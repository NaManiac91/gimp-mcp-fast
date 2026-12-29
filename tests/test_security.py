"""Unit tests for security helpers (tokens, state perms, path confinement)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from gimp_mcp_fast.protocol import BridgeError, ERR_INVALID_ARG, ERR_PERMISSION_DENIED
from gimp_mcp_fast.security import (
    ensure_private_dir,
    generate_token,
    read_state_file,
    validate_file_path,
    validate_output_extension,
    verify_token,
    write_state_file,
)


class SecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(__file__).resolve().parent.parent / ".test_runtime"
        self._base.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=self._base)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_token_generation_and_constant_time_verify(self) -> None:
        tok = generate_token()
        self.assertGreaterEqual(len(tok), 32)
        self.assertTrue(verify_token(tok, tok))
        self.assertFalse(verify_token("wrong", tok))
        self.assertFalse(verify_token(None, tok))
        self.assertTrue(verify_token(None, None))

    def test_private_dir_and_state_file_permissions(self) -> None:
        pdir = ensure_private_dir(self.root / "private")
        state = pdir / "bridge.json"
        write_state_file(state, {"transport": "tcp", "port": 12345, "token": "abc"})
        loaded = read_state_file(state)
        self.assertEqual(loaded["port"], 12345)
        if os.name == "posix":
            self.assertEqual(pdir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)

    def test_allowed_roots_blocks_traversal_and_symlink_escape(self) -> None:
        allowed = self.root / "allowed"
        outside = self.root / "outside"
        allowed.mkdir()
        outside.mkdir()
        secret = outside / "secret.png"
        secret.write_bytes(b"secret")

        ok_file = allowed / "ok.png"
        ok_file.write_bytes(b"ok")
        self.assertEqual(validate_file_path(str(ok_file), allowed_roots=[allowed], must_exist=True), ok_file.resolve())

        with self.assertRaises(BridgeError) as ctx:
            validate_file_path(str(allowed / ".." / "outside" / "secret.png"), allowed_roots=[allowed])
        self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)

        link = allowed / "escape.png"
        link.symlink_to(secret)
        with self.assertRaises(BridgeError) as ctx2:
            validate_file_path(str(link), allowed_roots=[allowed], must_exist=True)
        self.assertEqual(ctx2.exception.code, ERR_PERMISSION_DENIED)

    def test_nul_byte_and_extension_validation(self) -> None:
        with self.assertRaises(BridgeError) as ctx:
            validate_file_path("bad\x00.png")
        self.assertEqual(ctx.exception.code, ERR_INVALID_ARG)

        with self.assertRaises(BridgeError):
            validate_output_extension(self.root / "noext", {".png"})
        with self.assertRaises(BridgeError):
            validate_output_extension(self.root / "bad.exe", {".png"})
        validate_output_extension(self.root / "ok.png", {".png"})

    def test_allowed_roots_does_not_leak_existence_outside(self) -> None:
        allowed = self.root / "allowed"
        allowed.mkdir()
        outside_missing = self.root / "outside_missing.png"
        with self.assertRaises(BridgeError) as ctx:
            validate_file_path(str(outside_missing), allowed_roots=[allowed], must_exist=True)
        self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)

        missing_inside = allowed / "missing.png"
        with self.assertRaises(BridgeError) as ctx2:
            validate_file_path(str(missing_inside), allowed_roots=[allowed], must_exist=True)
        self.assertEqual(ctx2.exception.code, "NOT_FOUND")

    def test_default_runtime_dir_avoids_isolated_xdg_runtime(self) -> None:
        from unittest import mock
        from gimp_mcp_fast.security import get_runtime_dir

        if os.name != "posix":
            self.skipTest("POSIX-specific Flatpak compatibility test")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000"}, clear=False):
            os.environ.pop("GIMP_MCP_RUNTIME_DIR", None)
            rdir = get_runtime_dir()
            self.assertEqual(rdir.parent, Path("/tmp"))
            self.assertTrue(rdir.name.startswith("gimp-mcp-fast-"))

    def test_resolve_output_path_anchors_relative_and_blocks_escape(self) -> None:
        from gimp_mcp_fast.security import resolve_output_path

        out_dir = self.root / "exports"
        out_dir.mkdir()
        self.assertEqual(
            resolve_output_path("banner.png", output_dir=out_dir),
            (out_dir / "banner.png").resolve(),
        )
        self.assertEqual(
            resolve_output_path(None, default_name="untitled.xcf", output_dir=out_dir),
            (out_dir / "untitled.xcf").resolve(),
        )
        with self.assertRaises(BridgeError) as ctx:
            resolve_output_path("../escape.png", output_dir=out_dir)
        self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)
        with self.assertRaises(BridgeError) as ctx2:
            resolve_output_path(None, default_name="../escape.xcf", output_dir=out_dir)
        self.assertEqual(ctx2.exception.code, ERR_PERMISSION_DENIED)
        with self.assertRaises(BridgeError) as ctx3:
            resolve_output_path(123, output_dir=out_dir)  # type: ignore[arg-type]
        self.assertEqual(ctx3.exception.code, ERR_INVALID_ARG)
        with self.assertRaises(BridgeError) as ctx4:
            resolve_output_path(None, default_name="bad\x00.xcf", output_dir=out_dir)
        self.assertEqual(ctx4.exception.code, ERR_INVALID_ARG)

    def test_verify_token_handles_utf16_surrogates(self) -> None:
        tok = generate_token()
        self.assertFalse(verify_token("\ud800", tok))
        self.assertFalse(verify_token(tok, "\ud800"))
        self.assertFalse(verify_token(123, tok))  # type: ignore[arg-type]

    def test_ensure_private_dir_and_read_state_file_reject_symlinks_perms_and_oversize(self) -> None:
        from gimp_mcp_fast.security import MAX_STATE_FILE_BYTES, validate_existing_private_dir

        if os.name != "posix":
            self.skipTest("POSIX-specific symlink/permission checks")

        real_dir = self.root / "real_dir"
        real_dir.mkdir(mode=0o700)
        link_dir = self.root / "link_dir"
        link_dir.symlink_to(real_dir)
        with self.assertRaises(BridgeError) as ctx:
            ensure_private_dir(link_dir)
        self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)

        broken_link = self.root / "broken_link"
        broken_link.symlink_to(self.root / "nonexistent_target")
        with self.assertRaises(BridgeError) as ctx_b:
            ensure_private_dir(broken_link)
        self.assertEqual(ctx_b.exception.code, ERR_PERMISSION_DENIED)

        loose_dir = self.root / "loose_dir"
        loose_dir.mkdir(mode=0o755)
        os.chmod(loose_dir, 0o755)
        with self.assertRaises(BridgeError) as ctx_l:
            validate_existing_private_dir(loose_dir)
        self.assertEqual(ctx_l.exception.code, ERR_PERMISSION_DENIED)
        loose_state = loose_dir / "bridge.json"
        loose_state.write_text('{"transport":"tcp","port":1234,"token":"x"}', encoding="utf-8")
        os.chmod(loose_state, 0o600)
        self.assertIsNone(read_state_file(loose_state))

        pdir = ensure_private_dir(self.root / "priv_state")
        target = self.root / "other.json"
        target.write_text('{"transport":"tcp","port":1234,"token":"x"}', encoding="utf-8")
        os.chmod(target, 0o600)
        link_state = pdir / "bridge.json"
        link_state.symlink_to(target)
        self.assertIsNone(read_state_file(link_state))
        link_state.unlink()

        link_state.write_text('{"transport":"tcp","port":1234,"token":"x"}', encoding="utf-8")
        os.chmod(link_state, 0o644)
        self.assertIsNone(read_state_file(link_state))

        os.chmod(link_state, 0o600)
        link_state.write_text('{"pad":"' + ("a" * MAX_STATE_FILE_BYTES) + '"}', encoding="utf-8")
        self.assertIsNone(read_state_file(link_state))

        link_state.write_text('{"port": NaN}', encoding="utf-8")
        self.assertIsNone(read_state_file(link_state))
