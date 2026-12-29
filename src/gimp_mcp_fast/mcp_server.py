"""Zero-dependency MCP JSON-RPC 2.0 stdio server."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from . import (
    DEFAULT_MCP_PROTOCOL_VERSION,
    SUPPORTED_MCP_PROTOCOL_VERSIONS,
    __version__,
)
from .client import BridgeClient
from .protocol import BridgeError, MAX_FRAME_BYTES
from .tools import TOOL_DEFINITIONS, execute_tool

JSONRPC_VERSION = "2.0"
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL_RPC = -32603


def _negotiate_protocol_version(requested: Any) -> str:
    if isinstance(requested, str) and requested in SUPPORTED_MCP_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_MCP_PROTOCOL_VERSION


def _is_valid_rpc_id(value: Any) -> bool:
    if value is None or isinstance(value, str):
        return True
    return isinstance(value, int) and not isinstance(value, bool)


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": err}


class McpStdioServer:
    """Handles MCP JSON-RPC 2.0 requests line-by-line over stdin/stdout."""

    def __init__(self, client: BridgeClient, *, server_name: str = "gimp-mcp-fast") -> None:
        self.client = client
        self.server_name = server_name
        self.initialized = False

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Process one parsed JSON-RPC object and return a response or None for notifications."""
        if not isinstance(message, dict) or message.get("jsonrpc") != JSONRPC_VERSION:
            return _rpc_error(None, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request")

        is_notification = "id" not in message
        req_id = message.get("id")
        if not is_notification and not _is_valid_rpc_id(req_id):
            return _rpc_error(None, ERR_INVALID_REQUEST, "Request 'id' must be a string, integer, or null")

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(None if is_notification else req_id, ERR_INVALID_REQUEST, "Request 'method' must be a non-empty string")

        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            return None if is_notification else _rpc_error(req_id, ERR_INVALID_PARAMS, "'params' must be an object")
        params = params or {}

        if is_notification:
            if method == "notifications/initialized":
                self.initialized = True
            return None

        if method == "initialize":
            version = _negotiate_protocol_version(params.get("protocolVersion"))
            return _rpc_result(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": self.server_name,
                        "version": __version__,
                    },
                },
            )
        if method == "ping":
            return _rpc_result(req_id, {})
        if not self.initialized:
            return _rpc_error(
                req_id,
                ERR_INVALID_REQUEST,
                "Server not initialized; complete initialize handshake and send notifications/initialized first",
            )
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                return _rpc_error(req_id, ERR_INVALID_PARAMS, "tools/call requires string 'name'")
            try:
                tool_result = execute_tool(self.client, name, params.get("arguments"))
            except BridgeError as exc:
                return _rpc_error(req_id, ERR_INVALID_PARAMS, exc.message, exc.to_dict())
            return _rpc_result(req_id, tool_result)

        return _rpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        """Run the newline-delimited JSON-RPC loop until EOF with byte-bounded line size."""
        in_stream = sys.stdin if stdin is None else stdin
        out_stream = sys.stdout if stdout is None else stdout
        bin_in = getattr(in_stream, "buffer", None) if stdin is None else None
        try:
            while True:
                if bin_in is not None:
                    raw_bytes = bin_in.readline(MAX_FRAME_BYTES + 1)
                    if not raw_bytes:
                        break
                    if len(raw_bytes) > MAX_FRAME_BYTES:
                        if not raw_bytes.endswith(b"\n"):
                            while True:
                                chunk = bin_in.readline(65536)
                                if not chunk or chunk.endswith(b"\n"):
                                    break
                        if not self._write_line(
                            out_stream,
                            _rpc_error(None, ERR_INVALID_REQUEST, "Request line exceeds size limit"),
                        ):
                            break
                        continue
                    try:
                        raw = raw_bytes.decode("utf-8").strip()
                    except UnicodeDecodeError as exc:
                        if not self._write_line(out_stream, _rpc_error(None, ERR_PARSE, f"Parse error: {exc}")):
                            break
                        continue
                else:
                    line = in_stream.readline(MAX_FRAME_BYTES + 1)
                    if not line:
                        break
                    encoded_len = len(line.encode("utf-8", errors="replace"))
                    if len(line) > MAX_FRAME_BYTES or encoded_len > MAX_FRAME_BYTES:
                        if not line.endswith("\n"):
                            while True:
                                chunk = in_stream.readline(65536)
                                if not chunk or chunk.endswith("\n"):
                                    break
                        if not self._write_line(
                            out_stream,
                            _rpc_error(None, ERR_INVALID_REQUEST, "Request line exceeds size limit"),
                        ):
                            break
                        continue
                    raw = line.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw, parse_constant=_reject_non_finite_constant)
                except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                    if not self._write_line(out_stream, _rpc_error(None, ERR_PARSE, f"Parse error: {exc}")):
                        break
                    continue
                if not isinstance(msg, dict):
                    if not self._write_line(out_stream, _rpc_error(None, ERR_INVALID_REQUEST, "Expected JSON object")):
                        break
                    continue
                try:
                    response = self.handle_message(msg)
                except Exception:
                    req_id = msg.get("id") if _is_valid_rpc_id(msg.get("id")) else None
                    response = _rpc_error(req_id, ERR_INTERNAL_RPC, "Internal server error")
                if response is not None:
                    if not self._write_line(out_stream, response):
                        break
        finally:
            self.client.close()
        return 0

    @staticmethod
    def _write_line(stream: TextIO, payload: dict[str, Any]) -> bool:
        encoding = (getattr(stream, "encoding", None) or "utf-8").lower()
        ascii_only = encoding not in ("utf-8", "utf8")
        try:
            stream.write(
                json.dumps(
                    payload,
                    separators=(",", ":"),
                    ensure_ascii=ascii_only,
                    allow_nan=False,
                )
                + "\n"
            )
            stream.flush()
            return True
        except (BrokenPipeError, OSError):
            return False
