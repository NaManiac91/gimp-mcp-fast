"""Security helpers: private runtime dirs, token auth, and path confinement.

Stdlib-only so the module can also be bundled inside GIMP's plugin directory.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import secrets
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .protocol import (
    BridgeError,
    ERR_INVALID_ARG,
    ERR_NOT_FOUND,
    ERR_PERMISSION_DENIED,
    reject_non_finite_constant,
)

RUNTIME_DIR_ENV = "GIMP_MCP_RUNTIME_DIR"
ALLOWED_ROOTS_ENV = "GIMP_MCP_ALLOWED_ROOTS"
OUTPUT_DIR_ENV = "GIMP_MCP_OUTPUT_DIR"
STATE_FILENAME = "bridge.json"
SOCKET_FILENAME = "bridge.sock"
LOCK_FILENAME = "bridge.lock"
MAX_STATE_FILE_BYTES = 64 * 1024  # 64 KiB cap for discovery JSON
# AF_UNIX paths are capped at ~104-108 bytes across macOS/Linux.
MAX_UNIX_SOCKET_PATH = 100


def is_loopback_host(host: str) -> bool:
    """Return True if ``host`` refers strictly to a loopback address."""
    if not isinstance(host, str):
        return False
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def get_runtime_dir(explicit: str | Path | None = None) -> Path:
    """Resolve the private per-user runtime directory for sockets and state.

    Uses ``/tmp/gimp-mcp-fast-<uid>`` on POSIX rather than ``$XDG_RUNTIME_DIR``
    because Flatpak isolates ``/run/user/<uid>`` by default while sharing
    ``/tmp`` with the host. ``ensure_private_dir`` enforces ``0700`` ownership
    and rejects symlinks.
    """
    if explicit is not None:
        return Path(explicit).expanduser()
    env_val = os.environ.get(RUNTIME_DIR_ENV)
    if env_val:
        return Path(env_val).expanduser()
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "gimp-mcp-fast"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path("/tmp") / f"gimp-mcp-fast-{uid}"


def _restrict_windows_acl(path: Path) -> None:
    """Restrict a Windows directory ACL to the current user and SYSTEM, failing closed on errors."""
    try:
        whoami = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if whoami.returncode != 0 or not whoami.stdout.strip():
            raise BridgeError(ERR_PERMISSION_DENIED, f"Failed to determine current Windows SID for ACL hardening on '{path}'")
        first_line = whoami.stdout.strip().splitlines()[0]
        parts = first_line.split(",")
        if len(parts) < 2:
            raise BridgeError(ERR_PERMISSION_DENIED, f"Unexpected whoami output while hardening ACL on '{path}'")
        sid = parts[-1].strip().strip('"')
        if not sid.startswith("S-1-"):
            raise BridgeError(ERR_PERMISSION_DENIED, f"Invalid Windows SID while hardening ACL on '{path}'")
        icacls = subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"*{sid}:(OI)(CI)F",
                "/grant:r",
                "*S-1-5-18:(OI)(CI)F",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if icacls.returncode != 0:
            raise BridgeError(ERR_PERMISSION_DENIED, f"icacls failed (exit {icacls.returncode}) while hardening ACL on '{path}'")
    except BridgeError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise BridgeError(ERR_PERMISSION_DENIED, f"Failed to restrict Windows ACL on '{path}': {exc}") from exc


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` if needed, verify ownership/non-symlink via fd, and enforce 0700."""
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except FileExistsError as exc:
        raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory") from exc
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Runtime directory '{path}' is not owned by the current user",
                )
            if (st.st_mode & 0o777) != 0o700 and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    elif os.name == "nt":
        if not path.is_dir() or path.is_symlink():
            raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory")
        _restrict_windows_acl(path)
    return path


def validate_existing_private_dir(path: Path) -> bool:
    """Read-only check: return False if absent, True if safe, raise if unsafe."""
    if not os.path.lexists(path):
        return False
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Runtime directory '{path}' is not owned by the current user",
                )
            if (st.st_mode & 0o077) != 0:
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Runtime directory '{path}' permissions must be owner-only (0700)",
                )
        finally:
            os.close(fd)
        return True
    if path.is_symlink() or not path.is_dir():
        raise BridgeError(ERR_PERMISSION_DENIED, f"Runtime path '{path}' must be a real directory")
    return True


