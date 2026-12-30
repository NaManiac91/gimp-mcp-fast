"""GIMP 3.x bridge server and Gimp.PlugIn entry point.

Runs the socket listener on a daemon thread and executes every GIMP API call
on the plugin process's main thread via a bounded FIFO queue so libgimp wire
calls remain strictly single-threaded and deadlock-free.
"""

from __future__ import annotations

import ipaddress
import math
import os
import queue
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..protocol import (
    BridgeError,
    ERR_AUTH,
    ERR_INTERNAL,
    ERR_INVALID_ARG,
    ERR_NOT_CONNECTED,
    ERR_PROTOCOL,
    ERR_TIMEOUT,
    MAX_FRAME_BYTES,
    MAX_PREAUTH_FRAME_BYTES,
    PROTOCOL_VERSION,
    ProtocolError,
    make_response,
    read_frame,
    write_frame,
)
from ..security import (
    SOCKET_FILENAME,
    STATE_FILENAME,
    acquire_server_lock,
    ensure_private_dir,
    generate_token,
    get_runtime_dir,
    is_loopback_host,
    release_server_lock,
    remove_file_quietly,
    supports_unix_socket,
    verify_token,
    write_state_file,
)
from .bridge_core import BridgeRouter

DEFAULT_COMMAND_TIMEOUT = 120.0
PREAUTH_TIMEOUT = 5.0
MAX_PENDING_REQUESTS = 32
MAX_CONCURRENT_CLIENTS = 8
MAX_AUTH_FAILURES = 3


@dataclass
class _WorkItem:
    cmd: str
    params: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BridgeError | None = None


