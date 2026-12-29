"""Integration tests for BridgeServer + BridgeClient over AF_UNIX and TCP+token."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path

from gimp_mcp_fast.client import BridgeClient
from gimp_mcp_fast.discovery import GimpInstallation
from gimp_mcp_fast.headless import build_headless_command
from gimp_mcp_fast.plugin.bridge_core import BridgeRouter
from gimp_mcp_fast.plugin.gimp_mcp_fast_plugin import BridgeServer
from gimp_mcp_fast.protocol import BridgeError, ERR_AUTH
from gimp_mcp_fast.security import supports_unix_socket
from tests.test_bridge_core import FakeBackend


class ClientServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(__file__).resolve().parent.parent / ".test_runtime"
        self._base.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=self._base)
        self.rdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_server(self, transport: str) -> tuple[BridgeServer, dict[str, object], threading.Thread]:
        router = BridgeRouter(FakeBackend(), mode="live")
        server = BridgeServer(router, runtime_dir=self.rdir, transport=transport, write_discovery=True)
        state = server.start()
        thread = threading.Thread(target=server.serve_main_thread, daemon=True)
        thread.start()
        return server, state, thread

    def test_unix_socket_round_trip_and_batch(self) -> None:
        if not supports_unix_socket(self.rdir / "bridge.sock"):
            self.skipTest("AF_UNIX path limit exceeded on this platform")
        server, state, thread = self._start_server("unix")
        client = BridgeClient(runtime_dir=self.rdir, mode="live")
        try:
            self.assertEqual(state["transport"], "unix")
            if os.name == "posix":
                self.assertEqual((self.rdir / "bridge.sock").stat().st_mode & 0o777, 0o600)
            pong = client.call("ping")
            self.assertTrue(pong["pong"])
            created = client.call("image_create", {"width": 640, "height": 480})
            self.assertEqual(created["width"], 640)
            snap = client.call("gimp_snapshot", {"image_id": created["image_id"], "format": "webp"})
            self.assertFalse(snap["cache_hit"])
            snap2 = client.call("gimp_snapshot", {"image_id": created["image_id"], "format": "webp"})
            self.assertTrue(snap2["cache_hit"])
        finally:
            client.close()
            server.stop()
            thread.join(timeout=2.0)

    def test_tcp_loopback_enforces_token_auth(self) -> None:
        server, state, thread = self._start_server("tcp")
        client = BridgeClient(runtime_dir=self.rdir, mode="live")
        try:
            self.assertEqual(state["transport"], "tcp")
            self.assertEqual(state["host"], "127.0.0.1")
            self.assertIsNotNone(state["token"])

            # Valid token succeeds
            self.assertTrue(client.call("ping")["pong"])

            # Bad token is rejected and call_direct does not corrupt cached connection.
            bad_state = {**state, "token": "not-the-right-token"}
            with self.assertRaises(BridgeError) as ctx:
                client.call_direct(bad_state, "ping")
            self.assertEqual(ctx.exception.code, ERR_AUTH)
            self.assertTrue(client.call("ping")["pong"])

            # Non-loopback TCP host is rejected.
            with self.assertRaises(BridgeError):
                client.call_direct({**state, "host": "10.0.0.5"}, "ping")
        finally:
            client.close()
            server.stop()
            thread.join(timeout=2.0)

    def test_build_headless_command_flatpak_and_native(self) -> None:
        fp = GimpInstallation("flatpak", ("flatpak", "run", "org.gimp.GIMP"), "3.2.8", self.rdir)
        cmd, env = build_headless_command(
            fp,
            runtime_dir=self.rdir / "rt",
            profile_dir=self.rdir / "prof",
            transport="tcp",
            allowed_roots=str(self.rdir / "allowed"),
            output_dir=str(self.rdir / "out"),
        )
        self.assertEqual(cmd[:2], ["flatpak", "run"])
        self.assertTrue(any(arg.startswith("--env=GIMP_MCP_RUNTIME_DIR=") for arg in cmd))
        self.assertTrue(any(arg.startswith("--env=GIMP3_DIRECTORY=") for arg in cmd))
        self.assertTrue(any(arg.startswith("--env=GIMP_MCP_ALLOWED_ROOTS=") for arg in cmd))
        self.assertTrue(any(arg.startswith("--env=GIMP_MCP_OUTPUT_DIR=") for arg in cmd))
        self.assertTrue(any(arg.startswith("--filesystem=") and arg.endswith(":create") for arg in cmd))
        self.assertIn("--batch-interpreter=python-fu-eval", cmd)
        self.assertIn("--quit", cmd)
        self.assertIn("GIMP_MCP_RUNTIME_DIR", env)
        self.assertIn("GIMP_MCP_ALLOWED_ROOTS", env)
        self.assertIn("GIMP_MCP_OUTPUT_DIR", env)

        with self.assertRaises(BridgeError):
            build_headless_command(fp, runtime_dir=self.rdir / "rt", idle_timeout=float("inf"))

        native = GimpInstallation("native", ("gimp-3.2",), "3.2.8", self.rdir)
        cmd_n, _ = build_headless_command(native, runtime_dir=self.rdir / "rt")
        self.assertEqual(cmd_n[0], "gimp-3.2")
        self.assertIn("-i", cmd_n)
