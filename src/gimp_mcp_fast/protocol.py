"""Length-prefixed JSON wire protocol shared by server, client, and plugin.

This module uses Python stdlib only so it can be copied directly into GIMP's
plug-ins directory alongside the bridge plugin without external dependencies.
"""

from __future__ import annotations

import json
import math
import re
import socket
import struct
import time
from typing import Any

_HEX_RE = re.compile(r"^[0-9a-f]+$")

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB hard safety cap
MAX_PREAUTH_FRAME_BYTES = 8 * 1024  # 8 KiB cap before token authentication
DEFAULT_FRAME_TIMEOUT = 120.0
_HEADER = struct.Struct(">I")

# Structured error codes shared between bridge and MCP tool responses.
ERR_INVALID_ARG = "INVALID_ARG"
ERR_NOT_FOUND = "NOT_FOUND"
ERR_NOT_CONNECTED = "NOT_CONNECTED"
ERR_PERMISSION_DENIED = "PERMISSION_DENIED"
ERR_TIMEOUT = "TIMEOUT"
ERR_PROTOCOL = "PROTOCOL_ERROR"
ERR_AUTH = "AUTH_FAILED"
ERR_GIMP = "GIMP_ERROR"
ERR_INTERNAL = "INTERNAL_ERROR"


class BridgeError(Exception):
    """Structured error raised on either side of the GIMP bridge."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ProtocolError(BridgeError):
    """Raised when a wire frame is malformed, truncated, or exceeds limits."""

    def __init__(self, message: str) -> None:
        super().__init__(ERR_PROTOCOL, message)


def reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


_reject_non_finite_constant = reject_non_finite_constant


def encode_frame(payload: dict[str, Any], max_bytes: int = MAX_FRAME_BYTES) -> bytes:
    """Serialize a dict as a 4-byte big-endian length-prefixed UTF-8 JSON frame."""
    try:
        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"Cannot encode JSON payload: {exc}") from exc
    if len(body) > max_bytes:
        raise ProtocolError(f"Frame size {len(body)} bytes exceeds limit {max_bytes}")
    return _HEADER.pack(len(body)) + body


def _recv_exact(sock: socket.socket, count: int, deadline: float | None = None) -> bytes:
    """Read exactly ``count`` bytes from ``sock`` enforcing an optional total deadline."""
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("Frame read deadline exceeded")
            sock.settimeout(left)
        chunk = sock.recv(min(remaining, 65536))
        if not chunk:
            if not chunks:
                raise EOFError("Connection closed cleanly")
            raise ProtocolError("Connection closed mid-frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(
    sock: socket.socket,
    max_bytes: int = MAX_FRAME_BYTES,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Read and decode a single length-prefixed JSON object frame from ``sock``."""
    prev_timeout = sock.gettimeout()
    effective_timeout = timeout if timeout is not None else prev_timeout
    deadline = (time.monotonic() + effective_timeout) if effective_timeout is not None else None
    try:
        header = _recv_exact(sock, _HEADER.size, deadline=deadline)
        (length,) = _HEADER.unpack(header)
        if length == 0 or length > max_bytes:
            raise ProtocolError(f"Invalid frame length: {length} (max {max_bytes})")
        raw = _recv_exact(sock, length, deadline=deadline)
    finally:
        try:
            sock.settimeout(prev_timeout)
        except OSError:
            pass

    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ProtocolError(f"Invalid JSON payload: {exc}") from exc
    if not isinstance(data, dict):
        raise ProtocolError("Wire frame payload must be a JSON object")
    return data


def write_frame(
    sock: socket.socket,
    payload: dict[str, Any],
    max_bytes: int = MAX_FRAME_BYTES,
) -> None:
    """Encode and send a single length-prefixed JSON frame over ``sock``."""
    sock.sendall(encode_frame(payload, max_bytes=max_bytes))


