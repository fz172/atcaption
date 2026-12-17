"""HDLC ``0x7E`` framing and FAA GDL 90 Rev A CRC-16-CCITT codec.

Pure stdlib (§12.4).
"""

from __future__ import annotations

from typing import Iterator

__all__ = [
    "GDL90_ESCAPE",
    "GDL90_FLAG",
    "encode_frame",
    "gdl90_crc",
    "iter_frames",
]

GDL90_FLAG = 0x7E
GDL90_ESCAPE = 0x7D


def _build_crc_table() -> tuple[int, ...]:
    table: list[int] = []
    for i in range(256):
        crc = (i << 8) & 0xFFFF
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC_TABLE = _build_crc_table()


def gdl90_crc(payload: bytes) -> int:
    """Compute the FAA GDL 90 Rev A (§2.2.3) 16-bit CCITT CRC."""
    crc = 0
    for b in payload:
        crc = (_CRC_TABLE[crc >> 8] ^ (crc << 8) ^ b) & 0xFFFF
    return crc


def encode_frame(payload: bytes) -> bytes:
    """Wrap *payload* with LSB-first CRC-16, HDLC byte-stuffing, and ``0x7E`` flags."""
    crc = gdl90_crc(payload)
    body = payload + bytes((crc & 0xFF, (crc >> 8) & 0xFF))
    out = bytearray((GDL90_FLAG,))
    for b in body:
        if b in (GDL90_FLAG, GDL90_ESCAPE):
            out.append(GDL90_ESCAPE)
            out.append(b ^ 0x20)
        else:
            out.append(b)
    out.append(GDL90_FLAG)
    return bytes(out)


def _unescape_and_verify(raw: bytes) -> bytes | None:
    """Unescape one raw segment between ``0x7E`` flags and check CRC-16."""
    buf = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        if b == GDL90_ESCAPE:
            i += 1
            if i >= n:
                return None  # dangling escape
            buf.append(raw[i] ^ 0x20)
        else:
            buf.append(b)
        i += 1
    if len(buf) < 3:  # minimum: 1 msg_id byte + 2 CRC bytes
        return None
    payload = bytes(buf[:-2])
    rx_crc = buf[-2] | (buf[-1] << 8)
    if gdl90_crc(payload) != rx_crc:
        return None
    return payload


def iter_frames(datagram: bytes) -> Iterator[bytes]:
    """Yield verified unstuffed GDL 90 payloads from a UDP datagram.

    Supports single or concatenated HDLC frames; corrupted CRCs, dangling
    escapes, or truncated segments are silently skipped.
    """
    if not datagram:
        return
    in_frame = False
    seg = bytearray()
    for b in datagram:
        if b == GDL90_FLAG:
            if in_frame and seg:
                payload = _unescape_and_verify(bytes(seg))
                if payload is not None:
                    yield payload
                seg.clear()
            in_frame = True
        elif in_frame:
            seg.append(b)
