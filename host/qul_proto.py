"""Pure Python QUL1 wire protocol, CRC32C, LZ4 block decoder, and PNG writer."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Callable

QUL_WIRE_MAGIC = 0x314C5551  # "QUL1" little-endian
QUL_WIRE_MAGIC_BYTES = b"QUL1"
QUL_WIRE_HEADER_BYTES = 16
QUL_WIRE_MAX_PAYLOAD = 64 * 1024

CH_FW_LOG = 0x01
CH_KERN_LOG = 0x02
CH_IOS_LOG = 0x03
CH_CTRL_REQ = 0x10
CH_CTRL_RSP = 0x11
CH_INPUT = 0x20
CH_SNAP_META = 0x30
CH_SNAP_DATA = 0x31
CH_HANDOFF = 0x40

FLAG_COMPRESSED = 0x01
FLAG_EOF = 0x02
FLAG_URGENT = 0x04

CTRL_HELLO = 0x01
CTRL_PING = 0x02
CTRL_STATS = 0x03
CTRL_REPLAY_FW = 0x04
CTRL_SET_OSLOG_FILTER = 0x05
CTRL_SNAP_REQ = 0x06
CTRL_HANDOFF_IOS = 0x07
CTRL_REBOOT = 0x08

INPUT_TOUCH_CONTACT = 1
INPUT_SWIPE = 2
INPUT_KEY = 3
INPUT_BUTTON = 4

SNAP_ENC_RAW = 0
SNAP_ENC_LZ4 = 1

PIX_RGB24 = 1
PIX_BGRA32 = 2
PIX_RGBA32 = 3

_CRC32C_POLY = 0x82F63B78
_CRC32C_TABLE: list[int] | None = None


def _get_crc32c_table() -> list[int]:
    global _CRC32C_TABLE
    if _CRC32C_TABLE is None:
        tbl = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ _CRC32C_POLY if (c & 1) else (c >> 1)
            tbl.append(c)
        _CRC32C_TABLE = tbl
    return _CRC32C_TABLE


def crc32c(data: bytes, init: int = 0) -> int:
    tbl = _get_crc32c_table()
    crc = (~init) & 0xFFFFFFFF
    for b in data:
        crc = tbl[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return (~crc) & 0xFFFFFFFF


def encode_frame(channel: int, payload: bytes = b"", flags: int = 0, seq: int = 0) -> bytes:
    if len(payload) > QUL_WIRE_MAX_PAYLOAD:
        raise ValueError(f"Payload too large: {len(payload)}")
    crc = crc32c(payload) if payload else 0
    hdr = struct.pack("<IBBHII", QUL_WIRE_MAGIC, channel & 0xFF, flags & 0xFF,
                      seq & 0xFFFF, len(payload), crc)
    return hdr + payload


@dataclass
class WireFrame:
    channel: int
    flags: int
    seq: int
    payload: bytes


class QulStreamDecoder:
    """Incremental QUL1 wire stream decoder with noise resync & CRC32C check."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.frames_ok = 0
        self.bad_crc = 0
        self.resyncs = 0

    def feed(self, data: bytes, on_frame: Callable[[WireFrame], None] | None = None) -> list[WireFrame]:
        out: list[WireFrame] = []
        if not data:
            return out
        self._buf.extend(data)

        while len(self._buf) >= QUL_WIRE_HEADER_BYTES:
            idx = self._buf.find(QUL_WIRE_MAGIC_BYTES)
            if idx < 0:
                # Keep trailing up to 3 bytes in case magic spans chunks
                keep = min(3, len(self._buf))
                if len(self._buf) > keep:
                    self.resyncs += len(self._buf) - keep
                    del self._buf[: len(self._buf) - keep]
                break
            if idx > 0:
                self.resyncs += idx
                del self._buf[:idx]
            if len(self._buf) < QUL_WIRE_HEADER_BYTES:
                break

            magic, ch, flags, seq, length, expected_crc = struct.unpack_from(
                "<IBBHII", self._buf, 0
            )
            assert magic == QUL_WIRE_MAGIC
            if length > QUL_WIRE_MAX_PAYLOAD:
                # False magic inside noise; advance past 4 bytes and resync
                self.resyncs += 4
                del self._buf[:4]
                continue

            total = QUL_WIRE_HEADER_BYTES + length
            if len(self._buf) < total:
                break

            payload = bytes(self._buf[QUL_WIRE_HEADER_BYTES:total])
            del self._buf[:total]

            actual_crc = crc32c(payload) if length else 0
            if actual_crc != expected_crc:
                self.bad_crc += 1
                continue

            self.frames_ok += 1
            frame = WireFrame(channel=ch, flags=flags, seq=seq, payload=payload)
            out.append(frame)
            if on_frame is not None:
                on_frame(frame)

        return out


