"""Managed warm headless GIMP 3.x worker (native and Flatpak).

Launches GIMP with ``-i --batch-interpreter=python-fu-eval`` and isolates all
stdout/stderr streams so GIMP/GTK/GEGL diagnostics can never corrupt the MCP
server's JSON-RPC stdio stream.
"""

from __future__ import annotations

import atexit
import collections
import math
import os
import signal
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from .discovery import GimpInstallation, pick_primary_installation
from .protocol import BridgeError, ERR_INVALID_ARG, ERR_NOT_FOUND, ERR_TIMEOUT
from .security import (
    ALLOWED_ROOTS_ENV,
    OUTPUT_DIR_ENV,
    STATE_FILENAME,
    ensure_private_dir,
    read_state_file,
    remove_file_quietly,
)

DEFAULT_START_TIMEOUT = 45.0
DEFAULT_IDLE_TIMEOUT = 900.0
DEFAULT_COMMAND_TIMEOUT = 120.0

# Minimal allowlist of host environment variables forwarded to headless GIMP.
_ALLOWED_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "TERM",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_DATA_DIRS",
        "XDG_CONFIG_DIRS",
        "DBUS_SESSION_BUS_ADDRESS",
        "FONTCONFIG_PATH",
        "FONTCONFIG_FILE",
        "GTK_THEME",
        "GDK_BACKEND",
        "BABL_PATH",
        "GEGL_PATH",
        "GIMP3_DIRECTORY",
        "SYSTEMROOT",
        "WINDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PATHEXT",
        "COMSPEC",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    }
)


def _sanitized_base_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        if key in _ALLOWED_ENV_KEYS or key.upper() in _ALLOWED_ENV_KEYS or key.startswith("LC_"):
            env[key] = val
    return env


def _append_flatpak_filesystem(cmd: list[str], path_str: str, mode: str) -> None:
    if path_str.startswith("/tmp/"):
        return
    if any(ch in path_str for ch in (":", ";", "\n", "\r", "\x00")):
        raise BridgeError(
            ERR_INVALID_ARG,
            f"Flatpak filesystem path contains unsupported separator character: {path_str!r}",
        )
    cmd.append(f"--filesystem={path_str}:{mode}")


def _package_src_root() -> Path:
    """Return the directory containing the ``gimp_mcp_fast`` package."""
    return Path(__file__).resolve().parent.parent