def make_request(
    req_id: int | str,
    cmd: str,
    params: dict[str, Any] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Build a bridge request envelope."""
    req: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "id": req_id,
        "cmd": cmd,
        "params": params if params is not None else {},
    }
    if token is not None:
        req["token"] = token
    return req


def make_response(
    req_id: int | str | None,
    *,
    result: Any = None,
    error: BridgeError | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bridge response envelope."""
    resp: dict[str, Any] = {"v": PROTOCOL_VERSION, "id": req_id}
    if error is not None:
        resp["ok"] = False
        resp["error"] = error.to_dict() if isinstance(error, BridgeError) else error
    else:
        resp["ok"] = True
        resp["result"] = result
    return resp


def _normalize_rgb(nums: list[float]) -> tuple[float, float, float]:
    if any(c > 1.0 for c in nums[:3]):
        return (nums[0] / 255.0, nums[1] / 255.0, nums[2] / 255.0)
    return (nums[0], nums[1], nums[2])


def parse_color(value: Any) -> tuple[float, float, float, float]:
    """Parse hex, named, rgb/rgba string, or numeric sequence into 0..1 RGBA."""
    named = {
        "transparent": (0.0, 0.0, 0.0, 0.0),
        "black": (0.0, 0.0, 0.0, 1.0),
        "white": (1.0, 1.0, 1.0, 1.0),
        "red": (1.0, 0.0, 0.0, 1.0),
        "green": (0.0, 1.0, 0.0, 1.0),
        "blue": (0.0, 0.0, 1.0, 1.0),
        "yellow": (1.0, 1.0, 0.0, 1.0),
        "cyan": (0.0, 1.0, 1.0, 1.0),
        "magenta": (1.0, 0.0, 1.0, 1.0),
        "gray": (0.5, 0.5, 0.5, 1.0),
        "grey": (0.5, 0.5, 0.5, 1.0),
    }
    if isinstance(value, str):
        text = value.strip().lower()
        if text in named:
            return named[text]
        if text.startswith("#"):
            hx = text[1:]
            if len(hx) in (3, 4):
                hx = "".join(ch * 2 for ch in hx)
            if len(hx) not in (6, 8) or not _HEX_RE.fullmatch(hx):
                raise BridgeError(ERR_INVALID_ARG, f"Invalid hex color: {value!r}")
            r = int(hx[0:2], 16) / 255.0
            g = int(hx[2:4], 16) / 255.0
            b = int(hx[4:6], 16) / 255.0
            a = int(hx[6:8], 16) / 255.0 if len(hx) == 8 else 1.0
            return (r, g, b, a)
        if text.startswith(("rgb(", "rgba(")) and text.endswith(")"):
            inner = text[text.index("(") + 1 : -1]
            parts = [p.strip() for p in inner.split(",")]
            if len(parts) not in (3, 4):
                raise BridgeError(ERR_INVALID_ARG, f"Invalid rgb/rgba color: {value!r}")
            try:
                nums = [float(p) for p in parts]
            except (ValueError, OverflowError) as exc:
                raise BridgeError(ERR_INVALID_ARG, f"Invalid rgb/rgba color: {value!r}") from exc
            if any(not math.isfinite(c) for c in nums):
                raise BridgeError(ERR_INVALID_ARG, f"Invalid rgb/rgba color: {value!r}")
            r, g, b = _normalize_rgb(nums)
            a = nums[3] if len(nums) == 4 else 1.0
            if a > 1.0:
                a /= 255.0
            return _clamp_rgba(r, g, b, a, value)
        raise BridgeError(ERR_INVALID_ARG, f"Unsupported color format: {value!r}")

    if isinstance(value, (list, tuple)) and len(value) in (3, 4):
        if any(isinstance(c, bool) for c in value):
            raise BridgeError(ERR_INVALID_ARG, f"Invalid color sequence: {value!r}")
        try:
            nums = [float(c) for c in value]
        except (TypeError, ValueError, OverflowError) as exc:
            raise BridgeError(ERR_INVALID_ARG, f"Invalid color sequence: {value!r}") from exc
        if any(not math.isfinite(c) for c in nums):
            raise BridgeError(ERR_INVALID_ARG, f"Invalid color sequence: {value!r}")
        r, g, b = _normalize_rgb(nums)
        a = nums[3] if len(nums) == 4 else 1.0
        if a > 1.0:
            a /= 255.0
        return _clamp_rgba(r, g, b, a, value)

    raise BridgeError(ERR_INVALID_ARG, f"Invalid color value: {value!r}")


def srgb_to_linear(channel: float) -> float:
    """Convert an sRGB channel value in [0.0, 1.0] to linear RGB (IEC 61966-2-1)."""
    if channel <= 0.04045:
        return channel / 12.92
    return ((channel + 0.055) / 1.055) ** 2.4


def _clamp_rgba(r: float, g: float, b: float, a: float, raw: Any) -> tuple[float, float, float, float]:
    vals = (r, g, b, a)
    if any(not math.isfinite(c) or not (0.0 <= c <= 1.0) for c in vals):
        raise BridgeError(ERR_INVALID_ARG, f"Color channels out of range: {raw!r}")
    return vals
