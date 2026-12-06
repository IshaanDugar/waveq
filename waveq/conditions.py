# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Ishaan Dugar
"""Condition operands and predicates: constants, other signals, bit-selects, masks, signed compares.

An operand is a signal, optionally narrowed to a bit range (data[7:4]) and masked. Its value at a
sample is (int | None, has_x, has_z) over the selected, unmasked bits only, so data[3:0] is known
even while data[7:4] holds x. Every comparison involving an unknown value is false, except != which
is its negation (an unknown value is never equal to anything).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

FIND_OPS = ("==", "!=", "<", "<=", ">", ">=")
_CMP: dict[str, Callable[[int, int], bool]] = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}
_BITSEL_RE = re.compile(r"^(.*?)\s*\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\]$")
_DECLARED_RANGE_RE = re.compile(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*$")
# VHDL 9-state bits: l/h are weak 0/1; u, w and - are unknown like x.
_NINE_STATE = str.maketrans({"l": "0", "h": "1", "u": "x", "w": "x", "-": "x"})

Value = tuple[Any, bool, bool]  # (int | None, has_x, has_z)


def split_bit_select(name: str) -> tuple[str, int, int] | None:
    """'data[7:4]' -> ('data', 7, 4); 'data[3]' -> ('data', 3, 3); otherwise None."""
    m = _BITSEL_RE.match(name.strip())
    if not m or not m.group(1):
        return None
    hi = int(m.group(2))
    lo = int(m.group(3)) if m.group(3) is not None else hi
    return m.group(1), hi, lo


def parse_number(text: Any, *, allow_negative: bool = False) -> int:
    """Decimal, 0x-hex, 0b-/b-binary; underscores allowed. Negative decimals only when asked."""
    t = str(text).strip().lower().replace("_", "")
    neg = allow_negative and t.startswith("-")
    if neg:
        t = t[1:]
    try:
        if t.startswith("0x"):
            v = int(t[2:], 16)
        elif t.startswith("0b"):
            v = int(t[2:], 2)
        elif t.startswith("b"):
            v = int(t[1:], 2)
        else:
            v = int(t, 10)
    except ValueError:
        raise ValueError(f"value {text!r} must be x, z, decimal, 0x-hex, or 0b/b-binary") from None
    return -v if neg else v


def vector_bits(raw: str, width: int) -> str:
    """MSB-first 4-state bit string of exactly `width` chars, left-extended per IEEE 1364."""
    s = raw[1:] if raw[:1] in ("b", "B") else raw
    s = s.lower()
    if len(s) >= width:
        return s[len(s) - width:]
    pad = s[0] if s and s[0] in "xz" else "0"
    return pad * (width - len(s)) + s


@dataclass
class Operand:
    """A signal (by sampled-row index), optionally bit-selected, masked, and signed."""

    signal_id: int
    width: int  # declared width of the signal
    label: str
    lo: int = 0  # LSB offset of the selection, 0 = signal LSB
    sel_width: int = 0  # selected width (0 = whole signal)
    mask: int | None = None
    signed: bool = False
    index: int = -1  # position in the sampled signal list

    def __post_init__(self) -> None:
        if self.sel_width <= 0:
            self.sel_width = self.width
        self._cache: dict[int, Value] = {}
        self._whole = self.lo == 0 and self.sel_width == self.width and self.mask is None

    def value(self, row: Any) -> Value:
        vid = int(row["value_id"])
        hit = self._cache.get(vid)
        if hit is not None:
            return hit
        if len(self._cache) > 200000:
            self._cache.clear()
        hit = self._cache[vid] = self._compute(row)
        return hit

    def _compute(self, row: Any) -> Value:
        if self._whole and (row["int_value"] is not None or row["has_x"] or row["has_z"]):
            if row["int_value"] is None:
                return None, bool(row["has_x"]), bool(row["has_z"])
            return self._signed(int(row["int_value"])), False, False
        raw = str(row["raw_value"])
        if raw[:1] in ("r", "s"):
            return None, False, False
        bits = vector_bits(raw, self.width)
        hi_off = self.lo + self.sel_width - 1
        sel = bits[self.width - 1 - hi_off: self.width - self.lo]
        if self.mask is not None:
            m = self.mask
            sel = "".join(ch if (m >> (len(sel) - 1 - i)) & 1 else "0" for i, ch in enumerate(sel))
        sel = sel.translate(_NINE_STATE)
        has_x, has_z = "x" in sel, "z" in sel
        if has_x or has_z:
            return None, has_x, has_z
        return self._signed(int(sel, 2) if sel else 0), False, False

    def _signed(self, v: int) -> int:
        if self.signed and v >= 1 << (self.sel_width - 1):
            v -= 1 << self.sel_width
        return v

    def constant(self, text: Any) -> int:
        """Parse a constant for comparison with this operand (hex/binary is a bit pattern when signed)."""
        t = str(text).strip().lower().replace("_", "")
        v = parse_number(t, allow_negative=self.signed)
        if self.signed and not t.startswith("-") and (t.startswith(("0x", "0b", "b"))):
            v &= (1 << self.sel_width) - 1
            if v >= 1 << (self.sel_width - 1):
                v -= 1 << self.sel_width
        return v


def declared_offsets(full_path: str, width: int, hi: int, lo: int) -> tuple[int, int]:
    """Map a bit-select [hi:lo] in declared indices to (lsb_offset, sel_width) from the signal LSB."""
    if hi < lo:
        hi, lo = lo, hi
    m = _DECLARED_RANGE_RE.search(full_path)
    if m:
        left, right = int(m.group(1)), int(m.group(2))
        if abs(left - right) + 1 == width:
            if left >= right:  # [7:0] style
                if lo < right or hi > left:
                    raise ValueError(f"bit-select [{hi}:{lo}] is outside {full_path}")
                return lo - right, hi - lo + 1
            # [0:7] style: index `left` is the MSB
            if lo < left or hi > right:
                raise ValueError(f"bit-select [{hi}:{lo}] is outside {full_path}")
            return right - hi, hi - lo + 1
    if hi >= width:
        raise ValueError(f"bit-select [{hi}:{lo}] is outside a {width}-bit signal")
    return lo, hi - lo + 1


@dataclass
class Condition:
    left: Operand
    op: str
    kind: str  # "x", "z", "num", "sig"
    const: int = 0
    right: Operand | None = None
    text: str = ""

    def __post_init__(self) -> None:
        self._cache: dict[Any, bool] = {}
        self._cmp = _CMP[self.op]

    def holds(self, rows: tuple[Any, ...]) -> bool:
        lrow = rows[self.left.index]
        if self.right is None:
            key: Any = int(lrow["value_id"])
        else:
            key = (int(lrow["value_id"]), int(rows[self.right.index]["value_id"]))
        hit = self._cache.get(key)
        if hit is None:
            if len(self._cache) > 200000:
                self._cache.clear()
            hit = self._cache[key] = self._eval(rows)
        return hit

    def _eval(self, rows: tuple[Any, ...]) -> bool:
        lv, lx, lz = self.left.value(rows[self.left.index])
        if self.kind == "x":
            return lx if self.op == "==" else not lx
        if self.kind == "z":
            return lz if self.op == "==" else not lz
        if self.kind == "num":
            rv: Any = self.const
        else:
            assert self.right is not None
            rv = self.right.value(rows[self.right.index])[0]
        if lv is None or rv is None:
            return self.op == "!="
        return self._cmp(lv, rv)

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"signal": self.left.label, "op": self.op}
        if self.right is not None:
            out["other"] = self.right.label
        else:
            out["value"] = self.text
        if self.left.mask is not None:
            out["mask"] = hex(self.left.mask)
        if self.left.signed:
            out["signed"] = True
        return out

    def short(self) -> str:
        rhs = self.right.label if self.right is not None else self.text
        mask = f"&{hex(self.left.mask)}" if self.left.mask is not None else ""
        return f"{self.left.label}{mask}{self.op}{rhs}"


def parse_delay(delay: Any, default: tuple[int, int | None]) -> tuple[int, int | None]:
    """SVA-style cycle delay: 3, '3', '##3', '##[1:3]', '[1:3]', '1:3', '##[1:$]'. None hi means '$' (end of window)."""
    if delay is None or delay == "":
        return default
    if isinstance(delay, bool):
        raise ValueError(f"bad delay {delay!r}")
    if isinstance(delay, int):
        if delay < 0:
            raise ValueError("delay must be >= 0")
        return delay, delay
    t = str(delay).strip().replace(" ", "")
    if t.startswith("##"):
        t = t[2:]
    t = t.strip("[]")
    lo_s, sep, hi_s = t.partition(":")
    try:
        lo = int(lo_s)
        hi: int | None = lo if not sep else (None if hi_s == "$" else int(hi_s))
    except ValueError:
        raise ValueError(f"delay {delay!r} must look like 3, ##3, ##[1:3] or ##[1:$]") from None
    if lo < 0 or (hi is not None and hi < lo):
        raise ValueError(f"delay {delay!r} needs 0 <= min <= max")
    return lo, hi
