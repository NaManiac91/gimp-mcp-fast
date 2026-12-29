"""Persistent bridge client with safe reconnect and dual-mode fallback."""

from __future__ import annotations

import ipaddress
import itertools
import math
import os
import socket
import stat
import threading
from pathlib import Path
from typing import Any

from .headless import HeadlessWorker
from .protocol import (
    BridgeError,
    ERR_AUTH,
    ERR_GIMP,
    ERR_INVALID_ARG,
    ERR_NOT_CONNECTED,
    ERR_PERMISSION_DENIED,
    ERR_PROTOCOL,
    ERR_TIMEOUT,
    ProtocolError,
    make_request,
    read_frame,
    write_frame,
)
from .security import (
    STATE_FILENAME,
    ensure_private_dir,
    get_runtime_dir,
    is_loopback_host,
    read_state_file,
    validate_existing_private_dir,
)

DEFAULT_REQUEST_TIMEOUT = 120.0

_IDEMPOTENT_COMMANDS = frozenset(
    {
        "ping",
        "gimp_status",
        "image_list",
        "image_info",
        "gimp_snapshot",
        "pdb_search",
    }
)


_is_loopback_host = is_loopback_host


class BridgeClient:
    """Connects to a live GIMP plugin or spawns a warm headless GIMP worker."""

    def __init__(
        self,
        *,
        runtime_dir: Path | None = None,
        mode: str = "auto",  # "auto" | "live" | "headless"
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        headless_transport: str = "auto",
        headless_idle_timeout: float = 900.0,
        profile_dir: Path | None = None,
    ) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise BridgeError(ERR_INVALID_ARG, "timeout must be a positive finite number")
        timeout_val = float(timeout)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise BridgeError(ERR_INVALID_ARG, "timeout must be a positive finite number")
        self.live_runtime_dir = get_runtime_dir(runtime_dir)
        self.live_state_path = self.live_runtime_dir / STATE_FILENAME
        self.headless_runtime_dir = self.live_runtime_dir / "headless"
        self.mode_pref = mode
        self.timeout = timeout_val
        self._worker = HeadlessWorker(
            self.headless_runtime_dir,
            transport=headless_transport,
            idle_timeout=headless_idle_timeout,
            command_timeout=timeout_val,
            profile_dir=profile_dir,
        )
        self._sock: socket.socket | None = None
        self._state: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._id_counter = itertools.count(1)

    def _validate_unix_socket_path(self, sock_path: str) -> None:
        if not sock_path or "\x00" in sock_path:
            raise BridgeError(ERR_PROTOCOL, "Invalid unix socket path in bridge state")
        sock_p = Path(sock_path)
        allowed_dirs = (
            self.live_runtime_dir.resolve(strict=False),
            self.headless_runtime_dir.resolve(strict=False),
        )
        parent_resolved = sock_p.parent.resolve(strict=False)
        if parent_resolved not in allowed_dirs:
            raise BridgeError(
                ERR_PERMISSION_DENIED,
                f"Refusing unix socket outside runtime directory: '{sock_path}'",
            )
        validate_existing_private_dir(sock_p.parent)
        try:
            st = os.lstat(sock_p)
        except OSError as exc:
            raise BridgeError(ERR_NOT_CONNECTED, f"Unix socket not accessible: '{sock_path}'") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
            raise BridgeError(ERR_PERMISSION_DENIED, f"Bridge path '{sock_path}' must be a real unix socket")
        if os.name == "posix":
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise BridgeError(ERR_PERMISSION_DENIED, f"Unix socket '{sock_path}' is not owned by the current user")
            if (st.st_mode & 0o077) != 0:
                raise BridgeError(ERR_PERMISSION_DENIED, f"Unix socket '{sock_path}' permissions must be owner-only")

    def _open_socket(self, state: dict[str, Any]) -> socket.socket:
        transport = state.get("transport")
        if transport == "unix":
            sock_path = state.get("path")
            if not isinstance(sock_path, str):
                raise BridgeError(ERR_PROTOCOL, "Invalid unix socket path in bridge state")
            self._validate_unix_socket_path(sock_path)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(self.timeout)
                sock.connect(sock_path)
                return sock
            except Exception:
                try:
                    sock.close()
                except OSError:
                    pass
                raise
        if transport == "tcp":
            host = state.get("host", "127.0.0.1")
            if not isinstance(host, str) or not _is_loopback_host(host):
                raise BridgeError(ERR_PROTOCOL, f"Refusing non-loopback bridge host: {host!r}")
            token = state.get("token")
            if not isinstance(token, str) or not token:
                raise BridgeError(ERR_AUTH, "TCP bridge state requires a non-empty authentication token")
            raw_port = state.get("port")
            if isinstance(raw_port, bool) or not isinstance(raw_port, int):
                raise BridgeError(ERR_PROTOCOL, f"Invalid bridge port: {raw_port!r}")
            if not (1 <= raw_port <= 65535):
                raise BridgeError(ERR_PROTOCOL, f"Invalid bridge port: {raw_port}")
            host_clean = host.strip().strip("[]")
            family = socket.AF_INET
            try:
                if ipaddress.ip_address(host_clean).version == 6:
                    family = socket.AF_INET6
            except ValueError:
                pass
            sock = socket.socket(family, socket.SOCK_STREAM)
            try:
                sock.settimeout(self.timeout)
                sock.connect((host_clean, raw_port))
                return sock
            except Exception:
                try:
                    sock.close()
                except OSError:
                    pass
                raise
        raise BridgeError(ERR_PROTOCOL, f"Unsupported bridge transport: {transport!r}")

    def _disconnect_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _try_connect_state_locked(self, state: dict[str, Any]) -> bool:
        try:
            sock = self._open_socket(state)
        except (OSError, KeyError, ValueError, BridgeError):
            return False
        self._sock = sock
        self._state = state
        return True

    def _ensure_connected_locked(self) -> tuple[socket.socket, dict[str, Any]]:
        if self._sock is not None and self._state is not None:
            return self._sock, self._state

        if self.mode_pref in ("auto", "live"):
            validate_existing_private_dir(self.live_runtime_dir)
            live_state = read_state_file(self.live_state_path)
            if live_state is not None and self._try_connect_state_locked(live_state):
                return self._sock, self._state  # type: ignore[return-value]
            if self.mode_pref == "live":
                raise BridgeError(
                    ERR_NOT_CONNECTED,
                    "No running live GIMP bridge found. Open GIMP and click Tools -> MCP Fast Bridge -> Start MCP Fast Bridge, or run in auto/headless mode.",
                )

        if self.mode_pref in ("auto", "headless"):
            if os.path.lexists(self.live_runtime_dir):
                validate_existing_private_dir(self.live_runtime_dir)
            else:
                ensure_private_dir(self.live_runtime_dir)
            state = self._worker.start()
            if self._try_connect_state_locked(state):
                return self._sock, self._state  # type: ignore[return-value]
            raise BridgeError(ERR_NOT_CONNECTED, "Failed to connect to started headless GIMP worker")

        raise BridgeError(ERR_PROTOCOL, f"Invalid client mode: {self.mode_pref!r}")

    def _raise_from_response(self, resp: dict[str, Any]) -> Any:
        if resp.get("ok"):
            return resp.get("result")
        err = resp.get("error") or {}
        raise BridgeError(
            str(err.get("code", ERR_GIMP)),
            str(err.get("message", "Unknown GIMP bridge error")),
            details=err.get("details") if isinstance(err.get("details"), dict) else None,
        )

    def call(self, cmd: str, params: dict[str, Any] | None = None) -> Any:
        """Send a request over the persistent socket, retrying safely only when idempotent."""
        payload_params = params if params is not None else {}
        can_retry = cmd in _IDEMPOTENT_COMMANDS or (cmd == "pdb_call" and bool(payload_params.get("describe_only")))
        with self._lock:
            last_error: Exception | None = None
            max_attempts = 2 if can_retry else 1
            for attempt in range(max_attempts):
                sock, state = self._ensure_connected_locked()
                req_id = next(self._id_counter)
                req = make_request(req_id, cmd, payload_params, token=state.get("token"))
                try:
                    write_frame(sock, req)
                except ProtocolError:
                    # Request itself was invalid/oversized; never retry or drop live socket.
                    raise
                except OSError as exc:
                    self._disconnect_locked()
                    self._state = None
                    last_error = exc
                    if attempt == 0 and can_retry:
                        continue
                    raise BridgeError(ERR_NOT_CONNECTED, f"Lost connection sending '{cmd}': {exc}") from exc

                try:
                    resp = read_frame(sock, timeout=self.timeout)
                except socket.timeout as exc:
                    self._disconnect_locked()
                    raise BridgeError(ERR_TIMEOUT, f"GIMP command '{cmd}' timed out after {self.timeout:.1f}s") from exc
                except ProtocolError:
                    self._disconnect_locked()
                    raise
                except (EOFError, OSError) as exc:
                    self._disconnect_locked()
                    self._state = None
                    last_error = exc
                    if attempt == 0 and can_retry:
                        continue
                    raise BridgeError(ERR_NOT_CONNECTED, f"Lost connection waiting for '{cmd}': {exc}") from exc

                if resp.get("id") != req_id:
                    self._disconnect_locked()
                    self._state = None
                    raise ProtocolError(
                        f"Bridge response id mismatch: expected {req_id!r}, got {resp.get('id')!r}"
                    )
                return self._raise_from_response(resp)
            raise BridgeError(ERR_NOT_CONNECTED, f"Failed to execute '{cmd}': {last_error}")

    def call_direct(self, state: dict[str, Any], cmd: str, params: dict[str, Any] | None = None) -> Any:
        """Send a one-shot request to an explicit bridge state without altering cached state."""
        sock = self._open_socket(state)
        try:
            with self._lock:
                req_id = next(self._id_counter)
            req = make_request(req_id, cmd, params or {}, token=state.get("token"))
            write_frame(sock, req)
            resp = read_frame(sock, timeout=self.timeout)
            if resp.get("id") != req_id:
                raise ProtocolError(
                    f"Bridge response id mismatch: expected {req_id!r}, got {resp.get('id')!r}"
                )
            return self._raise_from_response(resp)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        """Close the client socket and gracefully stop any managed headless worker."""
        sent_shutdown = False
        with self._lock:
            sock = self._sock
            state = self._state
            if sock is not None and state is not None and state.get("mode") == "headless":
                try:
                    write_frame(
                        sock,
                        make_request(next(self._id_counter), "shutdown", {}, token=state.get("token")),
                    )
                    read_frame(sock, timeout=3.0)
                    sent_shutdown = True
                except (OSError, EOFError, BridgeError):
                    pass
            self._disconnect_locked()
            self._state = None
        if sent_shutdown and self._worker.wait_exit(timeout=3.0):
            return
        self._worker.stop()
