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
        if os.name == "posix":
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

        native = GimpInstallation("native", ("gimp-3.2",), "3.2.8", self.rdir)
        with self.assertRaises(BridgeError):
            build_headless_command(native, runtime_dir=self.rdir / "rt", idle_timeout=float("inf"))

        cmd_n, _ = build_headless_command(native, runtime_dir=self.rdir / "rt")
        self.assertEqual(cmd_n[0], "gimp-3.2")
        self.assertIn("-i", cmd_n)

    def test_headless_sanitizes_env_and_validates_flatpak_paths(self) -> None:
        from unittest import mock

        native = GimpInstallation("native", ("gimp-3.2",), "3.2.8", self.rdir)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret", "AWS_SECRET_ACCESS_KEY": "aws-secret"}, clear=False):
            _, env_n = build_headless_command(
                native,
                runtime_dir=self.rdir / "rt",
                allowed_roots=str(self.rdir / "allowed"),
            )
        self.assertNotIn("OPENAI_API_KEY", env_n)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env_n)

        if os.name == "posix":
            fp = GimpInstallation("flatpak", ("flatpak", "run", "org.gimp.GIMP"), "3.2.8", self.rdir)
            cmd, _ = build_headless_command(
                fp,
                runtime_dir=self.rdir / "rt",
                allowed_roots=str(self.rdir / "allowed"),
            )
            self.assertTrue(any(arg == f"--filesystem={(self.rdir / 'allowed').resolve()}:rw" for arg in cmd))

            with self.assertRaises(BridgeError):
                build_headless_command(fp, runtime_dir=self.rdir / "bad:path")

    def test_server_lock_auth_reset_version_surrogate_and_idle_timeout(self) -> None:
        import socket
        from gimp_mcp_fast.protocol import (
            ERR_PROTOCOL,
            make_request,
            read_frame,
            write_frame,
        )
        from gimp_mcp_fast.security import write_state_file

        # Second server in same runtime_dir is blocked by lockfile and does not clobber first.
        server, state, thread = self._start_server("tcp")
        try:
            second = BridgeServer(BridgeRouter(FakeBackend(), mode="live"), runtime_dir=self.rdir, transport="tcp")
            with self.assertRaises(BridgeError):
                second.start()
            second.stop()
            # First server still responds normally.
            client = BridgeClient(runtime_dir=self.rdir, mode="live")
            try:
                self.assertTrue(client.call("ping")["pong"])
                # TCP state without token rejected
                with self.assertRaises(BridgeError) as no_tok:
                    client.call_direct({**state, "token": ""}, "ping")
                self.assertEqual(no_tok.exception.code, ERR_AUTH)
                # Unix socket outside runtime_dir rejected
                with self.assertRaises(BridgeError) as bad_sock:
                    client.call_direct({"transport": "unix", "path": "/tmp/elsewhere.sock"}, "ping")
                self.assertEqual(bad_sock.exception.code, "PERMISSION_DENIED")
            finally:
                client.close()

            # Raw socket tests: UTF-16 surrogate token, bad protocol version, falsy params, auth reset.
            import struct

            with socket.create_connection((state["host"], state["port"]), timeout=3.0) as sock:
                # UTF-16 surrogate token rejected cleanly without crashing server thread.
                sur_body = b'{"v":1,"id":1,"cmd":"ping","params":{},"token":"\\ud800"}'
                sock.sendall(struct.pack(">I", len(sur_body)) + sur_body)
                resp_sur = read_frame(sock, timeout=3.0)
                self.assertFalse(resp_sur["ok"])
                self.assertEqual(resp_sur["error"]["code"], ERR_AUTH)

                # Authenticate properly.
                write_frame(sock, make_request(2, "ping", {}, token=state["token"]))
                self.assertTrue(read_frame(sock, timeout=3.0)["ok"])

                # Wrong protocol version rejected.
                write_frame(sock, {"v": 99, "id": 3, "cmd": "ping", "params": {}, "token": state["token"]})
                resp_v = read_frame(sock, timeout=3.0)
                self.assertEqual(resp_v["error"]["code"], ERR_PROTOCOL)

                # Falsy non-dict params rejected.
                write_frame(sock, {"v": 1, "id": 4, "cmd": "ping", "params": [], "token": state["token"]})
                resp_p = read_frame(sock, timeout=3.0)
                self.assertEqual(resp_p["error"]["code"], ERR_PROTOCOL)

                # Auth failure after auth drops authenticated state (oversized frame gets rejected).
                write_frame(sock, make_request(5, "ping", {}, token="wrong"))
                self.assertEqual(read_frame(sock, timeout=3.0)["error"]["code"], ERR_AUTH)
                write_frame(sock, make_request(6, "ping", {"pad": "x" * 9000}, token=state["token"]))
                resp_big = read_frame(sock, timeout=3.0)
                self.assertEqual(resp_big["error"]["code"], ERR_PROTOCOL)
        finally:
            server.stop()
            thread.join(timeout=2.0)

        # Idle timeout closes cleanly without sending unsolicited ERR_TIMEOUT frame.
        short_server = BridgeServer(
            BridgeRouter(FakeBackend(), mode="live"),
            runtime_dir=self.rdir,
            transport="tcp",
            command_timeout=0.3,
        )
        short_state = short_server.start()
        short_thread = threading.Thread(target=short_server.serve_main_thread, daemon=True)
        short_thread.start()
        try:
            with socket.create_connection((short_state["host"], short_state["port"]), timeout=3.0) as sock:
                write_frame(sock, make_request(1, "ping", {}, token=short_state["token"]))
                self.assertTrue(read_frame(sock, timeout=3.0)["ok"])
                with self.assertRaises(EOFError):
                    read_frame(sock, timeout=2.0)
        finally:
            short_server.stop()
            short_thread.join(timeout=2.0)

        # Mismatched response id raises ProtocolError in BridgeClient.
        if supports_unix_socket(self.rdir / "bridge.sock"):
            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock_path = self.rdir / "bridge.sock"
            srv_sock.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            srv_sock.listen(1)
            write_state_file(self.rdir / "bridge.json", {"transport": "unix", "path": str(sock_path), "mode": "live", "token": None})

            def _bad_id_server() -> None:
                conn, _ = srv_sock.accept()
                try:
                    read_frame(conn, timeout=2.0)
                    write_frame(conn, {"v": 1, "id": 999, "ok": True, "result": {"pong": True}})
                finally:
                    conn.close()
                    srv_sock.close()

            t = threading.Thread(target=_bad_id_server, daemon=True)
            t.start()
            bad_client = BridgeClient(runtime_dir=self.rdir, mode="live")
            try:
                with self.assertRaises(BridgeError) as id_ctx:
                    bad_client.call("ping")
                self.assertEqual(id_ctx.exception.code, ERR_PROTOCOL)
            finally:
                bad_client.close()
                t.join(timeout=2.0)

        # Untrusted live_runtime_dir (0755) fails loudly on POSIX.
        if os.name == "posix":
            loose = self.rdir / "loose_rt"
            loose.mkdir(mode=0o755)
            os.chmod(loose, 0o755)
            loose_client = BridgeClient(runtime_dir=loose, mode="live")
            try:
                with self.assertRaises(BridgeError) as perm_ctx:
                    loose_client.call("ping")
                self.assertEqual(perm_ctx.exception.code, "PERMISSION_DENIED")
            finally:
                loose_client.close()

            # Constructing BridgeClient for a nonexistent runtime dir must not pre-create it with 0755.
            fresh = self.rdir / "fresh_rt"
            fresh_client = BridgeClient(runtime_dir=fresh, mode="auto")
            try:
                self.assertFalse(fresh.exists())
            finally:
                fresh_client.close()

    def test_tcp_oversized_drain_deadline_and_preauth_validation(self) -> None:
        import json
        import socket
        import time

        from gimp_mcp_fast.protocol import ERR_PROTOCOL, make_request, read_frame, write_frame

        server = BridgeServer(BridgeRouter(FakeBackend(), mode="live"), runtime_dir=self.rdir, transport="tcp")
        state = server.start()
        thread = threading.Thread(target=server.serve_main_thread, daemon=True)
        thread.start()
        try:
            # 1. Oversized pre-auth frame >64 KiB still delivers ERR_PROTOCOL without TCP RST.
            with socket.create_connection((state["host"], state["port"]), timeout=3.0) as sock:
                big_payload = json.dumps(make_request(1, "ping", {"pad": "x" * 80000}, token=state["token"])).encode("utf-8")
                sock.sendall(len(big_payload).to_bytes(4, "big") + big_payload)
                resp = read_frame(sock, timeout=3.0)
                self.assertEqual(resp["error"]["code"], ERR_PROTOCOL)

            # 2. Slow-drip peer after ERR_PROTOCOL releases its client slot within the wall-clock deadline (<1.2 s).
            from gimp_mcp_fast.plugin.gimp_mcp_fast_plugin import MAX_CONCURRENT_CLIENTS

            with socket.create_connection((state["host"], state["port"]), timeout=3.0) as sock:
                header = (100000).to_bytes(4, "big")
                sock.sendall(header + b"x" * 16)
                resp = read_frame(sock, timeout=3.0)
                self.assertEqual(resp["error"]["code"], ERR_PROTOCOL)
                start = time.monotonic()
                released = False
                for _ in range(15):
                    try:
                        sock.sendall(b"a")
                    except OSError:
                        pass
                    if server._client_slots._value == MAX_CONCURRENT_CLIENTS:
                        released = True
                        break
                    time.sleep(0.08)
                self.assertTrue(released, "server failed to release slow-drip client slot promptly")
                self.assertLess(time.monotonic() - start, 1.2)

            # 3. Unauthenticated invalid req id counts toward MAX_AUTH_FAILURES and closes socket.
            from gimp_mcp_fast.plugin.gimp_mcp_fast_plugin import MAX_AUTH_FAILURES

            with socket.create_connection((state["host"], state["port"]), timeout=3.0) as sock:
                for _ in range(MAX_AUTH_FAILURES):
                    write_frame(sock, {"v": 1, "id": True, "cmd": "ping", "params": {}})
                    resp = read_frame(sock, timeout=3.0)
                    self.assertEqual(resp["error"]["code"], ERR_PROTOCOL)
                with self.assertRaises((EOFError, OSError)):
                    write_frame(sock, {"v": 1, "id": True, "cmd": "ping", "params": {}})
                    read_frame(sock, timeout=1.0)

            # 4. Boolean protocol version v=True is rejected.
            with socket.create_connection((state["host"], state["port"]), timeout=3.0) as sock:
                write_frame(sock, {"v": True, "id": 1, "cmd": "ping", "params": {}, "token": state["token"]})
                resp_bool_v = read_frame(sock, timeout=3.0)
                self.assertEqual(resp_bool_v["error"]["code"], ERR_PROTOCOL)
        finally:
            server.stop()
            thread.join(timeout=2.0)

    def test_headless_worker_state_ownership_and_pid_collision(self) -> None:
        from gimp_mcp_fast.headless import HeadlessWorker
        from gimp_mcp_fast.security import write_state_file

        state_path = self.rdir / "bridge.json"

        # 1. Token mismatch with SAME PID (Flatpak PID reuse) must NOT delete foreign bridge.json.
        write_state_file(state_path, {"transport": "tcp", "host": "127.0.0.1", "port": 1, "pid": 42, "token": "new-tok"})
        HeadlessWorker._remove_owned_state(state_path, "old-tok", 42)
        self.assertTrue(state_path.exists())

        # 2. Corrupt/unreadable state file (read_state_file returns None) must NOT be deleted blindly.
        corrupt = self.rdir / "corrupt.json"
        corrupt.write_text("{bad json", encoding="utf-8")
        HeadlessWorker._remove_owned_state(corrupt, "tok", 42)
        self.assertTrue(corrupt.exists())

        # 3. Exact token match deletes owned bridge.json.
        HeadlessWorker._remove_owned_state(state_path, "new-tok", 42)
        self.assertFalse(state_path.exists())

        # 4. Tokenless ownership must NOT delete a file that carries a token, and deletes matching tokenless PID.
        write_state_file(state_path, {"transport": "unix", "path": "/tmp/a.sock", "pid": 99, "token": "tok"})
        HeadlessWorker._remove_owned_state(state_path, None, 99)
        self.assertTrue(state_path.exists())
        write_state_file(state_path, {"transport": "unix", "path": "/tmp/a.sock", "pid": 99, "token": None})
        HeadlessWorker._remove_owned_state(state_path, None, 99)
        self.assertFalse(state_path.exists())
