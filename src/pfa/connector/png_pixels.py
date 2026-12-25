"""Pure-stdlib bounded non-interlaced 8-bit RGB/RGBA PNG pixel decoder and RGBA fingerprinter.

Performs zero image transformations; used for lossless visual evidence verification.
"""
from __future__ import annotations

import binascii
import hashlib
import struct
import zlib


def decode_png(data: bytes) -> tuple[int, int, bytes]:
    """Decode an 8-bit non-interlaced RGB/RGBA PNG into (width, height, raw_rgba_bytes)."""
    if not isinstance(data, bytes) or len(data) > 8 * 1024 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("png_shape")
    pos = 8
    chunks: list[bytes] = []
    idat_parts: list[bytes] = []
    header = None
    ended = False
    while pos < len(data):
        if pos + 12 > len(data):
            raise ValueError("png_chunk")
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        kind = data[pos + 4 : pos + 8]
        raw = data[pos + 8 : pos + 8 + length]
        if pos + 12 + length > len(data):
            raise ValueError("png_chunk_bounds")
        expected_crc = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])[0]
        if (binascii.crc32(kind + raw) & 0xFFFFFFFF) != expected_crc:
            raise ValueError("png_crc")
        if not chunks and kind != b"IHDR":
            raise ValueError("png_header_first")
        if kind == b"IHDR":
            if header is not None or length != 13:
                raise ValueError("png_header")
            header = struct.unpack(">IIBBBBB", raw)
        elif kind == b"IDAT":
            idat_parts.append(raw)
        elif kind == b"IEND":
            if length != 0 or pos + 12 != len(data):
                raise ValueError("png_end")
            ended = True
            break
        elif not (kind[0] & 32):
            raise ValueError("png_unsupported_critical_chunk")
        chunks.append(kind)
        pos += length + 12

    if not ended or header is None or not idat_parts:
        raise ValueError("png_incomplete")
    width, height, depth, color_type, compression, filt, interlace = header
    if not (
        1 <= width <= 2400
        and 1 <= height <= 3200
        and width * height <= 4_000_000
        and depth == 8
        and color_type in (2, 6)
        and compression == 0
        and filt == 0
        and interlace == 0
    ):
        raise ValueError("png_unsupported_format")

    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    expected_size = (stride + 1) * height
    decompressor = zlib.decompressobj()
    raw_scanlines = decompressor.decompress(b"".join(idat_parts), expected_size + 1)
    if len(raw_scanlines) != expected_size or not decompressor.eof or decompressor.unconsumed_tail or decompressor.unused_data:
        raise ValueError("png_deflate_invalid")

    pixels = bytearray()
    prev = bytearray(stride)
    for y in range(height):
        offset = y * (stride + 1)
        filter_type = raw_scanlines[offset]
        row = bytearray(raw_scanlines[offset + 1 : offset + 1 + stride])
        if filter_type > 4:
            raise ValueError("png_filter_invalid")
        for x in range(stride):
            a = row[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if filter_type == 1:
                row[x] = (row[x] + a) & 255
            elif filter_type == 2:
                row[x] = (row[x] + b) & 255
            elif filter_type == 3:
                row[x] = (row[x] + ((a + b) // 2)) & 255
            elif filter_type == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                predictor = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                row[x] = (row[x] + predictor) & 255
        if color_type == 6:
            pixels += row
        else:
            for x in range(0, stride, 3):
                pixels += row[x : x + 3] + b"\xff"
        prev = row
    return width, height, bytes(pixels)


def rgba_fingerprint(data: bytes) -> dict[str, object]:
    """Return canonical dimensions and raw RGBA SHA-256 digest of a PNG image."""
    width, height, pixels = decode_png(data)
    return {"width": width, "height": height, "rgba_sha256": hashlib.sha256(pixels).hexdigest()}
