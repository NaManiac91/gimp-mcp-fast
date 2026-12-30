"""Unit tests for BridgeRouter, batching, rollback, and snapshot LRU cache."""

from __future__ import annotations

import base64
import unittest
from typing import Any

from gimp_mcp_fast.plugin.bridge_core import BridgeRouter, SnapshotCache, substitute_refs
from gimp_mcp_fast.protocol import BridgeError, ERR_INVALID_ARG, ERR_NOT_FOUND


class FakeBackend:
    """In-memory fake GIMP backend tracking undo groups, rollbacks, and renders."""

    def __init__(self) -> None:
        self.mode = "fake"
        self.next_id = 1
        self.images: dict[int, dict[str, Any]] = {}
        self.render_calls = 0
        self.undo_started = 0
        self.undo_ended = 0
        self.rollbacks = 0
        self.flushes = 0

    def get_version(self) -> str:
        return "3.2.8"

    def list_images(self) -> list[dict[str, Any]]:
        return [
            {"id": img_id, "width": img["width"], "height": img["height"], "name": img["name"]}
            for img_id, img in self.images.items()
        ]

    def get_image_info(self, image_id: int | None) -> dict[str, Any]:
        if image_id is None:
            image_id = next(iter(self.images))
        return dict(self.images[image_id])

    def create_image(self, params: dict[str, Any]) -> dict[str, Any]:
        img_id = self.next_id
        self.next_id += 1
        layer_id = img_id * 100
        self.images[img_id] = {
            "id": img_id,
            "name": params.get("layer_name", "Background"),
            "width": params.get("width", 100),
            "height": params.get("height", 100),
            "layers": [{"id": layer_id, "name": "Background", "filters": []}],
        }
        return {"image_id": img_id, "layer_id": layer_id, "width": params.get("width", 100), "height": params.get("height", 100)}

    def open_image(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.create_image({"layer_name": params["path"]})

    def save_image(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "path": params["path"], "bytes": 1234}

    def close_image(self, params: dict[str, Any]) -> dict[str, Any]:
        self.images.pop(params["image_id"], None)
        return {"closed": True, "image_id": params["image_id"]}

    def transform_image(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "action": params["action"]}

    def create_layer(self, params: dict[str, Any]) -> dict[str, Any]:
        img = self.images[params["image_id"]]
        lid = img["id"] * 100 + len(img["layers"])
        img["layers"].append({"id": lid, "name": params.get("name", "Layer"), "filters": []})
        return {"image_id": img["id"], "layer_id": lid, "name": params.get("name", "Layer")}

    def update_layer(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "layer_id": params.get("layer_id")}

    def manage_layer_mask(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "action": params.get("action")}

    def manage_text_layer(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("text") == "BOOM":
            raise BridgeError(ERR_INVALID_ARG, "Simulated failure")
        return {"image_id": params["image_id"], "layer_id": 777, "text": params.get("text", "")}

    def selection(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "action": params.get("action"), "non_empty": False}

    def color_adjust(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "operation": params.get("operation")}

    def apply_filter(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "layer_id": params.get("layer_id"), "filter": params.get("filter")}

    def manage_filter(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "action": params.get("action"), "filters": []}

    def draw(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "action": params.get("action")}

    def undo_redo(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"image_id": params["image_id"], "action": params.get("action"), "steps_done": 1}

    def render_snapshot(self, params: dict[str, Any]) -> tuple[bytes, str, dict[str, Any]]:
        self.render_calls += 1
        fmt = params.get("format", "webp")
        raw = f"IMG-{params['image_id']}-{self.render_calls}".encode("utf-8")
        return raw, f"image/{fmt}", {"image_id": params["image_id"], "width": 64, "height": 64, "format": fmt}

    def search_pdb(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"query": params.get("query", ""), "procedures": ["gimp-image-flatten"], "gegl_operations": []}

    def call_pdb(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"procedure": params["procedure"], "status": "SUCCESS", "outputs": []}

    def begin_undo_group(self, image_id: int | None) -> bool:
        self.undo_started += 1
        return True

    def end_undo_group(self, image_id: int | None) -> None:
        self.undo_ended += 1

    def rollback_undo_group(self, image_id: int | None) -> None:
        self.rollbacks += 1

    def flush_displays(self) -> None:
        self.flushes += 1


class BridgeCoreTests(unittest.TestCase):
    def test_substitute_refs_nested_and_bounds(self) -> None:
        results = [{"image_id": 10, "layers": [{"id": 99}], "matrix": [[1, 2], [3, 4]]}]
        resolved = substitute_refs(
            {"img": "$steps[0].image_id", "nested": ["$steps[0].layers[0].id"], "cell": "$steps[0].matrix[1][0]"},
            results,
        )
        self.assertEqual(resolved, {"img": 10, "nested": [99], "cell": 3})
        with self.assertRaises(BridgeError):
            substitute_refs("$steps[1].image_id", results)

    def test_bool_image_id_rejected_and_close_cleans_revision(self) -> None:
        router = BridgeRouter(FakeBackend())
        with self.assertRaises(BridgeError) as ctx:
            router.dispatch("image_info", {"image_id": True})
        self.assertEqual(ctx.exception.code, ERR_INVALID_ARG)

        created = router.dispatch("image_create", {"width": 100, "height": 100})
        img_id = created["image_id"]
        self.assertGreater(router.get_revision(img_id), 0)
        router.dispatch("image_close", {"image_id": img_id})
        self.assertEqual(router.get_revision(img_id), 0)

    def test_snapshot_cache_key_ignores_region_dict_order(self) -> None:
        backend = FakeBackend()
        router = BridgeRouter(backend)
        img_id = router.dispatch("image_create", {"width": 100, "height": 100})["image_id"]
        s1 = router.dispatch("gimp_snapshot", {"image_id": img_id, "region": {"x": 0, "y": 0, "width": 50, "height": 50}})
        s2 = router.dispatch("gimp_snapshot", {"image_id": img_id, "region": {"height": 50, "width": 50, "y": 0, "x": 0}})
        self.assertFalse(s1["cache_hit"])
        self.assertTrue(s2["cache_hit"])

    def test_snapshot_cache_hits_and_invalidation_on_mutation(self) -> None:
        backend = FakeBackend()
        router = BridgeRouter(backend)
        created = router.dispatch("image_create", {"width": 200, "height": 100})
        img_id = created["image_id"]

        snap1 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": "webp", "max_dim": 512})
        self.assertFalse(snap1["cache_hit"])
        self.assertEqual(backend.render_calls, 1)
        self.assertTrue(base64.b64decode(snap1["data_base64"]).startswith(b"IMG-"))

        snap2 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": "webp", "max_dim": 512})
        self.assertTrue(snap2["cache_hit"])
        self.assertEqual(backend.render_calls, 1)

        # Read-only selection bounds must NOT bump revision or invalidate cache.
        router.dispatch("selection", {"image_id": img_id, "action": "bounds"})
        snap3 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": "webp", "max_dim": 512})
        self.assertTrue(snap3["cache_hit"])
        self.assertEqual(backend.render_calls, 1)

        # Mutating command bumps revision and forces fresh snapshot.
        router.dispatch("layer_create", {"image_id": img_id, "name": "Top"})
        snap4 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": "webp", "max_dim": 512})
        self.assertFalse(snap4["cache_hit"])
        self.assertEqual(backend.render_calls, 2)

    def test_batch_chaining_single_undo_group(self) -> None:
        backend = FakeBackend()
        router = BridgeRouter(backend)
        created = router.dispatch("image_create", {"width": 800, "height": 600})
        img_id = created["image_id"]

        res = router.dispatch(
            "gimp_batch",
            {
                "image_id": img_id,
                "atomic": True,
                "steps": [
                    {"tool": "layer_create", "params": {"name": "FX"}},
                    {"tool": "filter_apply", "params": {"layer_id": "$steps[0].layer_id", "filter": "drop_shadow"}},
                    {"tool": "gimp_snapshot", "params": {"format": "webp"}},
                ],
            },
        )
        self.assertEqual(res["steps_executed"], 3)
        self.assertEqual(backend.undo_started, 1)
        self.assertEqual(backend.undo_ended, 1)
        self.assertEqual(backend.rollbacks, 0)
        self.assertEqual(res["results"][1]["layer_id"], res["results"][0]["layer_id"])

    def test_batch_atomic_rollback_on_failure(self) -> None:
        backend = FakeBackend()
        router = BridgeRouter(backend)
        created = router.dispatch("image_create", {"width": 300, "height": 300})
        img_id = created["image_id"]

        with self.assertRaises(BridgeError) as ctx:
            router.dispatch(
                "gimp_batch",
                {
                    "image_id": img_id,
                    "atomic": True,
                    "steps": [
                        {"tool": "layer_create", "params": {"name": "A"}},
                        {"tool": "text_layer", "params": {"text": "BOOM"}},
                    ],
                },
            )
        self.assertTrue(ctx.exception.details["rolled_back"])
        self.assertEqual(ctx.exception.details["failed_step"], 1)
        self.assertEqual(backend.undo_started, 1)
        self.assertEqual(backend.undo_ended, 1)
        self.assertEqual(backend.rollbacks, 1)

    def test_nested_batch_and_unknown_command_rejected(self) -> None:
        router = BridgeRouter(FakeBackend())
        with self.assertRaises(BridgeError) as ctx:
            router.dispatch("gimp_batch", {"steps": [{"tool": "gimp_batch", "params": {}}]})
        self.assertEqual(ctx.exception.code, ERR_INVALID_ARG)

        with self.assertRaises(BridgeError) as ctx2:
            router.dispatch("does_not_exist")
        self.assertEqual(ctx2.exception.code, ERR_NOT_FOUND)

    def test_snapshot_lru_eviction(self) -> None:
        cache = SnapshotCache(max_entries=2, max_bytes=1024)
        cache.put("a", b"111", "image/webp", {})
        cache.put("b", b"222", "image/webp", {})
        self.assertIsNotNone(cache.get("a"))
        cache.put("c", b"333", "image/webp", {})
        self.assertIsNone(cache.get("b"))
        self.assertIsNotNone(cache.get("a"))
        self.assertIsNotNone(cache.get("c"))

    def test_batch_begin_undo_group_false_and_cross_image_guard(self) -> None:
        backend = FakeBackend()
        backend.begin_undo_group = lambda _img_id: False  # type: ignore[method-assign]
        router = BridgeRouter(backend)
        img_id = router.dispatch("image_create", {"width": 100, "height": 100})["image_id"]

        res = router.dispatch(
            "gimp_batch",
            {
                "image_id": img_id,
                "atomic": True,
                "steps": [{"tool": "ping"}, {"tool": "layer_create", "params": {"name": "L"}}],
            },
        )
        self.assertFalse(res["atomic"])
        self.assertFalse(res["checkpointed"])
        self.assertTrue(res["results"][0]["pong"])

        # Re-enable undo group and verify cross-image mutations and image_create are rejected.
        backend.begin_undo_group = lambda _img_id: True  # type: ignore[method-assign]
        img2 = router.dispatch("image_create", {"width": 50, "height": 50})["image_id"]
        with self.assertRaises(BridgeError) as ctx:
            router.dispatch(
                "gimp_batch",
                {
                    "image_id": img_id,
                    "atomic": True,
                    "steps": [{"tool": "layer_create", "params": {"image_id": img2, "name": "Bad"}}],
                },
            )
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

        with self.assertRaises(BridgeError) as ctx2:
            router.dispatch(
                "gimp_batch",
                {"image_id": img_id, "atomic": True, "steps": [{"tool": "image_create", "params": {}}]},
            )
        self.assertEqual(ctx2.exception.code, "PERMISSION_DENIED")

    def test_falsy_non_dict_params_and_ref_depth_and_cache_normalization(self) -> None:
        backend = FakeBackend()
        router = BridgeRouter(backend)
        for bad_params in ([], 0, False, ""):
            with self.assertRaises(BridgeError) as ctx:
                router.dispatch("ping", bad_params)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.code, ERR_INVALID_ARG)
            with self.assertRaises(BridgeError) as ctx2:
                router.dispatch("gimp_batch", {"steps": [{"tool": "ping", "params": bad_params}]})
            self.assertEqual(ctx2.exception.code, ERR_INVALID_ARG)

        # Nested ref depth limit
        deep: Any = "leaf"
        for _ in range(40):
            deep = [deep]
        with self.assertRaises(BridgeError):
            substitute_refs(deep, [])

        # Snapshot cache normalizes jpg/jpeg and clamps max_dim/quality
        img_id = router.dispatch("image_create", {"width": 100, "height": 100})["image_id"]
        s1 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": " jpg ", "max_dim": 10, "quality": 999})
        s2 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": "jpeg", "max_dim": 64, "quality": 100})
        self.assertFalse(s1["cache_hit"])
        self.assertTrue(s2["cache_hit"])

        # Case-insensitive read-only subaction preserves snapshot cache
        router.dispatch("selection", {"image_id": img_id, "action": "BOUNDS"})
        router.dispatch("filter_manage", {"image_id": img_id, "action": "LIST"})
        s3 = router.dispatch("gimp_snapshot", {"image_id": img_id, "format": "jpeg", "max_dim": 64, "quality": 100})
        self.assertTrue(s3["cache_hit"])

    def test_atomic_batch_blocks_cross_image_pdb_call_and_no_image_id_injection(self) -> None:
        backend = FakeBackend()
        seen_params: list[dict[str, Any]] = []
        orig_call_pdb = backend.call_pdb

        def _recording_call_pdb(params: dict[str, Any]) -> dict[str, Any]:
            seen_params.append(dict(params))
            return orig_call_pdb(params)

        backend.call_pdb = _recording_call_pdb  # type: ignore[method-assign]
        router = BridgeRouter(backend)
        img1 = router.dispatch("image_create", {"width": 100, "height": 100})["image_id"]
        img2 = router.dispatch("image_create", {"width": 100, "height": 100})["image_id"]

        with self.assertRaises(BridgeError) as ctx:
            router.dispatch(
                "gimp_batch",
                {
                    "image_id": img1,
                    "atomic": True,
                    "steps": [{"tool": "pdb_call", "params": {"procedure": "gimp-image-flatten", "args": {"image": img2}}}],
                },
            )
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

        # Drawable/item-only, duplicate, and bool image args must also be rejected in atomic batches.
        for bad_pdb in (
            {"procedure": "gimp-drawable-invert", "args": {"drawable": 999}},
            {"procedure": "gimp-image-duplicate", "args": {"image": img1}},
            {"procedure": "gimp-image-flatten", "args": {"image": True}},
        ):
            with self.assertRaises(BridgeError) as bad_ctx:
                router.dispatch(
                    "gimp_batch",
                    {"image_id": img1, "atomic": True, "steps": [{"tool": "pdb_call", "params": bad_pdb}]},
                )
            self.assertEqual(bad_ctx.exception.code, "PERMISSION_DENIED")

        router.dispatch(
            "gimp_batch",
            {
                "image_id": img1,
                "atomic": True,
                "steps": [{"tool": "pdb_call", "params": {"procedure": "gimp-image-flatten", "args": {"image": img1}}}],
            },
        )
        self.assertNotIn("image_id", seen_params[-1])
