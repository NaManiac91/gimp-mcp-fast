"""Unit tests for Gimp3Backend security guards and bug fixes (zero gi dependency)."""

from __future__ import annotations

import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from gimp_mcp_fast.plugin.gimp_backend import (
    Gimp3Backend,
    MAX_DIMENSION,
    MAX_SNAPSHOT_RAW_BYTES,
    MAX_TOTAL_CHECKPOINT_BYTES,
)
from gimp_mcp_fast.protocol import BridgeError, ERR_GIMP, ERR_INVALID_ARG, ERR_NOT_FOUND, ERR_PERMISSION_DENIED


class _FakeParamSpec:
    def __init__(self, name: str, vtype: str, blurb: str = "") -> None:
        self.name = name
        self.value_type = types.SimpleNamespace(name=vtype)
        self._blurb = blurb

    def get_blurb(self) -> str:
        return self._blurb


class _FakeConfig:
    def __init__(self, specs: list[_FakeParamSpec]) -> None:
        self._specs = specs
        self.values: dict[str, object] = {}

    def list_properties(self) -> list[_FakeParamSpec]:
        return list(self._specs)

    def set_property(self, name: str, value: object) -> None:
        self.values[name] = value


class _FakeFilter:
    def __init__(self, op_name: str, visible: bool = True, specs: list[_FakeParamSpec] | None = None) -> None:
        self._op_name = op_name
        self._visible = visible
        self._opacity = 1.0
        self.updates = 0
        self._config = _FakeConfig(specs or [])

    def get_operation_name(self) -> str:
        return self._op_name

    def get_visible(self) -> bool:
        return self._visible

    def set_visible(self, vis: bool) -> None:
        self._visible = vis

    def get_opacity(self) -> float:
        return self._opacity

    def set_opacity(self, opacity: float) -> None:
        self._opacity = opacity

    def get_config(self) -> _FakeConfig:
        return self._config

    def update(self) -> None:
        self.updates += 1