def build_headless_command(
    installation: GimpInstallation,
    *,
    runtime_dir: Path,
    src_root: Path | None = None,
    transport: str = "auto",
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
    command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
    profile_dir: Path | None = None,
    allowed_roots: str | None = None,
    output_dir: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build the subprocess argv and sanitized env for starting a headless GIMP bridge."""
    timeout_val = float(idle_timeout)
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise BridgeError(ERR_INVALID_ARG, "idle_timeout must be a positive finite number")
    cmd_timeout_val = float(command_timeout)
    if not math.isfinite(cmd_timeout_val) or cmd_timeout_val <= 0:
        raise BridgeError(ERR_INVALID_ARG, "command_timeout must be a positive finite number")

    pkg_root = str((src_root or _package_src_root()).resolve())
    rdir = str(runtime_dir.resolve())
    bootstrap = (
        f"import sys; sys.path.insert(0, {pkg_root!r}); "
        f"from gimp_mcp_fast.plugin.gimp_mcp_fast_plugin import run_headless_server; "
        f"run_headless_server(runtime_dir={rdir!r}, transport={transport!r}, "
        f"idle_timeout={timeout_val!r}, command_timeout={cmd_timeout_val!r})"
    )

    env = _sanitized_base_env()
    env["GIMP_MCP_RUNTIME_DIR"] = rdir
    if profile_dir is not None:
        env["GIMP3_DIRECTORY"] = str(profile_dir.resolve())
    roots_env = os.environ.get(ALLOWED_ROOTS_ENV) if allowed_roots is None else allowed_roots
    if roots_env:
        env[ALLOWED_ROOTS_ENV] = roots_env
    out_env = os.environ.get(OUTPUT_DIR_ENV) if output_dir is None else output_dir
    out_resolved: str | None = None
    if out_env and out_env.strip():
        out_resolved = str(Path(out_env.strip()).expanduser().resolve(strict=False))
        env[OUTPUT_DIR_ENV] = out_resolved

    if installation.kind == "flatpak":
        # Flatpak only forwards host environment variables explicitly passed via --env.
        cmd = [
            *installation.command[:2],  # "flatpak", "run"
            f"--env=GIMP_MCP_RUNTIME_DIR={rdir}",
        ]
        # Ensure custom runtime/profile/output/allowed_roots paths are reachable in stricter sandboxes.
        _append_flatpak_filesystem(cmd, rdir, "create")
        if profile_dir is not None:
            pdir = str(profile_dir.resolve())
            cmd.append(f"--env=GIMP3_DIRECTORY={pdir}")
            _append_flatpak_filesystem(cmd, pdir, "create")
        if roots_env:
            cmd.append(f"--env={ALLOWED_ROOTS_ENV}={roots_env}")
            for entry in roots_env.split(os.pathsep):
                cleaned = entry.strip()
                if cleaned:
                    root_resolved = str(Path(cleaned).expanduser().resolve(strict=False))
                    _append_flatpak_filesystem(cmd, root_resolved, "rw")
        if out_resolved is not None:
            cmd.append(f"--env={OUTPUT_DIR_ENV}={out_resolved}")
            _append_flatpak_filesystem(cmd, out_resolved, "create")
        cmd.extend(installation.command[2:])  # "org.gimp.GIMP"
    else:
        cmd = list(installation.command)

    cmd.extend(
        [
            "-i",
            "--no-splash",
            "--batch-interpreter=python-fu-eval",
            "-b",
            bootstrap,
            "--quit",
        ]
    )
    return cmd, env


def _stop_weak_worker(worker_ref: weakref.ReferenceType[HeadlessWorker]) -> None:
    worker = worker_ref()
    if worker is not None:
        worker.stop()


class HeadlessWorker:
    """Owns a single warm headless GIMP subprocess and its private runtime dir."""

    def __init__(
        self,
        runtime_dir: Path,
        *,
        installation: GimpInstallation | None = None,
        transport: str = "auto",
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
        profile_dir: Path | None = None,
    ) -> None:
        self.runtime_dir = runtime_dir
        self.state_path = self.runtime_dir / STATE_FILENAME
        self.installation = installation
        self.transport = transport
        self.idle_timeout = idle_timeout
        self.command_timeout = command_timeout
        self.profile_dir = profile_dir
        self._proc: subprocess.Popen[bytes] | None = None
        self._logs: collections.deque[str] = collections.deque(maxlen=200)
        self._log_lock = threading.Lock()
        self._drain_threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._atexit_registered = False
        self._owned_state_token: str | None = None
        self._owned_state_pid: int | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def recent_logs(self) -> str:
        with self._log_lock:
            return "\n".join(self._logs)

    def _drain_stream(self, stream: Any, label: str) -> None:
        try:
            for raw_line in iter(stream.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    with self._log_lock:
                        self._logs.append(f"[{label}] {line}")
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    @staticmethod
    def _remove_owned_state(
        state_path: Path,
        owned_token: str | None,
        owned_pid: int | None,
    ) -> None:
        """Delete bridge.json only when its contents still prove ownership by this specific worker."""
        if owned_token is None and owned_pid is None:
            return
        state = read_state_file(state_path)
        if state is None:
            return
        state_token = state.get("token")
        if owned_token is not None:
            if state_token != owned_token:
                return
        else:
            if state_token is not None or state.get("pid") != owned_pid:
                return
        remove_file_quietly(state_path)

    def _signal_proc(self, proc: subprocess.Popen[bytes], *, force: bool = False) -> None:
        if os.name == "posix" and hasattr(os, "killpg"):
            sig = signal.SIGKILL if force else signal.SIGTERM
            try:
                os.killpg(proc.pid, sig)
                return
            except OSError:
                pass
        if force:
            proc.kill()
        else:
            proc.terminate()

    def _terminate_proc(
        self,
        proc: subprocess.Popen[bytes] | None,
        *,
        state_path: Path | None = None,
        owned_token: str | None = None,
        owned_pid: int | None = None,
        timeout: float = 5.0,
    ) -> None:
        target_state_path = self.state_path if state_path is None else state_path
        if proc is None:
            self._remove_owned_state(target_state_path, owned_token, owned_pid)
            return
        try:
            if proc.poll() is None:
                self._signal_proc(proc, force=False)
                proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                self._signal_proc(proc, force=True)
                proc.wait(timeout=2.0)
            except (OSError, subprocess.SubprocessError):
                pass
        except OSError:
            pass
        finally:
            self._remove_owned_state(target_state_path, owned_token, owned_pid)

    def _join_drains(self, timeout: float = 0.5) -> None:
        with self._lock:
            threads = list(self._drain_threads)
            self._drain_threads.clear()
        for t in threads:
            t.join(timeout=timeout)

    def start(self, timeout: float = DEFAULT_START_TIMEOUT) -> dict[str, Any]:
        """Spawn the headless GIMP worker if needed and wait for its state file."""
        timed_out_proc: subprocess.Popen[bytes] | None = None
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                state = read_state_file(self.state_path)
                if state is not None:
                    return state

            inst = self.installation or pick_primary_installation()
            if inst is None:
                raise BridgeError(
                    ERR_NOT_FOUND,
                    "No GIMP 3.x installation found (checked native binaries and Flatpak org.gimp.GIMP)",
                )

            self.runtime_dir = ensure_private_dir(self.runtime_dir)
            self.state_path = self.runtime_dir / STATE_FILENAME
            self._owned_state_token = None
            self._owned_state_pid = None
            with self._log_lock:
                self._logs.clear()
            cmd, env = build_headless_command(
                inst,
                runtime_dir=self.runtime_dir,
                transport=self.transport,
                idle_timeout=self.idle_timeout,
                command_timeout=self.command_timeout,
                profile_dir=self.profile_dir,
            )
            pre_existing_state = read_state_file(self.state_path)
            pre_existing_token = pre_existing_state.get("token") if pre_existing_state else None
            pre_existing_pid = pre_existing_state.get("pid") if pre_existing_state else None
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=(os.name == "posix"),
            )
            self._proc = proc
            try:
                if not self._atexit_registered:
                    atexit.register(_stop_weak_worker, weakref.ref(self))
                    self._atexit_registered = True

                self._drain_threads.clear()
                for stream, label in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
                    if stream is not None:
                        t = threading.Thread(
                            target=self._drain_stream,
                            args=(stream, label),
                            name=f"gimp-headless-{label}",
                            daemon=True,
                        )
                        t.start()
                        self._drain_threads.append(t)

                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        code = proc.returncode
                        self._proc = None
                        threads = list(self._drain_threads)
                        self._drain_threads.clear()
                        break
                    state = read_state_file(self.state_path)
                    if state is not None:
                        is_stale = (
                            pre_existing_state is not None
                            and state.get("token") == pre_existing_token
                            and state.get("pid") == pre_existing_pid
                        )
                        if not is_stale and (inst.kind != "native" or state.get("pid") == proc.pid):
                            self._owned_state_token = state.get("token")
                            self._owned_state_pid = state.get("pid")
                            return state
                    time.sleep(0.05)
                else:
                    timed_out_proc = proc
                    timed_out_state = (self.state_path, self._owned_state_token, self._owned_state_pid)
                    self._proc = None
                    self._owned_state_token = None
                    self._owned_state_pid = None
                    code = None
                    threads = []
            except Exception:
                owned_tok = self._owned_state_token
                owned_pid = self._owned_state_pid
                state_p = self.state_path
                self._proc = None
                self._owned_state_token = None
                self._owned_state_pid = None
                self._terminate_proc(proc, state_path=state_p, owned_token=owned_tok, owned_pid=owned_pid)
                for t in list(self._drain_threads):
                    t.join(timeout=0.5)
                self._drain_threads.clear()
                raise

        if timed_out_proc is not None:
            # Release self._lock before terminating/waiting to prevent deadlock.
            self._terminate_proc(
                timed_out_proc,
                state_path=timed_out_state[0],
                owned_token=timed_out_state[1],
                owned_pid=timed_out_state[2],
            )
            self._join_drains(0.5)
            raise BridgeError(
                ERR_TIMEOUT,
                f"Timed out waiting {timeout:.1f}s for headless GIMP bridge.\n{self.recent_logs()}",
            )

        for t in threads:
            t.join(timeout=0.5)
        raise BridgeError(
            ERR_NOT_FOUND,
            f"Headless GIMP exited early (code {code}).\n{self.recent_logs()}",
        )

    def wait_exit(self, timeout: float = 3.0) -> bool:
        """Wait for an already-signaled headless worker to exit cleanly."""
        with self._lock:
            proc = self._proc
            state_path = self.state_path
            owned_token = self._owned_state_token
            owned_pid = self._owned_state_pid
        if proc is None:
            return True
        try:
            proc.wait(timeout=timeout)
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                    self._owned_state_token = None
                    self._owned_state_pid = None
            self._remove_owned_state(state_path, owned_token, owned_pid)
            return True
        except subprocess.TimeoutExpired:
            return False

    def stop(self, timeout: float = 5.0) -> None:
        """Terminate the managed headless GIMP subprocess cleanly."""
        with self._lock:
            proc = self._proc
            state_path = self.state_path
            owned_token = self._owned_state_token
            owned_pid = self._owned_state_pid
            self._proc = None
            self._owned_state_token = None
            self._owned_state_pid = None
        self._terminate_proc(
            proc,
            state_path=state_path,
            owned_token=owned_token,
            owned_pid=owned_pid,
            timeout=timeout,
        )
        self._join_drains(0.5)
