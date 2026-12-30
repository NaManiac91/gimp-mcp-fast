"""Cross-platform and Flatpak GIMP 3.x discovery and plugin location helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

FLATPAK_APP_ID = "org.gimp.GIMP"
_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_PLUGIN_DIR_NAME = "gimp-mcp-fast"


@dataclass(frozen=True)
class GimpInstallation:
    """Represents a discovered GIMP 3.x executable and its profile directory."""

    kind: str  # "native" | "flatpak"
    command: tuple[str, ...]
    version: str | None
    config_base: Path

    @property
    def major_minor(self) -> str:
        if self.version:
            match = _VERSION_RE.search(self.version)
            if match:
                return f"{match.group(1)}.{match.group(2)}"
        return "3.2"

    def profile_dir(self) -> Path:
        """Select the best matching GIMP 3.x user profile directory."""
        if self.version:
            candidate = self.config_base / self.major_minor
            if candidate.is_dir():
                return candidate
        if self.config_base.is_dir():
            versions = _sorted_version_dirs(self.config_base)
            if versions:
                return versions[0]
        return self.config_base / self.major_minor

    def plugins_dir(self) -> Path:
        return self.profile_dir() / "plug-ins" / _PLUGIN_DIR_NAME


def _sorted_version_dirs(config_base: Path) -> list[Path]:
    found: list[tuple[tuple[int, int], Path]] = []
    try:
        entries = list(config_base.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        match = re.fullmatch(r"(\d+)\.(\d+)", entry.name)
        if not match:
            continue
        major, minor = int(match.group(1)), int(match.group(2))
        if major >= 3:
            found.append(((major, minor), entry))
    found.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in found]


def _default_native_config_base(platform: str | None = None, home: Path | None = None) -> Path:
    plat = sys.platform if platform is None else platform
    user_home = Path.home() if home is None else home
    if plat == "darwin":
        return user_home / "Library" / "Application Support" / "GIMP"
    if plat == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "GIMP"
        return user_home / "AppData" / "Roaming" / "GIMP"
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else user_home / ".config"
    return base / "GIMP"


def _default_flatpak_config_base(home: Path | None = None) -> Path:
    user_home = Path.home() if home is None else home
    return user_home / ".var" / "app" / FLATPAK_APP_ID / "config" / "GIMP"


def _flatpak_uses_host_xdg_config(
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    """Return True if Flatpak exposes writable host ``xdg-config/GIMP`` (bind-mounted over sandbox config)."""
    try:
        proc = runner(
            ["flatpak", "info", "--show-permissions", FLATPAK_APP_ID],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False

    current_section: str | None = None
    general_xdg_config: bool | None = None
    specific_gimp_config: bool | None = None
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1].strip()
            continue
        if current_section != "Context" or not line.startswith("filesystems="):
            continue
        for item in line.split("=", 1)[1].split(";"):
            entry = item.strip()
            if not entry:
                continue
            negated = entry.startswith("!")
            spec = entry[1:] if negated else entry
            if ":" in spec:
                path_part, maybe_mode = spec.rsplit(":", 1)
                if maybe_mode in ("ro", "rw", "create"):
                    mode_part = maybe_mode
                else:
                    path_part, mode_part = spec, "rw"
            else:
                path_part, mode_part = spec, "rw"
            normalized_path = path_part.rstrip("/")
            if normalized_path == "xdg-config/GIMP":
                specific_gimp_config = not negated and mode_part != "ro"
            elif normalized_path == "xdg-config":
                general_xdg_config = not negated and mode_part != "ro"
    if specific_gimp_config is not None:
        return specific_gimp_config
    return bool(general_xdg_config)


def _probe_version(cmd: list[str], runner: Callable[..., subprocess.CompletedProcess[str]]) -> str | None:
    try:
        proc = runner(
            cmd,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = f"{proc.stdout}\n{proc.stderr}"
    match = _VERSION_RE.search(output)
    return match.group(0) if match else None


def detect_gimp_installations(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    platform: str | None = None,
    home: Path | None = None,
    env_override: str | None = None,
) -> list[GimpInstallation]:
    """Discover native and Flatpak GIMP 3.x installations in preference order."""
    plat = sys.platform if platform is None else platform
    results: list[GimpInstallation] = []

    override = os.environ.get("GIMP_MCP_GIMP_BIN") if env_override is None else env_override
    if override:
        ver = _probe_version([override, "--version"], runner)
        if ver is not None and ver.startswith("3."):
            results.append(
                GimpInstallation(
                    kind="native",
                    command=(override,),
                    version=ver,
                    config_base=_default_native_config_base(plat, home),
                )
            )
        return results

    native_candidates = ["gimp-3.2", "gimp-3.0", "gimp-3", "gimp"]
    seen_bins: set[str] = set()
    for name in native_candidates:
        resolved = which(name)
        if resolved:
            real_bin = os.path.realpath(resolved)
            if real_bin in seen_bins:
                continue
            seen_bins.add(real_bin)
            ver = _probe_version([resolved, "--version"], runner)
            if ver is not None and ver.startswith("3."):
                results.append(
                    GimpInstallation(
                        kind="native",
                        command=(resolved,),
                        version=ver,
                        config_base=_default_native_config_base(plat, home),
                    )
                )

    if plat == "darwin":
        for app_bin in (
            Path("/Applications/GIMP.app/Contents/MacOS/gimp"),
            Path("/Applications/GIMP-3.app/Contents/MacOS/gimp"),
        ):
            real_app = os.path.realpath(str(app_bin))
            if app_bin.is_file() and real_app not in seen_bins:
                seen_bins.add(real_app)
                ver = _probe_version([str(app_bin), "--version"], runner)
                if ver is not None and ver.startswith("3."):
                    results.append(
                        GimpInstallation(
                            kind="native",
                            command=(str(app_bin),),
                            version=ver,
                            config_base=_default_native_config_base(plat, home),
                        )
                    )

    if plat == "win32":
        prog_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        for folder in sorted(prog_files.glob("GIMP 3*"), reverse=True):
            exe = folder / "bin" / "gimp-3.exe"
            if not exe.is_file():
                exe = folder / "bin" / "gimp.exe"
            real_exe = os.path.realpath(str(exe))
            if exe.is_file() and real_exe not in seen_bins:
                seen_bins.add(real_exe)
                ver = _probe_version([str(exe), "--version"], runner)
                if ver is not None and ver.startswith("3."):
                    results.append(
                        GimpInstallation(
                            kind="native",
                            command=(str(exe),),
                            version=ver,
                            config_base=_default_native_config_base(plat, home),
                        )
                    )

    if plat.startswith("linux") and which("flatpak"):
        try:
            proc = runner(
                ["flatpak", "info", FLATPAK_APP_ID],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                ver_match = re.search(r"Version:\s*(\d+\.\d+(?:\.\d+)?)", proc.stdout)
                ver = ver_match.group(1) if ver_match else _probe_version(
                    ["flatpak", "run", FLATPAK_APP_ID, "--version"], runner
                )
                if ver is None or not ver.startswith("3."):
                    return results
                config_base = (
                    _default_native_config_base(plat, home)
                    if _flatpak_uses_host_xdg_config(runner)
                    else _default_flatpak_config_base(home)
                )
                results.append(
                    GimpInstallation(
                        kind="flatpak",
                        command=("flatpak", "run", FLATPAK_APP_ID),
                        version=ver,
                        config_base=config_base,
                    )
                )
        except (OSError, subprocess.SubprocessError):
            pass

    return results


def pick_primary_installation(
    installations: list[GimpInstallation] | None = None,
) -> GimpInstallation | None:
    """Return the preferred GIMP 3.x installation (3.2+ preferred over 3.0)."""
    found = detect_gimp_installations() if installations is None else installations
    if not found:
        return None

    def _rank(inst: GimpInstallation) -> tuple[int, int, int]:
        if inst.version:
            match = _VERSION_RE.search(inst.version)
            if match:
                return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
        return (0, 0, 0)

    return sorted(found, key=_rank, reverse=True)[0]