class BridgeServer:
    """Thread-safe socket server forwarding framed commands to a ``BridgeRouter``."""

    def __init__(
        self,
        router: BridgeRouter,
        *,
        runtime_dir: Path | None = None,
        transport: str = "auto",  # "auto" | "unix" | "tcp"
        tcp_host: str = "127.0.0.1",
        tcp_port: int = 0,
        require_token: bool | None = None,
        idle_timeout: float | None = None,
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
        write_discovery: bool = True,
    ) -> None:
        if not is_loopback_host(tcp_host):
            raise BridgeError(ERR_PROTOCOL, f"Refusing non-loopback tcp_host: {tcp_host!r}")
        if not isinstance(command_timeout, (int, float)) or isinstance(command_timeout, bool):
            raise BridgeError(ERR_INVALID_ARG, "command_timeout must be a positive finite number")
        cmd_timeout_val = float(command_timeout)
        if not math.isfinite(cmd_timeout_val) or cmd_timeout_val <= 0:
            raise BridgeError(ERR_INVALID_ARG, "command_timeout must be a positive finite number")
        self.router = router
        self.runtime_dir = ensure_private_dir(get_runtime_dir(runtime_dir))
        self.state_path = self.runtime_dir / STATE_FILENAME
        self.socket_path = self.runtime_dir / SOCKET_FILENAME
        self.transport_pref = transport
        self.tcp_host = tcp_host.strip()
        self.tcp_port = tcp_port
        self.idle_timeout = idle_timeout
        self.command_timeout = cmd_timeout_val
        self.write_discovery = write_discovery

        self._work_queue: queue.Queue[_WorkItem] = queue.Queue(maxsize=MAX_PENDING_REQUESTS)
        self._client_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CLIENTS)
        self._stop_event = threading.Event()
        self._cleaned_up = False
        self._last_activity = time.monotonic()
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._lock_fd: int | None = None
        self._started = False
        self.transport = "unix"
        self.address: dict[str, Any] = {}
        self.token: str | None = None
        self._require_token = require_token

    def start(self) -> dict[str, Any]:
        """Acquire runtime lock, bind socket, publish discovery state, and start listener."""
        if self.transport_pref == "unix" and not supports_unix_socket(self.socket_path):
            raise BridgeError(ERR_PROTOCOL, f"AF_UNIX socket unsupported or path too long: {self.socket_path}")
        use_unix = self.transport_pref == "unix" or (
            self.transport_pref == "auto" and supports_unix_socket(self.socket_path)
        )
        self._lock_fd = acquire_server_lock(self.runtime_dir)
        cleanup_stale = getattr(self.router.backend, "cleanup_stale_temps", None)
        if callable(cleanup_stale):
            try:
                cleanup_stale()
            except Exception:
                pass
        sock: socket.socket | None = None
        try:
            if use_unix:
                remove_file_quietly(self.socket_path)
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.bind(str(self.socket_path))
                os.chmod(self.socket_path, 0o600)
                sock.listen(8)
                sock.settimeout(0.5)
                self.transport = "unix"
                self.address = {"transport": "unix", "path": str(self.socket_path)}
                self.token = generate_token() if self._require_token else None
            else:
                host_clean = self.tcp_host.strip("[]")
                family = socket.AF_INET
                try:
                    if ipaddress.ip_address(host_clean).version == 6:
                        family = socket.AF_INET6
                except ValueError:
                    pass
                sock = socket.socket(family, socket.SOCK_STREAM)
                if os.name == "nt":
                    exclusive_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                    if exclusive_opt is not None:
                        sock.setsockopt(socket.SOL_SOCKET, exclusive_opt, 1)
                else:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host_clean, self.tcp_port))
                sock_name = sock.getsockname()
                host, port = sock_name[0], sock_name[1]
                sock.listen(8)
                sock.settimeout(0.5)
                self.transport = "tcp"
                self.address = {"transport": "tcp", "host": host, "port": port}
                self.token = generate_token() if (self._require_token is not False) else None

            state = {
                **self.address,
                "mode": self.router.mode,
                "pid": os.getpid(),
                "token": self.token,
                "started_at": time.time(),
            }
            if self.write_discovery:
                write_state_file(self.state_path, state)
        except Exception:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            if use_unix:
                remove_file_quietly(self.socket_path)
            release_server_lock(self._lock_fd)
            self._lock_fd = None
            raise

        self._started = True
        self._listener = sock
        self._accept_thread = threading.Thread(target=self._accept_loop, name="gimp-mcp-accept", daemon=True)
        self._accept_thread.start()
        return state

    def request_stop(self) -> None:
        """Signal the server to stop gracefully from any thread or signal handler."""
        self._stop_event.set()

    def _drain_pending_queue(self) -> None:
        while True:
            try:
                item = self._work_queue.get_nowait()
            except queue.Empty:
                break
            item.error = BridgeError(ERR_NOT_CONNECTED, "Bridge server is shutting down")
            item.done.set()

    def stop(self) -> None:
        """Stop accepting connections, wake queued callers, and remove socket/state files."""
        self._stop_event.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        self._drain_pending_queue()
        if self._started:
            if self.transport == "unix":
                remove_file_quietly(self.socket_path)
            if self.write_discovery:
                remove_file_quietly(self.state_path)
            self._started = False
        if self._lock_fd is not None:
            lock_fd = self._lock_fd
            self._lock_fd = None
            release_server_lock(lock_fd)

    def _cleanup_backend_on_main_thread(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        cleanup_fn = getattr(self.router.backend, "cleanup", None)
        if callable(cleanup_fn):
            try:
                cleanup_fn()
            except Exception:
                pass

    def serve_main_thread(self) -> None:
        """Process queued GIMP commands on the calling (main) thread until stopped."""
        try:
            while not self._stop_event.is_set():
                if self.idle_timeout is not None and (time.monotonic() - self._last_activity) > self.idle_timeout:
                    break
                try:
                    item = self._work_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if item.cancelled.is_set():
                    item.error = BridgeError(ERR_TIMEOUT, f"Command '{item.cmd}' cancelled after timeout")
                    item.done.set()
                    continue
                self._last_activity = time.monotonic()
                try:
                    if item.cmd == "shutdown":
                        item.result = {"shutting_down": True}
                        self._stop_event.set()
                    else:
                        item.result = self.router.dispatch(item.cmd, item.params)
                except BridgeError as exc:
                    item.error = exc
                except Exception as exc:
                    item.error = BridgeError(ERR_INTERNAL, str(exc))
                finally:
                    item.done.set()
        finally:
            self.stop()
            self._cleanup_backend_on_main_thread()

    def _accept_loop(self) -> None:
        assert self._listener is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._client_slots.acquire(blocking=False):
                try:
                    conn.settimeout(1.0)
                    write_frame(
                        conn,
                        make_response(None, error=BridgeError(ERR_TIMEOUT, "Too many concurrent bridge clients")),
                    )
                except (OSError, BridgeError):
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
                continue
            worker = threading.Thread(
                target=self._handle_client,
                args=(conn,),
                name="gimp-mcp-client",
                daemon=True,
            )
            worker.start()

    def _safe_write(self, conn: socket.socket, payload: dict[str, Any]) -> bool:
        try:
            write_frame(conn, payload)
            return True
        except ProtocolError as exc:
            err_resp = make_response(payload.get("id"), error=exc)
            try:
                write_frame(conn, err_resp)
            except (OSError, BridgeError):
                return False
            return True
        except OSError:
            return False

    @staticmethod
    def _close_after_error(conn: socket.socket) -> None:
        """Half-close and briefly drain unread TCP bytes so the peer gets the error frame instead of RST."""
        if conn.family == getattr(socket, "AF_UNIX", None):
            return
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            return
        deadline = time.monotonic() + 0.25
        try:
            drained = 0
            # Bound draining by both wall-clock deadline and bytes so slow-drip peers cannot stall a slot.
            while drained < 262144:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                conn.settimeout(remaining)
                chunk = conn.recv(8192)
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass

    def _handle_client(self, conn: socket.socket) -> None:
        authenticated = self.token is None
        auth_failures = 0
        try:
            while not self._stop_event.is_set():
                frame_limit = MAX_FRAME_BYTES if authenticated else MAX_PREAUTH_FRAME_BYTES
                read_timeout = self.command_timeout if authenticated else PREAUTH_TIMEOUT
                conn.settimeout(read_timeout)
                try:
                    req = read_frame(conn, max_bytes=frame_limit, timeout=read_timeout)
                except (EOFError, socket.timeout):
                    # Close quietly on clean EOF or idle/pre-auth timeout so no unsolicited frame pollutes client state.
                    break
                except BridgeError as exc:
                    if self._safe_write(conn, make_response(None, error=exc)):
                        self._close_after_error(conn)
                    break

                req_id = req.get("id")
                if not (req_id is None or isinstance(req_id, str) or (isinstance(req_id, int) and not isinstance(req_id, bool))):
                    if not authenticated:
                        auth_failures += 1
                    self._safe_write(
                        conn,
                        make_response(None, error=BridgeError(ERR_PROTOCOL, "Request 'id' must be string, integer, or null")),
                    )
                    if not authenticated and auth_failures >= MAX_AUTH_FAILURES:
                        break
                    continue
                if not verify_token(req.get("token"), self.token):
                    authenticated = False
                    auth_failures += 1
                    self._safe_write(
                        conn,
                        make_response(req_id, error=BridgeError(ERR_AUTH, "Invalid or missing bridge token")),
                    )
                    if auth_failures >= MAX_AUTH_FAILURES:
                        break
                    continue
                authenticated = True
                auth_failures = 0

                version = req.get("v")
                if type(version) is not int or version != PROTOCOL_VERSION:
                    self._safe_write(
                        conn,
                        make_response(
                            req_id,
                            error=BridgeError(ERR_PROTOCOL, f"Unsupported protocol version: {version!r}"),
                        ),
                    )
                    continue

                cmd = req.get("cmd")
                raw_params = req.get("params")
                params = {} if raw_params is None else raw_params
                if not isinstance(cmd, str) or not isinstance(params, dict):
                    self._safe_write(
                        conn,
                        make_response(
                            req_id,
                            error=BridgeError(ERR_PROTOCOL, "Request requires string 'cmd' and object 'params'"),
                        ),
                    )
                    continue

                self._last_activity = time.monotonic()
                item = _WorkItem(cmd=cmd, params=params)
                try:
                    self._work_queue.put(item, timeout=5.0)
                except queue.Full:
                    self._safe_write(
                        conn,
                        make_response(req_id, error=BridgeError(ERR_TIMEOUT, "Bridge command queue is full")),
                    )
                    continue

                if not item.done.wait(timeout=self.command_timeout):
                    item.cancelled.set()
                    self._safe_write(
                        conn,
                        make_response(req_id, error=BridgeError(ERR_TIMEOUT, f"Command '{cmd}' timed out")),
                    )
                    continue

                if item.error is not None:
                    ok = self._safe_write(conn, make_response(req_id, error=item.error))
                else:
                    ok = self._safe_write(conn, make_response(req_id, result=item.result))
                if not ok or cmd == "shutdown":
                    break
        except (OSError, BridgeError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            self._client_slots.release()


def run_headless_server(
    runtime_dir: str | None = None,
    transport: str = "auto",
    idle_timeout: float = 900.0,
    command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
) -> None:
    """Entry point executed inside ``gimp -i --batch-interpreter=python-fu-eval``."""
    from .gimp_backend import Gimp3Backend

    rdir = Path(runtime_dir) if runtime_dir else get_runtime_dir()
    backend = Gimp3Backend(mode="headless", runtime_dir=rdir)
    router = BridgeRouter(backend, mode="headless")
    server = BridgeServer(
        router,
        runtime_dir=rdir,
        transport=transport,
        idle_timeout=idle_timeout,
        command_timeout=command_timeout,
        write_discovery=True,
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        server.request_stop()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    server.start()
    server.serve_main_thread()


def launch_gimp_plugin() -> None:
    """Register and run the GIMP 3.x plugin inside GIMP's Python host."""
    import gi

    gi.require_version("Gimp", "3.0")
    from gi.repository import GLib, GObject, Gimp

    class GimpMcpFastPlugin(Gimp.PlugIn):
        def do_set_i18n(self, name: str) -> bool:
            return False

        def do_query_procedures(self) -> list[str]:
            return ["plug-in-gimp-mcp-fast-start"]

        def do_create_procedure(self, name: str) -> Any:
            proc = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PLUGIN, self._run, None)
            proc.set_menu_label("Start MCP Fast Bridge")
            proc.set_documentation(
                "Start the gimp-mcp-fast local bridge server",
                "Starts a low-latency local socket server so MCP clients can control this GIMP session.",
                name,
            )
            proc.set_attribution("gimp-mcp-fast", "gimp-mcp-fast contributors", "2026")
            proc.add_enum_argument(
                "run-mode",
                "Run mode",
                "The run mode",
                Gimp.RunMode,
                Gimp.RunMode.INTERACTIVE,
                GObject.ParamFlags.READWRITE,
            )
            proc.add_menu_path("<Image>/Tools/MCP Fast Bridge")
            if hasattr(Gimp, "ProcedureSensitivityMask"):
                proc.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.ALWAYS)
            return proc

        def _run(self, procedure: Any, config: Any, data: Any) -> Any:
            from .gimp_backend import Gimp3Backend

            rdir = get_runtime_dir()
            backend = Gimp3Backend(mode="live", runtime_dir=rdir)
            router = BridgeRouter(backend, mode="live")
            server = BridgeServer(router, runtime_dir=rdir, transport="auto", write_discovery=True)
            server.start()
            server.serve_main_thread()
            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

    Gimp.main(GimpMcpFastPlugin.__gtype__, sys.argv)
