"""Optional end-to-end test against a real GIMP 3.x headless worker.

Skipped by default so CI and offline environments stay fast and zero-dependency.
Run with:
    GIMP_MCP_TEST_LIVE=1 PYTHONPATH=src python3 -m unittest tests.test_gimp_live_integration -v
"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path

from gimp_mcp_fast.client import BridgeClient


@unittest.skipUnless(os.environ.get("GIMP_MCP_TEST_LIVE") == "1", "Set GIMP_MCP_TEST_LIVE=1 to run live GIMP 3.x test")
class GimpLiveIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo_root = Path(__file__).resolve().parent.parent
        self._base = self._repo_root / ".test_runtime"
        self._base.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=self._base)
        self.work_dir = Path(self._tmp.name)
        self.profile_dir = self._repo_root / ".test_gimp_profile"
        self.profile_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_end_to_end_batch_filter_export_and_snapshot(self) -> None:
        out_dir = self.work_dir / "exports"
        out_dir.mkdir()
        from unittest import mock

        with mock.patch.dict(os.environ, {"GIMP_MCP_OUTPUT_DIR": str(out_dir)}, clear=False):
            client = BridgeClient(
                runtime_dir=self.work_dir / "rt",
                mode="headless",
                timeout=60.0,
                profile_dir=self.profile_dir,
            )
            out_png = out_dir / "banner.png"
            try:
                status = client.call("gimp_status")
                self.assertTrue(status["connected"])
                self.assertEqual(status["mode"], "headless")
                self.assertEqual(status["output_dir"], str(out_dir.resolve()))

                # Verify sRGB -> linear color conversion produces accurate #1e293b dark navy pixels.
                solid = client.call("image_create", {"width": 8, "height": 8, "background": "#1e293b"})
                solid_save = client.call("image_save", {"image_id": solid["image_id"], "path": "navy.png"})
                self.assertEqual(Path(solid_save["path"]), (out_dir / "navy.png").resolve())
                navy_rgb = self._read_png_top_left_rgb(out_dir / "navy.png")
                for actual, expected in zip(navy_rgb, (0x1E, 0x29, 0x3B)):
                    self.assertLessEqual(abs(actual - expected), 2, f"Expected ~{expected}, got {navy_rgb}")
                client.call("image_close", {"image_id": solid["image_id"]})

                batch = client.call(
                    "gimp_batch",
                    {
                        "atomic": True,
                        "steps": [
                            {
                                "tool": "image_create",
                                "params": {"width": 640, "height": 360, "background": "#101828"},
                            },
                            {
                                "tool": "text_layer",
                                "params": {
                                    "image_id": "$steps[0].image_id",
                                    "text": "gimp-mcp-fast",
                                    "size": 48,
                                    "color": "#FFFFFF",
                                    "x": 60,
                                    "y": 140,
                                },
                            },
                            {
                                "tool": "filter_apply",
                                "params": {
                                    "image_id": "$steps[0].image_id",
                                    "layer_id": "$steps[1].layer_id",
                                    "filter": "drop_shadow",
                                    "non_destructive": True,
                                },
                            },
                            {
                                "tool": "color_adjust",
                                "params": {
                                    "image_id": "$steps[0].image_id",
                                    "layer_id": "$steps[0].layer_id",
                                    "operation": "brightness_contrast",
                                    "properties": {"brightness": 0.05, "contrast": 0.1},
                                    "non_destructive": True,
                                },
                            },
                            {
                                "tool": "image_save",
                                "params": {
                                    "image_id": "$steps[0].image_id",
                                    "path": "banner.png",
                                },
                            },
                            {
                                "tool": "gimp_snapshot",
                                "params": {
                                    "image_id": "$steps[0].image_id",
                                    "format": "webp",
                                    "max_dim": 400,
                                },
                            },
                        ],
                    },
                )
                self.assertEqual(batch["steps_executed"], 6)
                self.assertTrue(out_png.is_file())
                self.assertGreater(out_png.stat().st_size, 500)

                snap_entry = batch["results"][5]
                self.assertIn("data_base64", snap_entry)
                raw = base64.b64decode(snap_entry["data_base64"])
                self.assertGreater(len(raw), 100)

                # Second snapshot with identical state should hit cache immediately.
                cached_snap = client.call(
                    "gimp_snapshot",
                    {"image_id": batch["results"][0]["image_id"], "format": "webp", "max_dim": 400},
                )
                self.assertTrue(cached_snap["cache_hit"])

                # Verify PDB search, describe, and call work on demand.
                pdb_res = client.call("pdb_search", {"query": "flatten", "limit": 10})
                self.assertGreater(pdb_res["total_pdb"], 0)
                self.assertIn("gimp-image-flatten", pdb_res["procedures"])

                desc = client.call("pdb_call", {"procedure": "gimp-image-flatten", "describe_only": True})
                self.assertEqual(desc["name"], "gimp-image-flatten")
                self.assertTrue(any(a["name"] == "image" for a in desc["arguments"]))

                # Verify image_info exposes non-destructive filters and layers.
                img_id = batch["results"][0]["image_id"]
                text_layer_id = batch["results"][1]["layer_id"]
                info = client.call("image_info", {"image_id": img_id})
                self.assertEqual(len(info["layers"]), 2)
                text_meta = next(lyr for lyr in info["layers"] if lyr["id"] == text_layer_id)
                self.assertEqual(text_meta["type"], "text")
                self.assertGreaterEqual(len(text_meta["filters"]), 1)

                # Verify filter_manage toggle + list.
                flt_list = client.call("filter_manage", {"image_id": img_id, "layer_id": text_layer_id, "action": "list"})
                self.assertGreaterEqual(len(flt_list["filters"]), 1)
                toggled = client.call(
                    "filter_manage",
                    {"image_id": img_id, "layer_id": text_layer_id, "action": "toggle", "index": 0, "visible": False},
                )
                self.assertFalse(toggled["visible"])

                # Verify selection + layer mask + undo/redo.
                client.call("selection", {"image_id": img_id, "action": "rect", "x": 10, "y": 10, "width": 100, "height": 50})
                bounds = client.call("selection", {"image_id": img_id, "action": "bounds"})
                self.assertTrue(bounds["non_empty"])
                self.assertEqual(bounds["width"], 100)
                client.call("selection", {"image_id": img_id, "action": "none"})
                client.call("undo_redo", {"image_id": img_id, "action": "checkpoint"})
                client.call("layer_mask", {"image_id": img_id, "layer_id": text_layer_id, "action": "add", "mask_type": "WHITE"})
                client.call("layer_mask", {"image_id": img_id, "layer_id": text_layer_id, "action": "invert"})
                client.call("layer_mask", {"image_id": img_id, "layer_id": text_layer_id, "action": "apply"})
                undo_res = client.call("undo_redo", {"image_id": img_id, "action": "undo", "steps": 1})
                self.assertEqual(undo_res["steps_done"], 1)
                redo_res = client.call("undo_redo", {"image_id": img_id, "action": "redo", "steps": 1})
                self.assertEqual(redo_res["steps_done"], 1)

                # Verify atomic batch rollback on real GIMP 3.2.8.
                before_count = len(client.call("image_info", {"image_id": img_id})["layers"])
                from gimp_mcp_fast.protocol import BridgeError

                with self.assertRaises(BridgeError) as err_ctx:
                    client.call(
                        "gimp_batch",
                        {
                            "image_id": img_id,
                            "atomic": True,
                            "steps": [
                                {"tool": "layer_create", "params": {"name": "ShouldRollback"}},
                                {"tool": "filter_apply", "params": {"layer_id": "$steps[0].layer_id", "filter": "gegl:does-not-exist"}},
                            ],
                        },
                    )
                self.assertTrue(err_ctx.exception.details.get("rolled_back"))
                after_count = len(client.call("image_info", {"image_id": img_id})["layers"])
                self.assertEqual(after_count, before_count)

                # Verify PDB security denylist blocks arbitrary code execution procedures.
                with self.assertRaises(BridgeError) as sec_ctx:
                    client.call("pdb_call", {"procedure": "python-fu-eval", "args": {"code": "print(1)"}})
                self.assertEqual(sec_ctx.exception.code, "PERMISSION_DENIED")

                # Verify single-layer snapshot isolation works on duplicated image IDs
                # (re-fetch current text layer ID since checkpoint restore assigns fresh IDs).
                refreshed = client.call("image_info", {"image_id": img_id})
                current_text_id = next(lyr["id"] for lyr in refreshed["layers"] if lyr["type"] == "text")
                layer_snap = client.call(
                    "gimp_snapshot",
                    {"image_id": img_id, "layer_id": current_text_id, "format": "png", "max_dim": 200},
                )
                self.assertGreater(len(base64.b64decode(layer_snap["data_base64"])), 50)

                # Verify PDB call executes cleanly.
                flat = client.call("pdb_call", {"procedure": "gimp-image-flatten", "args": {"image": img_id}})
                self.assertEqual(flat["status"], "SUCCESS")
            finally:
                client.close()

    @staticmethod
    def _read_png_top_left_rgb(path: Path) -> tuple[int, int, int]:
        import struct
        import zlib

        raw = path.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"
        pos = 8
        idat = bytearray()
        color_type = 2
        while pos < len(raw):
            length = struct.unpack(">I", raw[pos : pos + 4])[0]
            ctype = raw[pos + 4 : pos + 8]
            chunk = raw[pos + 8 : pos + 8 + length]
            pos += 12 + length
            if ctype == b"IHDR":
                color_type = chunk[9]
            elif ctype == b"IDAT":
                idat.extend(chunk)
            elif ctype == b"IEND":
                break
        decoded = zlib.decompress(bytes(idat))
        # For top-left pixel (0, 0), all PNG predictors (None/Sub/Up/Average/Paeth) use 0 as neighbors.
        assert decoded[0] in (0, 1, 2, 3, 4), f"Unexpected PNG filter byte: {decoded[0]}"
        if color_type in (2, 6):
            return (decoded[1], decoded[2], decoded[3])
        raise AssertionError(f"Unexpected PNG color type: {color_type}")
