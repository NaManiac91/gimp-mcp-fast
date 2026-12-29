"""Cohesive 22-tool MCP schema catalog and result formatting helpers."""

from __future__ import annotations

import json
import math
from typing import Any

from .client import BridgeClient
from .protocol import BridgeError, ERR_INVALID_ARG

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "gimp_status",
        "description": "Return bridge connection mode (live GUI or warm headless), GIMP version, open image count, uptime, and snapshot cache stats.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "image_list",
        "description": "List all currently open images with id, name, path, dimensions, color mode, layer count, dirty flag, and revision.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "image_create",
        "description": "Create a new GIMP image with an initial layer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "width": {"type": "integer", "minimum": 1, "maximum": 32768, "default": 1024},
                "height": {"type": "integer", "minimum": 1, "maximum": 32768, "default": 1024},
                "color_mode": {"type": "string", "enum": ["RGB", "GRAY", "INDEXED"], "default": "RGB"},
                "background": {"type": "string", "description": "Hex/named color or 'transparent'.", "default": "transparent"},
                "layer_name": {"type": "string", "default": "Background"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "image_open",
        "description": "Open an image file (.xcf, .png, .jpg, .webp, .tif, .psd, etc.) in GIMP.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or user-relative path to the image file."},
                "display": {"type": "boolean", "description": "Attach a GUI display window in live mode.", "default": True},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "image_save",
        "description": "Save or export an image to disk. Relative paths (or omitted path for unsaved images) resolve under GIMP_MCP_OUTPUT_DIR when configured. Supports .xcf, .png, .jpg, .webp, .tif, .bmp, .gif, .avif, .psd, .pdf.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "path": {"type": "string", "description": "Absolute path, or filename/relative path under GIMP_MCP_OUTPUT_DIR."},
                "format": {"type": "string", "description": "Optional explicit format override (e.g. png, jpeg, webp, xcf)."},
                "quality": {"type": "number", "minimum": 1, "maximum": 100},
                "compression": {"type": "integer", "minimum": 0, "maximum": 9},
                "flatten": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "image_close",
        "description": "Close an open image by id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "save_check": {"type": "boolean", "description": "Fail instead of discarding unsaved changes.", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "image_info",
        "description": "Return detailed image metadata including selection bounds, full recursive layer tree, masks, and attached non-destructive filters.",
        "inputSchema": {
            "type": "object",
            "properties": {"image_id": {"type": "integer"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "image_transform",
        "description": "Transform the image canvas: crop, scale, resize, rotate (90/180/270), flip, flatten, or merge_visible.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "action": {"type": "string", "enum": ["crop", "scale", "resize", "rotate", "flip", "flatten", "merge_visible"]},
                "width": {"type": "integer", "minimum": 1, "maximum": 32768},
                "height": {"type": "integer", "minimum": 1, "maximum": 32768},
                "x": {"type": "integer", "default": 0},
                "y": {"type": "integer", "default": 0},
                "offset_x": {"type": "integer", "default": 0},
                "offset_y": {"type": "integer", "default": 0},
                "angle": {"type": "integer", "enum": [90, 180, 270]},
                "direction": {"type": "string", "enum": ["horizontal", "vertical"]},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "layer_create",
        "description": "Create a raster layer, group layer, or duplicate an existing layer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "kind": {"type": "string", "enum": ["raster", "group", "duplicate"], "default": "raster"},
                "name": {"type": "string", "default": "Layer"},
                "width": {"type": "integer", "minimum": 1, "maximum": 32768},
                "height": {"type": "integer", "minimum": 1, "maximum": 32768},
                "opacity": {"type": "number", "minimum": 0, "maximum": 100, "default": 100},
                "blend_mode": {"type": "string", "default": "NORMAL"},
                "fill_color": {"type": "string", "default": "transparent"},
                "parent_id": {"type": "integer"},
                "position": {"type": "integer", "minimum": 0, "default": 0},
                "source_layer_id": {"type": "integer"},
                "source_layer_name": {"type": "string"},
                "offset_x": {"type": "integer"},
                "offset_y": {"type": "integer"},
                "visible": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "layer_update",
        "description": "Update layer properties (name, visible, opacity, blend_mode, offsets, locks, position, scale) or perform delete/merge_down/resize_to_image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "layer_name": {"type": "string"},
                "action": {"type": "string", "enum": ["update", "delete", "merge_down", "resize_to_image"], "default": "update"},
                "name": {"type": "string"},
                "visible": {"type": "boolean"},
                "opacity": {"type": "number", "minimum": 0, "maximum": 100},
                "blend_mode": {"type": "string"},
                "offset_x": {"type": "integer"},
                "offset_y": {"type": "integer"},
                "lock_alpha": {"type": "boolean"},
                "lock_content": {"type": "boolean"},
                "position": {"type": "integer", "minimum": 0},
                "scale_width": {"type": "integer", "minimum": 1, "maximum": 32768},
                "scale_height": {"type": "integer", "minimum": 1, "maximum": 32768},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "layer_mask",
        "description": "Add, apply, delete, invert, or show/hide a layer mask.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "layer_name": {"type": "string"},
                "action": {"type": "string", "enum": ["add", "apply", "delete", "invert", "show"], "default": "add"},
                "mask_type": {"type": "string", "enum": ["WHITE", "BLACK", "ALPHA", "ALPHA_TRANSFER", "SELECTION", "COPY"], "default": "WHITE"},
                "show": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "text_layer",
        "description": "Create a new text layer or update an existing text layer (text, font, size, color, justification, spacing, position).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer", "description": "If set, updates this existing text layer."},
                "name": {"type": "string"},
                "text": {"type": "string"},
                "font": {"type": "string"},
                "size": {"type": "number", "minimum": 1, "default": 48},
                "unit": {"type": "string", "enum": ["px", "pt"], "default": "px"},
                "color": {"type": "string"},
                "justification": {"type": "string", "enum": ["LEFT", "CENTER", "RIGHT", "FILL"]},
                "letter_spacing": {"type": "number"},
                "line_spacing": {"type": "number"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "position": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "selection",
        "description": "Create, modify, inspect, fill, or clear selections.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "action": {
                    "type": "string",
                    "enum": ["bounds", "rect", "ellipse", "all", "none", "invert", "feather", "grow", "shrink", "border", "by_color", "fuzzy", "from_alpha", "fill", "clear"],
                },
                "op": {"type": "string", "enum": ["REPLACE", "ADD", "SUBTRACT", "INTERSECT"], "default": "REPLACE"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "width": {"type": "number"},
                "height": {"type": "number"},
                "radius": {"type": "number"},
                "threshold": {"type": "number", "minimum": 0, "maximum": 1},
                "color": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "color_adjust",
        "description": "Apply color/tone adjustments (non-destructive GIMP 3 DrawableFilter by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "layer_name": {"type": "string"},
                "operation": {
                    "type": "string",
                    "enum": ["brightness_contrast", "hue_saturation", "levels", "curves", "color_balance", "exposure", "desaturate", "invert", "threshold", "posterize", "auto_levels"],
                },
                "properties": {"type": "object"},
                "non_destructive": {"type": "boolean", "default": True},
            },
            "required": ["operation"],
            "additionalProperties": False,
        },
    },
    {
        "name": "filter_apply",
        "description": "Apply a friendly preset filter (gaussian_blur, unsharp_mask, drop_shadow, vignette, sepia, pixelize, etc.) or an allowlisted pure image-processing GEGL operation (e.g. 'gegl:gaussian-blur'). Non-destructive by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "layer_name": {"type": "string"},
                "filter": {"type": "string"},
                "name": {"type": "string"},
                "properties": {"type": "object"},
                "non_destructive": {"type": "boolean", "default": True},
            },
            "required": ["filter"],
            "additionalProperties": False,
        },
    },
    {
        "name": "filter_manage",
        "description": "List, toggle, update, remove, or merge_all non-destructive filters on a layer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "layer_name": {"type": "string"},
                "action": {"type": "string", "enum": ["list", "toggle", "update", "remove", "merge_all"], "default": "list"},
                "filter_id": {"type": "integer"},
                "index": {"type": "integer", "minimum": 0},
                "visible": {"type": "boolean"},
                "opacity": {"type": "number", "minimum": 0, "maximum": 1},
                "properties": {"type": "object"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "draw",
        "description": "Draw shapes, lines, fills, bucket fills, or gradients onto a layer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "layer_name": {"type": "string"},
                "action": {"type": "string", "enum": ["fill", "clear", "line", "rect", "ellipse", "bucket_fill", "gradient"]},
                "color": {"type": "string"},
                "background_color": {"type": "string"},
                "brush_size": {"type": "number", "minimum": 0.1},
                "stroke_width": {"type": "number", "minimum": 0.1},
                "filled": {"type": "boolean", "default": True},
                "points": {"type": "array", "items": {"type": "number"}},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "width": {"type": "number"},
                "height": {"type": "number"},
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "threshold": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "undo_redo",
        "description": "Save a lossless XCF checkpoint, undo/redo checkpoint steps (GIMP 3.x removed libgimp undo/redo), or clear history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "action": {"type": "string", "enum": ["checkpoint", "undo", "redo", "clear_history"], "default": "undo"},
                "steps": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "gimp_snapshot",
        "description": "Capture a fast downscaled visual preview (WebP/JPEG/PNG) of the image, single layer, or cropped region. Uses an LRU revision cache so unchanged states return instantly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "layer_id": {"type": "integer"},
                "region": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "integer"},
                        "y": {"type": "integer"},
                        "width": {"type": "integer", "minimum": 1},
                        "height": {"type": "integer", "minimum": 1},
                    },
                    "required": ["x", "y", "width", "height"],
                    "additionalProperties": False,
                },
                "format": {"type": "string", "enum": ["webp", "jpeg", "png"], "default": "webp"},
                "max_dim": {"type": "integer", "minimum": 64, "maximum": 4096, "default": 1024},
                "quality": {"type": "integer", "minimum": 1, "maximum": 100, "default": 82},
                "use_cache": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "gimp_batch",
        "description": "Execute multiple tool calls in a single round-trip and GIMP undo group. Supports '$steps[i].field' reference substitution across steps. Atomic rollback covers in-place mutations to the single top-level image_id only (not disk exports or image create/open/close).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer", "description": "Optional default image_id injected into steps that accept it."},
                "atomic": {"type": "boolean", "description": "Wrap steps in one undo group and roll back on error (requires top-level image_id for existing images).", "default": True},
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "params": {"type": "object"},
                        },
                        "required": ["tool"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pdb_search",
        "description": "Search GIMP's Procedural Database (PDB) and GEGL operations on demand by keyword.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "include_gegl": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pdb_call",
        "description": "Inspect (describe_only=true) or invoke any GIMP PDB procedure by name using native Gimp.ProcedureConfig typing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "procedure": {"type": "string"},
                "args": {"type": "object"},
                "describe_only": {"type": "boolean", "default": False},
            },
            "required": ["procedure"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES: frozenset[str] = frozenset(tool["name"] for tool in TOOL_DEFINITIONS)
_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {tool["name"]: tool["inputSchema"] for tool in TOOL_DEFINITIONS}


def validate_against_schema(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Lightweight stdlib-only validator enforcing TOOL_DEFINITIONS inputSchema rules."""
    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(value, dict):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be an object")
        for req_key in schema.get("required", ()):
            if req_key not in value:
                raise BridgeError(ERR_INVALID_ARG, f"{path}.{req_key} is required")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    raise BridgeError(ERR_INVALID_ARG, f"Unexpected argument '{path}.{key}'")
        for key, item_val in value.items():
            if key in props:
                validate_against_schema(item_val, props[key], f"{path}.{key}")
    elif expected_type == "array":
        if not isinstance(value, list):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be an array")
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must have at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must have at most {schema['maxItems']} items")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, entry in enumerate(value):
                validate_against_schema(entry, item_schema, f"{path}[{idx}]")
    elif expected_type == "string":
        if not isinstance(value, str):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be a string")
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be a boolean")
    elif expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be an integer")
        if "minimum" in schema and value < schema["minimum"]:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be <= {schema['maximum']}")
    elif expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be a finite number")
        try:
            fval = float(value)
        except OverflowError as exc:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be a finite number") from exc
        if not math.isfinite(fval):
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be a finite number")
        if "minimum" in schema and fval < schema["minimum"]:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be >= {schema['minimum']}")
        if "maximum" in schema and fval > schema["maximum"]:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be <= {schema['maximum']}")

    if "enum" in schema:
        allowed = schema["enum"]
        # Avoid Python's True == 1 / False == 0 matching integer enums.
        matched = any(type(value) is type(opt) and value == opt for opt in allowed)
        if not matched:
            raise BridgeError(ERR_INVALID_ARG, f"{path} must be one of {allowed!r}")


def format_tool_result(tool_name: str, result: Any) -> list[dict[str, Any]]:
    """Convert a bridge response into MCP content blocks (inline image for snapshots)."""
    if tool_name == "gimp_snapshot" and isinstance(result, dict) and "data_base64" in result:
        meta = {k: v for k, v in result.items() if k != "data_base64"}
        return [
            {
                "type": "image",
                "data": result["data_base64"],
                "mimeType": result.get("mime_type", "image/webp"),
            },
            {
                "type": "text",
                "text": json.dumps(meta, separators=(",", ":")),
            },
        ]

    # Inside gimp_batch, lift any embedded snapshot images so agents can see them directly.
    if tool_name == "gimp_batch" and isinstance(result, dict) and isinstance(result.get("results"), list):
        images: list[dict[str, Any]] = []
        sanitized_steps: list[Any] = []
        for entry in result["results"]:
            if isinstance(entry, dict) and "data_base64" in entry and "mime_type" in entry:
                images.append(
                    {
                        "type": "image",
                        "data": entry["data_base64"],
                        "mimeType": entry["mime_type"],
                    }
                )
                sanitized_steps.append({k: v for k, v in entry.items() if k != "data_base64"})
            else:
                sanitized_steps.append(entry)
        compact = {**result, "results": sanitized_steps}
        return [{"type": "text", "text": json.dumps(compact, separators=(",", ":"))}, *images]

    return [{"type": "text", "text": json.dumps(result, separators=(",", ":"))}]


def execute_tool(client: BridgeClient, tool_name: str, arguments: Any) -> dict[str, Any]:
    """Validate tool name/args, invoke the bridge, and return an MCP CallToolResult."""
    if tool_name not in TOOL_NAMES:
        raise BridgeError(ERR_INVALID_ARG, f"Unknown tool: {tool_name}")
    args = arguments if arguments is not None else {}
    if not isinstance(args, dict):
        raise BridgeError(ERR_INVALID_ARG, "Tool arguments must be a JSON object")
    validate_against_schema(args, _TOOL_SCHEMAS[tool_name])

    try:
        result = client.call(tool_name, args)
        return {"content": format_tool_result(tool_name, result), "isError": False}
    except BridgeError as exc:
        return {
            "content": [{"type": "text", "text": json.dumps({"error": exc.to_dict()}, separators=(",", ":"))}],
            "isError": True,
        }