def acquire_server_lock(runtime_dir: Path) -> int:
    """Acquire an exclusive non-blocking lockfile in ``runtime_dir``."""
    ensure_private_dir(runtime_dir)
    lock_path = runtime_dir / LOCK_FILENAME
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise BridgeError(ERR_PERMISSION_DENIED, f"Cannot open bridge lock file '{lock_path}': {exc}") from exc
    try:
        if os.name == "posix":
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise BridgeError(ERR_PERMISSION_DENIED, f"Bridge lock path '{lock_path}' must be a regular file")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise BridgeError(ERR_PERMISSION_DENIED, f"Bridge lock file '{lock_path}' is not owned by current user")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Another bridge server is already running in '{runtime_dir}'",
                ) from exc
        elif os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Another bridge server is already running in '{runtime_dir}'",
                ) from exc
        return fd
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def release_server_lock(fd: int | None) -> None:
    """Release and close a lockfile descriptor returned by ``acquire_server_lock``."""
    if fd is None or fd < 0:
        return
    try:
        if os.name == "posix":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
        elif os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def supports_unix_socket(path: Path | None = None) -> bool:
    """Return True if AF_UNIX sockets are supported and path length fits."""
    import socket

    if not hasattr(socket, "AF_UNIX") or os.name == "nt":
        return False
    if path is None:
        return True
    return len(os.fsencode(str(path))) <= MAX_UNIX_SOCKET_PATH


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe CSPRNG authentication token."""
    return secrets.token_urlsafe(nbytes)


def verify_token(provided: str | None, expected: str | None) -> bool:
    """Constant-time token comparison. Returns True if no token is required."""
    if expected is None:
        return True
    if not isinstance(expected, str) or not isinstance(provided, str) or not provided:
        return False
    try:
        provided_bytes = provided.encode("utf-8")
        expected_bytes = expected.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(provided_bytes, expected_bytes)


def write_state_file(state_path: Path, data: dict[str, Any]) -> None:
    """Atomically write bridge discovery state with owner-only 0600 permissions."""
    ensure_private_dir(state_path.parent)
    encoded = json.dumps(data, indent=2, allow_nan=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".bridge-", suffix=".tmp", dir=str(state_path.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix" and hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            count = os.write(fd, view[written:])
            if count <= 0:
                raise OSError("Short write to bridge state file")
            written += count
        os.close(fd)
        fd = -1
        os.replace(tmp_path, state_path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        remove_file_quietly(tmp_path)
        raise


def read_state_file(state_path: Path) -> dict[str, Any] | None:
    """Read bridge state JSON safely if present, owned by us, non-symlink, and bounded."""
    if os.name == "posix":
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            dir_fd = os.open(state_path.parent, dir_flags)
        except OSError:
            return None
        try:
            dir_st = os.fstat(dir_fd)
            if not stat.S_ISDIR(dir_st.st_mode):
                return None
            if hasattr(os, "getuid") and dir_st.st_uid != os.getuid():
                return None
            if (dir_st.st_mode & 0o077) != 0:
                return None
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(state_path.name, file_flags, dir_fd=dir_fd)
            except OSError:
                return None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return None
                if hasattr(os, "getuid") and st.st_uid != os.getuid():
                    return None
                if (st.st_mode & 0o077) != 0:
                    return None
                if st.st_size > MAX_STATE_FILE_BYTES:
                    return None
                chunks: list[bytes] = []
                total = 0
                while total <= MAX_STATE_FILE_BYTES:
                    chunk = os.read(fd, 8192)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_STATE_FILE_BYTES:
                        return None
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8")
            finally:
                os.close(fd)
        except (OSError, UnicodeDecodeError):
            return None
        finally:
            os.close(dir_fd)
    else:
        if state_path.is_symlink() or not state_path.is_file():
            return None
        try:
            if state_path.stat().st_size > MAX_STATE_FILE_BYTES:
                return None
            with state_path.open("rb") as fh:
                raw_bytes = fh.read(MAX_STATE_FILE_BYTES + 1)
            if len(raw_bytes) > MAX_STATE_FILE_BYTES:
                return None
            raw = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    try:
        data = json.loads(raw, parse_constant=reject_non_finite_constant)
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None


def remove_file_quietly(path: Path) -> None:
    """Best-effort unlink ignoring missing files."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def get_output_dir(explicit: str | Path | None = None) -> Path | None:
    """Return the configured default output directory for ``image_save``, if any."""
    if explicit is not None:
        return Path(explicit).expanduser().resolve(strict=False)
    env_val = os.environ.get(OUTPUT_DIR_ENV)
    if env_val and env_val.strip():
        return Path(env_val.strip()).expanduser().resolve(strict=False)
    return None


