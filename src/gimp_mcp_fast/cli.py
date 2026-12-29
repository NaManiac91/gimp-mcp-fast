"""Command-line interface for gimp-mcp-fast.

Subcommands:
    serve             Run the MCP stdio server (dual-mode auto/live/headless)
    install-plugin    Install the self-contained GIMP 3.x plugin bridge
    uninstall-plugin  Remove the installed GIMP 3.x plugin bridge
    doctor            Inspect GIMP installations, runtime dir, and bridge health
    config            Print MCP client configuration JSON snippet
    bench             Measure local IPC round-trip latency
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .client import BridgeClient
from .discovery import GimpInstallation, detect_gimp_installations, pick_primary_installation
from .mcp_server import McpStdioServer
from .protocol import BridgeError, ERR_INVALID_ARG, ERR_PERMISSION_DENIED
from .security import (
    OUTPUT_DIR_ENV,
    STATE_FILENAME,
    get_output_dir,
    get_runtime_dir,
    read_state_file,
    remove_file_quietly,
    supports_unix_socket,
    validate_existing_private_dir,
)

_LAUNCHER_TEMPLATE = """#!/usr/bin/env python3
\"\"\"Executable GIMP 3.x plug-in entrypoint for gimp-mcp-fast.\"\"\"

import sys
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from gimp_mcp_fast.plugin.gimp_mcp_fast_plugin import launch_gimp_plugin

if __name__ == "__main__":
    launch_gimp_plugin()
