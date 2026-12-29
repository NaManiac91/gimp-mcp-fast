"""Unit tests for the zero-dependency MCP JSON-RPC 2.0 stdio server."""

from __future__ import annotations

import base64
import io
import json
import unittest
from typing import Any

from gimp_mcp_fast.mcp_server import ERR_INVALID_PARAMS, ERR_METHOD_NOT_FOUND, ERR_PARSE, McpStdioServer
from gimp_mcp_fast.protocol import BridgeError, ERR_NOT_CONNECTED
from gimp_mcp_fast.tools import TOOL_DEFINITIONS


class StubClient:
    def __init__(self) -> None:
        self.closed = False

    def call(self, cmd: str, params: dict[str, Any] | None = None) -> Any:
        if cmd == "gimp_status":
            return {"connected": True, "mode": "headless", "gimp_version": "3.2.8"}
        if cmd == "gimp_snapshot":
            return {
                "image_id": 1,
                "width": 32,
                "height": 32,
                "format": "webp",
                "mime_type": "image/webp",
                "data_base64": base64.b64encode(b"RIFFfakeWEBP").decode("ascii"),
                "cache_hit": False,
            }
        if cmd == "gimp_batch":
            return {
                "steps_executed": 2,
                "results": [
                    {"image_id": 1},
                    {
                        "image_id": 1,
                        "mime_type": "image/webp",
                        "data_base64": base64.b64encode(b"batch-img").decode("ascii"),
                    },
                ],
            }
        if cmd == "image_close":
            raise BridgeError(ERR_NOT_CONNECTED, "No running GIMP")
        return {"ok": True}

    def close(self) -> None:
        self.closed = True


class McpServerTests(unittest.TestCase):
    def test_full_stdio_lifecycle_and_snapshot_image_block(self) -> None:
        client = StubClient()
        server = McpStdioServer(client)  # type: ignore[arg-type]
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gimp_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "gimp_snapshot", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "gimp_batch", "arguments": {"steps": [{"tool": "image_create"}]}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "image_close", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "unknown_tool", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 9, "method": "unknown/method"},
        ]
        stdin_text = "\n".join(json.dumps(r) for r in requests) + "\n{bad json\n"
        stdout_buf = io.StringIO()

        rc = server.serve(stdin=io.StringIO(stdin_text), stdout=stdout_buf)
        self.assertEqual(rc, 0)
        self.assertTrue(client.closed)
        self.assertTrue(server.initialized)

        lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        # 10 requests - 1 notification + 1 parse error = 10 responses
        self.assertEqual(len(lines), 10)
        self.assertEqual(lines[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(lines[1]["result"], {})
        self.assertEqual(len(lines[2]["result"]["tools"]), len(TOOL_DEFINITIONS))
        self.assertEqual(len(TOOL_DEFINITIONS), 22)

        # gimp_status
        self.assertFalse(lines[3]["result"]["isError"])
        # gimp_snapshot returns native MCP image content block first
        snap_content = lines[4]["result"]["content"]
        self.assertEqual(snap_content[0]["type"], "image")
        self.assertEqual(snap_content[0]["mimeType"], "image/webp")
        self.assertEqual(snap_content[1]["type"], "text")
        # gimp_batch lifts embedded image blocks out of text JSON
        batch_content = lines[5]["result"]["content"]
        self.assertEqual(batch_content[0]["type"], "text")
        self.assertEqual(batch_content[1]["type"], "image")
        self.assertNotIn("data_base64", batch_content[0]["text"])
        # Bridge error becomes isError=True inside tool result
        self.assertTrue(lines[6]["result"]["isError"])
        # Unknown tool -> -32602
        self.assertEqual(lines[7]["error"]["code"], ERR_INVALID_PARAMS)
        # Unknown method -> -32601
        self.assertEqual(lines[8]["error"]["code"], ERR_METHOD_NOT_FOUND)
        # Malformed JSON -> -32700
        self.assertEqual(lines[9]["error"]["code"], ERR_PARSE)

    def test_invalid_rpc_id_and_nan_rejected(self) -> None:
        server = McpStdioServer(StubClient())  # type: ignore[arg-type]
        raw = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": True, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}),
                '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}',
            ]
        ) + "\n"
        out = io.StringIO()
        server.serve(stdin=io.StringIO(raw), stdout=out)
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 3)
        self.assertEqual(responses[0]["error"]["code"], -32600)
        self.assertEqual(responses[1]["error"]["code"], -32600)
        self.assertEqual(responses[2]["error"]["code"], ERR_PARSE)

    def test_requires_initialization_and_validates_tool_schema_and_sanitizes_internal_error(self) -> None:
        server = McpStdioServer(StubClient())  # type: ignore[arg-type]
        # Before initialization, tools/list and tools/call are rejected.
        resp_pre = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertIsNotNone(resp_pre)
        self.assertEqual(resp_pre["error"]["code"], -32600)

        server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
        server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # Schema validation rejects bool-as-int, oversize scale_width, and unknown properties.
        for bad_args in (
            {"width": True},
            {"extra": 1},
        ):
            r = server.handle_message(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "image_create", "arguments": bad_args}}
            )
            self.assertEqual(r["error"]["code"], ERR_INVALID_PARAMS)

        r_scale = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "layer_update", "arguments": {"scale_width": 99999, "scale_height": 10}},
            }
        )
        self.assertEqual(r_scale["error"]["code"], ERR_INVALID_PARAMS)

        # Internal exception message is sanitized.
        class BoomClient(StubClient):
            def call(self, cmd: str, params: dict[str, Any] | None = None) -> Any:
                raise RuntimeError("secret-internal-detail")

        boom_server = McpStdioServer(BoomClient())  # type: ignore[arg-type]
        raw = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gimp_status", "arguments": {}}}),
            ]
        ) + "\n"
        out = io.StringIO()
        boom_server.serve(stdin=io.StringIO(raw), stdout=out)
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(responses[1]["error"]["code"], -32603)
        self.assertEqual(responses[1]["error"]["message"], "Internal server error")
        self.assertNotIn("secret-internal-detail", out.getvalue())

        # Byte-bounded UTF-8 line limit rejects oversized multi-byte line.
        from gimp_mcp_fast.protocol import MAX_FRAME_BYTES

        big_multibyte = '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"s":"' + ("é" * (MAX_FRAME_BYTES // 2 + 100)) + '"}}\n'
        out_big = io.StringIO()
        server.serve(stdin=io.StringIO(big_multibyte), stdout=out_big)
        resp_big = json.loads(out_big.getvalue().strip())
        self.assertEqual(resp_big["error"]["code"], -32600)