def lz4_decompress_block(src: bytes, expected_len: int | None = None) -> bytes:
    """Decode standard LZ4 block format using pure Python (or lz4.block if installed)."""
    try:
        import lz4.block  # type: ignore
        if expected_len is not None:
            return lz4.block.decompress(src, uncompressed_size=expected_len)
    except ImportError:
        pass

    ip = 0
    n = len(src)
    out = bytearray()

    while ip < n:
        token = src[ip]
        ip += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if ip >= n:
                    raise ValueError("Truncated LZ4 literal length")
                b = src[ip]
                ip += 1
                lit_len += b
                if b != 255:
                    break
        if ip + lit_len > n:
            raise ValueError("Truncated LZ4 literals")
        out.extend(src[ip : ip + lit_len])
        ip += lit_len
        if ip >= n:
            break

        if ip + 2 > n:
            raise ValueError("Truncated LZ4 match offset")
        offset = src[ip] | (src[ip + 1] << 8)
        ip += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Invalid LZ4 match offset={offset}")

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if ip >= n:
                    raise ValueError("Truncated LZ4 match length")
                b = src[ip]
                ip += 1
                match_len += b
                if b != 255:
                    break

        for _ in range(match_len):
            out.append(out[-offset])

    result = bytes(out)
    if expected_len is not None and len(result) != expected_len:
        raise ValueError(f"LZ4 size mismatch: got {len(result)}, expected {expected_len}")
    return result


def encode_png(width: int, height: int, pixel_fmt: int, raw_pixels: bytes) -> bytes:
    """Encode RGB24/BGRA32/RGBA32 buffer into a lossless PNG using stdlib zlib."""
    if width <= 0 or height <= 0:
        raise ValueError("Invalid dimensions")

    rows = bytearray()
    if pixel_fmt == PIX_RGB24:
        stride = width * 3
        if len(raw_pixels) != stride * height:
            raise ValueError("RGB24 size mismatch")
        color_type = 2
        for y in range(height):
            rows.append(0)  # filter None
            rows.extend(raw_pixels[y * stride : (y + 1) * stride])
    elif pixel_fmt in (PIX_RGBA32, PIX_BGRA32):
        stride = width * 4
        if len(raw_pixels) != stride * height:
            raise ValueError("32bpp size mismatch")
        color_type = 6
        for y in range(height):
            rows.append(0)
            row = raw_pixels[y * stride : (y + 1) * stride]
            if pixel_fmt == PIX_RGBA32:
                rows.extend(row)
            else:
                for x in range(0, stride, 4):
                    rows.extend((row[x + 2], row[x + 1], row[x], row[x + 3]))
    else:
        raise ValueError(f"Unsupported pixel_fmt={pixel_fmt}")

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def make_ctrl_req(opcode: int, arg0: int = 0, arg1: int = 0, seq: int = 0) -> bytes:
    payload = struct.pack("<HHII", opcode, 0, arg0 & 0xFFFFFFFF, arg1 & 0xFFFFFFFF)
    return encode_frame(CH_CTRL_REQ, payload, flags=FLAG_URGENT, seq=seq)


def make_tap(x: int, y: int, frames: int = 6, seq: int = 0) -> bytes:
    payload = struct.pack("<BBBBHHHHHH", INPUT_SWIPE, 1, 1, 0, x, y, x, y, frames, 0)
    return encode_frame(CH_INPUT, payload, flags=FLAG_URGENT, seq=seq)


def make_swipe(x0: int, y0: int, x1: int, y1: int, frames: int = 24, seq: int = 0) -> bytes:
    payload = struct.pack("<BBBBHHHHHH", INPUT_SWIPE, 1, 1, 0, x0, y0, x1, y1, frames, 0)
    return encode_frame(CH_INPUT, payload, flags=FLAG_URGENT, seq=seq)


def make_key(keycode: int, down: bool, seq: int = 0) -> bytes:
    payload = struct.pack("<BBBBHHHHHH", INPUT_KEY, 1 if down else 0, 0, 0, 0, 0, 0, 0, 0, keycode)
    return encode_frame(CH_INPUT, payload, flags=FLAG_URGENT, seq=seq)


def make_button(button_id: int, down: bool, seq: int = 0) -> bytes:
    payload = struct.pack("<BBBBHHHHHH", INPUT_BUTTON, 1 if down else 0, 0, 0, 0, 0, 0, 0, 0, button_id)
    return encode_frame(CH_INPUT, payload, flags=FLAG_URGENT, seq=seq)
