"""Native GIMP 3.x (PyGObject / GEGL / DrawableFilter) backend implementation."""

from __future__ import annotations

import math
import os
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..protocol import (
    BridgeError,
    ERR_GIMP,
    ERR_INVALID_ARG,
    ERR_NOT_FOUND,
    ERR_PERMISSION_DENIED,
    MAX_FRAME_BYTES,
    parse_color,
    srgb_to_linear,
)
from ..security import (
    ensure_private_dir,
    get_output_dir,
    resolve_output_path,
    validate_file_path,
    validate_output_extension,
)

MAX_DIMENSION = 32768
MAX_TOTAL_CHECKPOINT_BYTES = 256 * 1024 * 1024  # 256 MiB global cap across open images
MAX_SNAPSHOT_RAW_BYTES = (MAX_FRAME_BYTES * 3 // 4) - 4096
MAX_DRAW_POINTS = 10000

_BLOCKED_PDB_PREFIXES = (
    "python-fu-",
    "script-fu-",
    "gimp-script-fu-",
    "gimp-gimprc-",
    "gimp-plug-in-",
    "gimp-plugin-",
    "gimp-module-",
    "extension-",
    "plug-in-script-fu-",
    "plug-in-python-",
    "plug-in-gimp-mcp-fast-",
    "gimp-quit",
    "gimp-exit",
    "gimp-debug-",
    "gimp-pdb-",
    "gimp-proc-db-",
    "gimp-temp-",
    "gimp-message",
    "gimp-image-delete",
)
_BLOCKED_PDB_SUBSTRINGS = (
    "-eval",
    "-console",
    "-shell",
    "-server",
    "gimprc",
    "plug-in",
    "plugin",
    "script-fu",
)
_ALLOWED_PDB_PREFIXES = (
    "gimp-image-",
    "gimp-layer-",
    "gimp-text-layer-",
    "gimp-group-layer-",
    "gimp-drawable-",
    "gimp-item-",
    "gimp-channel-",
    "gimp-selection-",
    "gimp-path-",
    "gimp-vectors-",
    "gimp-palette-",
    "gimp-gradient-",
    "gimp-brush-",
    "gimp-pattern-",
    "gimp-font-",
    "gimp-context-",
    "gimp-edit-",
    "gimp-color-",
    "gimp-buffer-",
    "gimp-unit-",
    "gimp-displays-",
)
_ALLOWED_PDB_EXACT = frozenset(
    {
        "gimp-version",
        "gimp-get-images",
        "gimp-get-version",
        "gimp-get-default-comment",
        "gimp-get-default-unit",
        "gimp-get-monitor-resolution",
        "file-xcf-load",
        "file-xcf-save",
        "file-xcf-export",
        "file-png-load",
        "file-png-export",
        "file-png-save",
        "file-jpeg-load",
        "file-jpeg-export",
        "file-jpeg-save",
        "file-webp-load",
        "file-webp-export",
        "file-webp-save",
        "file-tiff-load",
        "file-tiff-export",
        "file-tiff-save",
        "file-bmp-load",
        "file-bmp-export",
        "file-bmp-save",
        "file-gif-load",
        "file-gif-export",
        "file-gif-save",
        "file-heif-load",
        "file-heif-export",
        "file-avif-load",
        "file-avif-export",
        "file-psd-load",
        "file-psd-export",
        "file-psd-save",
        "file-pdf-export",
        "file-pdf-save",
    }
)
_PDB_PATH_PARAM_TOKENS = frozenset(
    {
        "file",
        "filename",
        "filepath",
        "path",
        "pathname",
        "uri",
        "url",
        "dir",
        "dirname",
        "directory",
        "folder",
        "dest",
        "destination",
        "source",
        "src",
        "target",
        "output",
        "outfile",
        "input",
        "infile",
        "outdir",
        "location",
    }
)
_FORBIDDEN_FILTER_PROP_TOKENS = frozenset(
    {
        "path",
        "file",
        "filename",
        "uri",
        "url",
        "src",
        "dst",
        "dest",
        "destination",
        "source",
        "target",
        "location",
        "dir",
        "directory",
        "folder",
        "output",
        "input",
        "command",
        "script",
    }
)

SUPPORTED_EXPORT_EXTENSIONS = {
    ".xcf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".avif",
    ".psd",
    ".pdf",
}

SUPPORTED_OPEN_EXTENSIONS = {
    ".xcf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".avif",
    ".heif",
    ".heic",
    ".psd",
    ".tga",
    ".ppm",
    ".pgm",
    ".pbm",
    ".pnm",
    ".ico",
    ".jp2",
    ".j2k",
    ".ora",
    ".kra",
    ".exr",
    ".hdr",
}

_FRIENDLY_FILTERS: dict[str, tuple[str, dict[str, Any]]] = {
    "gaussian_blur": ("gegl:gaussian-blur", {"std-dev-x": 4.0, "std-dev-y": 4.0}),
    "unsharp_mask": ("gegl:unsharp-mask", {"std-dev": 1.5, "scale": 0.6}),
    "drop_shadow": ("gegl:dropshadow", {"x": 8.0, "y": 8.0, "radius": 10.0, "opacity": 0.6}),
    "vignette": ("gegl:vignette", {"radius": 1.2, "softness": 0.8}),
    "noise_reduction": ("gegl:noise-reduction", {"iterations": 4}),
    "edge_detect": ("gegl:edge", {"amount": 2.0}),
    "pixelize": ("gegl:pixelize", {"size-x": 16, "size-y": 16}),
    "emboss": ("gegl:emboss", {"azimuth": 30.0, "elevation": 45.0, "depth": 20}),
    "sepia": ("gegl:sepia", {"scale": 0.9}),
    "median_blur": ("gegl:median-blur", {"radius": 3}),
    "oilify": ("gegl:oilify", {"mask-radius": 4}),
    "bloom": ("gegl:bloom", {"threshold": 50.0, "radius": 10.0, "strength": 50.0}),
}

_FRIENDLY_COLOR_OPS: dict[str, str] = {
    "brightness_contrast": "gimp:brightness-contrast",
    "hue_saturation": "gimp:hue-saturation",
    "levels": "gimp:levels",
    "curves": "gimp:curves",
    "color_balance": "gimp:color-balance",
    "exposure": "gegl:exposure",
    "desaturate": "gimp:desaturate",
    "invert": "gegl:invert-gamma",
    "threshold": "gimp:threshold",
    "posterize": "gimp:posterize",
}

# Explicit allowlist of pure image-processing operations permitted via filter_apply/filter_manage.
_ALLOWED_GEGL_OPERATIONS: frozenset[str] = frozenset(
    {
        *(op for op, _ in _FRIENDLY_FILTERS.values()),
        *_FRIENDLY_COLOR_OPS.values(),
        "gegl:motion-blur-linear",
        "gegl:motion-blur-circular",
        "gegl:motion-blur-zoom",
        "gegl:focus-blur",
        "gegl:lens-blur",
        "gegl:mean-curvature-blur",
        "gegl:box-blur",
        "gegl:bilateral-filter",
        "gegl:high-pass",
        "gegl:long-shadow",
        "gegl:noise-rgb",
        "gegl:noise-hurl",
        "gegl:noise-cie-lch",
        "gegl:noise-pick",
        "gegl:noise-spread",
        "gegl:noise-slur",
        "gegl:noise-solid",
        "gegl:noise-simplex",
        "gegl:noise-perlin",
        "gegl:edge-sobel",
        "gegl:edge-laplace",
        "gegl:edge-neon",
        "gegl:mosaic",
        "gegl:cubism",
        "gegl:cartoon",
        "gegl:photocopy",
        "gegl:softglow",
        "gegl:ripple",
        "gegl:wave",
        "gegl:waves",
        "gegl:whirl-pinch",
        "gegl:spherize",
        "gegl:newsprint",
        "gegl:video-degradation",
        "gegl:red-eye-removal",
        "gegl:supernova",
        "gegl:lens-flare",
        "gegl:diffraction-patterns",
        "gegl:maze",
        "gegl:grid",
        "gegl:checkerboard",
        "gegl:plasma",
        "gegl:sinus",
        "gegl:linear-gradient",
        "gegl:radial-gradient",
        "gegl:invert-linear",
        "gegl:value-invert",
        "gegl:brightness-contrast",
        "gegl:hue-chroma",
        "gegl:color-temperature",
        "gegl:color-enhance",
        "gegl:color-exchange",
        "gegl:color-rotate",
        "gegl:color-to-alpha",
        "gegl:channel-mixer",
        "gegl:mono-mixer",
        "gegl:gray",
        "gegl:shadows-highlights",
        "gegl:levels",
        "gegl:stretch-contrast",
        "gegl:stretch-contrast-hsv",
        "gegl:auto-stretch-contrast",
        "gegl:c2g",
        "gegl:reinhard05",
        "gegl:mantiuk06",
        "gegl:fattal02",
        "gegl:drago03",
        "gegl:stress",
        "gegl:posterize",
        "gegl:threshold",
        "gegl:alien-map",
        "gegl:dither",
        "gegl:bayer-matrix",
        "gegl:rgb-clip",
        "gegl:normal-map",
        "gegl:bump-map",
        "gegl:distance-transform",
        "gegl:dilate",
        "gegl:erode",
        "gegl:value-propagate",
        "gegl:crop",
        "gegl:mirror",
        "gegl:kaleidoscope",
        "gegl:polar-coordinates",
        "gegl:little-planet",
        "gegl:panorama-projection",
        "gegl:recursive-transform",
        "gegl:tile",
        "gegl:tile-seamless",
        "gegl:tile-glass",
        "gegl:tile-paper",
        "gegl:wind",
        "gegl:engrave",
        "gegl:illusion",
        "gegl:deinterlace",
        "gegl:alpha-inpaint",
        "gegl:matting-global",
        "gegl:matting-levin",
    }
)


def _strict_int(
    value: Any,
    name: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be an integer")
    if min_val is not None and value < min_val:
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be >= {min_val}")
    if max_val is not None and value > max_val:
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be <= {max_val}")
    return value


def _finite_float(
    value: Any,
    name: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be a finite number")
    try:
        out = float(value)
    except OverflowError as exc:
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be a finite number") from exc
    if not math.isfinite(out):
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be a finite number")
    if min_val is not None and out < min_val:
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be >= {min_val}")
    if max_val is not None and out > max_val:
        raise BridgeError(ERR_INVALID_ARG, f"'{name}' must be <= {max_val}")
    return out


class Gimp3Backend:
    """Executes structured bridge operations using GIMP 3.x native PyGObject API."""

    def __init__(self, *, mode: str = "live", runtime_dir: Path | None = None) -> None:
        import gi

        gi.require_version("Gimp", "3.0")
        gi.require_version("Gegl", "0.4")
        from gi.repository import GLib, GObject, Gegl, Gimp, Gio

        self.Gimp = Gimp
        self.Gegl = Gegl
        self.Gio = Gio
        self.GLib = GLib
        self.GObject = GObject
        self.mode = mode
        self._runtime_dir = runtime_dir
        self._pdb_meta_cache: dict[str, dict[str, Any]] = {}
        self._pdb_names_cache: list[str] | None = None
        self._gegl_ops_cache: list[str] | None = None
        # GIMP 3.x removed libgimp undo()/redo() calls; maintain bounded XCF checkpoints
        # so both atomic batch rollback and explicit undo_redo work losslessly in-place.
        self._undo_stacks: dict[int, list[tuple[Path, int, int, int]]] = {}
        self._redo_stacks: dict[int, list[tuple[Path, int, int, int]]] = {}
        self._max_checkpoints = 8
        self._total_checkpoint_bytes = 0
        self.Gegl.init(None)

    def get_version(self) -> str:
        Gimp = self.Gimp
        try:
            return f"{Gimp.MAJOR_VERSION}.{Gimp.MINOR_VERSION}.{Gimp.MICRO_VERSION}"
        except AttributeError:
            return str(Gimp.version())

    def _make_color(self, value: Any) -> Any:
        # Gegl.Color.set_rgba expects linear RGB values; convert parsed sRGB channels first.
        r, g, b, a = parse_color(value)
        color = self.Gegl.Color.new("black")
        color.set_rgba(srgb_to_linear(r), srgb_to_linear(g), srgb_to_linear(b), a)
        return color

    def _get_image(self, image_id: int | None) -> Any:
        images = list(self.Gimp.get_images())
        if not images:
            raise BridgeError(ERR_NOT_FOUND, "No open images in GIMP")
        if image_id is None:
            return images[0]
        target_id = _strict_int(image_id, "image_id")
        for img in images:
            if img.get_id() == target_id:
                return img
        raise BridgeError(ERR_NOT_FOUND, f"Image {target_id} not found")

    def _iter_layers_recursive(self, container: Any) -> list[Any]:
        result: list[Any] = []
        for layer in container.get_layers():
            result.append(layer)
            if hasattr(layer, "is_group_layer") and layer.is_group_layer():
                result.extend(self._iter_layers_recursive(layer))
        return result

    def _get_layer(self, image: Any, layer_id: int | None = None, layer_name: str | None = None) -> Any:
        all_layers = self._iter_layers_recursive(image)
        if not all_layers:
            raise BridgeError(ERR_NOT_FOUND, f"Image {image.get_id()} has no layers")
        if layer_id is not None:
            target_lid = _strict_int(layer_id, "layer_id")
            for layer in all_layers:
                if layer.get_id() == target_lid:
                    return layer
            raise BridgeError(ERR_NOT_FOUND, f"Layer {target_lid} not found in image {image.get_id()}")
        if layer_name is not None:
            for layer in all_layers:
                if layer.get_name() == layer_name:
                    return layer
            raise BridgeError(ERR_NOT_FOUND, f"Layer '{layer_name}' not found in image {image.get_id()}")
        selected = list(image.get_selected_layers())
        if selected:
            return selected[0]
        return all_layers[0]

    def _base_type(self, name: str | None) -> Any:
        Gimp = self.Gimp
        key = (name or "RGB").strip().upper()
        mapping = {
            "RGB": Gimp.ImageBaseType.RGB,
            "GRAY": Gimp.ImageBaseType.GRAY,
            "GRAYSCALE": Gimp.ImageBaseType.GRAY,
            "INDEXED": Gimp.ImageBaseType.INDEXED,
        }
        if key not in mapping:
            raise BridgeError(ERR_INVALID_ARG, f"Invalid color mode '{name}' (expected RGB, GRAY, INDEXED)")
        return mapping[key]

    def _layer_image_type(self, image: Any, has_alpha: bool = True) -> Any:
        Gimp = self.Gimp
        base = image.get_base_type()
        if base == Gimp.ImageBaseType.GRAY:
            return Gimp.ImageType.GRAYA_IMAGE if has_alpha else Gimp.ImageType.GRAY_IMAGE
        if base == Gimp.ImageBaseType.INDEXED:
            return Gimp.ImageType.INDEXEDA_IMAGE if has_alpha else Gimp.ImageType.INDEXED_IMAGE
        return Gimp.ImageType.RGBA_IMAGE if has_alpha else Gimp.ImageType.RGB_IMAGE

    def _layer_mode(self, name: str | None) -> Any:
        Gimp = self.Gimp
        if not name:
            return Gimp.LayerMode.NORMAL
        key = name.strip().upper().replace("-", "_").replace(" ", "_")
        mode = getattr(Gimp.LayerMode, key, None)
        if mode is None:
            raise BridgeError(ERR_INVALID_ARG, f"Unknown blend mode: {name!r}")
        return mode

    def _selection_op(self, name: str | None) -> Any:
        Gimp = self.Gimp
        key = (name or "REPLACE").strip().upper()
        mapping = {
            "REPLACE": Gimp.ChannelOps.REPLACE,
            "ADD": Gimp.ChannelOps.ADD,
            "SUBTRACT": Gimp.ChannelOps.SUBTRACT,
            "INTERSECT": Gimp.ChannelOps.INTERSECT,
        }
        if key not in mapping:
            raise BridgeError(ERR_INVALID_ARG, f"Invalid selection op '{name}' (REPLACE, ADD, SUBTRACT, INTERSECT)")
        return mapping[key]

    def _serialize_filters(self, layer: Any) -> list[dict[str, Any]]:
        if not hasattr(layer, "get_filters"):
            return []
        items: list[dict[str, Any]] = []
        for idx, flt in enumerate(layer.get_filters()):
            items.append(
                {
                    "index": idx,
                    "id": flt.get_id() if hasattr(flt, "get_id") else idx,
                    "name": flt.get_name(),
                    "operation": flt.get_operation_name() if hasattr(flt, "get_operation_name") else "",
                    "visible": bool(flt.get_visible()) if hasattr(flt, "get_visible") else True,
                    "opacity": float(flt.get_opacity()) if hasattr(flt, "get_opacity") else 1.0,
                }
            )
        return items

    def _serialize_layer(self, layer: Any) -> dict[str, Any]:
        is_group = bool(hasattr(layer, "is_group_layer") and layer.is_group_layer())
        is_text = bool(hasattr(layer, "is_text_layer") and layer.is_text_layer())
        offsets = layer.get_offsets()
        if isinstance(offsets, tuple) and len(offsets) == 3:
            _, ox, oy = offsets
        elif isinstance(offsets, tuple) and len(offsets) == 2:
            ox, oy = offsets
        else:
            ox, oy = 0, 0

        data: dict[str, Any] = {
            "id": layer.get_id(),
            "name": layer.get_name(),
            "type": "group" if is_group else ("text" if is_text else "raster"),
            "visible": bool(layer.get_visible()),
            "opacity": float(layer.get_opacity()),
            "blend_mode": layer.get_mode().value_nick if hasattr(layer.get_mode(), "value_nick") else str(layer.get_mode()),
            "width": layer.get_width(),
            "height": layer.get_height(),
            "offset_x": int(ox),
            "offset_y": int(oy),
            "has_alpha": bool(layer.has_alpha()),
            "has_mask": layer.get_mask() is not None,
            "filters": self._serialize_filters(layer),
        }
        if is_text:
            try:
                data["text"] = layer.get_text()
            except Exception:
                pass
        if is_group:
            data["children"] = [self._serialize_layer(child) for child in layer.get_layers()]
        return data

    def _serialize_image_summary(self, img: Any) -> dict[str, Any]:
        gfile = img.get_file()
        path = gfile.get_path() if gfile is not None else None
        base_type = img.get_base_type()
        return {
            "id": img.get_id(),
            "name": img.get_name(),
            "path": path,
            "width": img.get_width(),
            "height": img.get_height(),
            "base_type": base_type.value_nick if hasattr(base_type, "value_nick") else str(base_type),
            "layer_count": len(self._iter_layers_recursive(img)),
            "dirty": bool(img.is_dirty()),
        }

    def list_images(self) -> list[dict[str, Any]]:
        return [self._serialize_image_summary(img) for img in self.Gimp.get_images()]

    def get_image_info(self, image_id: int | None) -> dict[str, Any]:
        img = self._get_image(image_id)
        info = self._serialize_image_summary(img)
        bounds = self.Gimp.Selection.bounds(img)
        if isinstance(bounds, tuple) and len(bounds) == 6:
            _, non_empty, x1, y1, x2, y2 = bounds
        elif isinstance(bounds, tuple) and len(bounds) == 5:
            non_empty, x1, y1, x2, y2 = bounds
        else:
            non_empty, x1, y1, x2, y2 = False, 0, 0, 0, 0
        info["selection"] = {
            "non_empty": bool(non_empty),
            "x": int(x1),
            "y": int(y1),
            "width": int(x2 - x1),
            "height": int(y2 - y1),
        }
        info["layers"] = [self._serialize_layer(layer) for layer in img.get_layers()]
        return info

    def _maybe_display(self, image: Any) -> None:
        if self.mode == "live":
            try:
                self.Gimp.Display.new(image)
            except Exception:
                pass

    def flush_displays(self) -> None:
        if self.mode == "live":
            try:
                self.Gimp.displays_flush()
            except Exception:
                pass

    def _require_runtime_dir(self) -> Path:
        if self._runtime_dir is None:
            raise BridgeError(ERR_GIMP, "Backend runtime directory is required for temporary checkpoints/snapshots")
        return ensure_private_dir(self._runtime_dir)

    def cleanup_stale_temps(self) -> None:
        """Remove leftover checkpoint/snapshot temp files from a prior run inside runtime_dir."""
        if self._runtime_dir is None or not os.path.lexists(self._runtime_dir):
            return
        rdir = ensure_private_dir(self._runtime_dir)
        for pattern in ("gimp-ckpt-*.xcf", "gimp-snap-*"):
            for entry in rdir.glob(pattern):
                try:
                    st = os.lstat(entry)
                    if stat.S_ISREG(st.st_mode):
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass

    def _unlink_ckpt(self, ckpt: tuple[Path, int, int, int]) -> None:
        path, _, _, size = ckpt
        self._total_checkpoint_bytes = max(0, self._total_checkpoint_bytes - size)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _save_checkpoint(self, image: Any) -> tuple[Path, int, int, int]:
        base_dir = str(self._require_runtime_dir())
        fd, raw_name = tempfile.mkstemp(prefix="gimp-ckpt-", suffix=".xcf", dir=base_dir)
        os.close(fd)
        path = Path(raw_name)
        gfile = self.Gio.File.new_for_path(str(path))
        try:
            ok = self.Gimp.file_save(self.Gimp.RunMode.NONINTERACTIVE, image, gfile, None)
            if not ok:
                raise BridgeError(ERR_GIMP, "Failed to save image checkpoint")
            size = path.stat().st_size if path.is_file() else 0
            return (path, int(image.get_width()), int(image.get_height()), size)
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _restore_checkpoint(self, image: Any, ckpt: tuple[Path, int, int, int]) -> None:
        path, width, height, _ = ckpt
        gfile = self.Gio.File.new_for_path(str(path))
        old_layers = list(image.get_layers())
        loaded = list(self.Gimp.file_load_layers(self.Gimp.RunMode.NONINTERACTIVE, image, gfile))
        if not loaded:
            raise BridgeError(ERR_GIMP, "Failed to restore layers from checkpoint")
        image.undo_group_start()
        try:
            for pos, layer in enumerate(loaded):
                image.insert_layer(layer, None, pos)
            for layer in old_layers:
                image.remove_layer(layer)
            if image.get_width() != width or image.get_height() != height:
                image.resize(width, height, 0, 0)
        finally:
            image.undo_group_end()

    def _clear_stack(self, stack: list[tuple[Path, int, int, int]]) -> None:
        while stack:
            self._unlink_ckpt(stack.pop())

    def _evict_global_checkpoint_budget(self, incoming_bytes: int) -> None:
        if incoming_bytes > MAX_TOTAL_CHECKPOINT_BYTES:
            raise BridgeError(
                ERR_GIMP,
                f"Checkpoint size ({incoming_bytes} bytes) exceeds global budget ({MAX_TOTAL_CHECKPOINT_BYTES} bytes)",
            )
        if self._total_checkpoint_bytes + incoming_bytes <= MAX_TOTAL_CHECKPOINT_BYTES:
            return
        for stack_map in (self._redo_stacks, self._undo_stacks):
            for img_id in list(stack_map.keys()):
                stack = stack_map[img_id]
                while stack and self._total_checkpoint_bytes + incoming_bytes > MAX_TOTAL_CHECKPOINT_BYTES:
                    self._unlink_ckpt(stack.pop(0))

    def _push_checkpoint(self, stack_map: dict[int, list[tuple[Path, int, int, int]]], image: Any) -> None:
        img_id = image.get_id()
        ckpt = self._save_checkpoint(image)
        try:
            self._evict_global_checkpoint_budget(ckpt[3])
        except Exception:
            try:
                ckpt[0].unlink(missing_ok=True)
            except OSError:
                pass
            raise
        stack = stack_map.setdefault(img_id, [])
        stack.append(ckpt)
        self._total_checkpoint_bytes += ckpt[3]
        while len(stack) > self._max_checkpoints:
            self._unlink_ckpt(stack.pop(0))

    def _clear_image_checkpoints(self, img_id: int) -> None:
        self._clear_stack(self._undo_stacks.pop(img_id, []))
        self._clear_stack(self._redo_stacks.pop(img_id, []))

    def cleanup(self) -> None:
        """Delete all temporary checkpoint files owned by this backend."""
        for img_id in list(self._undo_stacks.keys()):
            self._clear_stack(self._undo_stacks.pop(img_id, []))
        for img_id in list(self._redo_stacks.keys()):
            self._clear_stack(self._redo_stacks.pop(img_id, []))

    def begin_undo_group(self, image_id: int | None) -> bool:
        pushed = False
        img = None
        try:
            img = self._get_image(image_id)
            self._push_checkpoint(self._undo_stacks, img)
            pushed = True
            self._clear_stack(self._redo_stacks.setdefault(img.get_id(), []))
            img.undo_group_start()
            return True
        except Exception:
            if pushed and img is not None:
                stack = self._undo_stacks.get(img.get_id(), [])
                if stack:
                    self._unlink_ckpt(stack.pop())
            return False

    def end_undo_group(self, image_id: int | None) -> None:
        try:
            img = self._get_image(image_id)
            img.undo_group_end()
        except Exception:
            pass

    def rollback_undo_group(self, image_id: int | None) -> None:
        img = self._get_image(image_id)
        stack = self._undo_stacks.get(img.get_id(), [])
        if not stack:
            return
        ckpt = stack.pop()
        try:
            self._restore_checkpoint(img, ckpt)
        finally:
            self._unlink_ckpt(ckpt)

    def _with_undo(self, image: Any, fn: Any) -> Any:
        image.undo_group_start()
        try:
            return fn()
        finally:
            image.undo_group_end()

    def create_image(self, params: dict[str, Any]) -> dict[str, Any]:
        width = _strict_int(params.get("width", 1024), "width", min_val=1, max_val=MAX_DIMENSION)
        height = _strict_int(params.get("height", 1024), "height", min_val=1, max_val=MAX_DIMENSION)

        base_type = self._base_type(params.get("color_mode", "RGB"))
        img = self.Gimp.Image.new(width, height, base_type)
        layer_name = str(params.get("layer_name") or params.get("name") or "Background")
        bg_color = params.get("background", "transparent")
        r, g, b, alpha = parse_color(bg_color)
        has_alpha = alpha < 1.0
        layer = self.Gimp.Layer.new(
            img,
            layer_name,
            width,
            height,
            self._layer_image_type(img, has_alpha=has_alpha),
            100.0,
            self.Gimp.LayerMode.NORMAL,
        )
        img.insert_layer(layer, None, 0)
        if alpha > 0.0:
            self.Gimp.context_push()
            try:
                self.Gimp.context_set_foreground(self._make_color((r, g, b, alpha)))
                layer.edit_fill(self.Gimp.FillType.FOREGROUND)
            finally:
                self.Gimp.context_pop()
        self._maybe_display(img)
        return {
            "image_id": img.get_id(),
            "layer_id": layer.get_id(),
            "width": width,
            "height": height,
            "color_mode": params.get("color_mode", "RGB"),
        }

    @staticmethod
    def _validate_open_extension(path: Path) -> None:
        name_low = path.name.lower()
        if name_low.endswith((".xcf.gz", ".xcf.bz2")):
            return
        ext = path.suffix.lower()
        if ext not in SUPPORTED_OPEN_EXTENSIONS:
            raise BridgeError(
                ERR_PERMISSION_DENIED,
                f"Unsupported or disallowed image input extension '{ext}'",
                details={"supported": sorted(SUPPORTED_OPEN_EXTENSIONS)},
            )

    def open_image(self, params: dict[str, Any]) -> dict[str, Any]:
        path = validate_file_path(params.get("path", ""), must_exist=False)
        self._validate_open_extension(path)
        if not path.exists():
            raise BridgeError(ERR_NOT_FOUND, f"File not found: '{path}'")
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise BridgeError(ERR_INVALID_ARG, f"Path '{path}' must be a regular file")
        gfile = self.Gio.File.new_for_path(str(path))
        img = self.Gimp.file_load(self.Gimp.RunMode.NONINTERACTIVE, gfile)
        if img is None:
            raise BridgeError(ERR_GIMP, f"GIMP failed to load '{path}'")
        if params.get("display", True):
            self._maybe_display(img)
        return {
            "image_id": img.get_id(),
            "path": str(path),
            "width": img.get_width(),
            "height": img.get_height(),
            "layer_count": len(self._iter_layers_recursive(img)),
        }

    def _export_with_pdb(
        self,
        proc_name: str,
        image: Any,
        gfile: Any,
        properties: dict[str, Any],
    ) -> bool:
        pdb = self.Gimp.get_pdb()
        proc = pdb.lookup_procedure(proc_name)
        if proc is None:
            return False
        cfg = proc.create_config()
        cfg.set_property("run-mode", self.Gimp.RunMode.NONINTERACTIVE)
        cfg.set_property("image", image)
        cfg.set_property("file", gfile)
        valid_props = {p.name for p in cfg.list_properties()}
        for key, value in properties.items():
            if key in valid_props:
                cfg.set_property(key, value)
        res = proc.run(cfg)
        return res.index(0) == self.Gimp.PDBStatusType.SUCCESS

    def save_image(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        raw_path = params.get("path")
        if raw_path is not None and not isinstance(raw_path, str):
            raise BridgeError(ERR_INVALID_ARG, "'path' must be a string")
        if not raw_path or not raw_path.strip():
            existing = img.get_file()
            if existing is not None and existing.get_path() is not None:
                path = validate_file_path(existing.get_path(), must_exist=False)
            elif get_output_dir() is not None:
                fmt_hint = (
                    str(params["format"]).strip().lower().lstrip(".")
                    if params.get("format") is not None
                    else "xcf"
                )
                safe_stem = (
                    "".join(
                        ch if ch.isalnum() or ch in ("-", "_") else "_"
                        for ch in (img.get_name() or f"image_{img.get_id()}")
                    ).strip("_")
                    or f"image_{img.get_id()}"
                )
                path = resolve_output_path(None, default_name=f"{safe_stem}.{fmt_hint}")
            else:
                raise BridgeError(ERR_INVALID_ARG, "Image has no file path; provide 'path' or set GIMP_MCP_OUTPUT_DIR")
        else:
            path = resolve_output_path(raw_path)
        validate_output_extension(path, SUPPORTED_EXPORT_EXTENSIONS)
        fmt_ext = path.suffix.lower()
        if params.get("format") is not None:
            fmt_raw = str(params["format"]).strip().lower().lstrip(".")
            fmt_ext = f".{fmt_raw}"
            if fmt_ext not in SUPPORTED_EXPORT_EXTENSIONS:
                raise BridgeError(
                    ERR_INVALID_ARG,
                    f"Unsupported image format '{fmt_raw}'",
                    details={"supported": sorted(SUPPORTED_EXPORT_EXTENSIONS)},
                )
            if fmt_ext != path.suffix.lower():
                raise BridgeError(
                    ERR_INVALID_ARG,
                    f"Format '{fmt_raw}' does not match path extension '{path.suffix}'",
                )

        quality = params.get("quality")
        if quality is not None:
            quality = _finite_float(quality, "quality", min_val=1.0, max_val=100.0)
        compression = params.get("compression")
        if compression is not None:
            compression = _strict_int(compression, "compression", min_val=0, max_val=9)

        path.parent.mkdir(parents=True, exist_ok=True)
        # Re-validate destination confinement right before writing to reduce symlink races.
        path = validate_file_path(str(path), must_exist=False)

        export_img = img
        temp_img = None
        tmp_out_path: Path | None = None
        ext = fmt_ext
        try:
            if params.get("flatten"):
                temp_img = img.duplicate()
                temp_img.flatten()
                export_img = temp_img

            fd, raw_tmp = tempfile.mkstemp(prefix=".gimp-save-", suffix=ext, dir=str(path.parent))
            os.close(fd)
            tmp_out_path = Path(raw_tmp)
            gfile = self.Gio.File.new_for_path(str(tmp_out_path))

            saved = False
            if ext in (".jpg", ".jpeg") and quality is not None:
                saved = self._export_with_pdb(
                    "file-jpeg-export",
                    export_img,
                    gfile,
                    {"quality": max(0.01, min(1.0, quality / 100.0))},
                )
            elif ext == ".webp" and quality is not None:
                saved = self._export_with_pdb(
                    "file-webp-export",
                    export_img,
                    gfile,
                    {"quality": float(max(0.0, min(100.0, quality)))},
                )
            elif ext == ".png" and compression is not None:
                saved = self._export_with_pdb(
                    "file-png-export",
                    export_img,
                    gfile,
                    {"compression": compression},
                )
            if not saved:
                ok = self.Gimp.file_save(self.Gimp.RunMode.NONINTERACTIVE, export_img, gfile, None)
                if not ok:
                    raise BridgeError(ERR_GIMP, f"Failed to save image to '{path}'")

            if os.name == "posix":
                dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                try:
                    dir_fd = os.open(path.parent, dir_flags)
                except OSError as exc:
                    raise BridgeError(ERR_PERMISSION_DENIED, f"Output directory '{path.parent}' is not a real directory") from exc
                try:
                    os.replace(tmp_out_path.name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                finally:
                    os.close(dir_fd)
            else:
                os.replace(tmp_out_path, path)
            tmp_out_path = None
        finally:
            if tmp_out_path is not None:
                try:
                    tmp_out_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if temp_img is not None:
                temp_img.delete()

        size = path.stat().st_size if path.is_file() else 0
        return {"image_id": img.get_id(), "path": str(path), "format": ext.lstrip("."), "bytes": size}

    def close_image(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        img_id = img.get_id()
        if params.get("save_check") and img.is_dirty():
            raise BridgeError(ERR_INVALID_ARG, f"Image {img_id} has unsaved changes; pass save_check=false to discard")
        img.delete()
        self._clear_image_checkpoints(img_id)
        return {"closed": True, "image_id": img_id}

    def transform_image(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        action = str(params.get("action", "")).lower()

        def _op() -> dict[str, Any]:
            Gimp = self.Gimp
            if action == "crop":
                x = _strict_int(params.get("x", 0), "x")
                y = _strict_int(params.get("y", 0), "y")
                w = _strict_int(params.get("width"), "width", min_val=1, max_val=MAX_DIMENSION)
                h = _strict_int(params.get("height"), "height", min_val=1, max_val=MAX_DIMENSION)
                img.crop(w, h, x, y)
            elif action == "scale":
                w = _strict_int(params.get("width"), "width", min_val=1, max_val=MAX_DIMENSION)
                h = _strict_int(params.get("height"), "height", min_val=1, max_val=MAX_DIMENSION)
                img.scale(w, h)
            elif action == "resize":
                w = _strict_int(params.get("width"), "width", min_val=1, max_val=MAX_DIMENSION)
                h = _strict_int(params.get("height"), "height", min_val=1, max_val=MAX_DIMENSION)
                ox = _strict_int(params.get("offset_x", 0), "offset_x")
                oy = _strict_int(params.get("offset_y", 0), "offset_y")
                img.resize(w, h, ox, oy)
            elif action == "rotate":
                angle = _strict_int(params.get("angle", 90), "angle") % 360
                mapping = {
                    90: Gimp.RotationType.DEGREES90,
                    180: Gimp.RotationType.DEGREES180,
                    270: Gimp.RotationType.DEGREES270,
                }
                if angle not in mapping:
                    raise BridgeError(ERR_INVALID_ARG, "angle must be 90, 180, or 270")
                img.rotate(mapping[angle])
            elif action == "flip":
                direction = str(params.get("direction", "horizontal")).lower()
                if direction == "horizontal":
                    img.flip(Gimp.OrientationType.HORIZONTAL)
                elif direction == "vertical":
                    img.flip(Gimp.OrientationType.VERTICAL)
                else:
                    raise BridgeError(ERR_INVALID_ARG, "direction must be 'horizontal' or 'vertical'")
            elif action == "flatten":
                img.flatten()
            elif action == "merge_visible":
                img.merge_visible_layers(Gimp.MergeType.CLIP_TO_IMAGE)
            else:
                raise BridgeError(ERR_INVALID_ARG, f"Unknown transform action: {action!r}")
            return {"image_id": img.get_id(), "action": action, "width": img.get_width(), "height": img.get_height()}

        return self._with_undo(img, _op)

    def create_layer(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        kind = str(params.get("kind", "raster")).lower()
        name = str(params.get("name", "Layer"))
        position = _strict_int(params.get("position", 0), "position", min_val=0)
        parent = None
        if params.get("parent_id") is not None:
            parent = self._get_layer(img, layer_id=_strict_int(params["parent_id"], "parent_id"))

        def _op() -> dict[str, Any]:
            if kind == "group":
                layer = self.Gimp.GroupLayer.new(img, name)
            elif kind == "duplicate":
                src_id = params.get("source_layer_id")
                if src_id is not None:
                    src_id = _strict_int(src_id, "source_layer_id")
                src = self._get_layer(img, layer_id=src_id, layer_name=params.get("source_layer_name"))
                layer = src.copy()
                if params.get("name"):
                    layer.set_name(name)
            elif kind == "raster":
                w = _strict_int(params.get("width", img.get_width()), "width", min_val=1, max_val=MAX_DIMENSION)
                h = _strict_int(params.get("height", img.get_height()), "height", min_val=1, max_val=MAX_DIMENSION)
                opacity = _finite_float(params.get("opacity", 100.0), "opacity", min_val=0.0, max_val=100.0)
                mode = self._layer_mode(params.get("blend_mode", "NORMAL"))
                layer = self.Gimp.Layer.new(img, name, w, h, self._layer_image_type(img, True), opacity, mode)
            else:
                raise BridgeError(ERR_INVALID_ARG, f"Unknown layer kind '{kind}' (raster, group, duplicate)")

            img.insert_layer(layer, parent, position)
            if kind == "raster" and params.get("fill_color") is not None:
                fr, fg, fb, fa = parse_color(params["fill_color"])
                if fa > 0.0:
                    self.Gimp.context_push()
                    try:
                        self.Gimp.context_set_foreground(self._make_color((fr, fg, fb, fa)))
                        layer.edit_fill(self.Gimp.FillType.FOREGROUND)
                    finally:
                        self.Gimp.context_pop()
            if kind != "raster":
                if "opacity" in params and params["opacity"] is not None:
                    layer.set_opacity(_finite_float(params["opacity"], "opacity", min_val=0.0, max_val=100.0))
                if "blend_mode" in params and params["blend_mode"] is not None:
                    layer.set_mode(self._layer_mode(params["blend_mode"]))
            if "visible" in params and params["visible"] is not None:
                layer.set_visible(bool(params["visible"]))
            if "offset_x" in params or "offset_y" in params:
                offsets = layer.get_offsets()
                cur_x, cur_y = (offsets[1], offsets[2]) if len(offsets) == 3 else (offsets[0], offsets[1])
                ox = _strict_int(params.get("offset_x", cur_x), "offset_x")
                oy = _strict_int(params.get("offset_y", cur_y), "offset_y")
                layer.set_offsets(ox, oy)
            return {"image_id": img.get_id(), "layer_id": layer.get_id(), "name": layer.get_name(), "type": kind}

        return self._with_undo(img, _op)

    def update_layer(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        layer_id = params.get("layer_id")
        if layer_id is not None:
            layer_id = _strict_int(layer_id, "layer_id")
        layer = self._get_layer(img, layer_id=layer_id, layer_name=params.get("layer_name"))

        def _op() -> dict[str, Any]:
            action = str(params.get("action", "update")).lower()
            if action == "delete":
                lid = layer.get_id()
                img.remove_layer(layer)
                return {"image_id": img.get_id(), "deleted_layer_id": lid}
            if action == "merge_down":
                merged = img.merge_down(layer, self.Gimp.MergeType.CLIP_TO_IMAGE)
                return {"image_id": img.get_id(), "layer_id": merged.get_id() if merged else None}
            if action == "resize_to_image":
                layer.resize_to_image_size()
            elif action != "update":
                raise BridgeError(ERR_INVALID_ARG, f"Unknown layer_update action: {action!r}")
            if "name" in params and params["name"] is not None:
                layer.set_name(str(params["name"]))
            if "visible" in params and params["visible"] is not None:
                layer.set_visible(bool(params["visible"]))
            if "opacity" in params and params["opacity"] is not None:
                layer.set_opacity(_finite_float(params["opacity"], "opacity", min_val=0.0, max_val=100.0))
            if "blend_mode" in params and params["blend_mode"]:
                layer.set_mode(self._layer_mode(params["blend_mode"]))
            if "offset_x" in params or "offset_y" in params:
                offsets = layer.get_offsets()
                cur_x, cur_y = (offsets[1], offsets[2]) if len(offsets) == 3 else (offsets[0], offsets[1])
                ox = _strict_int(params.get("offset_x", cur_x), "offset_x")
                oy = _strict_int(params.get("offset_y", cur_y), "offset_y")
                layer.set_offsets(ox, oy)
            if "lock_alpha" in params:
                layer.set_lock_alpha(bool(params["lock_alpha"]))
            if "lock_content" in params:
                layer.set_lock_content(bool(params["lock_content"]))
            if "position" in params:
                parent = layer.get_parent()
                img.reorder_item(layer, parent, _strict_int(params["position"], "position", min_val=0))
            if "scale_width" in params or "scale_height" in params:
                if "scale_width" not in params or "scale_height" not in params:
                    raise BridgeError(ERR_INVALID_ARG, "Provide both 'scale_width' and 'scale_height'")
                sw = _strict_int(params["scale_width"], "scale_width", min_val=1, max_val=MAX_DIMENSION)
                sh = _strict_int(params["scale_height"], "scale_height", min_val=1, max_val=MAX_DIMENSION)
                layer.scale(sw, sh, False)
            return {"image_id": img.get_id(), "layer": self._serialize_layer(layer)}

        return self._with_undo(img, _op)

    def manage_layer_mask(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        layer = self._get_layer(img, layer_id=params.get("layer_id"), layer_name=params.get("layer_name"))
        action = str(params.get("action", "add")).lower()

        def _op() -> dict[str, Any]:
            Gimp = self.Gimp
            if action == "add":
                if layer.get_mask() is not None:
                    raise BridgeError(ERR_INVALID_ARG, f"Layer {layer.get_id()} already has a mask")
                mask_type_name = str(params.get("mask_type", "WHITE")).upper()
                types = {
                    "WHITE": Gimp.AddMaskType.WHITE,
                    "BLACK": Gimp.AddMaskType.BLACK,
                    "ALPHA": Gimp.AddMaskType.ALPHA,
                    "ALPHA_TRANSFER": Gimp.AddMaskType.ALPHA_TRANSFER,
                    "SELECTION": Gimp.AddMaskType.SELECTION,
                    "COPY": Gimp.AddMaskType.COPY,
                }
                if mask_type_name not in types:
                    raise BridgeError(ERR_INVALID_ARG, f"Unknown mask_type: {mask_type_name}")
                mask = layer.create_mask(types[mask_type_name])
                layer.add_mask(mask)
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "mask_id": mask.get_id()}
            if action == "apply":
                layer.remove_mask(Gimp.MaskApplyMode.APPLY)
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "applied": True}
            if action == "delete":
                layer.remove_mask(Gimp.MaskApplyMode.DISCARD)
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "deleted": True}
            if action == "show":
                layer.set_show_mask(bool(params.get("show", True)))
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "show_mask": bool(params.get("show", True))}
            if action == "invert":
                mask = layer.get_mask()
                if mask is None:
                    raise BridgeError(ERR_NOT_FOUND, "Layer has no mask")
                mask.invert(False)
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "inverted": True}
            raise BridgeError(ERR_INVALID_ARG, f"Unknown layer_mask action: {action!r}")

        return self._with_undo(img, _op)

    def manage_text_layer(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        raw_text = params.get("text")
        text = "" if raw_text is None else str(raw_text)
        font_name = params.get("font")
        size = _finite_float(params.get("size", 48.0), "size", min_val=1.0, max_val=float(MAX_DIMENSION))
        unit_name = str(params.get("unit", "px")).lower()
        unit = self.Gimp.Unit.point() if unit_name in ("pt", "point") else self.Gimp.Unit.pixel()

        def _resolve_font() -> Any:
            if font_name:
                found = self.Gimp.Font.get_by_name(str(font_name))
                if found is None:
                    raise BridgeError(ERR_NOT_FOUND, f"Font '{font_name}' not found")
                return found
            return self.Gimp.context_get_font()

        def _op() -> dict[str, Any]:
            if params.get("layer_id") is not None:
                layer = self._get_layer(img, layer_id=_strict_int(params["layer_id"], "layer_id"))
                if not layer.is_text_layer():
                    raise BridgeError(ERR_INVALID_ARG, f"Layer {layer.get_id()} is not a text layer")
                if "text" in params and raw_text is not None:
                    layer.set_text(text)
                if "size" in params and params["size"] is not None:
                    layer.set_font_size(size, unit)
                if font_name:
                    layer.set_font(_resolve_font())
            else:
                font_obj = _resolve_font()
                layer = self.Gimp.TextLayer.new(img, text, font_obj, size, unit)
                img.insert_layer(layer, None, _strict_int(params.get("position", 0), "position", min_val=0))
                if params.get("name"):
                    layer.set_name(str(params["name"]))

            if "color" in params and params["color"] is not None:
                layer.set_color(self._make_color(params["color"]))
            if "justification" in params and params["justification"]:
                jkey = str(params["justification"]).strip().upper()
                jmap = {
                    "LEFT": self.Gimp.TextJustification.LEFT,
                    "CENTER": self.Gimp.TextJustification.CENTER,
                    "RIGHT": self.Gimp.TextJustification.RIGHT,
                    "FILL": self.Gimp.TextJustification.FILL,
                }
                if jkey not in jmap:
                    raise BridgeError(
                        ERR_INVALID_ARG,
                        f"Invalid justification '{params['justification']}' (expected LEFT, CENTER, RIGHT, FILL)",
                    )
                layer.set_justification(jmap[jkey])
            if "letter_spacing" in params and params["letter_spacing"] is not None:
                layer.set_letter_spacing(_finite_float(params["letter_spacing"], "letter_spacing"))
            if "line_spacing" in params and params["line_spacing"] is not None:
                layer.set_line_spacing(_finite_float(params["line_spacing"], "line_spacing"))
            if "x" in params or "y" in params:
                offsets = layer.get_offsets()
                cur_x, cur_y = (offsets[1], offsets[2]) if len(offsets) == 3 else (offsets[0], offsets[1])
                ox = _strict_int(params.get("x", cur_x), "x")
                oy = _strict_int(params.get("y", cur_y), "y")
                layer.set_offsets(ox, oy)
            return {"image_id": img.get_id(), "layer_id": layer.get_id(), "text": layer.get_text()}

        return self._with_undo(img, _op)

    def selection(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        action = str(params.get("action", "bounds")).lower()
        Gimp = self.Gimp

        if action == "bounds":
            bounds = Gimp.Selection.bounds(img)
            if isinstance(bounds, tuple) and len(bounds) == 6:
                _, non_empty, x1, y1, x2, y2 = bounds
            elif isinstance(bounds, tuple) and len(bounds) == 5:
                non_empty, x1, y1, x2, y2 = bounds
            else:
                non_empty, x1, y1, x2, y2 = False, 0, 0, 0, 0
            return {
                "image_id": img.get_id(),
                "non_empty": bool(non_empty),
                "x": int(x1),
                "y": int(y1),
                "width": int(x2 - x1),
                "height": int(y2 - y1),
            }

        def _op() -> dict[str, Any]:
            op = self._selection_op(params.get("op", "REPLACE"))
            if action == "rect":
                img.select_rectangle(
                    op,
                    _finite_float(params.get("x"), "x"),
                    _finite_float(params.get("y"), "y"),
                    _finite_float(params.get("width"), "width", min_val=0.0, max_val=float(MAX_DIMENSION)),
                    _finite_float(params.get("height"), "height", min_val=0.0, max_val=float(MAX_DIMENSION)),
                )
            elif action == "ellipse":
                img.select_ellipse(
                    op,
                    _finite_float(params.get("x"), "x"),
                    _finite_float(params.get("y"), "y"),
                    _finite_float(params.get("width"), "width", min_val=0.0, max_val=float(MAX_DIMENSION)),
                    _finite_float(params.get("height"), "height", min_val=0.0, max_val=float(MAX_DIMENSION)),
                )
            elif action == "all":
                Gimp.Selection.all(img)
            elif action == "none":
                Gimp.Selection.none(img)
            elif action == "invert":
                Gimp.Selection.invert(img)
            elif action == "feather":
                Gimp.Selection.feather(img, _finite_float(params.get("radius", 5.0), "radius", min_val=0.0, max_val=float(MAX_DIMENSION)))
            elif action == "grow":
                Gimp.Selection.grow(img, _strict_int(params.get("radius", 2), "radius", min_val=0, max_val=MAX_DIMENSION))
            elif action == "shrink":
                Gimp.Selection.shrink(img, _strict_int(params.get("radius", 2), "radius", min_val=0, max_val=MAX_DIMENSION))
            elif action == "border":
                Gimp.Selection.border(img, _strict_int(params.get("radius", 2), "radius", min_val=0, max_val=MAX_DIMENSION))
            elif action == "by_color":
                if "color" not in params or params["color"] is None:
                    raise BridgeError(ERR_INVALID_ARG, "'color' is required for selection action 'by_color'")
                layer = self._get_layer(img, layer_id=params.get("layer_id"))
                Gimp.context_push()
                try:
                    Gimp.context_set_sample_threshold(_finite_float(params.get("threshold", 0.08), "threshold", min_val=0.0, max_val=1.0))
                    img.select_color(op, layer, self._make_color(params["color"]))
                finally:
                    Gimp.context_pop()
            elif action == "fuzzy":
                layer = self._get_layer(img, layer_id=params.get("layer_id"))
                Gimp.context_push()
                try:
                    Gimp.context_set_sample_threshold(_finite_float(params.get("threshold", 0.08), "threshold", min_val=0.0, max_val=1.0))
                    img.select_contiguous_color(op, layer, _finite_float(params.get("x"), "x"), _finite_float(params.get("y"), "y"))
                finally:
                    Gimp.context_pop()
            elif action == "from_alpha":
                layer = self._get_layer(img, layer_id=params.get("layer_id"))
                img.select_item(op, layer)
            elif action == "fill":
                layer = self._get_layer(img, layer_id=params.get("layer_id"))
                Gimp.context_push()
                try:
                    if "color" in params:
                        Gimp.context_set_foreground(self._make_color(params["color"]))
                    layer.edit_fill(Gimp.FillType.FOREGROUND)
                finally:
                    Gimp.context_pop()
            elif action == "clear":
                layer = self._get_layer(img, layer_id=params.get("layer_id"))
                layer.edit_clear()
            else:
                raise BridgeError(ERR_INVALID_ARG, f"Unknown selection action: {action!r}")
            return {"image_id": img.get_id(), "action": action, "ok": True}

        return self._with_undo(img, _op)

    @staticmethod
    def _validate_gegl_operation(op_name: str) -> str:
        normalized = op_name.strip().lower()
        if normalized not in _ALLOWED_GEGL_OPERATIONS:
            raise BridgeError(
                ERR_PERMISSION_DENIED,
                f"GEGL operation '{op_name}' is not allowed by security policy",
            )
        return normalized

    @staticmethod
    def _is_forbidden_filter_property(prop_name: str, vtype: str) -> bool:
        if vtype == "GFile":
            return True
        tokens = set(prop_name.lower().replace("_", "-").split("-"))
        return bool(tokens & _FORBIDDEN_FILTER_PROP_TOKENS)

    def _set_filter_properties(self, config: Any, properties: dict[str, Any]) -> None:
        prop_specs = {p.name: p for p in config.list_properties()}
        for key, value in properties.items():
            if not isinstance(key, str):
                raise BridgeError(ERR_INVALID_ARG, "Filter property names must be strings")
            prop_name = key.replace("_", "-")
            if prop_name not in prop_specs:
                raise BridgeError(
                    ERR_INVALID_ARG,
                    f"Unknown filter property '{prop_name}'",
                    details={"available_properties": sorted(prop_specs.keys())},
                )
            pspec = prop_specs[prop_name]
            vtype = pspec.value_type.name
            if self._is_forbidden_filter_property(prop_name, vtype):
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Filter property '{prop_name}' ({vtype}) is blocked by security policy",
                )
            if vtype == "GeglColor":
                value = self._make_color(value)
            elif vtype in ("gdouble", "gfloat"):
                value = _finite_float(value, prop_name)
            elif vtype in ("gint", "guint", "glong", "gulong"):
                value = _strict_int(value, prop_name)
            elif vtype == "gboolean":
                if not isinstance(value, bool):
                    raise BridgeError(ERR_INVALID_ARG, f"Filter property '{prop_name}' must be a boolean")
            elif vtype == "gchararray" and isinstance(value, str):
                if "\x00" in value or "://" in value:
                    raise BridgeError(
                        ERR_PERMISSION_DENIED,
                        f"Filter property '{prop_name}' rejects NUL bytes and URI schemes",
                    )
            config.set_property(prop_name, value)

    def _apply_gegl_filter(
        self,
        img: Any,
        layer: Any,
        op_name: str,
        display_name: str,
        properties: dict[str, Any],
        non_destructive: bool,
    ) -> dict[str, Any]:
        safe_op = self._validate_gegl_operation(op_name)
        flt = self.Gimp.DrawableFilter.new(layer, safe_op, display_name)
        if flt is None:
            raise BridgeError(ERR_NOT_FOUND, f"GEGL operation '{safe_op}' is not available")
        cfg = flt.get_config()
        if properties:
            self._set_filter_properties(cfg, properties)
        flt.update()
        if non_destructive:
            layer.append_filter(flt)
            return {
                "image_id": img.get_id(),
                "layer_id": layer.get_id(),
                "operation": safe_op,
                "name": display_name,
                "non_destructive": True,
                "filter_id": flt.get_id() if hasattr(flt, "get_id") else None,
            }
        layer.merge_filter(flt)
        return {
            "image_id": img.get_id(),
            "layer_id": layer.get_id(),
            "operation": safe_op,
            "name": display_name,
            "non_destructive": False,
        }

    def color_adjust(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        layer = self._get_layer(img, layer_id=params.get("layer_id"), layer_name=params.get("layer_name"))
        op = str(params.get("operation", "")).lower()
        raw_props = params.get("properties")
        if raw_props is None:
            props: dict[str, Any] = {}
        elif isinstance(raw_props, dict):
            props = dict(raw_props)
        else:
            raise BridgeError(ERR_INVALID_ARG, "'properties' must be an object")
        non_destructive = bool(params.get("non_destructive", True))

        def _op() -> dict[str, Any]:
            if op == "auto_levels":
                layer.levels_stretch()
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "operation": "auto_levels", "non_destructive": False}
            gegl_op = _FRIENDLY_COLOR_OPS.get(op)
            if gegl_op is None:
                raise BridgeError(ERR_INVALID_ARG, f"Unknown color adjustment '{op}'", details={"supported": sorted([*_FRIENDLY_COLOR_OPS.keys(), "auto_levels"])})
            return self._apply_gegl_filter(img, layer, gegl_op, op, props, non_destructive)

        return self._with_undo(img, _op)

    def apply_filter(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        layer = self._get_layer(img, layer_id=params.get("layer_id"), layer_name=params.get("layer_name"))
        raw_filter = str(params.get("filter", "")).strip()
        raw_props = params.get("properties")
        if raw_props is None:
            user_props: dict[str, Any] = {}
        elif isinstance(raw_props, dict):
            user_props = dict(raw_props)
        else:
            raise BridgeError(ERR_INVALID_ARG, "'properties' must be an object")
        non_destructive = bool(params.get("non_destructive", True))
        label = str(params.get("name") or raw_filter)

        if raw_filter in _FRIENDLY_FILTERS:
            op_name, defaults = _FRIENDLY_FILTERS[raw_filter]
            merged = {**defaults, **user_props}
        else:
            op_name = raw_filter
            merged = user_props

        return self._with_undo(img, lambda: self._apply_gegl_filter(img, layer, op_name, label, merged, non_destructive))

    def manage_filter(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        layer = self._get_layer(img, layer_id=params.get("layer_id"), layer_name=params.get("layer_name"))
        action = str(params.get("action", "list")).lower()
        filters = list(layer.get_filters())

        if action == "list":
            return {"image_id": img.get_id(), "layer_id": layer.get_id(), "filters": self._serialize_filters(layer)}

        def _find_filter() -> Any:
            target_id = params.get("filter_id")
            idx = params.get("index")
            if target_id is not None:
                parsed_id = _strict_int(target_id, "filter_id")
                for flt in filters:
                    if hasattr(flt, "get_id") and flt.get_id() == parsed_id:
                        return flt
            if idx is not None:
                parsed_idx = _strict_int(idx, "index", min_val=0)
                if parsed_idx < len(filters):
                    return filters[parsed_idx]
            raise BridgeError(ERR_NOT_FOUND, "Specified filter not found on layer")

        def _op() -> dict[str, Any]:
            if action == "merge_all":
                layer.merge_filters()
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "merged": True}
            flt = _find_filter()
            if action == "toggle":
                vis = bool(params["visible"]) if params.get("visible") is not None else not bool(flt.get_visible())
                flt.set_visible(vis)
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "visible": vis}
            if action == "update":
                updated = False
                if "properties" in params and params["properties"] is not None:
                    if not isinstance(params["properties"], dict):
                        raise BridgeError(ERR_INVALID_ARG, "'properties' must be an object")
                    op_name = flt.get_operation_name() if hasattr(flt, "get_operation_name") else ""
                    self._validate_gegl_operation(op_name)
                    self._set_filter_properties(flt.get_config(), params["properties"])
                    updated = True
                if "opacity" in params and params["opacity"] is not None:
                    flt.set_opacity(_finite_float(params["opacity"], "opacity", min_val=0.0, max_val=1.0))
                    updated = True
                if updated:
                    flt.update()
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "updated": True}
            if action == "remove":
                layer.remove_filter(flt)
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "removed": True}
            raise BridgeError(ERR_INVALID_ARG, f"Unknown filter_manage action: {action!r}")

        return self._with_undo(img, _op)

    def _has_non_empty_selection(self, img: Any) -> bool:
        bounds = self.Gimp.Selection.bounds(img)
        if isinstance(bounds, tuple) and len(bounds) == 6:
            return bool(bounds[1])
        if isinstance(bounds, tuple) and len(bounds) == 5:
            return bool(bounds[0])
        return False

    def draw(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        layer = self._get_layer(img, layer_id=params.get("layer_id"), layer_name=params.get("layer_name"))
        action = str(params.get("action", "")).lower()
        Gimp = self.Gimp

        def _op() -> dict[str, Any]:
            Gimp.context_push()
            try:
                if "color" in params and params["color"] is not None:
                    Gimp.context_set_foreground(self._make_color(params["color"]))
                if "background_color" in params and params["background_color"] is not None:
                    Gimp.context_set_background(self._make_color(params["background_color"]))
                if "brush_size" in params and params["brush_size"] is not None:
                    Gimp.context_set_brush_size(_finite_float(params["brush_size"], "brush_size", min_val=0.1, max_val=float(MAX_DIMENSION)))

                if action == "fill":
                    layer.edit_fill(Gimp.FillType.FOREGROUND)
                elif action == "clear":
                    layer.edit_clear()
                elif action == "line":
                    pts = params.get("points")
                    if not isinstance(pts, list) or len(pts) < 4 or len(pts) % 2 != 0:
                        raise BridgeError(ERR_INVALID_ARG, "'points' must be an even list [x1, y1, x2, y2, ...]")
                    if len(pts) > MAX_DRAW_POINTS:
                        raise BridgeError(ERR_INVALID_ARG, f"'points' exceeds limit of {MAX_DRAW_POINTS} coordinates")
                    coords = [_finite_float(p, "points") for p in pts]
                    Gimp.paintbrush_default(layer, coords)
                elif action in ("rect", "ellipse"):
                    x = _finite_float(params.get("x"), "x")
                    y = _finite_float(params.get("y"), "y")
                    w = _finite_float(params.get("width"), "width", min_val=0.0, max_val=float(MAX_DIMENSION))
                    h = _finite_float(params.get("height"), "height", min_val=0.0, max_val=float(MAX_DIMENSION))
                    saved_sel = img.selection_save() if self._has_non_empty_selection(img) else None
                    try:
                        if action == "rect":
                            img.select_rectangle(Gimp.ChannelOps.REPLACE, x, y, w, h)
                        else:
                            img.select_ellipse(Gimp.ChannelOps.REPLACE, x, y, w, h)
                        if params.get("filled", True):
                            layer.edit_fill(Gimp.FillType.FOREGROUND)
                        else:
                            Gimp.context_set_line_width(_finite_float(params.get("stroke_width", 2.0), "stroke_width", min_val=0.1, max_val=float(MAX_DIMENSION)))
                            layer.edit_stroke_selection()
                    finally:
                        if saved_sel is not None:
                            try:
                                img.select_item(Gimp.ChannelOps.REPLACE, saved_sel)
                            finally:
                                try:
                                    img.remove_channel(saved_sel)
                                except Exception:
                                    pass
                        else:
                            Gimp.Selection.none(img)
                elif action == "bucket_fill":
                    x = _finite_float(params.get("x", 0), "x")
                    y = _finite_float(params.get("y", 0), "y")
                    Gimp.context_set_sample_threshold(_finite_float(params.get("threshold", 0.08), "threshold", min_val=0.0, max_val=1.0))
                    layer.edit_bucket_fill(Gimp.FillType.FOREGROUND, x, y)
                elif action == "gradient":
                    x1 = _finite_float(params.get("x1", 0), "x1")
                    y1 = _finite_float(params.get("y1", 0), "y1")
                    x2 = _finite_float(params.get("x2", 0), "x2")
                    y2 = _finite_float(params.get("y2", img.get_height()), "y2")
                    layer.edit_gradient_fill(Gimp.GradientType.LINEAR, 0.0, False, 1.0, 0.0, True, x1, y1, x2, y2)
                else:
                    raise BridgeError(ERR_INVALID_ARG, f"Unknown draw action: {action!r}")
                return {"image_id": img.get_id(), "layer_id": layer.get_id(), "action": action, "ok": True}
            finally:
                Gimp.context_pop()

        return self._with_undo(img, _op)

    def undo_redo(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self._get_image(params.get("image_id"))
        img_id = img.get_id()
        action = str(params.get("action", "undo")).lower()
        steps = _strict_int(params.get("steps", 1), "steps", min_val=1, max_val=100)
        done = 0
        def _swap_checkpoint(
            source_stack: list[tuple[Path, int, int, int]],
            dest_map: dict[int, list[tuple[Path, int, int, int]]],
        ) -> None:
            ckpt = source_stack[-1]
            new_ckpt = self._save_checkpoint(img)
            new_path, _, _, new_size = new_ckpt
            if new_size > MAX_TOTAL_CHECKPOINT_BYTES:
                try:
                    new_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise BridgeError(
                    ERR_GIMP,
                    f"Checkpoint size ({new_size} bytes) exceeds global budget ({MAX_TOTAL_CHECKPOINT_BYTES} bytes)",
                )
            try:
                self._restore_checkpoint(img, ckpt)
            except Exception:
                # Unlink directly because new_ckpt has not been added to _total_checkpoint_bytes yet.
                try:
                    new_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            source_stack.pop()
            self._unlink_ckpt(ckpt)
            self._evict_global_checkpoint_budget(new_size)
            dstack = dest_map.setdefault(img_id, [])
            dstack.append(new_ckpt)
            self._total_checkpoint_bytes += new_size
            while len(dstack) > self._max_checkpoints:
                self._unlink_ckpt(dstack.pop(0))

        if action == "checkpoint":
            self._push_checkpoint(self._undo_stacks, img)
            self._clear_stack(self._redo_stacks.setdefault(img_id, []))
            done = 1
        elif action == "undo":
            undo_stack = self._undo_stacks.get(img_id, [])
            for _ in range(steps):
                if not undo_stack:
                    break
                _swap_checkpoint(undo_stack, self._redo_stacks)
                done += 1
        elif action == "redo":
            redo_stack = self._redo_stacks.get(img_id, [])
            for _ in range(steps):
                if not redo_stack:
                    break
                _swap_checkpoint(redo_stack, self._undo_stacks)
                done += 1
        elif action == "clear_history":
            self._clear_image_checkpoints(img_id)
            img.clean_all()
            done = 1
        else:
            raise BridgeError(ERR_INVALID_ARG, "action must be 'checkpoint', 'undo', 'redo', or 'clear_history'")
        return {
            "image_id": img_id,
            "action": action,
            "steps_done": done,
            "undo_available": len(self._undo_stacks.get(img_id, [])),
            "redo_available": len(self._redo_stacks.get(img_id, [])),
        }

    def render_snapshot(self, params: dict[str, Any]) -> tuple[bytes, str, dict[str, Any]]:
        img = self._get_image(params.get("image_id"))
        fmt = str(params.get("format", "webp")).lower()
        if fmt == "jpg":
            fmt = "jpeg"
        if fmt not in ("webp", "jpeg", "png"):
            raise BridgeError(ERR_INVALID_ARG, "format must be 'webp', 'jpeg', or 'png'")

        max_dim = max(64, min(4096, _strict_int(params.get("max_dim", 1024), "max_dim")))
        quality = max(1, min(100, _strict_int(params.get("quality", 82), "quality")))
        region = params.get("region")

        temp_img = img.duplicate()
        temp_file_path: Path | None = None
        try:
            if params.get("layer_id") is not None:
                target_id = _strict_int(params["layer_id"], "layer_id")
                target_path = self._find_layer_tree_path(img, target_id)
                if target_path is None:
                    raise BridgeError(ERR_NOT_FOUND, f"Layer {target_id} not found in image {img.get_id()}")
                self._isolate_layer_by_tree_path(temp_img, target_path)
            if fmt == "jpeg":
                temp_img.flatten()
            else:
                temp_img.merge_visible_layers(self.Gimp.MergeType.CLIP_TO_IMAGE)

            if isinstance(region, dict):
                rx = _strict_int(region.get("x", 0), "region.x")
                ry = _strict_int(region.get("y", 0), "region.y")
                rw = _strict_int(region.get("width", temp_img.get_width()), "region.width", min_val=1, max_val=MAX_DIMENSION)
                rh = _strict_int(region.get("height", temp_img.get_height()), "region.height", min_val=1, max_val=MAX_DIMENSION)
                temp_img.crop(rw, rh, rx, ry)

            w, h = temp_img.get_width(), temp_img.get_height()
            scale = min(1.0, max_dim / max(w, h, 1))
            if scale < 1.0:
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
                temp_img.scale(new_w, new_h)
                w, h = new_w, new_h

            base_dir = str(self._require_runtime_dir())
            fd, raw_name = tempfile.mkstemp(prefix="gimp-snap-", suffix=f".{fmt}", dir=base_dir)
            os.close(fd)
            temp_file_path = Path(raw_name)
            gfile = self.Gio.File.new_for_path(str(temp_file_path))

            saved = False
            if fmt == "webp":
                saved = self._export_with_pdb("file-webp-export", temp_img, gfile, {"quality": float(quality)})
            elif fmt == "jpeg":
                saved = self._export_with_pdb("file-jpeg-export", temp_img, gfile, {"quality": float(quality) / 100.0})
            elif fmt == "png":
                saved = self._export_with_pdb("file-png-export", temp_img, gfile, {"compression": 6})

            if not saved:
                try:
                    ok = bool(self.Gimp.file_save(self.Gimp.RunMode.NONINTERACTIVE, temp_img, gfile, None))
                except Exception:
                    ok = False
                if not ok:
                    fmt = "png"
                    temp_file_path.unlink(missing_ok=True)
                    fd_fb, raw_fb = tempfile.mkstemp(prefix="gimp-snap-", suffix=".png", dir=base_dir)
                    os.close(fd_fb)
                    temp_file_path = Path(raw_fb)
                    fb_ok = self.Gimp.file_save(
                        self.Gimp.RunMode.NONINTERACTIVE,
                        temp_img,
                        self.Gio.File.new_for_path(str(temp_file_path)),
                        None,
                    )
                    if not fb_ok:
                        raise BridgeError(ERR_GIMP, "Failed to export snapshot image")

            snap_size = temp_file_path.stat().st_size
            if snap_size > MAX_SNAPSHOT_RAW_BYTES:
                raise BridgeError(
                    ERR_GIMP,
                    f"Snapshot size ({snap_size} bytes) exceeds maximum transport frame limit",
                )
            data = temp_file_path.read_bytes()
            mime = f"image/{fmt}"
            meta = {"image_id": img.get_id(), "width": w, "height": h, "format": fmt}
            return data, mime, meta
        finally:
            temp_img.delete()
            if temp_file_path is not None:
                try:
                    temp_file_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _describe_pdb_proc(self, proc_name: str) -> dict[str, Any]:
        cached = self._pdb_meta_cache.get(proc_name)
        if cached is not None:
            return cached
        pdb = self.Gimp.get_pdb()
        proc = pdb.lookup_procedure(proc_name)
        if proc is None:
            raise BridgeError(ERR_NOT_FOUND, f"PDB procedure '{proc_name}' not found")
        args = []
        for pspec in proc.get_arguments():
            args.append(
                {
                    "name": pspec.name,
                    "type": pspec.value_type.name,
                    "blurb": pspec.get_blurb() or "",
                }
            )
        returns = []
        for pspec in proc.get_return_values():
            returns.append(
                {
                    "name": pspec.name,
                    "type": pspec.value_type.name,
                    "blurb": pspec.get_blurb() or "",
                }
            )
        info = {
            "name": proc_name,
            "blurb": proc.get_blurb() or "",
            "arguments": args,
            "returns": returns,
        }
        self._pdb_meta_cache[proc_name] = info
        return info

    def search_pdb(self, params: dict[str, Any]) -> dict[str, Any]:
        query = str(params.get("query", "")).strip().lower()
        limit = max(1, min(100, _strict_int(params.get("limit", 25), "limit")))
        offset = max(0, _strict_int(params.get("offset", 0), "offset"))
        include_gegl = bool(params.get("include_gegl", True))

        if self._pdb_names_cache is None:
            pdb = self.Gimp.get_pdb()
            try:
                raw_names = pdb.query_procedures("", "", "", "", "", "", "", "")
            except TypeError:
                raw_names = pdb.query_procedures("", "", "", "", "", "", "")
            self._pdb_names_cache = sorted(raw_names)
        matches = [n for n in self._pdb_names_cache if query in n.lower()]
        gegl_matches: list[str] = []
        if include_gegl:
            if self._gegl_ops_cache is None:
                ops = set(self.Gegl.list_operations())
                if hasattr(self.Gimp.DrawableFilter, "operation_get_available"):
                    try:
                        ops.update(self.Gimp.DrawableFilter.operation_get_available())
                    except Exception:
                        pass
                self._gegl_ops_cache = sorted(ops)
            gegl_matches = [n for n in self._gegl_ops_cache if query in n.lower()]

        page = matches[offset : offset + limit]
        gegl_page = gegl_matches[offset : offset + limit] if include_gegl else []
        return {
            "query": query,
            "total_pdb": len(matches),
            "procedures": page,
            "gegl_operations": gegl_page,
        }

    def _find_layer_tree_path(self, container: Any, target_id: int, prefix: tuple[int, ...] = ()) -> tuple[int, ...] | None:
        for idx, layer in enumerate(container.get_layers()):
            cur_path = (*prefix, idx)
            if layer.get_id() == target_id:
                return cur_path
            if hasattr(layer, "is_group_layer") and layer.is_group_layer():
                found = self._find_layer_tree_path(layer, target_id, cur_path)
                if found is not None:
                    return found
        return None

    def _isolate_layer_by_tree_path(self, container: Any, target_path: tuple[int, ...], prefix: tuple[int, ...] = ()) -> None:
        for idx, layer in enumerate(container.get_layers()):
            cur_path = (*prefix, idx)
            if cur_path == target_path:
                layer.set_visible(True)
            elif len(cur_path) < len(target_path) and target_path[: len(cur_path)] == cur_path:
                # Keep ancestor group visible so the target child renders properly.
                layer.set_visible(True)
                self._isolate_layer_by_tree_path(layer, target_path, cur_path)
            else:
                layer.set_visible(False)

    @staticmethod
    def _is_blocked_pdb_procedure(proc_name: str) -> bool:
        low = proc_name.strip().lower()
        if not low:
            return True
        if any(low.startswith(prefix) for prefix in _BLOCKED_PDB_PREFIXES):
            return True
        if any(sub in low for sub in _BLOCKED_PDB_SUBSTRINGS):
            return True
        if low in _ALLOWED_PDB_EXACT:
            return False
        if any(low.startswith(prefix) for prefix in _ALLOWED_PDB_PREFIXES):
            return False
        return True

    @staticmethod
    def _validate_pdb_string_path(value: str, *, as_local_path: bool = False) -> str:
        if "\x00" in value:
            raise BridgeError(ERR_INVALID_ARG, "File path must not contain NUL bytes")
        stripped = value.strip()
        if not stripped:
            raise BridgeError(ERR_INVALID_ARG, "File path must be a non-empty string")
        # Allow Windows drive-letter paths (e.g. C:\foo\bar.png) without misreading drive as URI scheme.
        is_windows_drive = (
            len(stripped) >= 3
            and stripped[0].isalpha()
            and stripped[1] == ":"
            and stripped[2] in ("\\", "/")
        )
        if not is_windows_drive:
            parsed = urlparse(stripped)
            scheme = parsed.scheme.lower()
            if scheme == "file":
                netloc = (parsed.netloc or "").lower()
                if netloc not in ("", "localhost"):
                    raise BridgeError(
                        ERR_PERMISSION_DENIED,
                        f"Remote file URI host '{parsed.netloc}' is not allowed",
                    )
                local_raw = unquote(parsed.path)
                if os.name == "nt" and len(local_raw) >= 3 and local_raw[0] == "/" and local_raw[2] == ":":
                    local_raw = local_raw[1:]
                resolved = validate_file_path(local_raw)
                return str(resolved) if as_local_path else resolved.as_uri()
            if scheme != "":
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"URI scheme '{parsed.scheme}' is not allowed in pdb_call",
                )
            if parsed.netloc:
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    f"Network path host '{parsed.netloc}' is not allowed in pdb_call",
                )
        resolved = validate_file_path(stripped)
        return str(resolved)

    def _coerce_pdb_value(self, type_name: str, value: Any) -> Any:
        if value is None:
            return None
        if type_name == "GimpImage":
            img_id = _strict_int(value, "GimpImage")
            return self._get_image(img_id)
        if type_name in ("GimpLayer", "GimpDrawable", "GimpItem"):
            drawable_id = _strict_int(value, type_name)
            for img in self.Gimp.get_images():
                try:
                    return self._get_layer(img, layer_id=drawable_id)
                except BridgeError:
                    continue
            raise BridgeError(ERR_NOT_FOUND, f"Drawable {drawable_id} not found")
        if type_name == "GFile":
            if not isinstance(value, str):
                raise BridgeError(ERR_INVALID_ARG, "GFile argument must be a string path or file:// URI")
            local_path = self._validate_pdb_string_path(value, as_local_path=True)
            return self.Gio.File.new_for_path(local_path)
        if type_name == "GeglColor":
            return self._make_color(value)
        if type_name == "gboolean":
            if not isinstance(value, bool):
                raise BridgeError(ERR_INVALID_ARG, "Boolean argument must be true or false")
            return value
        if type_name in ("gint", "guint", "glong", "gulong"):
            return _strict_int(value, type_name)
        if type_name in ("gdouble", "gfloat"):
            return _finite_float(value, type_name)
        return value

    def _serialize_pdb_return(self, value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if hasattr(value, "get_id"):
            return {"id": value.get_id(), "type": type(value).__name__}
        if hasattr(value, "value_nick"):
            return value.value_nick
        if isinstance(value, (list, tuple)):
            return [self._serialize_pdb_return(v) for v in value]
        return str(value)

    def _check_pdb_file_extension(self, proc_name: str, local_path: Path) -> None:
        low = proc_name.lower()
        if (low.startswith("file-") and low.endswith(("-export", "-save"))) or low.endswith("-export-to-file"):
            validate_output_extension(local_path, SUPPORTED_EXPORT_EXTENSIONS)
        elif low.startswith("file-") and low.endswith("-load"):
            self._validate_open_extension(local_path)

    def call_pdb(self, params: dict[str, Any]) -> dict[str, Any]:
        proc_name = str(params.get("procedure", "")).strip()
        if not proc_name:
            raise BridgeError(ERR_INVALID_ARG, "'procedure' name is required")
        if self._is_blocked_pdb_procedure(proc_name):
            raise BridgeError(
                ERR_PERMISSION_DENIED,
                f"PDB procedure '{proc_name}' is blocked by security policy",
            )
        meta = self._describe_pdb_proc(proc_name)
        if params.get("describe_only"):
            return meta

        pdb = self.Gimp.get_pdb()
        proc = pdb.lookup_procedure(proc_name)
        cfg = proc.create_config()
        type_map = {a["name"]: a["type"] for a in meta["arguments"]}
        provided_raw = params.get("args")
        if provided_raw is None:
            provided = {}
        elif isinstance(provided_raw, dict):
            provided = dict(provided_raw)
        else:
            raise BridgeError(ERR_INVALID_ARG, "'args' must be an object")
        if "run-mode" in type_map:
            requested_mode = provided.pop("run-mode", provided.pop("run_mode", None))
            if requested_mode is not None and str(requested_mode).upper() not in ("NONINTERACTIVE", "1", "GIMP_RUN_NONINTERACTIVE"):
                raise BridgeError(
                    ERR_PERMISSION_DENIED,
                    "Only NONINTERACTIVE run-mode is permitted via pdb_call",
                )
            cfg.set_property("run-mode", self.Gimp.RunMode.NONINTERACTIVE)

        for key, value in provided.items():
            if not isinstance(key, str):
                raise BridgeError(ERR_INVALID_ARG, "PDB argument names must be strings")
            prop_name = key.replace("_", "-")
            if prop_name not in type_map:
                raise BridgeError(
                    ERR_INVALID_ARG,
                    f"Unknown argument '{prop_name}' for '{proc_name}'",
                    details={"expected": list(type_map.keys())},
                )
            ptype = type_map[prop_name]
            prop_tokens = {t.rstrip("0123456789") for t in prop_name.lower().replace("_", "-").split("-")}
            is_path_param = bool(prop_tokens & _PDB_PATH_PARAM_TOKENS)
            if ptype == "GFile" and value is not None:
                if not isinstance(value, str):
                    raise BridgeError(ERR_INVALID_ARG, f"Argument '{prop_name}' (GFile) must be a string")
                local_str = self._validate_pdb_string_path(value, as_local_path=True)
                self._check_pdb_file_extension(proc_name, Path(local_str))
                value = local_str
            elif ptype == "gchararray" and isinstance(value, str) and value:
                if "\x00" in value:
                    raise BridgeError(ERR_INVALID_ARG, f"Argument '{prop_name}' must not contain NUL bytes")
                if is_path_param or "://" in value:
                    local_str = self._validate_pdb_string_path(value, as_local_path=True)
                    if is_path_param:
                        self._check_pdb_file_extension(proc_name, Path(local_str))
                    value = self._validate_pdb_string_path(value, as_local_path=False)
            elif ptype == "GStrv" and isinstance(value, (list, tuple)):
                sanitized_list: list[str] = []
                for entry in value:
                    if not isinstance(entry, str):
                        raise BridgeError(ERR_INVALID_ARG, f"Argument '{prop_name}' (GStrv) elements must be strings")
                    if "\x00" in entry:
                        raise BridgeError(ERR_INVALID_ARG, f"Argument '{prop_name}' must not contain NUL bytes")
                    if entry and (is_path_param or "://" in entry):
                        local_str = self._validate_pdb_string_path(entry, as_local_path=True)
                        if is_path_param:
                            self._check_pdb_file_extension(proc_name, Path(local_str))
                        sanitized_list.append(self._validate_pdb_string_path(entry, as_local_path=False))
                    else:
                        sanitized_list.append(entry)
                value = sanitized_list
            cfg.set_property(prop_name, self._coerce_pdb_value(ptype, value))

        res = proc.run(cfg)
        status = res.index(0)
        if status != self.Gimp.PDBStatusType.SUCCESS:
            raise BridgeError(ERR_GIMP, f"PDB procedure '{proc_name}' returned status {status}")
        outputs = [self._serialize_pdb_return(res.index(i)) for i in range(1, res.length())]
        return {"procedure": proc_name, "status": "SUCCESS", "outputs": outputs}
