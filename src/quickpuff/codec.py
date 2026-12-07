"""Encode / decode Puffco CBOR color payloads (hex colors + ULIDs)."""

from __future__ import annotations

import ast
import io
import re

import cbor2

HEX6 = re.compile(r"#?([0-9a-fA-F]{6})$")
C32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_TABLE = {ch: i for i, ch in enumerate(C32)}
_ULID_TABLE.update({ch.lower(): i for i, ch in enumerate(C32)})
for _k in "iIlL":
    _ULID_TABLE[_k] = 1
for _k in "oO":
    _ULID_TABLE[_k] = 0
_ULID_SHIFTS = tuple(range(125, -1, -5))
_ULID_MASK = (1 << 128) - 1


def ulid26_to_16(u: str) -> bytes:
    table = _ULID_TABLE
    value = 0
    for ch in u:
        value = (value << 5) | table[ch]
    return (value & _ULID_MASK).to_bytes(16, "big")


def ulid16_to_str(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    c32 = C32
    return "".join(c32[(n >> s) & 31] for s in _ULID_SHIFTS)


def _parse_hex6(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError(f"expected hex color string, got {value!r}")
    match = HEX6.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid hex color: {value!r}")
    return bytes.fromhex(match.group(1))


def hexify(obj, key=None):
    if isinstance(obj, dict):
        return {k: hexify(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        # A lamp's colour table ("color" on pikaled2, "colors" on migrtn1) is one
        # packed RGB byte string, as the app's rgbArray format writes it.
        if key in ("color", "colors"):
            return b"".join(_parse_hex6(x) for x in obj)
        if key == "userColors":
            return [_parse_hex6(x) for x in obj]
        return [hexify(v) for v in obj]
    if isinstance(obj, str):
        if key and key.endswith("Ulid") and len(obj) == 26:
            return ulid26_to_16(obj)
        match = HEX6.fullmatch(obj)
        return bytes.fromhex(match.group(1)) if match else obj
    return obj


def _as_bytes_literal(s: str):
    if not isinstance(s, str):
        return None
    if s.startswith('b""'):
        s = 'b"' + s[3:]
    if s.startswith('b"') and s.endswith('"'):
        return ast.literal_eval(s)
    return None


def _hex(raw: bytes) -> str:
    return f"#{raw[0]:02x}{raw[1]:02x}{raw[2]:02x}"


def _decode(obj, parent=None, key=None):
    if isinstance(obj, dict):
        return {k: _decode(v, obj, k) for k, v in obj.items()}
    if isinstance(obj, list):
        if key == "userColors":
            return [
                _hex(x) if isinstance(x, (bytes, bytearray)) and len(x) >= 3 else _decode(x)
                for x in obj
            ]
        return [_decode(v, parent, None) for v in obj]
    if isinstance(obj, str):
        raw = _as_bytes_literal(obj)
        return _decode(raw, parent, key) if raw is not None else obj
    if isinstance(obj, (bytes, bytearray)):
        raw = bytes(obj)
        if key in ("color", "colors"):
            n = parent.get("colorLen") if key == "color" and isinstance(parent, dict) else None
            n = int(n) if isinstance(n, int) and not isinstance(n, bool) and n > 0 else len(raw) // 3
            n = min(n, len(raw) // 3)
            return [_hex(raw[i * 3 : i * 3 + 3]) for i in range(n)]
        if isinstance(key, str) and key.endswith("Ulid") and len(raw) == 16:
            return ulid16_to_str(raw)
        if len(raw) == 3:
            return _hex(raw)
    return obj


def decode_puffco_json(payload: dict) -> dict:
    return _decode(payload)


def first_cbor_item(raw: bytes) -> bytes:
    """The bytes of the first CBOR item in `raw`, dropping whatever trails it
    (the Peak's files keep zero padding after a shorter write)."""
    fp = io.BytesIO(raw)
    cbor2.CBORDecoder(fp).decode()
    return raw[: fp.tell()]


def first_color(decoded) -> str | None:
    if not isinstance(decoded, dict):
        return None
    lamp = decoded.get("lamp") or {}
    param = lamp.get("param") or {}
    colors = param.get("color") or param.get("colors") or decoded.get("meta", {}).get("userColors") or []
    if isinstance(colors, list) and colors:
        value = colors[0]
        if isinstance(value, str) and value.startswith("#"):
            return value
    return None
