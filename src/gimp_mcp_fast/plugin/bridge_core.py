"""Pure-Python command router, atomic batch engine, and snapshot LRU cache.

This module has zero ``gi.repository`` imports so all routing, batching,
``$steps[i].field`` reference interpolation, rollback-on-error, and caching
can be thoroughly unit-tested without starting GIMP.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import time
from collections import OrderedDict
from typing import Any, Protocol

from ..protocol import (
    BridgeError,
    ERR_GIMP,
    ERR_INVALID_ARG,
    ERR_NOT_FOUND,
    ERR_PERMISSION_DENIED,
)
from ..security import get_output_dir

MAX_BATCH_STEPS = 64
MAX_REF_DEPTH = 32
MAX_REF_EXPANSIONS = 10000
MAX_SNAPSHOT_CACHE_ENTRIES = 16
MAX_SNAPSHOT_CACHE_BYTES = 8 * 1024 * 1024  # 8 MiB
_REF_PATTERN = re.compile(r"^\$steps\[(\d+)\](?:\.([A-Za-z0-9_.\[\]]+))?$")
_INDEX_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class GimpBackendProtocol(Protocol):
    """Contract implemented by ``Gimp3Backend`` and unit-test fake backends."""

    mode: str

    def get_version(self) -> str: ...
    def list_images(self) -> list[dict[str, Any]]: ...
    def get_image_info(self, image_id: int | None) -> dict[str, Any]: ...
    def create_image(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def open_image(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def save_image(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def close_image(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def transform_image(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def create_layer(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def update_layer(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def manage_layer_mask(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def manage_text_layer(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def selection(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def color_adjust(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def apply_filter(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def manage_filter(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def draw(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def undo_redo(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def render_snapshot(self, params: dict[str, Any]) -> tuple[bytes, str, dict[str, Any]]: ...
    def search_pdb(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def call_pdb(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def begin_undo_group(self, image_id: int | None) -> bool: ...
    def end_undo_group(self, image_id: int | None) -> None: ...
    def rollback_undo_group(self, image_id: int | None) -> None: ...
    def flush_displays(self) -> None: ...


class SnapshotCache:
    """Bounded LRU cache storing rendered snapshot bytes keyed by revision."""

    def __init__(
        self,
        max_entries: int = MAX_SNAPSHOT_CACHE_ENTRIES,
        max_bytes: int = MAX_SNAPSHOT_CACHE_BYTES,
    ) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._entries: OrderedDict[str, tuple[bytes, str, dict[str, Any]]] = OrderedDict()
        self._total_bytes = 0
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> tuple[bytes, str, dict[str, Any]] | None:
        item = self._entries.get(key)
        if item is None:
            self.misses += 1
            return None
        self._entries.move_to_end(key)
        self.hits += 1
        return item

    def put(self, key: str, data: bytes, mime_type: str, meta: dict[str, Any]) -> None:
        if len(data) > self._max_bytes:
            return
        old = self._entries.pop(key, None)
        if old is not None:
            self._total_bytes -= len(old[0])
        while self._entries and (
            len(self._entries) >= self._max_entries or self._total_bytes + len(data) > self._max_bytes
        ):
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted[0])
        self._entries[key] = (data, mime_type, dict(meta))
        self._total_bytes += len(data)

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0

    def stats(self) -> dict[str, Any]:
        return {
            "entries": len(self._entries),
            "bytes": self._total_bytes,
            "hits": self.hits,
            "misses": self.misses,
        }


def _resolve_ref_path(target: Any, path: str | None) -> Any:
    if not path:
        return target
    current = target
    for match in _INDEX_TOKEN_RE.finditer(path):
        key_name, idx_str = match.group(1), match.group(2)
        if key_name is not None:
            if not isinstance(current, dict) or key_name not in current:
                raise BridgeError(ERR_INVALID_ARG, f"Reference key '{key_name}' not found")
            current = current[key_name]
        else:
            idx = int(idx_str)
            if not isinstance(current, (list, tuple)) or not (0 <= idx < len(current)):
                raise BridgeError(ERR_INVALID_ARG, f"Reference index [{idx}] out of range")
            current = current[idx]
    return current


def _count_nodes(obj: Any, budget: list[int]) -> None:
    budget[0] += 1
    if budget[0] > MAX_REF_EXPANSIONS:
        raise BridgeError(ERR_INVALID_ARG, "Batch reference expansion exceeded safety limit")
    if isinstance(obj, list):
        for item in obj:
            _count_nodes(item, budget)
    elif isinstance(obj, dict):
        for val in obj.values():
            _count_nodes(val, budget)


def substitute_refs(
    value: Any,
    step_results: list[Any],
    *,
    _depth: int = 0,
    _budget: list[int] | None = None,
) -> Any:
    """Recursively substitute ``$steps[i].field`` references with depth/expansion bounds."""
    if _depth > MAX_REF_DEPTH:
        raise BridgeError(ERR_INVALID_ARG, f"Batch reference nesting exceeds limit of {MAX_REF_DEPTH}")
    budget = [0] if _budget is None else _budget
    budget[0] += 1
    if budget[0] > MAX_REF_EXPANSIONS:
        raise BridgeError(ERR_INVALID_ARG, "Batch reference expansion exceeded safety limit")
    if isinstance(value, str):
        match = _REF_PATTERN.match(value.strip())
        if match:
            idx = int(match.group(1))
            if idx >= len(step_results):
                raise BridgeError(
                    ERR_INVALID_ARG,
                    f"Batch reference '$steps[{idx}]' refers to an unexecuted step",
                )
            resolved = _resolve_ref_path(step_results[idx], match.group(2))
            if isinstance(resolved, (dict, list)):
                _count_nodes(resolved, budget)
                return copy.deepcopy(resolved)
            return resolved
        return value
    if isinstance(value, list):
        return [
            substitute_refs(item, step_results, _depth=_depth + 1, _budget=budget)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            k: substitute_refs(v, step_results, _depth=_depth + 1, _budget=budget)
            for k, v in value.items()
        }
    return value


def _snapshot_cache_key(image_id: int, revision: int, params: dict[str, Any]) -> str:
    raw_fmt = str(params.get("format", "webp")).strip().lower()
    if raw_fmt == "jpg":
        raw_fmt = "jpeg"
    raw_max_dim = params.get("max_dim", 1024)
    if not _is_strict_int(raw_max_dim):
        raise BridgeError(ERR_INVALID_ARG, "max_dim must be an integer")
    raw_quality = params.get("quality", 82)
    if not _is_strict_int(raw_quality):
        raise BridgeError(ERR_INVALID_ARG, "quality must be an integer")
    payload = {
        "image_id": image_id,
        "revision": revision,
        "layer_id": params.get("layer_id"),
        "region": params.get("region"),
        "max_dim": max(64, min(4096, raw_max_dim)),
        "format": raw_fmt,
        "quality": max(1, min(100, raw_quality)),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


_MUTATING_COMMANDS = frozenset(
    {
        "image_create",
        "image_open",
        "image_close",
        "image_transform",
        "layer_create",
        "layer_update",
        "layer_mask",
        "text_layer",
        "selection",
        "color_adjust",
        "filter_apply",
        "filter_manage",
        "draw",
        "undo_redo",
        "pdb_call",
    }
)


class BridgeRouter:
    """Dispatches validated bridge commands to a GIMP backend with caching & batching."""

    def __init__(self, backend: GimpBackendProtocol, *, mode: str | None = None) -> None:
        self.backend = backend
        self.mode = mode or getattr(backend, "mode", "live")
        self._started_at = time.monotonic()
        self._revisions: dict[int, int] = {}
        self._global_revision = 0
        self.snapshot_cache = SnapshotCache()
        self.commands_executed = 0

    def _bump_revision(self, image_id: int | None = None) -> int:
        self._global_revision += 1
        if image_id is not None:
            self._revisions[image_id] = self._revisions.get(image_id, 0) + 1
            return self._revisions[image_id]
        # Unknown target image (e.g. generic pdb_call): invalidate cached snapshots.
        self.snapshot_cache.clear()
        return self._global_revision

    def get_revision(self, image_id: int) -> int:
        return self._revisions.get(image_id, 0)

    def _status(self) -> dict[str, Any]:
        images = self.backend.list_images()
        out_dir = get_output_dir()
        return {
            "connected": True,
            "mode": self.mode,
            "gimp_version": self.backend.get_version(),
            "uptime_s": round(time.monotonic() - self._started_at, 3),
            "open_images": len(images),
            "output_dir": str(out_dir) if out_dir is not None else None,
            "commands_executed": self.commands_executed,
            "global_revision": self._global_revision,
            "snapshot_cache": self.snapshot_cache.stats(),
        }

    def _extract_image_id(self, params: dict[str, Any], result: Any = None) -> int | None:
        if isinstance(result, dict):
            if _is_strict_int(result.get("image_id")):
                return result["image_id"]
            if _is_strict_int(result.get("id")) and "width" in result:
                return result["id"]
        if _is_strict_int(params.get("image_id")):
            return params["image_id"]
        images = self.backend.list_images()
        if len(images) == 1 and _is_strict_int(images[0].get("id")):
            return images[0]["id"]
        return None

    def dispatch(self, cmd: str, params: dict[str, Any] | None = None) -> Any:
        """Execute a single bridge command and return its JSON-serializable result."""
        if params is None:
            args: dict[str, Any] = {}
        elif isinstance(params, dict):
            args = params
        else:
            raise BridgeError(ERR_INVALID_ARG, "'params' must be an object")
        if not isinstance(cmd, str) or not cmd:
            raise BridgeError(ERR_INVALID_ARG, "Command name must be a non-empty string")
        self.commands_executed += 1

        if cmd == "ping":
            return {"pong": True, "mode": self.mode, "gimp_version": self.backend.get_version()}
        if cmd == "gimp_status":
            return self._status()
        if cmd == "gimp_batch":
            return self._execute_batch(args)
        if cmd == "gimp_snapshot":
            return self._execute_snapshot(args)

        result = self._dispatch_single(cmd, args)
        if cmd in _MUTATING_COMMANDS:
            if cmd == "image_close" and isinstance(result, dict) and _is_strict_int(result.get("image_id")):
                self._revisions.pop(result["image_id"], None)
                self._global_revision += 1
                self.snapshot_cache.clear()
                self.backend.flush_displays()
                return result
            if self._is_readonly_subaction(cmd, args):
                return result
            target_id = self._extract_image_id(args, result)
            rev = self._bump_revision(target_id)
            if isinstance(result, dict):
                result.setdefault("revision", rev)
            self.backend.flush_displays()
        return result

    @staticmethod
    def _is_readonly_subaction(cmd: str, args: dict[str, Any]) -> bool:
        if cmd == "selection":
            return str(args.get("action", "bounds")).strip().lower() == "bounds"
        if cmd == "filter_manage":
            return str(args.get("action", "list")).strip().lower() == "list"
        if cmd == "undo_redo":
            return str(args.get("action", "undo")).strip().lower() == "checkpoint"
        if cmd == "pdb_call":
            return bool(args.get("describe_only"))
        return False

    def _dispatch_single(self, cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "image_list":
            images = self.backend.list_images()
            for img in images:
                img_id = img.get("id")
                if _is_strict_int(img_id):
                    img["revision"] = self.get_revision(img_id)
            return {"images": images}
        if cmd == "image_info":
            img_id = args.get("image_id")
            if img_id is not None and not _is_strict_int(img_id):
                raise BridgeError(ERR_INVALID_ARG, "image_id must be an integer")
            info = self.backend.get_image_info(img_id)
            if isinstance(info, dict) and _is_strict_int(info.get("id")):
                info["revision"] = self.get_revision(info["id"])
            return info
        if cmd == "image_create":
            return self.backend.create_image(args)
        if cmd == "image_open":
            return self.backend.open_image(args)
        if cmd == "image_save":
            return self.backend.save_image(args)
        if cmd == "image_close":
            return self.backend.close_image(args)
        if cmd == "image_transform":
            return self.backend.transform_image(args)
        if cmd == "layer_create":
            return self.backend.create_layer(args)
        if cmd == "layer_update":
            return self.backend.update_layer(args)
        if cmd == "layer_mask":
            return self.backend.manage_layer_mask(args)
        if cmd == "text_layer":
            return self.backend.manage_text_layer(args)
        if cmd == "selection":
            return self.backend.selection(args)
        if cmd == "color_adjust":
            return self.backend.color_adjust(args)
        if cmd == "filter_apply":
            return self.backend.apply_filter(args)
        if cmd == "filter_manage":
            return self.backend.manage_filter(args)
        if cmd == "draw":
            return self.backend.draw(args)
        if cmd == "undo_redo":
            return self.backend.undo_redo(args)
        if cmd == "pdb_search":
            return self.backend.search_pdb(args)
        if cmd == "pdb_call":
            return self.backend.call_pdb(args)
        raise BridgeError(ERR_NOT_FOUND, f"Unknown command: {cmd}")

    def _execute_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        images = self.backend.list_images()
        if not images:
            raise BridgeError(ERR_NOT_FOUND, "No open image available for snapshot")

        img_id = args.get("image_id")
        if img_id is None:
            img_id = images[0]["id"]
        if not _is_strict_int(img_id):
            raise BridgeError(ERR_INVALID_ARG, "image_id must be an integer")

        revision = self.get_revision(img_id)
        use_cache = bool(args.get("use_cache", True))
        cache_key = _snapshot_cache_key(img_id, revision, args)

        if use_cache:
            cached = self.snapshot_cache.get(cache_key)
            if cached is not None:
                data, mime_type, meta = cached
                return {
                    **meta,
                    "mime_type": mime_type,
                    "data_base64": base64.b64encode(data).decode("ascii"),
                    "bytes": len(data),
                    "cache_hit": True,
                    "revision": revision,
                }

        normalized_args = dict(args)
        normalized_args["image_id"] = img_id
        data, mime_type, meta = self.backend.render_snapshot(normalized_args)
        self.snapshot_cache.put(cache_key, data, mime_type, meta)
        return {
            **meta,
            "mime_type": mime_type,
            "data_base64": base64.b64encode(data).decode("ascii"),
            "bytes": len(data),
            "cache_hit": False,
            "revision": revision,
        }

    def _execute_batch(self, args: dict[str, Any]) -> dict[str, Any]:
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            raise BridgeError(ERR_INVALID_ARG, "'steps' must be a non-empty list")
        if len(steps) > MAX_BATCH_STEPS:
            raise BridgeError(ERR_INVALID_ARG, f"Batch exceeds limit of {MAX_BATCH_STEPS} steps")

        raw_atomic = args.get("atomic", True)
        if not isinstance(raw_atomic, bool):
            raise BridgeError(ERR_INVALID_ARG, "'atomic' must be a boolean")
        atomic = raw_atomic
        batch_image_id = args.get("image_id")
        if batch_image_id is not None and not _is_strict_int(batch_image_id):
            raise BridgeError(ERR_INVALID_ARG, "batch image_id must be an integer")

        undo_started = False
        rollback_target = batch_image_id
        if atomic and rollback_target is not None:
            undo_started = bool(self.backend.begin_undo_group(rollback_target))

        results: list[Any] = []
        started = time.monotonic()
        try:
            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    raise BridgeError(ERR_INVALID_ARG, f"Batch step {idx} must be an object")
                step_cmd = step.get("tool") or step.get("cmd")
                if not isinstance(step_cmd, str) or not step_cmd:
                    raise BridgeError(ERR_INVALID_ARG, f"Batch step {idx} missing 'tool'")
                if step_cmd == "gimp_batch":
                    raise BridgeError(ERR_INVALID_ARG, "Nested gimp_batch is not allowed")

                if "params" not in step or step["params"] is None:
                    raw_params: Any = {}
                else:
                    raw_params = step["params"]
                if not isinstance(raw_params, dict):
                    raise BridgeError(ERR_INVALID_ARG, f"Batch step {idx} 'params' must be an object")
                resolved_params = substitute_refs(raw_params, results)
                if batch_image_id is not None and "image_id" not in resolved_params:
                    if step_cmd not in ("image_create", "image_open", "image_list", "gimp_status", "pdb_search", "pdb_call", "ping"):
                        resolved_params["image_id"] = batch_image_id

                if undo_started and rollback_target is not None:
                    if step_cmd in ("image_create", "image_open", "image_close"):
                        raise BridgeError(
                            ERR_PERMISSION_DENIED,
                            f"Atomic batch on image {rollback_target} does not permit '{step_cmd}'",
                        )
                    if step_cmd == "pdb_call" and not resolved_params.get("describe_only"):
                        proc_name = str(resolved_params.get("procedure", "")).strip().lower()
                        if (
                            proc_name.startswith("gimp-image-new")
                            or proc_name.startswith("gimp-image-duplicate")
                            or proc_name.startswith("gimp-image-delete")
                            or proc_name == "gimp-edit-paste-as-new-image"
                            or (proc_name.startswith("file-") and proc_name.endswith("-load"))
                            or not proc_name.startswith("gimp-image-")
                        ):
                            raise BridgeError(
                                ERR_PERMISSION_DENIED,
                                f"Atomic batch on image {rollback_target} does not permit PDB procedure '{proc_name}'",
                            )
                        pdb_args = resolved_params.get("args")
                        matched_target = False
                        if isinstance(pdb_args, dict):
                            for key in ("image", "image_id", "image-id"):
                                if key in pdb_args and pdb_args[key] is not None:
                                    target_img = pdb_args[key]
                                    if not _is_strict_int(target_img) or target_img != rollback_target:
                                        raise BridgeError(
                                            ERR_PERMISSION_DENIED,
                                            f"Atomic batch on image {rollback_target} does not permit mutating image {target_img!r} via pdb_call",
                                        )
                                    matched_target = True
                        if not matched_target:
                            raise BridgeError(
                                ERR_PERMISSION_DENIED,
                                f"Atomic batch on image {rollback_target} requires explicit image={rollback_target} for pdb_call '{proc_name}'",
                            )
                    if step_cmd in _MUTATING_COMMANDS and not self._is_readonly_subaction(step_cmd, resolved_params):
                        step_img_id = resolved_params.get("image_id")
                        if step_img_id is not None and step_img_id != rollback_target:
                            raise BridgeError(
                                ERR_PERMISSION_DENIED,
                                f"Atomic batch on image {rollback_target} does not permit mutating image {step_img_id}",
                            )

                step_result = self._execute_batch_step(step_cmd, resolved_params)
                results.append(step_result)
        except Exception as exc:
            rolled_back = False
            rollback_error: str | None = None
            if undo_started and rollback_target is not None:
                self.backend.end_undo_group(rollback_target)
                undo_started = False
                try:
                    self.backend.rollback_undo_group(rollback_target)
                    rolled_back = True
                except Exception as rb_exc:
                    rollback_error = str(rb_exc)
                self._bump_revision(rollback_target)
            extra: dict[str, Any] = {"failed_step": len(results), "rolled_back": rolled_back}
            if rollback_error is not None:
                extra["rollback_error"] = rollback_error
            if isinstance(exc, BridgeError):
                raise BridgeError(
                    exc.code,
                    f"Batch failed at step {len(results)}: {exc.message}",
                    details={**exc.details, **extra},
                ) from exc
            raise BridgeError(
                ERR_GIMP,
                f"Batch failed at step {len(results)}: {exc}",
                details=extra,
            ) from exc
        finally:
            if undo_started and rollback_target is not None:
                self.backend.end_undo_group(rollback_target)

        self.backend.flush_displays()
        return {
            "steps_executed": len(results),
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
            "atomic": bool(undo_started),
            "checkpointed": bool(undo_started),
            "results": results,
        }

    def _execute_batch_step(self, step_cmd: str, params: dict[str, Any]) -> Any:
        if step_cmd == "ping":
            return {"pong": True, "mode": self.mode, "gimp_version": self.backend.get_version()}
        if step_cmd == "gimp_snapshot":
            return self._execute_snapshot(params)
        if step_cmd == "gimp_status":
            return self._status()
        result = self._dispatch_single(step_cmd, params)
        if step_cmd in _MUTATING_COMMANDS:
            if step_cmd == "image_close" and isinstance(result, dict) and _is_strict_int(result.get("image_id")):
                self._revisions.pop(result["image_id"], None)
                self._global_revision += 1
                self.snapshot_cache.clear()
            elif not self._is_readonly_subaction(step_cmd, params):
                target_id = self._extract_image_id(params, result)
                self._bump_revision(target_id)
        return result