class _FakeLayer:
    def __init__(self, lid: int, name: str = "Layer", filters: list[_FakeFilter] | None = None) -> None:
        self._id = lid
        self._name = name
        self._filters = filters or []
        self._offsets = (True, 0, 0)

    def get_id(self) -> int:
        return self._id

    def get_name(self) -> str:
        return self._name

    def get_filters(self) -> list[_FakeFilter]:
        return list(self._filters)

    def is_group_layer(self) -> bool:
        return False

    def is_text_layer(self) -> bool:
        return False

    def get_offsets(self) -> tuple[bool, int, int]:
        return self._offsets

    def get_mode(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(value_nick="normal")

    def get_visible(self) -> bool:
        return True

    def get_opacity(self) -> float:
        return 100.0

    def get_width(self) -> int:
        return 64

    def get_height(self) -> int:
        return 64

    def has_alpha(self) -> bool:
        return True

    def get_mask(self) -> None:
        return None

    def edit_fill(self, _fill_type: object) -> None:
        pass

    def edit_stroke_selection(self) -> None:
        pass

    def scale(self, _w: int, _h: int, _local: bool) -> None:
        pass


class _FakeImage:
    def __init__(self, img_id: int, layers: list[_FakeLayer], *, fail_flatten: bool = False) -> None:
        self._id = img_id
        self._layers = layers
        self._fail_flatten = fail_flatten
        self.deleted = False
        self.events: list[str] = []
        self.selection_saved = False
        self.selection_restored = False
        self.channel_removed = False
        self.width = 64
        self.height = 64
        self._has_selection = False

    def get_id(self) -> int:
        return self._id

    def get_name(self) -> str:
        return "test_img"

    def get_file(self) -> None:
        return None

    def get_width(self) -> int:
        return self.width

    def get_height(self) -> int:
        return self.height

    def get_layers(self) -> list[_FakeLayer]:
        return list(self._layers)

    def get_selected_layers(self) -> list[_FakeLayer]:
        return self._layers[:1]

    def is_dirty(self) -> bool:
        return False

    def undo_group_start(self) -> None:
        pass

    def undo_group_end(self) -> None:
        pass

    def duplicate(self) -> _FakeImage:
        dup = _FakeImage(self._id + 1000, [l for l in self._layers], fail_flatten=self._fail_flatten)
        self.last_dup = dup
        return dup

    def flatten(self) -> None:
        if self._fail_flatten:
            raise RuntimeError("flatten boom")

    def merge_visible_layers(self, _mode: object) -> None:
        pass

    def crop(self, w: int, h: int, _x: int, _y: int) -> None:
        self.width = w
        self.height = h

    def scale(self, w: int, h: int) -> None:
        self.width = w
        self.height = h

    def resize(self, w: int, h: int, _ox: int, _oy: int) -> None:
        self.width = w
        self.height = h

    def delete(self) -> None:
        self.deleted = True
        self.events.append("delete")

    def selection_save(self) -> object:
        self.selection_saved = True
        return object()

    def select_rectangle(self, *_args: object) -> None:
        pass

    def select_item(self, _op: object, _item: object) -> None:
        self.selection_restored = True

    def remove_channel(self, _ch: object) -> None:
        self.channel_removed = True


class _FakeGeglColor:
    def set_rgba(self, *_args: float) -> None:
        pass


class _FakePdbResult:
    def __init__(self, items: list[object]) -> None:
        self._items = items

    def index(self, i: int) -> object:
        return self._items[i]

    def length(self) -> int:
        return len(self._items)


class _FakeProcedure:
    def __init__(self, name: str, args: list[_FakeParamSpec]) -> None:
        self.name = name
        self._args = args
        self.last_config: _FakeConfig | None = None

    def get_arguments(self) -> list[_FakeParamSpec]:
        return self._args

    def get_return_values(self) -> list[_FakeParamSpec]:
        return []

    def get_blurb(self) -> str:
        return ""

    def create_config(self) -> _FakeConfig:
        self.last_config = _FakeConfig(self._args)
        return self.last_config

    def run(self, _cfg: _FakeConfig) -> _FakePdbResult:
        return _FakePdbResult([0])


def _make_backend(runtime_dir: Path | None, images: list[_FakeImage], procs: dict[str, _FakeProcedure] | None = None) -> Gimp3Backend:
    backend = object.__new__(Gimp3Backend)
    backend.mode = "fake"
    backend._runtime_dir = runtime_dir
    backend._pdb_meta_cache = {}
    backend._pdb_names_cache = None
    backend._gegl_ops_cache = None
    backend._undo_stacks = {}
    backend._redo_stacks = {}
    backend._max_checkpoints = 8
    backend._total_checkpoint_bytes = 0

    proc_map = procs or {}

    class _FakePdb:
        def lookup_procedure(self, name: str) -> _FakeProcedure | None:
            return proc_map.get(name)

    class _FakeGFile:
        def __init__(self, path: str) -> None:
            self.path = path

        def get_path(self) -> str:
            return self.path

    backend.Gegl = types.SimpleNamespace(Color=types.SimpleNamespace(new=lambda _name: _FakeGeglColor()))
    backend.Gio = types.SimpleNamespace(File=types.SimpleNamespace(new_for_path=lambda p: _FakeGFile(p)))
    backend.Gimp = types.SimpleNamespace(
        RunMode=types.SimpleNamespace(NONINTERACTIVE=1),
        PDBStatusType=types.SimpleNamespace(SUCCESS=0),
        MergeType=types.SimpleNamespace(CLIP_TO_IMAGE=0),
        ChannelOps=types.SimpleNamespace(REPLACE=0, ADD=1, SUBTRACT=2, INTERSECT=3),
        FillType=types.SimpleNamespace(FOREGROUND=0),
        ImageBaseType=types.SimpleNamespace(RGB=0, GRAY=1, INDEXED=2),
        ImageType=types.SimpleNamespace(RGBA_IMAGE=0, RGB_IMAGE=1, GRAYA_IMAGE=2, GRAY_IMAGE=3, INDEXEDA_IMAGE=4, INDEXED_IMAGE=5),
        LayerMode=types.SimpleNamespace(NORMAL=0),
        Selection=types.SimpleNamespace(
            bounds=lambda img: (True, img._has_selection, 0, 0, 10 if img._has_selection else 0, 10 if img._has_selection else 0),
            none=lambda _img: None,
        ),
        get_images=lambda: images,
        get_pdb=lambda: _FakePdb(),
        file_save=lambda _mode, _img, gfile, _opts: (Path(gfile.get_path()).write_bytes(b"PNGDATA"), True)[1],
        context_push=lambda: None,
        context_pop=lambda: None,
        context_set_foreground=lambda _c: None,
        context_set_background=lambda _c: None,
        context_set_brush_size=lambda _s: None,
        context_set_line_width=lambda _w: None,
        Image=types.SimpleNamespace(new=lambda w, h, _bt: _FakeImage(99, [])),
    )
    return backend


class GimpBackendSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(__file__).resolve().parent.parent / ".test_runtime"
        self._base.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=self._base)
        self.root = Path(self._tmp.name)
        self.rdir = self.root / "rt"
        self.rdir.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pdb_allowlist_and_denylist(self) -> None:
        for blocked in (
            "python-fu-eval",
            "script-fu-console",
            "gimp-script-fu-eval",
            "gimp-gimprc-set",
            "gimp-gimprc-query",
            "gimp-plug-in-set-pdb-error-handler",
            "extension-script-fu",
            "plug-in-third-party",
            "file-csource-export",
            "file-html-table-export",
            "file-svg-load",
            "file-ps-load",
        ):
            self.assertTrue(Gimp3Backend._is_blocked_pdb_procedure(blocked), f"Expected blocked: {blocked}")

        for allowed in ("gimp-image-flatten", "gimp-layer-get-name", "file-png-export", "file-xcf-load"):
            self.assertFalse(Gimp3Backend._is_blocked_pdb_procedure(allowed), f"Expected allowed: {allowed}")

    def test_pdb_uri_and_gstrv_and_extension_confinement(self) -> None:
        allowed = self.root / "allowed"
        allowed.mkdir()
        ok_png = allowed / "ok.png"
        ok_png.write_bytes(b"ok")

        with mock.patch.dict(os.environ, {"GIMP_MCP_ALLOWED_ROOTS": str(allowed)}, clear=False):
            for bad in (
                "FILE:///etc/passwd",
                "file:///etc/passwd",
                ok_png.as_uri().replace("file:///", "file://evil.com/", 1),
                "http://evil.com/a.png",
                "sftp://evil.com/a.png",
                "smb://evil.com/a.png",
                "//evil.com/share/a.png",
                "bad\x00.png",
            ):
                with self.assertRaises(BridgeError, msg=f"Should reject {bad!r}"):
                    Gimp3Backend._validate_pdb_string_path(bad)

            uri_res = Gimp3Backend._validate_pdb_string_path(
                ok_png.as_uri().replace("file:///", "FILE://localhost/", 1)
            )
            self.assertTrue(uri_res.startswith("file:///"))

            # Non-file procedure with GStrv path parameter and file-png-export with bad extension
            img = _FakeImage(1, [_FakeLayer(10)])
            p_gstrv = _FakeProcedure("gimp-image-get-layers", [_FakeParamSpec("paths", "GStrv")])
            p_exp = _FakeProcedure("file-png-export", [_FakeParamSpec("run-mode", "GimpRunMode"), _FakeParamSpec("file", "GFile")])
            backend = _make_backend(self.rdir, [img], {"gimp-image-get-layers": p_gstrv, "file-png-export": p_exp})
            with self.assertRaises(BridgeError) as g_ctx:
                backend.call_pdb({"procedure": "gimp-image-get-layers", "args": {"paths": ["http://evil.com/x"]}})
            self.assertEqual(g_ctx.exception.code, ERR_PERMISSION_DENIED)

            with self.assertRaises(BridgeError) as e_ctx:
                backend.call_pdb({"procedure": "file-png-export", "args": {"file": str(allowed / "bad.c")}})
            self.assertEqual(e_ctx.exception.code, ERR_INVALID_ARG)

    def test_gegl_allowlist_and_filter_property_guards(self) -> None:
        img = _FakeImage(1, [_FakeLayer(10)])
        backend = _make_backend(self.rdir, [img])

        for bad_op in ("gegl:load", "gegl:save", "gegl:gegl", "gegl:does-not-exist", "evil:op"):
            with self.assertRaises(BridgeError) as ctx:
                backend._validate_gegl_operation(bad_op)
            self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)
        self.assertEqual(backend._validate_gegl_operation("gegl:gaussian-blur"), "gegl:gaussian-blur")

        cfg = _FakeConfig(
            [
                _FakeParamSpec("file", "GFile"),
                _FakeParamSpec("path", "gchararray"),
                _FakeParamSpec("label", "gchararray"),
                _FakeParamSpec("radius", "gdouble"),
                _FakeParamSpec("iterations", "gint"),
            ]
        )
        with self.assertRaises(BridgeError):
            backend._set_filter_properties(cfg, {"file": "/etc/passwd"})
        with self.assertRaises(BridgeError):
            backend._set_filter_properties(cfg, {"path": "/etc/passwd"})
        with self.assertRaises(BridgeError):
            backend._set_filter_properties(cfg, {"label": "http://evil.com"})
        with self.assertRaises(BridgeError):
            backend._set_filter_properties(cfg, {"radius": float("nan")})
        with self.assertRaises(BridgeError):
            backend._set_filter_properties(cfg, {"iterations": True})

    def test_open_extension_allowlist(self) -> None:
        img = _FakeImage(1, [_FakeLayer(10)])
        backend = _make_backend(self.rdir, [img])
        for bad in ("a.ps", "a.eps", "a.svg", "a.pdf", "a.exe"):
            with self.assertRaises(BridgeError) as ctx:
                backend._validate_open_extension(Path(bad))
            self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)
        backend._validate_open_extension(Path("ok.png"))
        backend._validate_open_extension(Path("ok.xcf.gz"))

    def test_manage_filter_toggle_and_update_opacity(self) -> None:
        flt = _FakeFilter("gegl:gaussian-blur", visible=True)
        img = _FakeImage(1, [_FakeLayer(10, filters=[flt])])
        backend = _make_backend(self.rdir, [img])

        res_toggle = backend.manage_filter({"image_id": 1, "layer_id": 10, "action": "toggle", "index": 0, "visible": None})
        self.assertFalse(res_toggle["visible"])
        res_toggle2 = backend.manage_filter({"image_id": 1, "layer_id": 10, "action": "toggle", "index": 0})
        self.assertTrue(res_toggle2["visible"])

        backend.manage_filter({"image_id": 1, "layer_id": 10, "action": "update", "index": 0, "opacity": 0.4})
        self.assertAlmostEqual(flt.get_opacity(), 0.4)
        self.assertEqual(flt.updates, 1)

        evil_flt = _FakeFilter("gegl:load", visible=True, specs=[_FakeParamSpec("path", "gchararray")])
        img2 = _FakeImage(2, [_FakeLayer(20, filters=[evil_flt])])
        backend2 = _make_backend(self.rdir, [img2])
        with self.assertRaises(BridgeError) as ctx:
            backend2.manage_filter({"image_id": 2, "layer_id": 20, "action": "update", "index": 0, "properties": {"path": "/etc/passwd"}})
        self.assertEqual(ctx.exception.code, ERR_PERMISSION_DENIED)

    def test_save_flatten_leak_format_strip_close_order_and_budget(self) -> None:
        img_fail = _FakeImage(1, [_FakeLayer(10)], fail_flatten=True)
        backend = _make_backend(self.rdir, [img_fail])
        with self.assertRaises(RuntimeError):
            backend.save_image({"image_id": 1, "path": str(self.root / "out.png"), "flatten": True})
        self.assertTrue(img_fail.last_dup.deleted)

        # Normalized format string with whitespace triggers PDB exporter cleanly.
        exp_proc = _FakeProcedure(
            "file-png-export",
            [_FakeParamSpec("run-mode", "GimpRunMode"), _FakeParamSpec("image", "GimpImage"), _FakeParamSpec("file", "GFile"), _FakeParamSpec("compression", "gint")],
        )
        img_ok = _FakeImage(1, [_FakeLayer(10)])
        backend_ok = _make_backend(self.rdir, [img_ok], {"file-png-export": exp_proc})
        # Create a temp file inside export stub or use fallback; verify compression prop passed.
        orig_export = backend_ok._export_with_pdb
        called_props: dict[str, object] = {}

        def _spy_export(name: str, im: object, gf: object, props: dict[str, object]) -> bool:
            called_props.update(props)
            Path(gf.get_path()).write_bytes(b"PNG")
            return orig_export(name, im, gf, props)

        backend_ok._export_with_pdb = _spy_export  # type: ignore[method-assign]
        res = backend_ok.save_image({"image_id": 1, "path": str(self.root / "out.png"), "format": " png ", "compression": 7})
        self.assertEqual(res["format"], "png")
        self.assertEqual(called_props["compression"], 7)

        # close_image deletes image before clearing checkpoints.
        ckpt = self.rdir / "gimp-ckpt-1.xcf"
        ckpt.write_bytes(b"xcf")
        backend_ok._undo_stacks[1] = [(ckpt, 64, 64, 3)]
        backend_ok._total_checkpoint_bytes = 3
        backend_ok.close_image({"image_id": 1})
        self.assertTrue(img_ok.deleted)
        self.assertFalse(ckpt.exists())

        # Single oversized checkpoint raises without wiping existing undo stacks.
        keep = self.rdir / "gimp-ckpt-keep.xcf"
        keep.write_bytes(b"keep")
        backend_ok._undo_stacks[2] = [(keep, 64, 64, 4)]
        backend_ok._total_checkpoint_bytes = 4
        with self.assertRaises(BridgeError) as b_ctx:
            backend_ok._evict_global_checkpoint_budget(MAX_TOTAL_CHECKPOINT_BYTES + 1)
        self.assertEqual(b_ctx.exception.code, ERR_GIMP)
        self.assertTrue(keep.exists())
        self.assertEqual(len(backend_ok._undo_stacks[2]), 1)

    def test_snapshot_runtime_dir_required_and_size_cap_and_dims_and_selection_restore(self) -> None:
        img = _FakeImage(1, [_FakeLayer(10)])
        img._has_selection = True
        no_rt = _make_backend(None, [img])
        with self.assertRaises(BridgeError):
            no_rt.render_snapshot({"image_id": 1, "format": "png"})

        # Oversized snapshot rejected before read_bytes.
        backend = _make_backend(self.rdir, [img])

        def _write_oversized(_m: object, _i: object, gf: object, _o: object) -> bool:
            with Path(gf.get_path()).open("wb") as fh:  # type: ignore[attr-defined]
                fh.truncate(MAX_SNAPSHOT_RAW_BYTES + 10)
            return True

        backend.Gimp.file_save = _write_oversized
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("Must not read oversized snapshot")):
            with self.assertRaises(BridgeError) as s_ctx:
                backend.render_snapshot({"image_id": 1, "format": "png"})
        self.assertEqual(s_ctx.exception.code, ERR_GIMP)

        # Out-of-range dimensions and bool rejected.
        with self.assertRaises(BridgeError):
            backend.transform_image({"image_id": 1, "action": "scale", "width": MAX_DIMENSION + 1, "height": 10})
        with self.assertRaises(BridgeError):
            backend.update_layer({"image_id": 1, "layer_id": 10, "scale_width": True, "scale_height": 10})

        # Draw rect preserves existing selection.
        backend.draw({"image_id": 1, "layer_id": 10, "action": "rect", "x": 0, "y": 0, "width": 10, "height": 10})
        self.assertTrue(img.selection_saved)
        self.assertTrue(img.selection_restored)
        self.assertTrue(img.channel_removed)

    def test_undo_redo_checkpoint_accounting_and_oversized_budget(self) -> None:
        img = _FakeImage(1, [_FakeLayer(10)])
        backend = _make_backend(self.rdir, [img])

        # Seed undo stack with one checkpoint (10 bytes accounted).
        orig_ckpt = self.rdir / "gimp-ckpt-orig.xcf"
        orig_ckpt.write_bytes(b"0123456789")
        backend._undo_stacks[1] = [(orig_ckpt, 64, 64, 10)]
        backend._total_checkpoint_bytes = 10

        # Failing _restore_checkpoint must NOT subtract the un-accounted redo checkpoint size.
        new_ckpt = self.rdir / "gimp-ckpt-redo.xcf"
        new_ckpt.write_bytes(b"abcde")
        with mock.patch.object(backend, "_save_checkpoint", return_value=(new_ckpt, 64, 64, 5)), \
             mock.patch.object(backend, "_restore_checkpoint", side_effect=BridgeError(ERR_GIMP, "boom")):
            with self.assertRaises(BridgeError):
                backend.undo_redo({"image_id": 1, "action": "undo", "steps": 1})
        self.assertEqual(backend._total_checkpoint_bytes, 10)
        self.assertFalse(new_ckpt.exists())
        self.assertTrue(orig_ckpt.exists())

        # Oversized redo checkpoint must fail BEFORE restore/pop and unlink the temp file.
        huge_ckpt = self.rdir / "gimp-ckpt-huge.xcf"
        huge_ckpt.write_bytes(b"huge")
        with mock.patch.object(backend, "_save_checkpoint", return_value=(huge_ckpt, 64, 64, MAX_TOTAL_CHECKPOINT_BYTES + 1)), \
             mock.patch.object(backend, "_restore_checkpoint", side_effect=AssertionError("must not restore")):
            with self.assertRaises(BridgeError):
                backend.undo_redo({"image_id": 1, "action": "undo", "steps": 1})
        self.assertEqual(len(backend._undo_stacks[1]), 1)
        self.assertEqual(backend._total_checkpoint_bytes, 10)
        self.assertFalse(huge_ckpt.exists())

    def test_pdb_delete_blocked_and_filter_strict_int_and_selection_color(self) -> None:
        img = _FakeImage(1, [_FakeLayer(10)])
        backend = _make_backend(self.rdir, [img])
        with self.assertRaises(BridgeError) as d_ctx:
            backend.call_pdb({"procedure": "gimp-image-delete", "args": {"image": 1}})
        self.assertEqual(d_ctx.exception.code, ERR_PERMISSION_DENIED)

        with self.assertRaises(BridgeError) as f_ctx:
            backend.manage_filter({"image_id": 1, "layer_id": 10, "action": "toggle", "index": True})
        self.assertEqual(f_ctx.exception.code, ERR_INVALID_ARG)

        with self.assertRaises(BridgeError) as s_ctx:
            backend.selection({"image_id": 1, "layer_id": 10, "action": "by_color"})
        self.assertEqual(s_ctx.exception.code, ERR_INVALID_ARG)

        # Non-path param named "pattern" or "direction" must not trigger path validation.
        proc = _FakeProcedure("gimp-context-set-pattern", [_FakeParamSpec("pattern", "gchararray")])
        backend_p = _make_backend(self.rdir, [img], {"gimp-context-set-pattern": proc})
        with mock.patch.dict(os.environ, {"GIMP_MCP_ALLOWED_ROOTS": str(self.rdir)}):
            res = backend_p.call_pdb({"procedure": "gimp-context-set-pattern", "args": {"pattern": "Pine"}})
        self.assertEqual(res["status"], "SUCCESS")