"""

_COPY_FILES = (
    "__init__.py",
    "protocol.py",
    "security.py",
    "plugin/__init__.py",
    "plugin/bridge_core.py",
    "plugin/gimp_backend.py",
    "plugin/gimp_mcp_fast_plugin.py",
)


def _atomic_write_bytes(dst: Path, data: bytes, mode: int = 0o644) -> None:
    if dst.is_symlink():
        raise BridgeError(ERR_PERMISSION_DENIED, f"Refusing to overwrite symlink '{dst}'")
    fd, tmp_name = tempfile.mkstemp(prefix=".gimp-inst-", suffix=".tmp", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(data):
            count = os.write(fd, view[written:])
            if count <= 0:
                raise OSError(f"Short write to '{tmp_path}'")
            written += count
        os.close(fd)
        fd = -1
        os.replace(tmp_path, dst)
    except Exception:
        if fd >= 0:
            os.close(fd)
        remove_file_quietly(tmp_path)
        raise


def install_plugin_to(target_dir: Path, *, package_dir: Path | None = None) -> Path:
    """Copy the self-contained stdlib-only plugin bundle into ``target_dir`` without following symlinks."""
    pkg = package_dir or Path(__file__).resolve().parent
    if target_dir.is_symlink():
        raise BridgeError(ERR_PERMISSION_DENIED, f"Refusing to install into symlink '{target_dir}'")
    target_dir.mkdir(parents=True, exist_ok=True)
    bundle_root = target_dir / "gimp_mcp_fast"
    if bundle_root.is_symlink():
        raise BridgeError(ERR_PERMISSION_DENIED, f"Refusing to write into symlink '{bundle_root}'")
    for rel in _COPY_FILES:
        src = pkg / rel
        dst = bundle_root / rel
        if dst.parent.is_symlink():
            raise BridgeError(ERR_PERMISSION_DENIED, f"Refusing to write into symlink '{dst.parent}'")
        dst.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(dst, src.read_bytes(), mode=0o644)

    launcher = target_dir / "gimp-mcp-fast.py"
    _atomic_write_bytes(launcher, _LAUNCHER_TEMPLATE.encode("utf-8"), mode=0o755)
    return launcher


def uninstall_plugin_from(target_dir: Path) -> bool:
    """Remove an installed plugin directory only if it is a real dir containing our marker entrypoint."""
    if not os.path.lexists(target_dir):
        return False
    if target_dir.is_symlink() or not target_dir.is_dir():
        raise BridgeError(
            ERR_PERMISSION_DENIED,
            f"Refusing to remove '{target_dir}': not a real directory",
        )
    marker = target_dir / "gimp-mcp-fast.py"
    if marker.is_symlink() or not marker.is_file():
        raise BridgeError(
            ERR_PERMISSION_DENIED,
            f"Refusing to remove '{target_dir}': missing real gimp-mcp-fast.py marker file",
        )
    shutil.rmtree(target_dir)
    return True


def build_mcp_config_snippet(
    *,
    client_kind: str = "antigravity",
    mode: str = "auto",
    server_name: str = "gimp",
    python_executable: str | None = None,
    src_dir: Path | None = None,
    use_installed_cli: bool = False,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """Generate a ready-to-paste MCP server JSON config snippet."""
    env: dict[str, str] = {}
    if use_installed_cli:
        entry: dict[str, Any] = {
            "command": "gimp-mcp-fast",
            "args": ["serve", "--mode", mode],
        }
    else:
        py = python_executable or sys.executable or "python3"
        pkg_src = str((src_dir or Path(__file__).resolve().parent.parent).resolve())
        env["PYTHONPATH"] = pkg_src
        entry = {
            "command": py,
            "args": ["-m", "gimp_mcp_fast", "serve", "--mode", mode],
        }
    if output_dir:
        env[OUTPUT_DIR_ENV] = str(Path(output_dir).expanduser().resolve(strict=False))
    if env:
        entry["env"] = env
    if client_kind == "raw":
        return entry
    return {"mcpServers": {server_name: entry}}


def _resolve_target_plugin_dir(explicit: str | None) -> tuple[Path, GimpInstallation | None]:
    if explicit:
        return Path(explicit).expanduser(), None
    inst = pick_primary_installation()
    if inst is None:
        raise BridgeError("NOT_FOUND", "No GIMP 3.x installation detected; pass --target-dir explicitly.")
    return inst.plugins_dir(), inst


def _cmd_serve(args: argparse.Namespace) -> int:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise BridgeError(ERR_INVALID_ARG, "--timeout must be a positive finite number")
    runtime_dir = Path(args.runtime_dir).expanduser() if args.runtime_dir else None
    profile_dir = Path(args.profile_dir).expanduser() if args.profile_dir else None
    client = BridgeClient(
        runtime_dir=runtime_dir,
        mode=args.mode,
        timeout=args.timeout,
        profile_dir=profile_dir,
    )
    server = McpStdioServer(client)
    return server.serve()


def _cmd_install_plugin(args: argparse.Namespace) -> int:
    target, inst = _resolve_target_plugin_dir(args.target_dir)
    launcher = install_plugin_to(target)
    info = {
        "installed": True,
        "launcher": str(launcher),
        "plugin_dir": str(target),
        "gimp_kind": inst.kind if inst else "custom",
        "gimp_version": inst.version if inst else None,
        "next_step": "Restart GIMP, then open Tools -> MCP Fast Bridge -> Start MCP Fast Bridge.",
    }
    print(json.dumps(info, indent=2))
    return 0


def _cmd_uninstall_plugin(args: argparse.Namespace) -> int:
    target, _ = _resolve_target_plugin_dir(args.target_dir)
    removed = uninstall_plugin_from(target)
    print(json.dumps({"removed": removed, "plugin_dir": str(target)}, indent=2))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    installs = detect_gimp_installations()
    rdir = get_runtime_dir(args.runtime_dir)
    runtime_dir_safe = True
    runtime_dir_error: str | None = None
    state: dict[str, Any] | None = None
    try:
        validate_existing_private_dir(rdir)
        state = read_state_file(rdir / STATE_FILENAME)
    except BridgeError as exc:
        runtime_dir_safe = False
        runtime_dir_error = exc.message
    out_dir = get_output_dir()
    report: dict[str, Any] = {
        "version": __version__,
        "python": sys.version.split()[0],
        "unix_socket_supported": supports_unix_socket(rdir / "bridge.sock"),
        "runtime_dir": str(rdir),
        "runtime_dir_safe": runtime_dir_safe,
        "output_dir": str(out_dir) if out_dir is not None else None,
        "live_bridge_state_present": state is not None,
        "live_bridge_transport": state.get("transport") if state else None,
        "installations": [
            {
                "kind": inst.kind,
                "version": inst.version,
                "command": list(inst.command),
                "profile_dir": str(inst.profile_dir()),
                "plugin_dir": str(inst.plugins_dir()),
                "plugin_installed": (inst.plugins_dir() / "gimp-mcp-fast.py").is_file(),
            }
            for inst in installs
        ],
    }
    if runtime_dir_error is not None:
        report["runtime_dir_error"] = runtime_dir_error
    print(json.dumps(report, indent=2))
    return 0 if runtime_dir_safe else 1


def _cmd_config(args: argparse.Namespace) -> int:
    snippet = build_mcp_config_snippet(
        client_kind=args.client,
        mode=args.mode,
        server_name=args.name,
        use_installed_cli=args.installed_cli,
        output_dir=args.output_dir,
    )
    print(json.dumps(snippet, indent=2))
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    from .plugin.bridge_core import BridgeRouter
    from .plugin.gimp_mcp_fast_plugin import BridgeServer

    class _NoopBackend:
        mode = "bench"

        def get_version(self) -> str:
            return "bench"

        def list_images(self) -> list[dict[str, Any]]:
            return []

    import contextlib
    import threading

    with contextlib.ExitStack() as stack:
        if args.runtime_dir is None:
            rdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="gimp-mcp-bench-")))
        else:
            rdir = get_runtime_dir(args.runtime_dir)
        server = BridgeServer(
            BridgeRouter(_NoopBackend(), mode="bench"),  # type: ignore[arg-type]
            runtime_dir=rdir,
            transport=args.transport,
            write_discovery=True,
        )
        state = server.start()
        thread = threading.Thread(target=server.serve_main_thread, daemon=True)
        thread.start()
        client = BridgeClient(runtime_dir=rdir, mode="live")
        try:
            # Warm-up persistent socket connection
            client.call("ping")
            iterations = max(1, int(args.iterations))
            samples_ms: list[float] = []
            for _ in range(iterations):
                t0 = time.perf_counter()
                client.call("ping")
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
            samples_ms.sort()
            avg = sum(samples_ms) / len(samples_ms)
            p95 = samples_ms[min(len(samples_ms) - 1, int(round(0.95 * (len(samples_ms) - 1))))]
            print(
                json.dumps(
                    {
                        "transport": state["transport"],
                        "iterations": iterations,
                        "min_ms": round(samples_ms[0], 3),
                        "avg_ms": round(avg, 3),
                        "p95_ms": round(p95, 3),
                        "max_ms": round(samples_ms[-1], 3),
                    },
                    indent=2,
                )
            )
        finally:
            client.close()
            server.stop()
            thread.join(timeout=2.0)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gimp-mcp-fast",
        description="Zero-dependency, dual-mode high-performance MCP server for GIMP 3.x",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the MCP stdio server")
    p_serve.add_argument("--mode", choices=("auto", "live", "headless"), default="auto")
    p_serve.add_argument("--runtime-dir", default=None)
    p_serve.add_argument("--profile-dir", default=None)
    p_serve.add_argument("--timeout", type=float, default=120.0)
    p_serve.set_defaults(func=_cmd_serve)

    p_inst = sub.add_parser("install-plugin", help="Install the GIMP 3.x bridge plug-in")
    p_inst.add_argument("--target-dir", default=None)
    p_inst.set_defaults(func=_cmd_install_plugin)

    p_uninst = sub.add_parser("uninstall-plugin", help="Remove the GIMP 3.x bridge plug-in")
    p_uninst.add_argument("--target-dir", default=None)
    p_uninst.set_defaults(func=_cmd_uninstall_plugin)

    p_doc = sub.add_parser("doctor", help="Inspect GIMP installations and bridge readiness")
    p_doc.add_argument("--runtime-dir", default=None)
    p_doc.set_defaults(func=_cmd_doctor)

    p_cfg = sub.add_parser("config", help="Print MCP client configuration JSON snippet")
    p_cfg.add_argument("--client", choices=("antigravity", "claude", "cursor", "raw"), default="antigravity")
    p_cfg.add_argument("--mode", choices=("auto", "live", "headless"), default="auto")
    p_cfg.add_argument("--name", default="gimp")
    p_cfg.add_argument("--installed-cli", action="store_true")
    p_cfg.add_argument("--output-dir", default=None, help="Set GIMP_MCP_OUTPUT_DIR in generated config")
    p_cfg.set_defaults(func=_cmd_config)

    p_bench = sub.add_parser("bench", help="Benchmark local bridge IPC round-trip latency")
    p_bench.add_argument("--transport", choices=("auto", "unix", "tcp"), default="auto")
    p_bench.add_argument("--iterations", type=int, default=200)
    p_bench.add_argument("--runtime-dir", default=None)
    p_bench.set_defaults(func=_cmd_bench)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BridgeError as exc:
        print(f"Error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