def resolve_output_path(
    raw_path: str | None,
    *,
    default_name: str | None = None,
    output_dir: Path | None = None,
    allowed_roots: list[Path] | None = None,
) -> Path:
    """Resolve an export path, anchoring relative/omitted names to ``GIMP_MCP_OUTPUT_DIR``."""
    out_dir = get_output_dir() if output_dir is None else output_dir
    if raw_path is not None and not isinstance(raw_path, str):
        raise BridgeError(ERR_INVALID_ARG, "File path must be a string")
    if raw_path is None or not raw_path.strip():
        if out_dir is None or not default_name:
            raise BridgeError(ERR_INVALID_ARG, "Provide 'path' or configure GIMP_MCP_OUTPUT_DIR")
        if not isinstance(default_name, str) or "\x00" in default_name:
            raise BridgeError(ERR_INVALID_ARG, "Default output name must be a string without NUL bytes")
        candidate = out_dir / default_name
        resolved = candidate.resolve(strict=False)
        try:
            resolved.relative_to(out_dir.resolve(strict=False))
        except ValueError as exc:
            raise BridgeError(ERR_PERMISSION_DENIED, f"Default output name escapes GIMP_MCP_OUTPUT_DIR: {default_name!r}") from exc
        return validate_file_path(str(resolved), allowed_roots=allowed_roots, must_exist=False)

    if "\x00" in raw_path:
        raise BridgeError(ERR_INVALID_ARG, "File path must not contain NUL bytes")
    path_obj = Path(raw_path).expanduser()
    if not path_obj.is_absolute() and out_dir is not None:
        resolved = (out_dir / path_obj).resolve(strict=False)
        try:
            resolved.relative_to(out_dir.resolve(strict=False))
        except ValueError as exc:
            raise BridgeError(
                ERR_PERMISSION_DENIED,
                f"Relative output path '{raw_path}' escapes GIMP_MCP_OUTPUT_DIR",
            ) from exc
        return validate_file_path(str(resolved), allowed_roots=allowed_roots, must_exist=False)
    return validate_file_path(raw_path, allowed_roots=allowed_roots, must_exist=False)


def parse_allowed_roots(raw: str | None = None) -> list[Path]:
    """Parse ``os.pathsep``-separated allowed root directories for file tools."""
    text = os.environ.get(ALLOWED_ROOTS_ENV, "") if raw is None else raw
    roots: list[Path] = []
    for entry in text.split(os.pathsep):
        cleaned = entry.strip()
        if cleaned:
            roots.append(Path(cleaned).expanduser().resolve(strict=False))
    return roots


def validate_file_path(
    raw_path: str,
    *,
    allowed_roots: list[Path] | None = None,
    must_exist: bool = False,
) -> Path:
    """Validate and resolve a file path against traversal, symlink escape, and allowed roots.

    Checks ``allowed_roots`` *before* checking file existence to avoid acting as
    an existence oracle for paths outside allowed directories.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BridgeError(ERR_INVALID_ARG, "File path must be a non-empty string")
    if "\x00" in raw_path:
        raise BridgeError(ERR_INVALID_ARG, "File path must not contain NUL bytes")

    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve(strict=False)

    roots = parse_allowed_roots() if allowed_roots is None else allowed_roots
    if roots:
        allowed = False
        for root in roots:
            root_resolved = root.resolve(strict=False)
            try:
                resolved.relative_to(root_resolved)
                allowed = True
                break
            except ValueError:
                continue
        if not allowed:
            raise BridgeError(
                ERR_PERMISSION_DENIED,
                f"Path '{resolved}' is outside allowed roots",
                details={"allowed_roots": [str(r) for r in roots]},
            )
    if must_exist and not resolved.exists():
        raise BridgeError(ERR_NOT_FOUND, f"File not found: '{resolved}'")
    return resolved


def validate_output_extension(path: Path, allowed_extensions: set[str] | None = None) -> None:
    """Ensure an export path has a valid image file extension."""
    ext = path.suffix.lower()
    if not ext:
        raise BridgeError(ERR_INVALID_ARG, f"Output path '{path}' must include a file extension")
    if allowed_extensions is not None and ext not in allowed_extensions:
        raise BridgeError(
            ERR_INVALID_ARG,
            f"Unsupported image extension '{ext}'",
            details={"supported": sorted(allowed_extensions)},
        )
