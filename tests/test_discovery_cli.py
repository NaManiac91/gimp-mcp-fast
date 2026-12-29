"""Unit tests for GIMP 3.x discovery, plugin install/uninstall, and CLI config."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from gimp_mcp_fast.cli import build_mcp_config_snippet, install_plugin_to, uninstall_plugin_from
from gimp_mcp_fast.discovery import GimpInstallation, detect_gimp_installations, pick_primary_installation


class DiscoveryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(__file__).resolve().parent.parent / ".test_runtime"
        self._base.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=self._base)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_detect_flatpak_gimp_and_profile_dir(self) -> None:
        fake_home = self.root / "home"
        prof = fake_home / ".var" / "app" / "org.gimp.GIMP" / "config" / "GIMP" / "3.2"
        prof.mkdir(parents=True)

        def fake_which(name: str) -> str | None:
            return "/usr/bin/flatpak" if name == "flatpak" else None

        def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["flatpak", "info", "org.gimp.GIMP"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="Name: GIMP\nVersion: 3.2.8\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        found = detect_gimp_installations(which=fake_which, runner=fake_run, platform="linux", home=fake_home)
        self.assertEqual(len(found), 1)
        inst = found[0]
        self.assertEqual(inst.kind, "flatpak")
        self.assertEqual(inst.version, "3.2.8")
        self.assertEqual(inst.profile_dir(), prof)
        self.assertEqual(inst.plugins_dir(), prof / "plug-ins" / "gimp-mcp-fast")

    def test_detect_flatpak_gimp_uses_host_xdg_config_when_exposed(self) -> None:
        fake_home = self.root / "home"
        host_prof = fake_home / ".config" / "GIMP" / "3.2"
        host_prof.mkdir(parents=True)
        (fake_home / ".var" / "app" / "org.gimp.GIMP" / "config" / "GIMP" / "3.2").mkdir(parents=True)

        def fake_which(name: str) -> str | None:
            return "/usr/bin/flatpak" if name == "flatpak" else None

        def _make_runner(perms: str):
            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                if cmd[:3] == ["flatpak", "info", "org.gimp.GIMP"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="Name: GIMP\nVersion: 3.2.8\n", stderr="")
                if cmd[:4] == ["flatpak", "info", "--show-permissions", "org.gimp.GIMP"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=perms, stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            return fake_run

        old_xdg = os.environ.pop("XDG_CONFIG_HOME", None)
        try:
            exposed = detect_gimp_installations(
                which=fake_which,
                runner=_make_runner("[Context]\nfilesystems=xdg-config/GIMP:create;/tmp;host;\n"),
                platform="linux",
                home=fake_home,
            )
            self.assertEqual(exposed[0].profile_dir(), host_prof)

            readonly = detect_gimp_installations(
                which=fake_which,
                runner=_make_runner("[Context]\nfilesystems=xdg-config/GIMP:ro;\n"),
                platform="linux",
                home=fake_home,
            )
            self.assertEqual(
                readonly[0].profile_dir(),
                fake_home / ".var" / "app" / "org.gimp.GIMP" / "config" / "GIMP" / "3.2",
            )

            negated = detect_gimp_installations(
                which=fake_which,
                runner=_make_runner("[Context]\nfilesystems=xdg-config/GIMP:create;!xdg-config/GIMP;\n"),
                platform="linux",
                home=fake_home,
            )
            self.assertEqual(
                negated[0].profile_dir(),
                fake_home / ".var" / "app" / "org.gimp.GIMP" / "config" / "GIMP" / "3.2",
            )
        finally:
            if old_xdg is not None:
                os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_pick_primary_prefers_newer_gimp3_version(self) -> None:
        old = GimpInstallation("native", ("gimp-3.0",), "3.0.4", self.root / "n")
        new = GimpInstallation("flatpak", ("flatpak", "run", "org.gimp.GIMP"), "3.2.8", self.root / "f")
        self.assertEqual(pick_primary_installation([old, new]), new)

    def test_install_and_uninstall_self_contained_plugin(self) -> None:
        target = self.root / "plug-ins" / "gimp-mcp-fast"
        launcher = install_plugin_to(target)
        self.assertTrue(launcher.is_file())
        if os.name == "posix":
            self.assertTrue(os.access(launcher, os.X_OK))
        self.assertTrue((target / "gimp_mcp_fast" / "protocol.py").is_file())
        self.assertTrue((target / "gimp_mcp_fast" / "security.py").is_file())
        self.assertTrue((target / "gimp_mcp_fast" / "plugin" / "bridge_core.py").is_file())
        self.assertTrue((target / "gimp_mcp_fast" / "plugin" / "gimp_backend.py").is_file())
        self.assertTrue((target / "gimp_mcp_fast" / "plugin" / "gimp_mcp_fast_plugin.py").is_file())

        # Ensure copied plugin bundle compiles cleanly without package install.
        import compileall

        self.assertTrue(compileall.compile_dir(str(target), quiet=1))

        # Refuse to delete a directory without our marker file.
        foreign = self.root / "foreign_dir"
        foreign.mkdir()
        (foreign / "keep.txt").write_text("do not delete", encoding="utf-8")
        from gimp_mcp_fast.protocol import BridgeError

        with self.assertRaises(BridgeError):
            uninstall_plugin_from(foreign)
        self.assertTrue((foreign / "keep.txt").is_file())

        self.assertTrue(uninstall_plugin_from(target))
        self.assertFalse(target.exists())
        self.assertFalse(uninstall_plugin_from(target))

    def test_config_snippet_variants(self) -> None:
        antigravity = build_mcp_config_snippet(client_kind="antigravity", mode="auto", server_name="gimp")
        self.assertIn("mcpServers", antigravity)
        self.assertIn("gimp", antigravity["mcpServers"])
        self.assertIn("PYTHONPATH", antigravity["mcpServers"]["gimp"]["env"])

        cli_raw = build_mcp_config_snippet(
            client_kind="raw",
            mode="live",
            use_installed_cli=True,
            output_dir=str(self.root / "out"),
        )
        self.assertEqual(cli_raw["command"], "gimp-mcp-fast")
        self.assertEqual(cli_raw["args"], ["serve", "--mode", "live"])
        self.assertEqual(cli_raw["env"]["GIMP_MCP_OUTPUT_DIR"], str((self.root / "out").resolve()))
