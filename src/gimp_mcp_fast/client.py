"""Persistent bridge client with safe reconnect and dual-mode fallback."""

from __future__ import annotations

import ipaddress
import itertools
import socket
import threading
from pathlib import Path
from typing import Any

from .headless import HeadlessWorker
from .protocol import (
    BridgeError,
    ERR_GIMP,
    ERR_NOT_CONNECTED,
    ERR_PROTOCOL,
    ERR_TIMEOUT,
    ProtocolError,
    make_request,
    read_frame,
    write_frame,
)
from .security import STATE_FILENAME, get_runtime_dir, read_state_file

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


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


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
        self.live_runtime_dir = get_runtime_dir(runtime_dir)
        self.live_state_path = self.live_runtime_dir / STATE_FILENAME
        self.headless_runtime_dir = self.live_runtime_dir / "headless"
        self.mode_pref = mode
        self.timeout = timeout
        self._worker = HeadlessWorker(
            self.headless_runtime_dir,
            transport=headless_transport,
            idle_timeout=headless_idle_timeout,
            profile_dir=profile_dir,
        )
        self._sock: socket.socket | None = None
        self._state: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._id_counter = itertools.count(1)

    def _open_socket(self, state: dict[str, Any]) -> socket.socket:
        transport = state.get("transport")
        if transport == "unix":
            sock_path = state.get("path")
            if not isinstance(sock_path, str):
                raise BridgeError(ERR_PROTOCOL, "Invalid unix socket path in bridge state")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect(sock_path)
            return sock
        if transport == "tcp":
            host = str(state.get("host", "127.0.0.1"))
            if not _is_loopback_host(host):
                raise BridgeError(ERR_PROTOCOL, f"Refusing non-loopback bridge host: {host!r}")
            port = int(state["port"])
            if not (1 <= port <= 65535):
                raise BridgeError(ERR_PROTOCOL, f"Invalid bridge port: {port}")
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect((host, port))
            return sock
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
            live_state = read_state_file(self.live_state_path)
            if live_state is not None and self._try_connect_state_locked(live_state):
                return self._sock, self._state  # type: ignore[return-value]
            if self.mode_pref == "live":
                raise BridgeError(
                    ERR_NOT_CONNECTED,
                    "No running live GIMP bridge found. Open GIMP and click Tools -> MCP Fast Bridge -> Start MCP Fast Bridge, or run in auto/headless mode.",
                )

        if self.mode_pref in ("auto", "headless"):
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
