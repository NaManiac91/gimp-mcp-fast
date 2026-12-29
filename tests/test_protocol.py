"""Unit tests for length-prefixed JSON wire protocol and color parsing."""

from __future__ import annotations

import socket
import struct
import unittest

from gimp_mcp_fast.protocol import (
    BridgeError,
    ERR_INVALID_ARG,
    ProtocolError,
    encode_frame,
    make_request,
    make_response,
    parse_color,
    read_frame,
    srgb_to_linear,
    write_frame,
)


class ProtocolTests(unittest.TestCase):
    def test_frame_round_trip_unicode(self) -> None:
        left, right = socket.socketpair()
        try:
            payload = make_request(42, "text_layer", {"text": "Ciao mondo — café 🎨"})
            write_frame(left, payload)
            received = read_frame(right)
            self.assertEqual(received, payload)
        finally:
            left.close()
            right.close()

    def test_response_envelopes(self) -> None:
        ok = make_response(7, result={"width": 800})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["result"]["width"], 800)

        err = make_response(8, error=BridgeError(ERR_INVALID_ARG, "bad value", {"field": "x"}))
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], ERR_INVALID_ARG)
        self.assertEqual(err["error"]["details"]["field"], "x")

    def test_oversized_encode_and_decode_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            encode_frame({"data": "x" * 200}, max_bytes=100)

        left, right = socket.socketpair()
        try:
            left.sendall(struct.pack(">I", 999999))
            with self.assertRaises(ProtocolError):
                read_frame(right, max_bytes=1024)
        finally:
            left.close()
            right.close()

    def test_zero_length_and_truncated_frame_rejected(self) -> None:
        left, right = socket.socketpair()
        try:
            left.sendall(struct.pack(">I", 0))
            with self.assertRaises(ProtocolError):
                read_frame(right)
        finally:
            left.close()
            right.close()

        left, right = socket.socketpair()
        try:
            left.sendall(struct.pack(">I", 50) + b'{"partial":')
            left.close()
            with self.assertRaises(ProtocolError):
                read_frame(right)
        finally:
            right.close()

    def test_clean_eof(self) -> None:
        left, right = socket.socketpair()
        left.close()
        try:
            with self.assertRaises(EOFError):
                read_frame(right)
        finally:
            right.close()

    def test_parse_color_variants(self) -> None:
        self.assertEqual(parse_color("white"), (1.0, 1.0, 1.0, 1.0))
        self.assertEqual(parse_color("transparent"), (0.0, 0.0, 0.0, 0.0))
        self.assertAlmostEqual(parse_color("#0f0")[1], 1.0)
        self.assertAlmostEqual(parse_color("#ff008080")[3], 128 / 255.0)
        self.assertAlmostEqual(parse_color("rgba(255, 0, 128, 0.5)")[3], 0.5)
        self.assertEqual(parse_color([0, 255, 0]), (0.0, 1.0, 0.0, 1.0))
        self.assertAlmostEqual(parse_color("rgb(255, 1, 0)")[1], 1 / 255.0)
        self.assertEqual(srgb_to_linear(0.0), 0.0)
        self.assertEqual(srgb_to_linear(1.0), 1.0)
        self.assertAlmostEqual(srgb_to_linear(0x1E / 255.0), 0.012983032, places=6)
        with self.assertRaises(BridgeError):
            parse_color("not-a-color")
        with self.assertRaises(BridgeError):
            parse_color("#12")
        with self.assertRaises(BridgeError):
            parse_color("#-f0000")
        with self.assertRaises(BridgeError):
            parse_color("#+f0000")
        with self.assertRaises(BridgeError):
            parse_color([10**400, 0, 0])
        with self.assertRaises(BridgeError):
            parse_color("rgb(1e500, 0, 0)")
        with self.assertRaises(BridgeError):
            parse_color([True, 0, 0])

    def test_non_finite_and_deep_recursion_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            encode_frame({"bad": float("nan")})

        left, right = socket.socketpair()
        try:
            deep = (b"[" * 2000) + (b"]" * 2000)
            left.sendall(struct.pack(">I", len(deep)) + deep)
            with self.assertRaises(ProtocolError):
                read_frame(right)
        finally:
            left.close()
            right.close()

        left, right = socket.socketpair()
        try:
            nan_body = b'{"x":NaN}'
            left.sendall(struct.pack(">I", len(nan_body)) + nan_body)
            with self.assertRaises(ProtocolError):
                read_frame(right)
        finally:
            left.close()
            right.close()
