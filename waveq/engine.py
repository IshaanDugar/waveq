# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Ishaan Dugar
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
import json
import re
import sqlite3
import time

from .db import (
    CLOCK_EDGE_KINDS,
    EDGE_KINDS,
    BuildStats,
    build_database,
    build_metadata_database,
    cache_path_for,
    cache_status,
    connect,
    rebuild_clock_edges,
    size_class_for_bytes,
)
from .conditions import FIND_OPS, Condition, Operand, declared_offsets, parse_delay, parse_number, split_bit_select
from .db import default_cache_dir_for
from .rv32 import decode_rv32
from .formats import prepare_source
from .timeparse import Timescale, parse_radius_to_ticks, parse_time_to_ticks


# Stay well under SQLite's historical 999 bound-parameter limit.
_SQL_CHUNK = 500

FIND_SAMPLES = ("before", "at")
RENDER_FORMATS = ("text", "wavedrom", "both")
RENDER_MAX_CYCLES = 128
RENDER_MAX_SIGNALS = 32
DECODERS = {"rv32": decode_rv32}
CONFIGURE_INDEX_MODES = ("auto", "full", "metadata")
# How much a list-returning tool sends back: count only; count + stats + a few examples;
# compact columns/rows with short names; or the full per-row objects.
OUTPUT_MODES = ("count", "summary", "table", "rows")
_SUMMARY_DISTINCT_CAP = 4096
_MAX_FIND_CONDITIONS = 16
_PAIR_MAX_EVENTS = 200000


def compile_condition(op: str, value: Any, width: int) -> Callable[[sqlite3.Row], bool]:
    """Build a predicate over a values_interned row for `signal <op> value`.

    value may be x / z (matches any value containing an x / z bit), decimal, 0x-hex, or
    0b-/b-binary. Numeric comparisons never match values containing x or z.
    """
    if op not in ("==", "!="):
        raise ValueError(f"op {op!r} is not one of: ==, !=")
    text = str(value).strip().lower().replace("_", "")
    if text in ("x", "z"):
        column = "has_x" if text == "x" else "has_z"

        def test(row: sqlite3.Row) -> bool:
            return bool(row[column])
    else:
        try:
            if text.startswith("0x"):
                target = int(text[2:], 16)
            elif text.startswith("0b"):
                target = int(text[2:], 2)
            elif text.startswith("b"):
                target = int(text[1:], 2)
            else:
                target = int(text, 10)
        except ValueError:
            raise ValueError(f"value {value!r} must be x, z, decimal, 0x-hex, or 0b/b-binary") from None
        if target < 0 or target >= (1 << width):
            raise ValueError(f"value {value!r} does not fit in {width} bit(s), so the condition can never match")

        def test(row: sqlite3.Row) -> bool:
            return row["int_value"] is not None and int(row["int_value"]) == target
    if op == "!=":
        return lambda row: not test(row)
    return test


def hex_of(int_value: Any, width: int) -> str | None:
    """0x-hex for a fully known value, zero-padded to the signal width; None when x/z/non-numeric."""
    if int_value is None:
        return None
    return f"0x{int(int_value):0{max(1, (width + 3) // 4)}x}"


def _strip_range(name: str) -> str:
    """'tb.u.data [7:0]' -> 'tb.u.data' (the declared range adds nothing to a column name)."""
    return re.sub(r"\s*\[\d+:\d+\]\s*$", "", name)


def _compact_names(names: list[str]) -> tuple[str, list[str]]:
    """Strip the scope prefix shared by every name (and declared ranges): (prefix, short names).

    Aliases have no dots, so any alias in the list leaves the prefix empty and names unchanged.
    """
    prefix = ""
    if names and all("." in n for n in names):
        prefix = names[0].rsplit(".", 1)[0]
        for nm in names[1:]:
            while prefix and not nm.startswith(prefix + "."):
                prefix = prefix.rsplit(".", 1)[0] if "." in prefix else ""
    short = [_strip_range(nm[len(prefix) + 1:] if prefix else nm) for nm in names]
    if len(set(short)) != len(short):  # stripping ranges collided: keep them
        short = [nm[len(prefix) + 1:] if prefix else nm for nm in names]
    return prefix, short


def display_value(row: sqlite3.Row, width: int) -> str:
    """Compact exact value: scalars as 0/1/x/z, known vectors as 0x-hex, otherwise the raw VCD value."""
    if width > 1:
        h = hex_of(row["int_value"], width)
        if h is not None:
            return h
    return str(row["raw_value"])


def ok(status: str, summary: str, data: Any = None, *, confidence: float = 1.0, limitations: list[str] | None = None) -> dict[str, Any]:
    return {
        "ok": True,
        "status": status,
        "summary": summary,
        "data": data if data is not None else {},
        "confidence": confidence,
        "limitations": limitations or [],
    }


def fail(status: str, summary: str, data: Any = None, *, limitations: list[str] | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "status": status,
        "summary": summary,
        "data": data if data is not None else {},
        "confidence": 0.0,
        "limitations": limitations or [],
    }


@dataclass(frozen=True)
class SignalRef:
    signal_id: int
    full_path: str
    scope: str
    leaf: str
    kind: str
    width: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SignalRef":
        return cls(
            signal_id=int(row["signal_id"]),
            full_path=row["full_path"],
            scope=row["scope"],
            leaf=row["leaf"],
            kind=row["kind"],
            width=int(row["width"]),
        )


@dataclass
class _DiffSetup:
    other: sqlite3.Connection
    other_vcd: str
    a: int
    b: int
    common: list[tuple[SignalRef, int]]
    only_a: list[str]
    only_b: list[str]
    width_mismatch: list[str]
    subset_note: list[str]
    max_a: int
    max_b: int


class WaveQEngine:
    def __init__(self) -> None:
        self.con: sqlite3.Connection | None = None
        self.db_path: Path | None = None
        self.vcd_path: Path | None = None
        self.cache_dir: str | None = None
        self.timescale: Timescale | None = None
        self.meta: dict[str, str] = {}
        # Per-cache memo: resolved names and defined clocks. Reset whenever the cache is (re)opened.
        self._sig_cache: dict[str, SignalRef] = {}
        self._clock_ok: set[tuple[int, str]] = set()
        self._indexed: set[int] | None = None
        # Short names: alias (lower-case) -> full path, and the display name per signal id.
        self._aliases: dict[str, str] = {}
        self._alias_of: dict[int, str] = {}
        self._alias_table: dict[str, str] = {}
        self._default_scope: str | None = None

    def close(self) -> None:
        if self.con is not None:
            try:
                self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.con.execute("PRAGMA journal_mode=DELETE")
            except sqlite3.Error:
                pass
            self.con.close()
        self.con = None
        self.db_path = None
        self.vcd_path = None
        self.cache_dir = None
        self.timescale = None
        self.meta = {}
        self._sig_cache = {}
        self._clock_ok = set()
        self._indexed = None
        self._aliases = {}
        self._alias_of = {}
        self._alias_table = {}
        self._default_scope = None

    def _open_cache(self, db_path: Path, vcd_path: str, cache_dir: str | None = None) -> None:
        self.close()
        self.con = connect(db_path, readonly=False)
        self.db_path = db_path
        self.vcd_path = Path(vcd_path).expanduser().resolve()
        self.cache_dir = cache_dir
        self.meta = {r["key"]: r["value"] for r in self.con.execute("SELECT key, value FROM meta")}
        if self.meta.get("ready_metadata") == "1":
            self.timescale = Timescale(int(self.meta["timescale_number"]), self.meta["timescale_unit"])
        if self.meta.get("index_subset") == "1":
            self._indexed = {int(r[0]) for r in self.con.execute("SELECT signal_id FROM indexed_signals")}
        self._default_scope = self.meta.get("default_scope") or None
        self._load_aliases()

    def _load_aliases(self) -> None:
        con = self.require()
        self._aliases, self._alias_of, self._alias_table = {}, {}, {}
        has_table = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='aliases'").fetchone()
        if not has_table:
            return
        for r in con.execute("SELECT a.alias, a.full_path, s.signal_id FROM aliases a JOIN signals s ON s.full_path=a.full_path ORDER BY a.alias"):
            self._aliases[r["alias"].lower()] = r["full_path"]
            self._alias_table[r["alias"]] = r["full_path"]
            self._alias_of.setdefault(int(r["signal_id"]), r["alias"])

    def _name(self, sig: SignalRef) -> str:
        """How answers name a signal: its alias when one is defined, else its full path."""
        return self._alias_of.get(sig.signal_id, sig.full_path)

    def _ready_levels(self) -> list[str]:
        return [level for level in ("metadata", "changes", "runs", "edges") if self.meta.get(f"ready_{level}") == "1"]

    def _query_ready(self) -> bool:
        levels = self._ready_levels()
        return "changes" in levels or "runs" in levels or "edges" in levels

    def _index_required(self, level: str) -> dict[str, Any] | None:
        self.require()
        if self.meta.get(f"ready_{level}") == "1":
            return None
        return fail(
            "index_required",
            f"{level} index is not ready; call build_index with level='{level}' or 'full'",
            {
                "required_level": level,
                "ready_levels": self._ready_levels(),
                "recommended_next_tool": "build_index",
                "recommended_build_level": level,
            },
        )

    def _size_data(self, path: Path | None = None) -> dict[str, Any]:
        p = path or self.vcd_path
        size = p.stat().st_size if p and p.exists() else 0
        return {"vcd_size_mb": round(size / (1024 * 1024), 3), "size_class": size_class_for_bytes(size)}

    def configure(
        self,
        vcd_path: str,
        cache_dir: str | None = None,
        rebuild: bool = False,
        index: str = "auto",
        signals: list[str] | None = None,
        start: str | int | None = None,
        end: str | int | None = None,
    ) -> dict[str, Any]:
        """Open (or build) the cache for a VCD.

        index="auto" fully indexes small files and does metadata only for larger ones; "full" always
        leaves the cache query-ready in one call; "metadata" never parses the dump body.
        signals / start / end make it query-ready for just those signals / that time window.
        """
        started = time.perf_counter()
        try:
            if index not in CONFIGURE_INDEX_MODES:
                return fail("bad_index_mode", f"index must be one of: {', '.join(CONFIGURE_INDEX_MODES)}", {"allowed": list(CONFIGURE_INDEX_MODES)})
            if signals or start is not None or end is not None:
                head = self.configure(vcd_path, cache_dir, rebuild, "metadata")
                if not head.get("ok"):
                    return head
                built = self.build_index(None, cache_dir, "full", signals, rebuild, start, end)
                if not built.get("ok"):
                    return built
                built["data"]["configure_seconds"] = time.perf_counter() - started
                return ok("ok", f"Loaded {self.vcd_path.name if self.vcd_path else vcd_path}: {built['data']['indexed_signal_count']} indexed signal(s), {built['data']['counts']['changes']} changes", built["data"])
            vcd_path, converted = self._prepare(vcd_path, cache_dir)
            source = Path(vcd_path).expanduser().resolve()
            size_class = size_class_for_bytes(source.stat().st_size)
            prior = cache_status(source, cache_dir)
            want_full = index == "full" or (index == "auto" and size_class == "small")
            prior_ready = prior.get("ready_levels", [])
            prior_partial = prior.get("metadata", {}).get("index_subset") == "1" or prior.get("metadata", {}).get("index_window") == "1"
            if not rebuild and prior.get("cache_valid") and "metadata" in prior_ready and (
                not want_full or (all(level in prior_ready for level in ("changes", "runs", "edges")) and not (index == "full" and prior_partial))
            ):
                stats = BuildStats(
                    db_path=cache_path_for(source, cache_dir),
                    signal_count=int(prior.get("metadata", {}).get("signal_count", 0)),
                    change_count=int(prior.get("metadata", {}).get("change_count", 0)),
                    run_count=int(prior.get("metadata", {}).get("run_count", 0)),
                    edge_count=int(prior.get("metadata", {}).get("edge_count", 0)),
                    min_tick=int(prior.get("metadata", {}).get("min_tick", 0)),
                    max_tick=int(prior.get("metadata", {}).get("max_tick", 0)),
                    build_seconds=0.0,
                    source_size_bytes=source.stat().st_size,
                    size_class=size_class,
                    built_level="metadata",
                    reused=True,
                )
            elif want_full:
                self.close()
                stats = build_database(vcd_path, cache_dir, rebuild=rebuild, level="full")
            else:
                self.close()
                stats = build_metadata_database(vcd_path, cache_dir, rebuild=True)
            self._open_cache(stats.db_path, vcd_path, cache_dir)
            elapsed = time.perf_counter() - started
            data = self._info_data()
            data["db_path"] = str(stats.db_path)
            data["build_seconds"] = stats.build_seconds
            data["configure_seconds"] = elapsed
            data["status"] = self.meta.get("build_state", "unknown")
            data["size_class"] = stats.size_class
            data["vcd_size_mb"] = round(stats.source_size_bytes / (1024 * 1024), 3)
            data["query_ready"] = self._query_ready()
            data["index_levels_ready"] = self._ready_levels()
            data["cache_reused"] = stats.reused
            if converted:
                data.update(converted)
            data["recommended_next_tool"] = None if data["query_ready"] else "build_index"
            data["recommended_build_level"] = None if data["query_ready"] else "full"
            summary = (
                f"Configured {self.vcd_path.name} metadata; indexes are not query-ready"
                if not data["query_ready"]
                else f"Loaded {self.vcd_path.name}: {stats.signal_count} signals, {stats.change_count} changes"
            )
            return ok("ok", summary, data)
        except Exception as exc:
            return fail("configure_failed", str(exc))

    @staticmethod
    def _prepare(path: str, cache_dir: str | None) -> tuple[str, dict[str, str] | None]:
        """Native files pass through; .fst/.lxt/.lxt2/.vzt are converted to VCD in the cache directory."""
        root = Path(cache_dir).expanduser().resolve() if cache_dir else default_cache_dir_for(path)
        out, info = prepare_source(path, root)
        return str(out), info

    def index_status(self, vcd_path: str | None = None, cache_dir: str | None = None) -> dict[str, Any]:
        try:
            if vcd_path:
                vcd_path = self._prepare(vcd_path, cache_dir if cache_dir is not None else self.cache_dir)[0]
            target = Path(vcd_path).expanduser().resolve() if vcd_path else self.vcd_path
            if target is None:
                return fail("not_configured", "no waveform configured and no vcd_path supplied")
            status = cache_status(target, cache_dir if cache_dir is not None else self.cache_dir)
            return ok(str(status["status"]), f"Cache status is {status['status']}", status)
        except Exception as exc:
            return fail("index_status_failed", str(exc))

    def build_index(
        self,
        vcd_path: str | None = None,
        cache_dir: str | None = None,
        level: str = "full",
        signals: list[str] | None = None,
        rebuild: bool = False,
        start: str | int | None = None,
        end: str | int | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            if vcd_path:
                vcd_path = str(self._prepare(vcd_path, cache_dir if cache_dir is not None else self.cache_dir)[0])
            target = str(Path(vcd_path).expanduser().resolve()) if vcd_path else (str(self.vcd_path) if self.vcd_path else None)
            use_cache_dir = cache_dir if cache_dir is not None else self.cache_dir
            if target is None:
                return fail("not_configured", "no waveform configured and no vcd_path supplied")
            subset: list[str] | None = None
            window: tuple[int | None, int | None] | None = None
            if signals or start is not None or end is not None:
                # Names and times resolve against the header (metadata), exactly as queries resolve them.
                if self.vcd_path is None or str(self.vcd_path) != target or self.meta.get("ready_metadata") != "1":
                    meta_stats = build_metadata_database(target, use_cache_dir)
                    self._open_cache(meta_stats.db_path, target, use_cache_dir)
            if start is not None or end is not None:
                ts = self._timescale()
                window = (
                    parse_time_to_ticks(start, ts) if start is not None else None,
                    parse_time_to_ticks(end, ts) if end is not None else None,
                )
            if signals:
                errors = []
                subset = []
                for name in signals:
                    sig = self.get_signal(str(name), require_indexed=False)
                    if isinstance(sig, dict):
                        errors.append({"signal": name, "status": sig.get("status"), "summary": sig.get("summary"), "data": sig.get("data")})
                    else:
                        subset.append(sig.full_path)
                if errors:
                    return fail("bad_signals", "One or more signals to index could not be resolved", {"errors": errors})
            self.close()
            stats = build_database(target, use_cache_dir, rebuild=rebuild, level=level, signals=subset, window=window)
            self._open_cache(stats.db_path, target, use_cache_dir)
            data = self._info_data()
            data.update({
                "db_path": str(stats.db_path),
                "requested_level": level,
                "built_level": stats.built_level,
                "elapsed_seconds": time.perf_counter() - started,
                "build_seconds": stats.build_seconds,
                "cache_reused": stats.reused,
                "index_levels_ready": self._ready_levels(),
                "query_ready": self._query_ready(),
                "index_subset": stats.indexed_signals is not None,
                "indexed_signal_count": stats.indexed_signals if stats.indexed_signals is not None else stats.signal_count,
                "index_window": self._window_info(),
                "counts": {
                    "signals": stats.signal_count,
                    "changes": stats.change_count,
                    "runs": stats.run_count,
                    "edges": stats.edge_count,
                },
            })
            return ok("ok", f"Built {level} index for {Path(target).name}", data)
        except Exception as exc:
            return fail("build_index_failed", str(exc))

    def require(self) -> sqlite3.Connection:
        if self.con is None:
            raise RuntimeError("no waveform configured; call configure_waveform first")
        return self.con

    def _timescale(self) -> Timescale:
        if self.timescale is None:
            raise RuntimeError("no waveform configured; call configure_waveform first")
        return self.timescale

    def parse_tick(self, value: str | int) -> int:
        return parse_time_to_ticks(value, self._timescale())

    def format_tick(self, tick: int) -> str:
        return self._timescale().format_tick(tick)

    def _info_data(self) -> dict[str, Any]:
        size_data = self._size_data()
        return {
            "source_path": self.meta.get("source_path"),
            "timescale": f"{self.meta.get('timescale_number')}{self.meta.get('timescale_unit')}",
            "signal_count": int(self.meta.get("signal_count", 0)),
            "change_count": int(self.meta.get("change_count", 0)),
            "run_count": int(self.meta.get("run_count", 0)),
            "edge_count": int(self.meta.get("edge_count", 0)),
            "min_tick": int(self.meta.get("min_tick", 0)),
            "max_tick": int(self.meta.get("max_tick", 0)),
            "min_time": self.format_tick(int(self.meta.get("min_tick", 0))) if self.timescale else None,
            "max_time": self.format_tick(int(self.meta.get("max_tick", 0))) if self.timescale else None,
            "build_state": self.meta.get("build_state", "unknown"),
            "index_window": self._window_info(),
            "index_subset": self._indexed is not None,
            "indexed_signal_count": len(self._indexed) if self._indexed is not None else int(self.meta.get("signal_count", 0)),
            "index_levels_ready": self._ready_levels(),
            "query_ready": self._query_ready(),
            "default_scope": self._default_scope,
            "aliases": dict(self._alias_table),
            **size_data,
        }

    def _window_info(self) -> dict[str, Any] | None:
        if self.meta.get("index_window") != "1" or self.timescale is None:
            return None
        lo, hi = self._lo(), int(self.meta.get("max_tick", 0))
        return {
            "start_time": self.format_tick(lo),
            "end_time": self.format_tick(hi),
            "stopped_early": self.meta.get("index_stopped_early") == "1",
            "note": "only this span is indexed; cycle indices count from the first clock edge inside it",
        }

    def info(self) -> dict[str, Any]:
        try:
            self.require()
            data = self._info_data()
            data["db_path"] = str(self.db_path) if self.db_path else None
            return ok("ok", "Waveform is configured", data)
        except Exception as exc:
            return fail("not_configured", str(exc))

    def resolve_signals(self, query: str, scope_hint: str | None = None, limit: int = 10, compact: bool = False) -> dict[str, Any]:
        try:
            con = self.require()
            q = (query or "").strip().lower()
            if not q:
                return fail("bad_query", "query must be non-empty")
            limit = max(1, min(int(limit), 100))
            scope_lc = (scope_hint or "").strip().lower()
            tokens = [t for t in q.replace("/", ".").replace("_", " ").replace(".", " ").split() if t]
            candidates: dict[int, tuple[float, str, sqlite3.Row]] = {}

            def add_rows(rows: Iterable[sqlite3.Row], base: float, reason: str) -> None:
                for r in rows:
                    score = base
                    full = r["full_path_lc"]
                    leaf = r["leaf_lc"]
                    scope = r["scope_lc"]
                    if scope_lc and scope_lc in scope:
                        score += 10
                    if all(tok in full for tok in tokens):
                        score += 8
                    if q == full:
                        score += 40
                    elif q == leaf:
                        score += 30
                    elif scope and q == f"{scope}.{leaf}":
                        score += 30
                    elif full.endswith("." + q):
                        score += 22
                    prev = candidates.get(int(r["signal_id"]))
                    if prev is None or score > prev[0]:
                        candidates[int(r["signal_id"])] = (score, reason, r)

            like = f"%{q}%"
            add_rows(
                con.execute(
                    "SELECT * FROM signals WHERE full_path_lc=? OR leaf_lc=? LIMIT 200",
                    (q, q),
                ),
                80,
                "exact full-path or leaf match",
            )
            add_rows(
                con.execute(
                    "SELECT * FROM signals WHERE full_path_lc LIKE ? OR leaf_lc LIKE ? LIMIT 500",
                    (like, like),
                ),
                45,
                "substring match",
            )
            if tokens:
                where = " AND ".join(["full_path_lc LIKE ?" for _ in tokens])
                args = [f"%{tok}%" for tok in tokens]
                add_rows(
                    con.execute(f"SELECT * FROM signals WHERE {where} LIMIT 500", args),
                    55,
                    "all query tokens appear in full path",
                )
            ranked = sorted(candidates.values(), key=lambda x: (-x[0], x[2]["full_path"]))[:limit]
            matches = [
                {
                    "signal_id": int(r["signal_id"]),
                    "full_path": r["full_path"],
                    "scope": r["scope"],
                    "leaf": r["leaf"],
                    "kind": r["kind"],
                    "width": int(r["width"]),
                    "score": round(min(score / 120.0, 1.0), 3),
                    "reason": reason,
                    "indexed": self._indexed is None or int(r["signal_id"]) in self._indexed,
                }
                for score, reason, r in ranked
            ]
            if not matches:
                return fail("not_found", f"No signal matched {query!r}.{self._array_hint(query)}", {"query": query})
            if compact:
                # One line per candidate: enough to pick a name, a fraction of the tokens.
                lines = [
                    f"{m['leaf']} | {m['width']} | {m['full_path']}" + ("" if m["indexed"] else " | not indexed")
                    for m in matches
                ]
                return ok("ok", f"Found {len(matches)} candidate signal(s)", {"query": query, "format": "leaf | width | full_path", "matches": lines})
            return ok("ok", f"Found {len(matches)} candidate signal(s)", {"query": query, "matches": matches})
        except Exception as exc:
            return fail("resolve_failed", str(exc))

    def define_alias(self, aliases: dict[str, str | None], replace: bool = False) -> dict[str, Any]:
        """Give signals short names. Aliases resolve before any other lookup and name the signal in answers.

        Stored in the cache, so they survive index rebuilds. A null/empty target removes that alias;
        replace=True drops every existing alias first.
        """
        try:
            con = self.require()
            if not isinstance(aliases, dict):
                return fail("bad_query", "aliases must be an object of {alias: signal}")
            errors = []
            resolved: dict[str, str | None] = {}
            for alias, target in aliases.items():
                name = str(alias).strip()
                if not name or any(ch in name for ch in " .[]"):
                    errors.append({"alias": alias, "status": "bad_alias", "summary": "aliases are single words without spaces, dots or brackets"})
                    continue
                if target is None or str(target).strip() == "":
                    resolved[name] = None
                    continue
                sig = self._lookup_signal_no_alias(str(target))
                if isinstance(sig, dict):
                    errors.append({"alias": alias, "signal": target, "status": sig.get("status"), "summary": sig.get("summary"), "data": sig.get("data")})
                else:
                    resolved[name] = sig.full_path
            if errors:
                return fail("bad_alias", "One or more aliases could not be defined", {"errors": errors})
            con.execute("CREATE TABLE IF NOT EXISTS aliases (alias TEXT PRIMARY KEY, full_path TEXT NOT NULL)")
            if replace:
                con.execute("DELETE FROM aliases")
            for name, full in resolved.items():
                con.execute("DELETE FROM aliases WHERE lower(alias)=?", (name.lower(),))
                if full is not None:
                    con.execute("INSERT INTO aliases(alias, full_path) VALUES(?, ?)", (name, full))
            con.commit()
            self._load_aliases()
            self._sig_cache = {}
            table = {r["alias"]: r["full_path"] for r in con.execute("SELECT alias, full_path FROM aliases ORDER BY alias")}
            return ok("ok", f"{len(table)} alias(es) defined", {"aliases": table, "default_scope": self._default_scope})
        except Exception as exc:
            return fail("define_alias_failed", str(exc))

    def set_scope(self, scope: str | None) -> dict[str, Any]:
        """Resolve bare names inside this scope first (clk -> <scope>.clk). Empty clears it."""
        try:
            con = self.require()
            q = (scope or "").strip().strip(".")
            if q:
                scopes = sorted({s for s, _ in self._scope_rows() for s in self._ancestors(s)})
                exact = [s for s in scopes if s.lower() == q.lower()]
                hits = exact or [s for s in scopes if s.lower().endswith("." + q.lower())]
                if not hits:
                    return fail("scope_not_found", f"No scope matched {scope!r}; call list_scopes to browse the hierarchy", {"scope": scope})
                if len(hits) > 1:
                    return fail("ambiguous_scope", f"Scope {scope!r} matches {len(hits)} scopes; give more of the path", {"candidates": hits[:20]})
                q = hits[0]
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('default_scope', ?)", (q,))
            con.commit()
            self.meta["default_scope"] = q
            self._default_scope = q or None
            self._sig_cache = {}
            summary = f"Bare names now resolve inside {q} first" if q else "Default scope cleared"
            return ok("ok", summary, {"default_scope": self._default_scope, "aliases": dict(self._alias_table)})
        except Exception as exc:
            return fail("set_scope_failed", str(exc))

    @staticmethod
    def _ancestors(scope: str) -> list[str]:
        parts = scope.split(".")
        return [".".join(parts[:k]) for k in range(1, len(parts) + 1)]

    def _lookup_signal_no_alias(self, name: str) -> SignalRef | dict[str, Any]:
        saved = self._aliases
        self._aliases = {}
        try:
            return self._lookup_signal(name)
        finally:
            self._aliases = saved

    def _get_signal_exact_rows(self, name: str) -> list[sqlite3.Row]:
        con = self.require()
        q = name.strip().lower()
        # scope + leaf lets "tb.u_apb.paddr" find the vector "tb.u_apb.paddr [7:0]".
        scope_q, _, leaf_q = q.rpartition(".")
        rows = list(con.execute(
            "SELECT * FROM signals WHERE full_path_lc=? OR leaf_lc=? OR (scope_lc=? AND leaf_lc=?) ORDER BY full_path",
            (q, q, scope_q, leaf_q),
        ))
        if not rows and "[" in q:
            # Tolerate range spacing differences: "data[7:0]" vs "data [7:0]". Fallback only (full scan).
            rows = list(con.execute(
                "SELECT * FROM signals WHERE REPLACE(full_path_lc, ' ', '')=? ORDER BY full_path",
                (q.replace(" ", ""),),
            ))
        return rows

    def get_signal(self, name: str, *, require_indexed: bool = True) -> SignalRef | dict[str, Any]:
        """Resolve a name to one signal. With a subset index, a signal outside it fails with
        signal_not_indexed instead of reading as a signal that never changed."""
        key = name.strip()  # case-sensitive: Verilog names tb.sig and tb.SIG are different signals
        sig = self._sig_cache.get(key)
        if sig is None:
            sig = self._lookup_signal(name)
            if isinstance(sig, dict):
                return sig
            self._sig_cache[key] = sig
        if require_indexed and self._indexed is not None and sig.signal_id not in self._indexed:
            return fail(
                "signal_not_indexed",
                f"{sig.full_path} is not in this cache's signal subset; call build_index with it in signals (the subset grows) or without signals for all",
                {"signal": sig.full_path, "indexed_signal_count": len(self._indexed), "recommended_next_tool": "build_index"},
            )
        return sig

    def _only_indexed(self, sigs: list[SignalRef]) -> tuple[list[SignalRef], list[str]]:
        """Drop signals outside a subset index; return the kept ones and a limitation line (if any)."""
        if self._indexed is None:
            return sigs, []
        kept = [s for s in sigs if s.signal_id in self._indexed]
        skipped = len(sigs) - len(kept)
        note = [f"{skipped} signal(s) in range are not in this cache's signal subset and were not checked"] if skipped else []
        return kept, note

    def _lookup_signal(self, name: str) -> SignalRef | dict[str, Any]:
        target = self._aliases.get(name.strip().lower())
        if target is not None:
            row = self.require().execute("SELECT * FROM signals WHERE full_path=?", (target,)).fetchone()
            if row:
                return SignalRef.from_row(row)
        if self._default_scope and not name.strip().lower().startswith(self._default_scope.lower() + "."):
            scoped = self._get_signal_exact_rows(f"{self._default_scope}.{name.strip()}")
            if len(scoped) == 1:
                return SignalRef.from_row(scoped[0])
        rows = self._get_signal_exact_rows(name)
        if len(rows) == 1:
            return SignalRef.from_row(rows[0])
        if len(rows) > 1:
            exact_case = [r for r in rows if r["full_path"] == name.strip() or f"{r['scope']}.{r['leaf']}" == name.strip()]
            if len(exact_case) == 1:
                return SignalRef.from_row(exact_case[0])
            q = name.strip().lower()
            exact_full = [r for r in rows if r["full_path_lc"] == q]
            if len(exact_full) == 1:
                return SignalRef.from_row(exact_full[0])
            scoped_leaf = [r for r in rows if f"{r['scope_lc']}.{r['leaf_lc']}" == q]
            if len(scoped_leaf) == 1:
                return SignalRef.from_row(scoped_leaf[0])
            return fail(
                "ambiguous_signal",
                f"Signal name {name!r} is ambiguous; use a full path",
                {"candidates": [{"full_path": r["full_path"], "width": int(r["width"])} for r in rows[:20]]},
            )
        resolved = self.resolve_signals(name, limit=5)
        if not resolved.get("ok"):
            return resolved
        matches = resolved["data"]["matches"]
        if matches and matches[0]["score"] >= 0.95:
            row = self.require().execute("SELECT * FROM signals WHERE signal_id=?", (matches[0]["signal_id"],)).fetchone()
            if row:
                return SignalRef.from_row(row)
        return fail("not_found", f"No exact signal matched {name!r}; call resolve_signals first", {"matches": matches})

    @staticmethod
    def _array_hint(name: str) -> str:
        return (
            " Unpacked arrays (mem[3], acc[k]) are often not dumped at all (xsim VCD omits them);"
            " add debug wires for the elements or dump in a format that keeps arrays."
        ) if "[" in name else ""

    def _check_tick_range(self, tick: int) -> dict[str, Any] | None:
        max_tick = int(self.meta.get("max_tick", 0))
        min_tick = self._lo()
        if tick < min_tick or tick > max_tick:
            return fail(
                "time_out_of_range",
                f"time {self.format_tick(tick)} is outside waveform range {self.format_tick(min_tick)}..{self.format_tick(max_tick)}",
                {"tick": tick, "min_tick": min_tick, "max_tick": max_tick},
            )
        return None

    def _check_window(self, a: int, b: int) -> dict[str, Any] | None:
        if b < a:
            return fail("bad_range", "end must be >= start")
        return self._check_tick_range(a) or self._check_tick_range(b)

    def _check_edge_kind(self, kind: str, allowed: tuple[str, ...]) -> dict[str, Any] | None:
        if kind in allowed:
            return None
        return fail("bad_edge_kind", f"edge kind {kind!r} is not one of: {', '.join(allowed)}", {"allowed": list(allowed)})

    def _clock_cycle_count(self, sig: SignalRef, edge: str) -> int:
        return int(self.require().execute(
            "SELECT COUNT(*) FROM clock_edges WHERE clock_signal_id=? AND edge_kind=?", (sig.signal_id, edge)
        ).fetchone()[0])

    def _require_clock(self, clock: str, edge: str) -> SignalRef | dict[str, Any]:
        bad = self._check_edge_kind(edge, CLOCK_EDGE_KINDS)
        if bad:
            return bad
        sig = self.get_signal(clock)
        if isinstance(sig, dict):
            return sig
        if (sig.signal_id, edge) in self._clock_ok:
            return sig
        if self.require().execute(
            "SELECT 1 FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? LIMIT 1", (sig.signal_id, edge)
        ).fetchone() is None:
            return fail("clock_not_defined", f"{sig.full_path} has no {edge}-edge cycle index; call define_clock first", {"clock": sig.full_path, "edge": edge})
        self._clock_ok.add((sig.signal_id, edge))
        return sig

    def value_at(self, signal: str, time_value: str | int) -> dict[str, Any]:
        try:
            need = self._index_required("runs")
            if need:
                return need
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            tick = self.parse_tick(time_value)
            bad = self._check_tick_range(tick)
            if bad:
                return bad
            row = self._held_rows([sig.signal_id], tick).get(sig.signal_id)
            if not row:
                return fail("not_found", f"No value recorded for {sig.full_path} at {self.format_tick(tick)}")
            data = {"tick": tick, "time": self.format_tick(tick), **self._value_data(sig, row)}
            return ok("ok", f"{self._name(sig)}={data['value']} at {data['time']}", data)
        except Exception as exc:
            return fail("value_at_failed", str(exc))

    def _held_rows(self, signal_ids: Iterable[int], tick: int) -> dict[int, sqlite3.Row]:
        """Held value for many signals at one tick, one indexed seek per signal in a single query."""
        ids = list(dict.fromkeys(signal_ids))
        out: dict[int, sqlite3.Row] = {}
        con = self.require()
        for i in range(0, len(ids), _SQL_CHUNK):
            chunk = ids[i:i + _SQL_CHUNK]
            rows = con.execute(
                f"""
                SELECT s.signal_id, r.value_id, v.raw_value, v.has_x, v.has_z, v.int_value, r.start_tick, r.end_tick
                FROM signals s
                JOIN signal_runs r ON r.signal_id=s.signal_id AND r.start_tick=(
                    SELECT start_tick FROM signal_runs
                    WHERE signal_id=s.signal_id AND start_tick<=? ORDER BY start_tick DESC LIMIT 1)
                JOIN values_interned v ON v.value_id=r.value_id
                WHERE s.signal_id IN ({",".join("?" * len(chunk))}) AND r.end_tick>?
                """,
                (tick, *chunk, tick),
            )
            out.update((int(r["signal_id"]), r) for r in rows)
        return out

    def _value_data(self, sig: SignalRef, row: sqlite3.Row) -> dict[str, Any]:
        # One exact form per fact: value is 0/1/x/z, 0x-hex for a known vector, else the raw VCD text
        # (bits with x/z, strings, reals); int_value is the decimal of a known vector.
        out: dict[str, Any] = {"signal": self._name(sig), "value": display_value(row, sig.width)}
        if sig.width > 1 and row["int_value"] is not None:
            out["int_value"] = row["int_value"]
        out.update({
            "has_x": bool(row["has_x"]),
            "has_z": bool(row["has_z"]),
            "held_from_time": self.format_tick(int(row["start_tick"])),
            "held_until_time_exclusive": self.format_tick(int(row["end_tick"])),
        })
        return out

    def values_at(self, signals: list[str], time_value: str | int) -> dict[str, Any]:
        try:
            need = self._index_required("runs")
            if need:
                return need
            if not signals:
                return fail("bad_query", "signals must be non-empty")
            tick = self.parse_tick(time_value)
            bad = self._check_tick_range(tick)
            if bad:
                return bad
            values = []
            errors = []
            resolved: list[tuple[str, SignalRef]] = []
            for name in signals:
                sig = self.get_signal(name)
                if isinstance(sig, dict):
                    errors.append({"signal": name, "status": sig.get("status"), "summary": sig.get("summary"), "data": sig.get("data")})
                else:
                    resolved.append((name, sig))
            held = self._held_rows((sig.signal_id for _, sig in resolved), tick)
            for name, sig in resolved:
                row = held.get(sig.signal_id)
                if row is None:
                    errors.append({"signal": name, "status": "not_found", "summary": f"No value recorded for {sig.full_path} at {self.format_tick(tick)}", "data": {}})
                else:
                    values.append(self._value_data(sig, row))
            if errors:
                return fail("partial_failure", "One or more signal lookups failed", {"tick": tick, "time": self.format_tick(tick), "values": values, "errors": errors})
            return ok("ok", f"Read {len(values)} signal value(s) at {self.format_tick(tick)}", {"tick": tick, "time": self.format_tick(tick), "values": values})
        except Exception as exc:
            return fail("values_at_failed", str(exc))

    def changes(self, signal: str, start: str | int, end: str | int, limit: int = 200, mode: str = "rows") -> dict[str, Any]:
        try:
            need = self._index_required("changes")
            if need:
                return need
            if mode not in OUTPUT_MODES:
                return fail("bad_mode", f"mode must be one of: {', '.join(OUTPUT_MODES)}", {"allowed": list(OUTPUT_MODES)})
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            a = self.parse_tick(start)
            b = self.parse_tick(end)
            bad = self._check_window(a, b)
            if bad:
                return bad
            limit = max(1, min(int(limit), 10000))
            if mode in ("count", "summary"):
                return self._changes_summary(sig, a, b, mode)
            rows = list(self.require().execute(
                """
                SELECT c.tick, c.ordinal, v.raw_value, v.has_x, v.has_z, v.int_value
                FROM changes c JOIN values_interned v ON v.value_id=c.value_id
                WHERE c.signal_id=? AND c.tick BETWEEN ? AND ?
                ORDER BY c.tick, c.ordinal LIMIT ?
                """,
                (sig.signal_id, a, b, limit + 1),
            ))
            truncated = len(rows) > limit
            rows = rows[:limit]
            if mode == "table":
                data = {
                    "signal": self._name(sig),
                    "start_time": self.format_tick(a),
                    "end_time": self.format_tick(b),
                    "change_count": len(rows),
                    "truncated": truncated,
                    "columns": ["time", "value"],
                    "rows": [[self.format_tick(int(r["tick"])), display_value(r, sig.width)] for r in rows],
                }
                return ok("ok", f"Found {len(rows)} change(s) for {self._name(sig)}", data, limitations=["result truncated"] if truncated else [])
            data = {
                "signal": self._name(sig),
                "start_tick": a,
                "end_tick": b,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "truncated": truncated,
                "changes": [
                    {
                        "tick": int(r["tick"]),
                        "time": self.format_tick(int(r["tick"])),
                        "value": r["raw_value"],
                        "int_value": r["int_value"],
                        "has_x": bool(r["has_x"]),
                        "has_z": bool(r["has_z"]),
                    }
                    for r in rows
                ],
            }
            return ok("ok", f"Found {len(rows)} change(s) for {self._name(sig)}", data, limitations=["result truncated"] if truncated else [])
        except Exception as exc:
            return fail("changes_failed", str(exc))

    def _changes_summary(self, sig: SignalRef, a: int, b: int, mode: str) -> dict[str, Any]:
        con = self.require()
        n, first, last = con.execute(
            "SELECT COUNT(*), MIN(tick), MAX(tick) FROM changes WHERE signal_id=? AND tick BETWEEN ? AND ?", (sig.signal_id, a, b)
        ).fetchone()
        data: dict[str, Any] = {
            "signal": self._name(sig),
            "start_time": self.format_tick(a),
            "end_time": self.format_tick(b),
            "change_count": int(n),
            "first_change_time": self.format_tick(int(first)) if first is not None else None,
            "last_change_time": self.format_tick(int(last)) if last is not None else None,
        }
        if mode == "summary" and n:
            top = list(con.execute(
                """
                SELECT v.raw_value, v.int_value, COUNT(*) AS c FROM changes c JOIN values_interned v ON v.value_id=c.value_id
                WHERE c.signal_id=? AND c.tick BETWEEN ? AND ? GROUP BY c.value_id ORDER BY c DESC LIMIT 3
                """,
                (sig.signal_id, a, b),
            ))
            data["distinct_values"] = int(con.execute(
                "SELECT COUNT(DISTINCT value_id) FROM changes WHERE signal_id=? AND tick BETWEEN ? AND ?", (sig.signal_id, a, b)
            ).fetchone()[0])
            data["top_values"] = [[display_value(r, sig.width), int(r["c"])] for r in top]
            ex = con.execute(
                """
                SELECT c.tick, v.raw_value, v.int_value FROM changes c JOIN values_interned v ON v.value_id=c.value_id
                WHERE c.signal_id=? AND c.tick BETWEEN ? AND ? ORDER BY c.tick, c.ordinal LIMIT 3
                """,
                (sig.signal_id, a, b),
            )
            data["examples"] = {"columns": ["time", "value"], "rows": [[self.format_tick(int(r["tick"])), display_value(r, sig.width)] for r in ex]}
        return ok("ok", f"{self._name(sig)} changed {n} time(s) between {self.format_tick(a)} and {self.format_tick(b)}", data)

    def changes_many(self, signals: list[str], start: str | int, end: str | int, limit_per_signal: int = 200, mode: str = "rows") -> dict[str, Any]:
        if not signals:
            return fail("bad_query", "signals must be non-empty")
        out = []
        errors = []
        for s in signals:
            r = self.changes(s, start, end, limit_per_signal, mode)
            if r.get("ok"):
                out.append(r["data"])
            else:
                errors.append({"signal": s, "status": r.get("status"), "summary": r.get("summary"), "data": r.get("data")})
        if errors:
            return fail("partial_failure", "One or more signal change queries failed", {"results": out, "errors": errors})
        return ok("ok", f"Queried changes for {len(out)} signal(s)", {"results": out})

    def edges(self, signal: str, kind: str | None = None, start: str | int | None = None, end: str | int | None = None, limit: int = 200, mode: str = "rows") -> dict[str, Any]:
        try:
            need = self._index_required("edges")
            if need:
                return need
            if mode not in OUTPUT_MODES:
                return fail("bad_mode", f"mode must be one of: {', '.join(OUTPUT_MODES)}", {"allowed": list(OUTPUT_MODES)})
            if kind:
                bad = self._check_edge_kind(kind, EDGE_KINDS)
                if bad:
                    return bad
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            a = self.parse_tick(start) if start is not None else self._lo()
            b = self.parse_tick(end) if end is not None else int(self.meta.get("max_tick", 0))
            bad = self._check_window(a, b)
            if bad:
                return bad
            limit = max(1, min(int(limit), 10000))
            args: list[Any] = [sig.signal_id, a, b]
            where = "e.signal_id=? AND e.tick BETWEEN ? AND ?"
            if kind:
                where += " AND e.edge_kind=?"
                args.append(kind)
            if mode in ("count", "summary"):
                per_kind = {
                    r[0]: {"count": int(r[1]), "first_time": self.format_tick(int(r[2])), "last_time": self.format_tick(int(r[3]))}
                    for r in self.require().execute(
                        f"SELECT e.edge_kind, COUNT(*), MIN(e.tick), MAX(e.tick) FROM signal_edges e WHERE {where} GROUP BY e.edge_kind ORDER BY 2 DESC", args
                    )
                }
                total = sum(v["count"] for v in per_kind.values())
                data = {"signal": self._name(sig), "kind": kind, "start_time": self.format_tick(a), "end_time": self.format_tick(b), "edge_count": total}
                data["by_kind"] = per_kind if mode == "summary" else {k: v["count"] for k, v in per_kind.items()}
                return ok("ok", f"{total} edge(s) for {self._name(sig)}", data)
            args.append(limit + 1)
            rows = list(self.require().execute(
                f"""
                SELECT e.tick, e.edge_kind, vf.raw_value AS from_value, vt.raw_value AS to_value
                FROM signal_edges e
                JOIN values_interned vf ON vf.value_id=e.from_value_id
                JOIN values_interned vt ON vt.value_id=e.to_value_id
                WHERE {where}
                ORDER BY e.tick LIMIT ?
                """,
                args,
            ))
            truncated = len(rows) > limit
            rows = rows[:limit]
            if mode == "table":
                data = {
                    "signal": self._name(sig),
                    "kind": kind,
                    "edge_count": len(rows),
                    "truncated": truncated,
                    "columns": ["time", "kind", "from", "to"],
                    "rows": [[self.format_tick(int(r["tick"])), r["edge_kind"], r["from_value"], r["to_value"]] for r in rows],
                }
                return ok("ok", f"Found {len(rows)} edge(s) for {self._name(sig)}", data, limitations=["result truncated"] if truncated else [])
            data = {
                "signal": self._name(sig),
                "kind": kind,
                "start_tick": a,
                "end_tick": b,
                "edges": [
                    {
                        "tick": int(r["tick"]),
                        "time": self.format_tick(int(r["tick"])),
                        "kind": r["edge_kind"],
                        "from": r["from_value"],
                        "to": r["to_value"],
                    }
                    for r in rows
                ],
                "truncated": truncated,
            }
            return ok("ok", f"Found {len(rows)} edge(s) for {sig.full_path}", data, limitations=["result truncated"] if truncated else [])
        except Exception as exc:
            return fail("edges_failed", str(exc))

    def first_edge_after(self, signal: str, kind: str, time_value: str | int) -> dict[str, Any]:
        try:
            need = self._index_required("edges")
            if need:
                return need
            bad = self._check_edge_kind(kind, EDGE_KINDS)
            if bad:
                return bad
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            tick = self.parse_tick(time_value)
            bad = self._check_tick_range(tick)
            if bad:
                return bad
            row = self.require().execute(
                """
                SELECT e.tick, e.edge_kind, vf.raw_value AS from_value, vt.raw_value AS to_value
                FROM signal_edges e
                JOIN values_interned vf ON vf.value_id=e.from_value_id
                JOIN values_interned vt ON vt.value_id=e.to_value_id
                WHERE e.signal_id=? AND e.edge_kind=? AND e.tick>?
                ORDER BY e.tick LIMIT 1
                """,
                (sig.signal_id, kind, tick),
            ).fetchone()
            if not row:
                return fail("not_found", f"No {kind} edge found for {sig.full_path} after {self.format_tick(tick)}")
            data = {
                "signal": sig.full_path,
                "kind": row["edge_kind"],
                "tick": int(row["tick"]),
                "time": self.format_tick(int(row["tick"])),
                "from": row["from_value"],
                "to": row["to_value"],
            }
            return ok("ok", f"First {kind} edge for {sig.full_path} after {self.format_tick(tick)} is at {data['time']}", data)
        except Exception as exc:
            return fail("first_edge_after_failed", str(exc))

    def stable_between(self, signal: str, start: str | int, end: str | int) -> dict[str, Any]:
        try:
            need = self._index_required("runs")
            if need:
                return need
            need = self._index_required("changes")
            if need:
                return need
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            a = self.parse_tick(start)
            b = self.parse_tick(end)
            bad = self._check_window(a, b)
            if bad:
                return bad
            rows = list(self.require().execute(
                """
                SELECT DISTINCT v.raw_value
                FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
                WHERE r.signal_id=? AND r.start_tick<=? AND r.end_tick>?
                """,
                (sig.signal_id, b, a),
            ))
            changes = int(self.require().execute(
                "SELECT COUNT(*) FROM changes WHERE signal_id=? AND tick>? AND tick<=?",
                (sig.signal_id, a, b),
            ).fetchone()[0])
            stable = changes == 0
            vals = [r["raw_value"] for r in rows]
            return ok(
                "ok",
                f"{sig.full_path} is {'stable' if stable else 'not stable'} between {self.format_tick(a)} and {self.format_tick(b)}",
                {"signal": self._name(sig), "start_tick": a, "end_tick": b, "stable": stable, "change_count": changes, "values_seen": vals},
            )
        except Exception as exc:
            return fail("stable_between_failed", str(exc))

    def window_digest(self, center_time: str | int, radius: str | int, signals: list[str] | None = None, scope: str | None = None, max_signals: int = 30) -> dict[str, Any]:
        try:
            for level in ("changes", "runs", "edges"):
                need = self._index_required(level)
                if need:
                    return need
            con = self.require()
            center = self.parse_tick(center_time)
            bad = self._check_tick_range(center)
            if bad:
                return bad
            rad = parse_radius_to_ticks(radius, self._timescale())
            a = max(self._lo(), center - rad)
            b = min(int(self.meta.get("max_tick", 0)), center + rad)
            max_signals = max(1, min(int(max_signals), 200))
            sigs: list[SignalRef] = []
            errors = []
            if signals:
                for name in signals:
                    sig = self.get_signal(name)
                    if isinstance(sig, dict):
                        errors.append({"signal": name, "status": sig.get("status"), "summary": sig.get("summary")})
                    else:
                        sigs.append(sig)
            else:
                args: list[Any] = [a, b]
                scope_clause = ""
                if scope:
                    scopes = [sc for sc, _ in self._scope_rows() if self._scope_matches(sc, scope)]
                    if not scopes:
                        return fail("scope_not_found", f"No scope matched {scope!r}; call list_scopes to browse the hierarchy", {"scope": scope})
                    scope_clause = f" AND s.scope IN ({','.join('?' * len(scopes))})"
                    args.extend(scopes)
                args.append(max_signals)
                rows = con.execute(
                    f"""
                    SELECT c.signal_id, s.full_path, s.scope, s.leaf, s.kind, s.width,
                           COUNT(*) AS n, MIN(c.tick) AS first_tick, MAX(c.tick) AS last_tick
                    FROM changes c JOIN signals s ON s.signal_id=c.signal_id
                    WHERE c.tick BETWEEN ? AND ? {scope_clause}
                    GROUP BY c.signal_id
                    ORDER BY n DESC, first_tick ASC
                    LIMIT ?
                    """,
                    args,
                )
                sigs = [SignalRef.from_row(r) for r in rows]
            # Dedupe while keeping order, then gather everything with a fixed number of batched queries.
            sigs = list({s.signal_id: s for s in sigs}.values())[:max_signals]
            ids = [s.signal_id for s in sigs]
            start_rows = self._held_rows(ids, a)
            end_rows = self._held_rows(ids, b)
            change_stats: dict[int, sqlite3.Row] = {}
            edge_counts: dict[int, int] = {}
            for i in range(0, len(ids), _SQL_CHUNK):
                chunk = ids[i:i + _SQL_CHUNK]
                marks = ",".join("?" * len(chunk))
                change_stats.update((int(r["signal_id"]), r) for r in con.execute(
                    f"""
                    SELECT signal_id, COUNT(*) AS n, MIN(tick) AS first_tick, MAX(tick) AS last_tick
                    FROM changes WHERE signal_id IN ({marks}) AND tick BETWEEN ? AND ? GROUP BY signal_id
                    """,
                    (*chunk, a, b),
                ))
                edge_counts.update((int(r[0]), int(r[1])) for r in con.execute(
                    f"SELECT signal_id, COUNT(*) FROM signal_edges WHERE signal_id IN ({marks}) AND tick BETWEEN ? AND ? GROUP BY signal_id",
                    (*chunk, a, b),
                ))
            summaries = []
            for sig in sigs:
                stats = change_stats.get(sig.signal_id)
                first_tick = int(stats["first_tick"]) if stats else None
                last_tick = int(stats["last_tick"]) if stats else None
                start_row = start_rows.get(sig.signal_id)
                end_row = end_rows.get(sig.signal_id)
                summaries.append(
                    {
                        "signal": self._name(sig),
                        "width": sig.width,
                        "change_count": int(stats["n"]) if stats else 0,
                        "edge_count": edge_counts.get(sig.signal_id, 0),
                        "first_change_time": self.format_tick(first_tick) if first_tick is not None else None,
                        "last_change_time": self.format_tick(last_tick) if last_tick is not None else None,
                        "start_value": display_value(start_row, sig.width) if start_row else None,
                        "end_value": display_value(end_row, sig.width) if end_row else None,
                    }
                )
            data = {
                "center_tick": center,
                "center_time": self.format_tick(center),
                "radius_ticks": rad,
                "start_tick": a,
                "end_tick": b,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "signals": summaries,
                "errors": errors,
                "suggested_next_queries": [
                    "values_at(signals, center_time)",
                    "changes_many(signals, start_time, end_time)",
                    "edges(signal, kind, start_time, end_time)",
                ],
            }
            if errors:
                return fail("partial_failure", "Window digest completed with signal resolution errors", data)
            return ok("ok", f"Window digest for {len(summaries)} signal(s) from {self.format_tick(a)} to {self.format_tick(b)}", data)
        except Exception as exc:
            return fail("window_digest_failed", str(exc))

    def define_clock(self, signal: str, edge: str = "rise") -> dict[str, Any]:
        try:
            need = self._index_required("edges")
            if need:
                return need
            edge = edge or "rise"
            bad = self._check_edge_kind(edge, CLOCK_EDGE_KINDS)
            if bad:
                return bad
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            con = self.require()
            available = con.execute(
                "SELECT 1 FROM signal_edges WHERE signal_id=? AND edge_kind=? LIMIT 1", (sig.signal_id, edge)
            ).fetchone()
            if available is None:
                return fail("no_clock_edges", f"{sig.full_path} has no {edge} edges; it cannot be used as a {edge}-edge clock", {"clock": sig.full_path, "edge": edge})
            cycles = rebuild_clock_edges(con, sig.signal_id, edge)
            con.commit()
            self._clock_ok.add((sig.signal_id, edge))
            return ok("ok", f"Defined clock {sig.full_path} on {edge} edges with {cycles} cycle(s)", {"clock": sig.full_path, "edge": edge, "cycles": cycles})
        except Exception as exc:
            return fail("define_clock_failed", str(exc))

    def time_to_cycle(self, clock: str, time_value: str | int, edge: str = "rise") -> dict[str, Any]:
        try:
            sig = self._require_clock(clock, edge)
            if isinstance(sig, dict):
                return sig
            tick = self.parse_tick(time_value)
            bad = self._check_tick_range(tick)
            if bad:
                return bad
            row = self.require().execute(
                "SELECT cycle_index, tick FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? AND tick<=? ORDER BY tick DESC LIMIT 1",
                (sig.signal_id, edge, tick),
            ).fetchone()
            if not row:
                return fail("before_first_cycle", f"{self.format_tick(tick)} is before the first {edge} edge of {sig.full_path}")
            data = {"clock": sig.full_path, "edge": edge, "query_tick": tick, "query_time": self.format_tick(tick), "cycle_index": int(row["cycle_index"]), "cycle_tick": int(row["tick"]), "cycle_time": self.format_tick(int(row["tick"]))}
            return ok("ok", f"{self.format_tick(tick)} maps to cycle {data['cycle_index']} of {sig.full_path}", data)
        except Exception as exc:
            return fail("time_to_cycle_failed", str(exc))

    def cycle_to_time(self, clock: str, cycle_index: int, edge: str = "rise") -> dict[str, Any]:
        try:
            sig = self._require_clock(clock, edge)
            if isinstance(sig, dict):
                return sig
            row = self.require().execute(
                "SELECT tick FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? AND cycle_index=?",
                (sig.signal_id, edge, int(cycle_index)),
            ).fetchone()
            if not row:
                cycles = self._clock_cycle_count(sig, edge)
                return fail("cycle_out_of_range", f"cycle {cycle_index} is outside 0..{cycles - 1} for {sig.full_path} ({edge} edges)", {"cycle_index": int(cycle_index), "cycles": cycles})
            tick = int(row["tick"])
            return ok("ok", f"Cycle {cycle_index} of {sig.full_path} is at {self.format_tick(tick)}", {"clock": sig.full_path, "edge": edge, "cycle_index": int(cycle_index), "tick": tick, "time": self.format_tick(tick)})
        except Exception as exc:
            return fail("cycle_to_time_failed", str(exc))

    def values_at_cycle(self, signals: list[str], clock: str, cycle_index: int, edge: str = "rise", sample: str = "at") -> dict[str, Any]:
        """Values at a clock cycle. sample="at" reads at the edge tick (post-edge, the historical
        default); sample="before" reads one tick earlier, the flip-flop view find_times uses."""
        if sample not in FIND_SAMPLES:
            return fail("bad_sample", f"sample must be one of: {', '.join(FIND_SAMPLES)}", {"allowed": list(FIND_SAMPLES)})
        cyc = self.cycle_to_time(clock, cycle_index, edge=edge)
        if not cyc.get("ok"):
            return cyc
        tick = int(cyc["data"]["tick"]) - (1 if sample == "before" else 0)
        if tick < 0:
            return fail("no_pre_edge_sample", f"cycle {cycle_index} is at tick 0, so there is no value just before its edge", {"cycle_index": int(cycle_index)})
        result = self.values_at(signals, tick)
        result.setdefault("data", {}).update({"clock": cyc["data"]["clock"], "edge": edge, "cycle_index": int(cycle_index), "edge_tick": int(cyc["data"]["tick"]), "sample": sample})
        return result

    def changes_by_cycle(self, signal: str, clock: str, start_cycle: int, end_cycle: int, edge: str = "rise", limit: int = 200) -> dict[str, Any]:
        a = self.cycle_to_time(clock, start_cycle, edge=edge)
        if not a.get("ok"):
            return a
        b = self.cycle_to_time(clock, end_cycle, edge=edge)
        if not b.get("ok"):
            return b
        return self.changes(signal, int(a["data"]["tick"]), int(b["data"]["tick"]), limit=limit)

    def _run_cursor(self, signal_id: int, a: int, b: int, con: sqlite3.Connection | None = None) -> sqlite3.Cursor:
        """Runs of one signal overlapping [a, b], in order, starting with the run that holds at a."""
        con = con or self.require()
        first = con.execute(
            "SELECT start_tick FROM signal_runs WHERE signal_id=? AND start_tick<=? ORDER BY start_tick DESC LIMIT 1",
            (signal_id, a),
        ).fetchone()
        lo = int(first[0]) if first else a
        return con.execute(
            """
            SELECT r.end_tick, r.value_id, v.raw_value, v.has_x, v.has_z, v.int_value
            FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
            WHERE r.signal_id=? AND r.start_tick BETWEEN ? AND ? ORDER BY r.start_tick
            """,
            (signal_id, lo, b),
        )

    def _segments(self, signal_ids: list[int], a: int, b: int, con: sqlite3.Connection | None = None) -> Iterator[tuple[int, int, tuple[sqlite3.Row, ...]]]:
        """Yield (start, end_exclusive, rows) tiling [a, b] so no listed signal changes inside a segment.

        Streams each signal's runs (contiguous by construction), so callers can stop early.
        """
        cursors = [self._run_cursor(sid, a, b, con) for sid in signal_ids]
        current = [cur.fetchone() for cur in cursors]
        if any(row is None for row in current):
            raise RuntimeError("signal run data does not cover the requested window")
        t = a
        while t <= b:
            end = min(min(int(row["end_tick"]) for row in current), b + 1)
            yield t, end, tuple(current)
            if end > b:
                return
            for i, row in enumerate(current):
                if int(row["end_tick"]) == end:
                    nxt = cursors[i].fetchone()
                    if nxt is None:
                        raise RuntimeError("signal run data ended before the requested window")
                    current[i] = nxt
            t = end

    def _sampler(self, signal_ids: list[int], a: int, b: int, con: sqlite3.Connection | None = None) -> Callable[[int], tuple[sqlite3.Row, ...]]:
        """Return at(tick) giving each signal's held row; ticks must be non-decreasing within [a, b].

        Walks the runs forward once, so sampling many increasing ticks costs one pass, not one query each.
        """
        segments = self._segments(signal_ids, a, b, con)
        state = list(next(segments))

        def at(tick: int) -> tuple[sqlite3.Row, ...]:
            while state[1] <= tick:
                state[:] = next(segments)
            return state[2]
        return at

    def _resolve_payload(self, payload: list[str] | None) -> tuple[list[SignalRef], list[dict[str, Any]]]:
        if payload is not None and not isinstance(payload, (list, tuple)):
            return [], [{"signal": payload, "status": "bad_payload", "summary": "payload must be a list of signal names"}]
        sigs: list[SignalRef] = []
        errors: list[dict[str, Any]] = []
        for name in payload or []:
            sig = self.get_signal(str(name))
            if isinstance(sig, dict):
                errors.append({"signal": name, "status": sig.get("status"), "summary": sig.get("summary"), "data": sig.get("data")})
            elif all(s.signal_id != sig.signal_id for s in sigs):
                sigs.append(sig)
        return sigs, errors

    # ------------------------------------------------------------------ conditions, cycles and output shaping

    def _lo(self) -> int:
        """First tick the index covers: 0, or the start of a time-window index."""
        return int(self.meta.get("index_start_tick", 0))

    def _operand(self, name: str, *, mask: Any = None, signed: bool = False) -> Operand | dict[str, Any]:
        """Resolve a signal, or a bit-select of one (data[7:4], data[3]), into a comparison operand."""
        text = str(name)
        sig = self.get_signal(text)
        lo, sel_width = 0, 0
        if isinstance(sig, dict):
            sel = split_bit_select(text)
            if sel is None or sig.get("status") != "not_found":
                return sig
            base = self.get_signal(sel[0])
            if isinstance(base, dict):
                return base if base.get("status") != "not_found" else sig
            try:
                lo, sel_width = declared_offsets(base.full_path, base.width, sel[1], sel[2])
            except ValueError as exc:
                return fail("bad_bit_select", str(exc), {"signal": text})
            sig = base
            label = f"{self._name(base)}[{sel[1]}]" if sel[1] == sel[2] else f"{self._name(base)}[{sel[1]}:{sel[2]}]"
        else:
            label = self._name(sig)
        if sig.kind.lower() in {"real", "realtime", "string"}:
            return fail("unsupported_signal_kind", f"conditions on {sig.kind} signals are not supported", {"signal": sig.full_path})
        width = sel_width or sig.width
        m: int | None = None
        if mask is not None and str(mask).strip() != "":
            try:
                m = parse_number(mask)
            except ValueError as exc:
                return fail("bad_condition", f"mask: {exc}", {"signal": text})
            if m < 0 or m >= 1 << width:
                return fail("bad_condition", f"mask {mask!r} does not fit in {width} bit(s)", {"signal": text})
        return Operand(sig.signal_id, sig.width, label, lo, sel_width, m, bool(signed))

    def _compile_conditions(self, conditions: list[dict[str, Any]], ids: list[int]) -> tuple[list[Condition], list[dict[str, Any]]]:
        """Compile condition objects; every operand's signal is appended to ids (deduplicated) and indexed."""
        out: list[Condition] = []
        errors: list[dict[str, Any]] = []

        def place(operand: Operand) -> Operand:
            if operand.signal_id not in ids:
                ids.append(operand.signal_id)
            operand.index = ids.index(operand.signal_id)
            return operand

        for cond in conditions:
            if not isinstance(cond, dict) or "signal" not in cond or ("value" not in cond and "other" not in cond):
                errors.append({"condition": cond, "status": "bad_condition", "summary": "each condition needs 'signal' and either 'value' or 'other' (and optional 'op', 'mask', 'signed')"})
                continue
            if "value" in cond and "other" in cond and cond.get("other") not in (None, ""):
                errors.append({"condition": cond, "status": "bad_condition", "summary": "give 'value' or 'other', not both"})
                continue
            op = str(cond.get("op") or "==")
            if op not in FIND_OPS:
                errors.append({"signal": cond["signal"], "status": "bad_condition", "summary": f"op {op!r} is not one of: {', '.join(FIND_OPS)}"})
                continue
            signed = bool(cond.get("signed", False))
            left = self._operand(str(cond["signal"]), mask=cond.get("mask"), signed=signed)
            if isinstance(left, dict):
                errors.append({"signal": cond["signal"], "status": left.get("status"), "summary": left.get("summary"), "data": left.get("data")})
                continue
            if cond.get("other") not in (None, ""):
                right = self._operand(str(cond["other"]), mask=cond.get("mask"), signed=signed)
                if isinstance(right, dict):
                    errors.append({"signal": cond["other"], "status": right.get("status"), "summary": right.get("summary"), "data": right.get("data")})
                    continue
                out.append(Condition(place(left), op, "sig", right=place(right)))
                continue
            text = str(cond["value"]).strip().lower().replace("_", "")
            if text in ("x", "z"):
                if op not in ("==", "!="):
                    errors.append({"signal": left.label, "status": "bad_condition", "summary": f"{text} can only be compared with == or !="})
                    continue
                out.append(Condition(place(left), op, text, text=text))
                continue
            try:
                const = left.constant(cond["value"])
            except ValueError as exc:
                errors.append({"signal": left.label, "status": "bad_condition", "summary": str(exc)})
                continue
            w = left.sel_width
            lo_v, hi_v = (-(1 << (w - 1)), (1 << (w - 1)) - 1) if signed else (0, (1 << w) - 1)
            if op in ("==", "!=") and not lo_v <= const <= hi_v:
                errors.append({"signal": left.label, "status": "bad_condition", "summary": f"value {cond['value']!r} does not fit in {w} bit(s), so the condition can never match"})
                continue
            out.append(Condition(place(left), op, "num", const=const, text=str(cond["value"])))
        return out, errors

    def _cycle_rows(
        self, clk: SignalRef, edge: str, sample: str, ids: list[int], a: int, b: int, skipped: list[int], con: sqlite3.Connection | None = None
    ) -> Iterator[tuple[int, int, int, tuple[sqlite3.Row, ...]]]:
        """Yield (cycle_index, edge_tick, sample_tick, rows) for each clock edge in [a, b], rows sampled
        just before the edge (sample="before") or at it. Cycles with no sample inside the index are
        appended to skipped."""
        offset = 1 if sample == "before" else 0
        lo = self._lo()
        edge_rows = self.require().execute(
            "SELECT cycle_index, tick FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? AND tick BETWEEN ? AND ? ORDER BY tick",
            (clk.signal_id, edge, a, b),
        ).fetchall()
        segments = self._segments(ids, max(lo, a - offset), b, con)
        seg_start, seg_end, rows = next(segments)
        for cycle_index, edge_tick in edge_rows:
            sample_tick = int(edge_tick) - offset
            if sample_tick < lo:
                skipped.append(int(cycle_index))
                continue
            while seg_end <= sample_tick:
                seg_start, seg_end, rows = next(segments)
            yield int(cycle_index), int(edge_tick), sample_tick, rows

    def _short_names(self, labels: list[str]) -> dict[str, str]:
        """label -> shortest dotted suffix that is unique among labels (aliases are already short)."""
        out: dict[str, str] = {}
        parts = {lab: _strip_range(lab).split(".") for lab in labels}
        for lab in labels:
            p = parts[lab]
            for k in range(1, len(p) + 1):
                cand = ".".join(p[-k:])
                if all(o == lab or ".".join(parts[o][-k:]) != cand for o in labels):
                    out[lab] = cand
                    break
            else:
                out[lab] = lab
        return out

    def find_times(
        self,
        conditions: list[dict[str, Any]],
        start: str | int | None = None,
        end: str | int | None = None,
        clock: str | None = None,
        edge: str = "rise",
        sample: str = "before",
        limit: int = 100,
        payload: list[str] | None = None,
        mode: str = "rows",
        examples: int = 3,
    ) -> dict[str, Any]:
        """Find when all conditions hold: as time intervals, or as clock cycles when a clock is given.

        Conditions compare a signal (or bit-select) with a constant or with another signal, using
        == != < <= > >=, optionally masked and signed. payload signals are sampled at each match.
        mode: rows (full objects), table (columns + rows, short names), summary (count, first/last,
        payload statistics, a few examples; scans every match), count (just the count; scans every match).
        """
        return self._find_times(conditions, start, end, clock, edge, sample, limit, payload, max_limit=10000, mode=mode, examples=examples)

    def _find_times(
        self,
        conditions: list[dict[str, Any]],
        start: str | int | None,
        end: str | int | None,
        clock: str | None,
        edge: str,
        sample: str,
        limit: int,
        payload: list[str] | None,
        *,
        max_limit: int,
        mode: str = "rows",
        examples: int = 3,
    ) -> dict[str, Any]:
        try:
            need = self._index_required("runs")
            if need:
                return need
            if mode not in OUTPUT_MODES:
                return fail("bad_mode", f"mode must be one of: {', '.join(OUTPUT_MODES)}", {"allowed": list(OUTPUT_MODES)})
            if not conditions:
                return fail("bad_query", "conditions must be non-empty")
            if len(conditions) > _MAX_FIND_CONDITIONS:
                return fail("bad_query", f"at most {_MAX_FIND_CONDITIONS} conditions are supported")
            ids: list[int] = []
            conds, errors = self._compile_conditions(conditions, ids)
            if errors:
                return fail("bad_condition", "One or more conditions could not be evaluated", {"errors": errors})
            payload_sigs, payload_errors = self._resolve_payload(payload)
            if payload_errors:
                return fail("bad_payload", "One or more payload signals could not be resolved", {"errors": payload_errors})

            window = self._window(start, end)
            if isinstance(window, dict):
                return window
            a, b = window
            limit = max(1, min(int(limit), max_limit))
            examples = max(0, min(int(examples), 50))
            scan_all = mode in ("count", "summary")
            payload_names = [self._name(p) for p in payload_sigs]
            payload_at: Callable[[int], tuple[sqlite3.Row, ...]] | None = None

            def payload_rows(tick: int) -> tuple[sqlite3.Row, ...]:
                nonlocal payload_at
                if payload_at is None:
                    payload_at = self._sampler([p.signal_id for p in payload_sigs], tick, b)
                return payload_at(tick)

            def holds(rows: tuple[sqlite3.Row, ...]) -> bool:
                for c in conds:
                    if not c.holds(rows):
                        return False
                return True

            cond_text = " && ".join(c.short() for c in conds)
            data: dict[str, Any] = {
                "conditions": [c.describe() for c in conds],
                "start_tick": a,
                "end_tick": b,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
            }
            if payload_sigs and mode == "rows":
                data["payload_signals"] = [{"signal": n, "width": p.width} for n, p in zip(payload_names, payload_sigs)]
                data["payload_format"] = "scalars 0/1/x/z; fully known vectors 0x-hex padded to width; vectors with x/z as raw VCD binary"
            limitations: list[str] = []
            truncated = False
            # matches: (key, start_tick, end_tick_or_sample, extra) kept for output; stats for summary.
            kept: list[tuple[Any, ...]] = []
            count = 0
            first: tuple[Any, ...] | None = None
            last: tuple[Any, ...] | None = None
            value_counts: list[Counter[str]] = [Counter() for _ in payload_sigs]
            value_min: list[int | None] = [None] * len(payload_sigs)
            value_max: list[int | None] = [None] * len(payload_sigs)
            unknown_counts = [0] * len(payload_sigs)
            capped = [False] * len(payload_sigs)

            def take(record: tuple[Any, ...], tick: int) -> bool:
                """Record one match; False stops the scan (rows/table limit reached)."""
                nonlocal count, first, last, truncated
                if not scan_all and count >= limit:
                    truncated = True
                    return False
                count += 1
                vals: list[str] = []
                if payload_sigs and (mode != "count"):
                    prow = payload_rows(tick)
                    for i, (p, row) in enumerate(zip(payload_sigs, prow)):
                        shown = display_value(row, p.width)
                        vals.append(shown)
                        if mode == "summary":
                            if row["int_value"] is None:
                                unknown_counts[i] += 1
                            else:
                                iv = int(row["int_value"])
                                value_min[i] = iv if value_min[i] is None or iv < value_min[i] else value_min[i]
                                value_max[i] = iv if value_max[i] is None or iv > value_max[i] else value_max[i]
                            vc = value_counts[i]
                            if shown in vc or len(vc) < _SUMMARY_DISTINCT_CAP:
                                vc[shown] += 1
                            else:
                                capped[i] = True
                full = (*record, vals)
                if first is None:
                    first = full
                last = full
                if not scan_all or len(kept) < examples:
                    kept.append(full)
                return True

            if clock is None:
                max_tick = int(self.meta.get("max_tick", 0))
                open_start: int | None = None
                open_end = a
                stopped = False
                for seg_start, seg_end, rows in self._segments(ids, a, b):
                    if holds(rows):
                        if open_start is None:
                            open_start = seg_start
                        open_end = seg_end
                    elif open_start is not None:
                        if not take((open_start, open_end), open_start):
                            stopped = True
                            break
                        open_start = None
                if open_start is not None and not stopped:
                    take((open_start, open_end), open_start)

                def interval_obj(r: tuple[Any, ...]) -> dict[str, Any]:
                    s, e, vals = r
                    obj = {
                        "start_tick": s,
                        "end_tick_exclusive": e,
                        "start_time": self.format_tick(s),
                        "end_time_exclusive": self.format_tick(e),
                        "duration_ticks": e - s,
                        "may_start_earlier": s == a and a > 0,
                        "may_continue_later": e == b + 1 and b < max_tick,
                    }
                    if payload_sigs and vals:
                        obj["values"] = dict(zip(payload_names, vals))
                    return obj

                data["mode"] = "intervals"
                make_obj = interval_obj
                table_cols = ["start", "end_excl"]
                table_key = lambda r: [self.format_tick(r[0]), self.format_tick(r[1])]  # noqa: E731
                where = ""
                unit = "interval(s)"
            else:
                if sample not in FIND_SAMPLES:
                    return fail("bad_sample", f"sample must be one of: {', '.join(FIND_SAMPLES)}", {"allowed": list(FIND_SAMPLES)})
                clk = self._require_clock(clock, edge)
                if isinstance(clk, dict):
                    return clk
                skipped: list[int] = []
                for cycle_index, edge_tick, sample_tick, rows in self._cycle_rows(clk, edge, sample, ids, a, b, skipped):
                    if holds(rows) and not take((cycle_index, edge_tick, sample_tick), sample_tick):
                        break
                for cyc in skipped:
                    limitations.append(f"cycle {cyc} has no pre-edge sample in the index and was skipped")

                def cycle_obj(r: tuple[Any, ...]) -> dict[str, Any]:
                    cyc, et, st, vals = r
                    obj: dict[str, Any] = {"cycle_index": cyc, "edge_tick": et, "edge_time": self.format_tick(et), "sample_tick": st}
                    if payload_sigs and vals:
                        obj["values"] = dict(zip(payload_names, vals))
                    return obj

                data.update({"mode": "clock_cycles", "clock": self._name(clk), "edge": edge, "sample": sample})
                make_obj = cycle_obj
                table_cols = ["cycle", "time"]
                table_key = lambda r: [r[0], self.format_tick(r[1])]  # noqa: E731
                where = " just before the edge" if sample == "before" else " at the edge"
                unit = f"{self._name(clk)} {edge}-edge cycle(s)"

            short = self._short_names(payload_names)

            def as_table(records: list[tuple[Any, ...]]) -> dict[str, Any]:
                table = {"columns": [*table_cols, *(short[n] for n in payload_names)], "rows": [[*table_key(r), *r[-1]] for r in records]}
                legend = {short[n]: n for n in payload_names if short[n] != n}
                if legend:
                    table["names"] = legend
                return table

            data["match_count"] = count
            data["output"] = mode
            if mode == "rows":
                data["matches"] = [make_obj(r) for r in kept]
                data["truncated"] = truncated
            elif mode == "table":
                data.update(as_table(kept))
                data["truncated"] = truncated
            else:
                if first is not None and last is not None:
                    data["first"] = {k: v for k, v in make_obj(first).items() if k != "values"}
                    data["last"] = {k: v for k, v in make_obj(last).items() if k != "values"}
                if mode == "summary":
                    if kept:
                        data["examples"] = as_table(kept)
                    if payload_sigs:
                        stats = {}
                        for i, (n, p) in enumerate(zip(payload_names, payload_sigs)):
                            vc = value_counts[i]
                            entry: dict[str, Any] = {
                                "distinct": len(vc) if not capped[i] else f">={len(vc)}",
                                "unknown": unknown_counts[i],
                                "top": [[v, c] for v, c in vc.most_common(3)],
                            }
                            if value_min[i] is not None:
                                entry["min"] = hex_of(value_min[i], p.width) if p.width > 1 else str(value_min[i])
                                entry["max"] = hex_of(value_max[i], p.width) if p.width > 1 else str(value_max[i])
                            stats[short[n]] = entry
                        data["payload_summary"] = stats
                        legend = {short[n]: n for n in payload_names if short[n] != n}
                        if legend:
                            data["names"] = legend
            if truncated:
                limitations.append("result truncated at limit")
            found = f"Found {count} {unit} where {cond_text}{where}"
            if count == 0:
                if mode == "rows":
                    data["matches"] = []
                return ok("no_match", f"No match for {cond_text} between {self.format_tick(a)} and {self.format_tick(b)}", data, limitations=limitations)
            return ok("ok", found, data, limitations=limitations)
        except Exception as exc:
            return fail("find_times_failed", str(exc))

    # ------------------------------------------------------------------ scope helpers and debug tools

    def _window(self, start: str | int | None, end: str | int | None) -> tuple[int, int] | dict[str, Any]:
        a = self.parse_tick(start) if start is not None else self._lo()
        b = self.parse_tick(end) if end is not None else int(self.meta.get("max_tick", 0))
        bad = self._check_window(a, b)
        return bad if bad else (a, b)

    def _scope_rows(self) -> list[tuple[str, int]]:
        return [(r[0], int(r[1])) for r in self.require().execute("SELECT scope, COUNT(*) FROM signals GROUP BY scope")]

    @staticmethod
    def _scope_matches(scope: str, query: str) -> bool:
        """Segment-aligned match: 'u_apb' matches tb.u_apb and tb.u_apb.sub, never tb.u_apb2."""
        q = query.strip().strip(".").lower()
        return not q or f".{q}." in f".{scope.lower()}."

    def _signals_in_scope(self, scope: str | None) -> list[SignalRef] | dict[str, Any]:
        con = self.require()
        if not scope:
            return [SignalRef.from_row(r) for r in con.execute("SELECT * FROM signals ORDER BY full_path")]
        scopes = [s for s, _ in self._scope_rows() if self._scope_matches(s, scope)]
        if not scopes:
            return fail("scope_not_found", f"No scope matched {scope!r}; call list_scopes to browse the hierarchy", {"scope": scope})
        out: list[SignalRef] = []
        for i in range(0, len(scopes), _SQL_CHUNK):
            chunk = scopes[i:i + _SQL_CHUNK]
            out.extend(SignalRef.from_row(r) for r in con.execute(
                f"SELECT * FROM signals WHERE scope IN ({','.join('?' * len(chunk))}) ORDER BY full_path", chunk
            ))
        return out

    def list_scopes(self, prefix: str | None = None, max_depth: int = 1, limit: int = 200) -> dict[str, Any]:
        """Browse the design hierarchy. Works on metadata alone, before any index build."""
        try:
            self.require()
            limit = max(1, min(int(limit), 2000))
            max_depth = max(0, int(max_depth))
            direct = dict(self._scope_rows())
            # Every ancestor scope exists in the hierarchy even if it declares no signals itself.
            all_scopes: dict[str, int] = {}
            for scope, n in direct.items():
                parts = scope.split(".")
                for k in range(1, len(parts) + 1):
                    all_scopes.setdefault(".".join(parts[:k]), 0)
                all_scopes[scope] = n
            total: dict[str, int] = dict.fromkeys(all_scopes, 0)
            for scope, n in direct.items():
                parts = scope.split(".")
                for k in range(1, len(parts) + 1):
                    total[".".join(parts[:k])] += n
            q = (prefix or "").strip().strip(".").lower()
            if q:
                roots = [s for s in all_scopes if s.lower() == q or s.lower().endswith("." + q)]
                if not roots:
                    return fail("scope_not_found", f"No scope matched {prefix!r}", {"prefix": prefix, "top_level": sorted(s for s in all_scopes if "." not in s)[:50]})
            else:
                roots = [s for s in all_scopes if "." not in s]
            rows = []
            for root in sorted(roots):
                depth0 = root.count(".")
                for scope in sorted(all_scopes):
                    if scope == root or scope.startswith(root + "."):
                        depth = scope.count(".") - depth0
                        if depth <= max_depth:
                            rows.append({"scope": scope, "depth": depth, "signals": all_scopes[scope], "signals_in_subtree": total[scope]})
            truncated = len(rows) > limit
            data: dict[str, Any] = {"prefix": prefix, "max_depth": max_depth, "scopes": rows[:limit], "scope_count": len(rows), "truncated": truncated}
            if len(roots) == 1:
                sigs = [r for r in self.require().execute(
                    "SELECT leaf, width, kind FROM signals WHERE scope=? ORDER BY leaf LIMIT 201", (roots[0],)
                )]
                data["root_signals"] = [{"leaf": r["leaf"], "width": int(r["width"]), "kind": r["kind"]} for r in sigs[:200]]
                data["root_signals_truncated"] = len(sigs) > 200
            return ok("ok", f"Found {len(rows)} scope(s)", data, limitations=["result truncated"] if truncated else [])
        except Exception as exc:
            return fail("list_scopes_failed", str(exc))

    def x_report(self, time_value: str | int | None = None, scope: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Signals holding x/z at a time, earliest-to-go-unknown first (the likely origin of an X)."""
        try:
            for level in ("runs", "edges"):
                need = self._index_required(level)
                if need:
                    return need
            con = self.require()
            tick = self.parse_tick(time_value) if time_value is not None else int(self.meta.get("max_tick", 0))
            bad = self._check_tick_range(tick)
            if bad:
                return bad
            limit = max(1, min(int(limit), 5000))
            sigs = self._signals_in_scope(scope)
            if isinstance(sigs, dict):
                return sigs
            sigs, subset_note = self._only_indexed(sigs)
            # String values can contain the letters x/z; they are not 4-state unknowns.
            sigs = [s for s in sigs if s.kind.lower() not in {"string", "real", "realtime"}]
            held = self._held_rows([s.signal_id for s in sigs], tick)
            unknown = [(s, held[s.signal_id]) for s in sigs if s.signal_id in held and (held[s.signal_id]["has_x"] or held[s.signal_id]["has_z"])]
            ids = [s.signal_id for s, _ in unknown]
            x_since: dict[int, int] = {}
            for i in range(0, len(ids), _SQL_CHUNK):
                chunk = ids[i:i + _SQL_CHUNK]
                # An x_enter edge is exactly a no-x -> has-x transition, so the last one is when the current x began.
                x_since.update((int(r[0]), int(r[1])) for r in con.execute(
                    f"SELECT signal_id, MAX(tick) FROM signal_edges WHERE signal_id IN ({','.join('?' * len(chunk))}) AND edge_kind='x_enter' AND tick<=? GROUP BY signal_id",
                    (*chunk, tick),
                ))
            entries = []
            lo = self._lo()
            # While dumping is off ($dumpoff) the simulator writes x for everything: not an observed unknown.
            dumpoff = [(int(s), None if e is None else int(e)) for s, e in json.loads(self.meta.get("dumpoff_intervals") or "[]")]

            def in_dumpoff(t: int) -> bool:
                return any(s <= t and (e is None or t < e) for s, e in dumpoff)

            for sig, row in unknown:
                if row["has_x"]:
                    since = x_since.get(sig.signal_id, lo)
                else:
                    # z-only: walk back to the end of the last run with no z (exact even when x_enter masked z_enter).
                    r = con.execute(
                        """SELECT MAX(r.end_tick) FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
                           WHERE r.signal_id=? AND r.start_tick<=? AND v.has_z=0""",
                        (sig.signal_id, tick),
                    ).fetchone()
                    since = int(r[0]) if r and r[0] is not None and int(r[0]) <= tick else lo
                since = max(since, lo)
                entries.append({
                    "signal": self._name(sig),
                    "width": sig.width,
                    "value": row["raw_value"],
                    "has_x": bool(row["has_x"]),
                    "has_z": bool(row["has_z"]),
                    "unknown_since_tick": since,
                    "unknown_since_time": self.format_tick(since),
                    "unknown_since_start": since == lo,
                    "began_during_dumpoff": in_dumpoff(since),
                })
            entries.sort(key=lambda e: (e["unknown_since_tick"], e["signal"]))
            truncated = len(entries) > limit
            data = {
                "tick": tick,
                "time": self.format_tick(tick),
                "scope": scope,
                "checked_signals": len(sigs),
                "unknown_count": len(entries),
                "x_count": sum(1 for e in entries if e["has_x"]),
                "z_count": sum(1 for e in entries if e["has_z"]),
                "signals": entries[:limit],
                "truncated": truncated,
                "dumping_on": not in_dumpoff(tick),
            }
            limitations = ["unknown_since is when the current unknown stretch began; unknown_since_start means unknown since the first indexed tick (0, or the window start)", *subset_note]
            off_note = ""
            if not data["dumping_on"]:
                off_note = "Dumping was off ($dumpoff) at this time, so these x values are placeholders, not observed unknowns. "
                limitations.append("dumping was off ($dumpoff) at this time; the dump holds x for every signal, not real values")
            elif any(e["began_during_dumpoff"] for e in entries):
                limitations.append("began_during_dumpoff marks an unknown stretch that started while dumping was off; its true start is not recorded")
            if truncated:
                limitations.append("result truncated at limit")
            if not entries:
                return ok("no_match", f"No x/z values in {len(sigs)} signal(s) at {self.format_tick(tick)}", data, limitations=limitations)
            first = entries[0]
            return ok(
                "ok",
                f"{off_note}{len(entries)} signal(s) hold x/z at {self.format_tick(tick)}; earliest: {first['signal']} since {first['unknown_since_time']}",
                data,
                limitations=limitations,
            )
        except Exception as exc:
            return fail("x_report_failed", str(exc))

    def activity(self, start: str | int | None = None, end: str | int | None = None, scope: str | None = None, ignore: list[str] | None = None, limit: int = 50) -> dict[str, Any]:
        """Which signals changed after start (up to end), when each last changed, and which stayed idle.

        Answers "where did the design go quiet?" for hangs; pass clocks in ignore so they do not mask it.
        """
        try:
            need = self._index_required("changes")
            if need:
                return need
            con = self.require()
            window = self._window(start, end)
            if isinstance(window, dict):
                return window
            a, b = window
            limit = max(1, min(int(limit), 5000))
            sigs = self._signals_in_scope(scope)
            if isinstance(sigs, dict):
                return sigs
            ignored_ids: set[int] = set()
            ignore_errors = []
            sigs, subset_note = self._only_indexed(sigs)
            for name in ignore or []:
                ref = self.get_signal(name, require_indexed=False)
                if isinstance(ref, dict):
                    ignore_errors.append({"signal": name, "status": ref.get("status"), "summary": ref.get("summary")})
                else:
                    ignored_ids.add(ref.signal_id)
            if ignore_errors:
                return fail("bad_ignore", "One or more ignore signals could not be resolved", {"errors": ignore_errors})
            sigs = [s for s in sigs if s.signal_id not in ignored_ids]
            stats: dict[int, tuple[int, int]] = {}
            ids = [s.signal_id for s in sigs]
            for i in range(0, len(ids), _SQL_CHUNK):
                chunk = ids[i:i + _SQL_CHUNK]
                stats.update((int(r[0]), (int(r[1]), int(r[2]))) for r in con.execute(
                    f"SELECT signal_id, COUNT(*), MAX(tick) FROM changes WHERE signal_id IN ({','.join('?' * len(chunk))}) AND tick>? AND tick<=? GROUP BY signal_id",
                    (*chunk, a, b),
                ))
            active = sorted((s for s in sigs if s.signal_id in stats), key=lambda s: (-stats[s.signal_id][1], s.full_path))
            idle = [s for s in sigs if s.signal_id not in stats]
            shown = active[:limit]
            end_vals = self._held_rows([s.signal_id for s in shown + idle[:limit]], b) if self.meta.get("ready_runs") == "1" else {}

            def end_value(s: SignalRef) -> str | None:
                row = end_vals.get(s.signal_id)
                return display_value(row, s.width) if row is not None else None

            last_tick = stats[active[0].signal_id][1] if active else None
            data = {
                "start_tick": a,
                "end_tick": b,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "scope": scope,
                "ignored": sorted(s.full_path for s in self._signals_by_ids(ignored_ids)),
                "checked_signals": len(sigs),
                "active_count": len(active),
                "idle_count": len(idle),
                "last_activity_tick": last_tick,
                "last_activity_time": self.format_tick(last_tick) if last_tick is not None else None,
                "most_recent": [
                    {
                        "signal": self._name(s),
                        "change_count": stats[s.signal_id][0],
                        "last_change_time": self.format_tick(stats[s.signal_id][1]),
                        "end_value": end_value(s),
                    }
                    for s in shown
                ],
                "idle": [{"signal": self._name(s), "end_value": end_value(s)} for s in idle[:limit]],
                "truncated": len(active) > limit or len(idle) > limit,
            }
            limitations = ["counts changes strictly after start and at or before end", *subset_note]
            if data["truncated"]:
                limitations.append("lists truncated at limit")
            if last_tick is None:
                summary = f"No signal changed after {self.format_tick(a)} up to {self.format_tick(b)} ({len(sigs)} checked)"
            else:
                summary = f"{len(active)} of {len(sigs)} signal(s) changed; last activity at {self.format_tick(last_tick)} ({active[0].full_path}); {len(idle)} idle"
            return ok("ok", summary, data, limitations=limitations)
        except Exception as exc:
            return fail("activity_failed", str(exc))

    def _signals_by_ids(self, ids: Iterable[int]) -> list[SignalRef]:
        ids = list(ids)
        if not ids:
            return []
        return [SignalRef.from_row(r) for r in self.require().execute(
            f"SELECT * FROM signals WHERE signal_id IN ({','.join('?' * len(ids))})", ids
        )]

    def state_transitions(self, signal: str, start: str | int | None = None, end: str | int | None = None, limit: int = 50) -> dict[str, Any]:
        """Transition counts (from -> to) and time spent in each value: an FSM summary in one call."""
        try:
            for level in ("runs", "edges"):
                need = self._index_required(level)
                if need:
                    return need
            sig = self.get_signal(signal)
            if isinstance(sig, dict):
                return sig
            window = self._window(start, end)
            if isinstance(window, dict):
                return window
            a, b = window
            limit = max(1, min(int(limit), 1000))
            con = self.require()
            trans = list(con.execute(
                """
                SELECT vf.raw_value AS f_raw, vf.int_value AS f_int, vt.raw_value AS t_raw, vt.int_value AS t_int,
                       COUNT(*) AS n, MIN(e.tick) AS first_tick, MAX(e.tick) AS last_tick
                FROM signal_edges e
                JOIN values_interned vf ON vf.value_id=e.from_value_id
                JOIN values_interned vt ON vt.value_id=e.to_value_id
                WHERE e.signal_id=? AND e.tick BETWEEN ? AND ?
                GROUP BY e.from_value_id, e.to_value_id
                ORDER BY n DESC, first_tick
                """,
                (sig.signal_id, a, b),
            ))
            first = con.execute(
                "SELECT start_tick FROM signal_runs WHERE signal_id=? AND start_tick<=? ORDER BY start_tick DESC LIMIT 1",
                (sig.signal_id, a),
            ).fetchone()
            lo = int(first[0]) if first else a
            dwell = list(con.execute(
                """
                SELECT v.raw_value, v.int_value, SUM(MIN(r.end_tick, ?) - MAX(r.start_tick, ?)) AS ticks, COUNT(*) AS visits
                FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
                WHERE r.signal_id=? AND r.start_tick BETWEEN ? AND ?
                GROUP BY r.value_id ORDER BY ticks DESC
                """,
                (b + 1, a, sig.signal_id, lo, b),
            ))
            span = b + 1 - a

            def show(raw: str, int_value: Any) -> str:
                if sig.width > 1:
                    h = hex_of(int_value, sig.width)
                    if h is not None:
                        return h
                return str(raw)

            data = {
                "signal": self._name(sig),
                "width": sig.width,
                "start_tick": a,
                "end_tick": b,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "transition_count": sum(int(r["n"]) for r in trans),
                "distinct_transitions": len(trans),
                "transitions": [
                    {
                        "from": show(r["f_raw"], r["f_int"]),
                        "to": show(r["t_raw"], r["t_int"]),
                        "count": int(r["n"]),
                        "first_time": self.format_tick(int(r["first_tick"])),
                        "last_time": self.format_tick(int(r["last_tick"])),
                        "first_tick": int(r["first_tick"]),
                        "last_tick": int(r["last_tick"]),
                    }
                    for r in trans[:limit]
                ],
                "distinct_values": len(dwell),
                "values": [
                    {
                        "value": show(r["raw_value"], r["int_value"]),
                        "ticks": int(r["ticks"]),
                        "fraction": round(int(r["ticks"]) / span, 6) if span else 0.0,
                        "visits": int(r["visits"]),
                    }
                    for r in dwell[:limit]
                ],
                "truncated": len(trans) > limit or len(dwell) > limit,
            }
            limitations = ["values are end-of-timestep; a change and change-back inside one timestep is not a transition"]
            if data["truncated"]:
                limitations.append("lists truncated at limit")
            return ok(
                "ok",
                f"{sig.full_path}: {data['transition_count']} transition(s) over {len(trans)} distinct from->to pair(s), {len(dwell)} distinct value(s)",
                data,
                limitations=limitations,
            )
        except Exception as exc:
            return fail("state_transitions_failed", str(exc))

    def pair_events(
        self,
        clock: str,
        request: list[dict[str, Any]],
        response: list[dict[str, Any]],
        edge: str = "rise",
        sample: str = "before",
        start: str | int | None = None,
        end: str | int | None = None,
        request_id: str | None = None,
        response_id: str | None = None,
        allow_same_cycle: bool = False,
        limit: int = 100,
        mode: str = "rows",
        examples: int = 3,
    ) -> dict[str, Any]:
        """Pair each request cycle with a later response cycle (in order, or in order per ID).

        Reports latencies and, most usefully for hangs, requests that never got a response.
        """
        try:
            if (request_id is None) != (response_id is None):
                return fail("bad_query", "give both request_id and response_id, or neither")
            if mode not in OUTPUT_MODES:
                return fail("bad_mode", f"mode must be one of: {', '.join(OUTPUT_MODES)}", {"allowed": list(OUTPUT_MODES)})
            limit = max(1, min(int(limit), 10000))
            if mode == "summary":
                limit = max(0, min(int(examples), 50))
            elif mode == "count":
                limit = 0
            req = self._find_times(request, start, end, clock, edge, sample, _PAIR_MAX_EVENTS, [request_id] if request_id else None, max_limit=_PAIR_MAX_EVENTS)
            if not req.get("ok"):
                return req
            rsp = self._find_times(response, start, end, clock, edge, sample, _PAIR_MAX_EVENTS, [response_id] if response_id else None, max_limit=_PAIR_MAX_EVENTS)
            if not rsp.get("ok"):
                return rsp
            if req["data"].get("truncated") or rsp["data"].get("truncated"):
                return fail("too_many_events", f"more than {_PAIR_MAX_EVENTS} request or response cycles; narrow start/end", {"max_events": _PAIR_MAX_EVENTS})
            req_id_path = req["data"]["payload_signals"][0]["signal"] if request_id else None
            rsp_id_path = rsp["data"]["payload_signals"][0]["signal"] if response_id else None

            def key_of(match: dict[str, Any], path: str | None) -> int | str | None:
                if path is None:
                    return "*"
                text = match["values"][path]
                if text.startswith("0x"):
                    return int(text, 16)
                if text in ("0", "1"):
                    return int(text)
                return None  # x/z ID: cannot be matched

            # One stream of (cycle, order, kind, match); order decides same-cycle handling.
            events: list[tuple[int, int, str, dict[str, Any]]] = []
            req_order, rsp_order = (0, 1) if allow_same_cycle else (1, 0)
            events.extend((m["cycle_index"], req_order, "req", m) for m in req["data"]["matches"])
            events.extend((m["cycle_index"], rsp_order, "rsp", m) for m in rsp["data"]["matches"])
            events.sort(key=lambda e: (e[0], e[1]))
            outstanding: dict[Any, deque[dict[str, Any]]] = {}
            pairs: list[dict[str, Any]] = []
            orphans: list[dict[str, Any]] = []
            unkeyed_requests: list[dict[str, Any]] = []
            for cycle, _order, kind, m in events:
                if kind == "req":
                    k = key_of(m, req_id_path)
                    if k is None:
                        unkeyed_requests.append(m)
                    else:
                        outstanding.setdefault(k, deque()).append(m)
                    continue
                k = key_of(m, rsp_id_path)
                queue = outstanding.get(k) if k is not None else None
                if not queue:
                    orphans.append(m)
                    continue
                r = queue.popleft()
                pairs.append({
                    "id": (m["values"][rsp_id_path] if rsp_id_path else None),
                    "request_cycle": r["cycle_index"],
                    "response_cycle": cycle,
                    "latency_cycles": cycle - r["cycle_index"],
                    "request_time": r["edge_time"],
                    "response_time": m["edge_time"],
                    "latency_ticks": m["edge_tick"] - r["edge_tick"],
                })
            unmatched = sorted((m for q in outstanding.values() for m in q), key=lambda m: m["cycle_index"])
            lat = sorted(p["latency_cycles"] for p in pairs)
            stats = None
            if lat:
                mid = len(lat) // 2
                median = lat[mid] if len(lat) % 2 else (lat[mid - 1] + lat[mid]) / 2
                worst = max(pairs, key=lambda p: (p["latency_cycles"], -p["request_cycle"]))
                stats = {"min": lat[0], "max": lat[-1], "mean": round(sum(lat) / len(lat), 3), "median": median, "worst": worst}

            def brief(m: dict[str, Any], path: str | None) -> dict[str, Any]:
                out = {"cycle_index": m["cycle_index"], "time": m["edge_time"]}
                if path:
                    out["id"] = m["values"][path]
                return out

            b_tick = int(rsp["data"]["end_tick"])
            data = {
                "clock": req["data"]["clock"],
                "edge": edge,
                "sample": sample,
                "pairing": "in order per ID" if request_id else "in order",
                "request_count": len(req["data"]["matches"]),
                "response_count": len(rsp["data"]["matches"]),
                "pair_count": len(pairs),
                "latency_cycles": stats,
                "pairs": pairs[:limit],
                "unmatched_request_count": len(unmatched),
                "unmatched_requests": [brief(m, req_id_path) for m in unmatched[:limit]],
                "orphan_response_count": len(orphans),
                "orphan_responses": [brief(m, rsp_id_path) for m in orphans[:limit]],
                "unknown_id_request_count": len(unkeyed_requests),
                "window_ends_before_sim_end": b_tick < int(self.meta.get("max_tick", 0)),
                "truncated": len(pairs) > limit or len(unmatched) > limit or len(orphans) > limit,
            }
            limitations = [
                "pairing assumes responses return in request order" + (" within each ID" if request_id else "") + "; out-of-order protocols need request_id/response_id",
                "same-cycle responses " + ("may" if allow_same_cycle else "may not") + " complete a request issued that cycle",
            ]
            if data["window_ends_before_sim_end"] and unmatched:
                limitations.append("window ends before the simulation does; unmatched requests may complete later")
            data["output"] = mode
            if mode in ("count", "summary"):
                data["truncated"] = False
                if stats:
                    stats["worst"] = {k: stats["worst"][k] for k in ("request_cycle", "response_cycle", "latency_cycles")}
                if mode == "count":
                    for key in ("pairs", "unmatched_requests", "orphan_responses"):
                        data.pop(key, None)
                else:
                    data["pairs"] = {
                        "columns": ["request_cycle", "response_cycle", "latency"] + (["id"] if request_id else []),
                        "rows": [[p["request_cycle"], p["response_cycle"], p["latency_cycles"]] + ([p["id"]] if request_id else []) for p in pairs[:limit]],
                    }
            elif mode == "table":
                data["pairs"] = {
                    "columns": ["request_cycle", "response_cycle", "latency"] + (["id"] if request_id else []),
                    "rows": [[p["request_cycle"], p["response_cycle"], p["latency_cycles"]] + ([p["id"]] if request_id else []) for p in pairs[:limit]],
                }
                data["unmatched_requests"] = [[m["cycle_index"], m.get("id")] if request_id else m["cycle_index"] for m in data["unmatched_requests"]]
                data["orphan_responses"] = [[m["cycle_index"], m.get("id")] if request_id else m["cycle_index"] for m in data["orphan_responses"]]
            if data["truncated"]:
                limitations.append("lists truncated at limit")
            summary = f"{len(pairs)} request/response pair(s)"
            if stats:
                summary += f", latency {stats['min']}..{stats['max']} cycles (mean {stats['mean']})"
            summary += f"; {len(unmatched)} unmatched request(s), {len(orphans)} orphan response(s)"
            if unkeyed_requests:
                summary += f", {len(unkeyed_requests)} request(s) with x/z ID"
            return ok("ok", summary, data, limitations=limitations)
        except Exception as exc:
            return fail("pair_events_failed", str(exc))

    # ------------------------------------------------------------------ properties, coverage, and explain

    def _operand_text(self, op: Operand, row: sqlite3.Row) -> str:
        v, has_x, has_z = op.value(row)
        if v is None:
            return "x" if has_x else ("z" if has_z else "?")
        if op.sel_width == 1 or op.signed:
            return str(v)
        return f"0x{v:0{max(1, (op.sel_width + 3) // 4)}x}"

    def _cycle_tick(self, clk: SignalRef, edge: str, cycle_index: int) -> int | None:
        row = self.require().execute(
            "SELECT tick FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? AND cycle_index=?", (clk.signal_id, edge, cycle_index)
        ).fetchone()
        return int(row[0]) if row else None

    def render_waveform(
        self,
        signals: list[str],
        clock: str,
        start_cycle: int = 0,
        cycles: int = 32,
        edge: str = "rise",
        sample: str = "before",
        format: str = "text",
        decode: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """A picture of a few signals over consecutive clock cycles: one value per cycle, sampled like
        find_times. format="text" is a fixed-width timing diagram to show inline; "wavedrom" is WaveDrom
        JSON (renders as SVG); "both" returns both. decode={"instr": "rv32"} shows that signal's
        values as RISC-V assembly."""
        try:
            need = self._index_required("runs")
            if need:
                return need
            if format not in RENDER_FORMATS:
                return fail("bad_format", f"format must be one of: {', '.join(RENDER_FORMATS)}", {"allowed": list(RENDER_FORMATS)})
            if sample not in FIND_SAMPLES:
                return fail("bad_sample", f"sample must be one of: {', '.join(FIND_SAMPLES)}", {"allowed": list(FIND_SAMPLES)})
            if not signals or len(signals) > RENDER_MAX_SIGNALS:
                return fail("bad_query", f"give 1 to {RENDER_MAX_SIGNALS} signals")
            decode = dict(decode or {})
            bad_decode = {k: v for k, v in decode.items() if k not in signals or v not in DECODERS}
            if bad_decode:
                return fail("bad_decode", f"decode maps a name from signals to one of: {', '.join(DECODERS)}", {"invalid": bad_decode, "allowed": list(DECODERS)})
            clk = self._require_clock(clock, edge)
            if isinstance(clk, dict):
                return clk
            ops: list[Operand] = []
            for name in signals:
                op = self._operand(str(name))
                if isinstance(op, dict):
                    return op
                ops.append(op)
            start_cycle, cycles = int(start_cycle), max(1, min(int(cycles), RENDER_MAX_CYCLES))
            ticks = []
            for cyc in range(start_cycle, start_cycle + cycles):
                tick = self._cycle_tick(clk, edge, cyc)
                if tick is None:
                    break
                ticks.append(tick)
            if not ticks:
                return fail("cycle_out_of_range", f"{self._name(clk)} has no {edge}-edge cycle {start_cycle} in the index", {"start_cycle": start_cycle})
            end_cycle = start_cycle + len(ticks) - 1
            limitations = [f"one value per cycle, sampled {'just before' if sample == 'before' else 'at'} each {edge} edge; changes between edges are not shown"]
            if len(ticks) < cycles:
                limitations.append(f"stopped at cycle {end_cycle}, the last {edge} edge in the index")
            if int(cycles) > RENDER_MAX_CYCLES:
                limitations.append(f"cycles capped at {RENDER_MAX_CYCLES}; page with start_cycle")

            # Per signal, the value text in each cycle ("?" when there is no sample before the first edge).
            ids = {op.signal_id for op in ops}
            vals: list[list[str]] = [[] for _ in ops]
            for tick in ticks:
                st = tick - 1 if sample == "before" else tick
                held = self._held_rows(ids, st) if st >= self._lo() else {}
                for i, op in enumerate(ops):
                    vals[i].append(self._operand_text(op, held[op.signal_id]) if op.signal_id in held else "?")
            for i, name in enumerate(signals):
                if str(name) in decode:
                    fn = DECODERS[decode[str(name)]]
                    vals[i] = [fn(int(v, 16)) if v.startswith("0x") else v for v in vals[i]]
            # Rows carry the names the caller asked for (short, and bit-selects stay visible).
            clk_name, sig_names = str(clock), [str(name) for name in signals]

            data: dict[str, Any] = {"clock": self._name(clk), "edge": edge, "sample": sample, "start_cycle": start_cycle, "end_cycle": end_cycle,
                                    "start_time": self.format_tick(ticks[0]), "end_time": self.format_tick(ticks[-1])}
            if format in ("text", "both"):
                w = max([len(str(end_cycle)), 3] + [len(v) for row in vals for v in row])
                label_w = max(len("cycle"), *(len(n) for n in sig_names))
                lines = [f"{'cycle':<{label_w}} | " + " ".join(f"{c:<{w}}" for c in range(start_cycle, end_cycle + 1))]
                for name, op, row in zip(sig_names, ops, vals):
                    cells = []
                    for k, v in enumerate(row):
                        if op.sel_width == 1 and v in ("0", "1"):
                            cells.append(("‾" if v == "1" else "_") * w)
                        elif op.sel_width == 1 or v in ("x", "z", "?"):
                            cells.append(v * w)
                        else:
                            cells.append(f"{v:<{w}}" if k == 0 or v != row[k - 1] else "." * w)
                    lines.append(f"{name:<{label_w}} | " + " ".join(cells))
                data["text"] = "\n".join(lines)
            if format in ("wavedrom", "both"):
                lanes: list[dict[str, Any]] = [{"name": clk_name, "wave": ("p" if edge == "rise" else "n") + "." * (len(ticks) - 1)}]
                for name, op, row in zip(sig_names, ops, vals):
                    wave, bus = [], []
                    for k, v in enumerate(row):
                        if k and v == row[k - 1]:
                            wave.append(".")
                        elif v in ("x", "z", "?"):
                            wave.append("z" if v == "z" else "x")
                        elif op.sel_width == 1:
                            wave.append(v)
                        else:
                            wave.append("=")
                            bus.append(v)
                    lane: dict[str, Any] = {"name": name, "wave": "".join(wave)}
                    if bus:
                        lane["data"] = bus
                    lanes.append(lane)
                data["wavedrom"] = {"signal": lanes, "head": {"tick": start_cycle}}
            return ok("ok", f"{len(ops)} signal(s) over cycles {start_cycle}..{end_cycle} of {self._name(clk)}", data, limitations=limitations)
        except Exception as exc:
            return fail("render_waveform_failed", str(exc))

    def check_property(
        self,
        clock: str,
        antecedent: list[dict[str, Any]],
        consequent: list[dict[str, Any]] | None = None,
        consequent_stable: list[str] | None = None,
        delay: Any = None,
        edge: str = "rise",
        sample: str = "before",
        start: str | int | None = None,
        end: str | int | None = None,
        limit: int = 3,
    ) -> dict[str, Any]:
        """Offline assertion over clock cycles: whenever antecedent holds, the consequent must follow.

        consequent: conditions that must hold in at least one cycle of the delay window after the
        antecedent cycle (SVA "|-> ##[m:n]"; default delay 0, the same cycle).
        consequent_stable: signals that must keep the value they had on the antecedent cycle through
        cycle +n (default n=1, the next cycle).
        Returns counts and the first few violations only.
        """
        try:
            need = self._index_required("runs")
            if need:
                return need
            if not antecedent:
                return fail("bad_query", "antecedent must be non-empty")
            if not consequent and not consequent_stable:
                return fail("bad_query", "give consequent conditions, consequent_stable signals, or both")
            if sample not in FIND_SAMPLES:
                return fail("bad_sample", f"sample must be one of: {', '.join(FIND_SAMPLES)}", {"allowed": list(FIND_SAMPLES)})
            clk = self._require_clock(clock, edge)
            if isinstance(clk, dict):
                return clk
            ids: list[int] = []
            ante, errors = self._compile_conditions(antecedent, ids)
            cons, cons_errors = self._compile_conditions(consequent or [], ids)
            errors += cons_errors
            stable_ops: list[Operand] = []
            for name in consequent_stable or []:
                op = self._operand(str(name))
                if isinstance(op, dict):
                    errors.append({"signal": name, "status": op.get("status"), "summary": op.get("summary")})
                    continue
                if op.signal_id not in ids:
                    ids.append(op.signal_id)
                op.index = ids.index(op.signal_id)
                stable_ops.append(op)
            if errors:
                return fail("bad_condition", "One or more conditions could not be evaluated", {"errors": errors})
            try:
                d_lo, d_hi = parse_delay(delay, (0, 0) if cons else (1, 1))
            except ValueError as exc:
                return fail("bad_delay", str(exc))
            window = self._window(start, end)
            if isinstance(window, dict):
                return window
            a, b = window
            limit = max(0, min(int(limit), 50))

            # Streaming check: antecedents wait in order until their window is satisfied, violated, or cut off.
            pend_c: deque[int] = deque()
            pend_s: deque[int] = deque()
            remaining: dict[int, int] = {}
            failed: dict[int, str] = {}
            stable_change: dict[int, int] = {}
            checked = passed = violation_count = 0
            violations: list[int] = []  # the first `limit` violating antecedents (positions)
            unresolved = 0
            base: int | None = None
            prev_key: tuple[Any, ...] | None = None
            n = 0
            skipped: list[int] = []

            def resolve(i: int, reason: str | None) -> None:
                nonlocal passed, violation_count
                if reason is not None and i not in failed:
                    failed[i] = reason
                remaining[i] -= 1
                if remaining[i] == 0:
                    del remaining[i]
                    if i in failed:
                        violation_count += 1
                        if len(violations) < limit:
                            violations.append(i)
                        else:
                            failed.pop(i, None)
                            stable_change.pop(i, None)
                    else:
                        passed += 1

            for j, (cyc, _edge_tick, _st, rows) in enumerate(self._cycle_rows(clk, edge, sample, ids, a, b, skipped)):
                if base is None:
                    base = cyc
                n = j + 1
                if cons:
                    while pend_c and d_hi is not None and pend_c[0] + d_hi < j:
                        resolve(pend_c.popleft(), "consequent did not hold in its window")
                    c_ok = all(c.holds(rows) for c in cons)
                    if c_ok:
                        while pend_c and pend_c[0] + d_lo <= j:
                            resolve(pend_c.popleft(), None)
                if stable_ops:
                    key = tuple(int(rows[op.index]["value_id"]) if op._whole else op.value(rows[op.index]) for op in stable_ops)
                    if prev_key is not None and key != prev_key:
                        while pend_s:
                            i = pend_s.popleft()
                            stable_change.setdefault(i, j)
                            resolve(i, "a stable signal changed")
                    prev_key = key
                    while pend_s and d_hi is not None and pend_s[0] + d_hi <= j:
                        resolve(pend_s.popleft(), None)
                if all(c.holds(rows) for c in ante):
                    checked += 1
                    remaining[j] = (1 if cons else 0) + (1 if stable_ops else 0)
                    if cons:
                        if d_lo == 0 and c_ok:
                            resolve(j, None)
                        else:
                            pend_c.append(j)
                    if stable_ops:
                        if d_hi == 0:
                            resolve(j, None)
                        else:
                            pend_s.append(j)
            # Window ends: bounded checks still open are cut off; '$' consequents never came.
            for pending, never in ((pend_c, "consequent never held before the window ended"), (pend_s, None)):
                for i in list(pending):
                    if i not in remaining:
                        continue
                    if d_hi is None:
                        resolve(i, never)
                    elif i in failed:  # already violated its other check
                        remaining[i] = 1
                        resolve(i, None)
                    else:
                        remaining.pop(i)
                        unresolved += 1
            examples = []
            all_ops = [c.left for c in ante] + [c.left for c in cons] + [c.right for c in cons if c.right is not None] + stable_ops
            labels = list(dict.fromkeys(op.label for op in all_ops))
            prefix, short_labels = _compact_names(labels)
            short_of = dict(zip(labels, short_labels))
            for i in sorted(violations)[:limit]:
                cyc = (base or 0) + i
                tick = self._cycle_tick(clk, edge, cyc)
                ex: dict[str, Any] = {"cycle": cyc, "time": self.format_tick(tick) if tick is not None else None, "reason": failed.get(i, "")}
                if cons:
                    hi = "end" if d_hi is None else cyc + d_hi
                    ex["window"] = f"{cyc + d_lo}..{hi}"
                sample_tick = (tick - (1 if sample == "before" else 0)) if tick is not None else None
                ops = [c.left for c in ante] + [c.left for c in cons] + [c.right for c in cons if c.right is not None] + stable_ops
                uniq = list({op.label: op for op in ops}.values())
                if sample_tick is not None and sample_tick >= self._lo():
                    held = self._held_rows({op.signal_id for op in uniq}, sample_tick)
                    ex["values"] = {short_of[op.label]: self._operand_text(op, held[op.signal_id]) for op in uniq if op.signal_id in held}
                if i in stable_change:
                    ccyc = (base or 0) + stable_change[i]
                    ctick = self._cycle_tick(clk, edge, ccyc)
                    ex["changed_at_cycle"] = ccyc
                    if ctick is not None:
                        st = ctick - (1 if sample == "before" else 0)
                        held = self._held_rows({op.signal_id for op in stable_ops}, st)
                        ex["values_at_change"] = {short_of[op.label]: self._operand_text(op, held[op.signal_id]) for op in stable_ops if op.signal_id in held}
                examples.append(ex)
            delay_text = (f"##[{d_lo}:{'$' if d_hi is None else d_hi}]" if d_hi != d_lo else f"##{d_lo}")
            parts = []
            if cons:
                parts.append(f"{delay_text} " + " && ".join(c.short() for c in cons))
            if stable_ops:
                parts.append(f"$stable({', '.join(op.label for op in stable_ops)}) through +{'end' if d_hi is None else d_hi}")
            prop = f"{' && '.join(c.short() for c in ante)} |-> {' and '.join(parts)}"
            # Antecedents whose window runs past the end are counted in checked but decide nothing.
            status = "vacuous" if checked == 0 else ("violated" if violation_count else ("inconclusive" if passed == 0 else "pass"))
            data: dict[str, Any] = {
                "property": prop,
                "clock": self._name(clk),
                "edge": edge,
                "sample": sample,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "cycles_scanned": n,
                "checked": checked,
                "passed": passed,
                "violations": violation_count,
                "unresolved_at_window_end": unresolved,
                "first_violations": examples,
            }
            if examples and prefix:
                data["prefix"] = prefix
            limitations = ["evidence over the sampled cycles in the window, not a formal proof"]
            if unresolved:
                limitations.append(f"{unresolved} antecedent(s) near the window end could not be decided because their window runs past it")
            if skipped:
                limitations.append(f"{len(skipped)} cycle(s) at the start had no pre-edge sample and were skipped")
            summary = {
                "pass": f"Property holds on all {passed} decided antecedent cycle(s)" + (f"; {unresolved} undecided at the window end" if unresolved else ""),
                "inconclusive": f"None of {checked} antecedent cycle(s) could be decided: each window runs past the end of the dump",
                "violated": f"{violation_count} violation(s) in {checked} antecedent cycle(s); first at cycle {examples[0]['cycle'] if examples else '?'}",
                "vacuous": "Antecedent never held in the window (vacuous)",
            }[status]
            return ok(status, summary, data, limitations=limitations)
        except Exception as exc:
            return fail("check_property_failed", str(exc))

    def histogram(
        self,
        signal: str,
        clock: str,
        when: list[dict[str, Any]] | None = None,
        bins: list[list[Any]] | None = None,
        edge: str = "rise",
        sample: str = "before",
        start: str | int | None = None,
        end: str | int | None = None,
        signed: bool = False,
        max_values: int = 64,
    ) -> dict[str, Any]:
        """Count a signal's sampled values per clock cycle (optionally only where `when` holds, optionally binned)."""
        try:
            need = self._index_required("runs")
            if need:
                return need
            if sample not in FIND_SAMPLES:
                return fail("bad_sample", f"sample must be one of: {', '.join(FIND_SAMPLES)}", {"allowed": list(FIND_SAMPLES)})
            clk = self._require_clock(clock, edge)
            if isinstance(clk, dict):
                return clk
            op = self._operand(str(signal), signed=signed)
            if isinstance(op, dict):
                return op
            ids = [op.signal_id]
            op.index = 0
            conds, errors = self._compile_conditions(when or [], ids)
            if errors:
                return fail("bad_condition", "One or more conditions could not be evaluated", {"errors": errors})
            w = op.sel_width
            max_v = (1 << (w - 1)) - 1 if signed else (1 << w) - 1
            parsed_bins: list[tuple[int, int, str]] = []
            for item in bins or []:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    return fail("bad_bins", "bins must be [[lo, hi], ...]; hi may be 'max'")
                try:
                    lo_b = parse_number(item[0], allow_negative=signed)
                    hi_b = max_v if str(item[1]).strip().lower() in ("max", "$") else parse_number(item[1], allow_negative=signed)
                except ValueError as exc:
                    return fail("bad_bins", str(exc))
                if hi_b < lo_b:
                    return fail("bad_bins", f"bin {item!r} has hi < lo")
                parsed_bins.append((lo_b, hi_b, f"{lo_b}..{hi_b}"))
            window = self._window(start, end)
            if isinstance(window, dict):
                return window
            a, b = window
            max_values = max(1, min(int(max_values), 1000))
            counts: Counter[Any] = Counter()
            total = 0
            skipped: list[int] = []
            for _cyc, _et, _st, rows in self._cycle_rows(clk, edge, sample, ids, a, b, skipped):
                if all(c.holds(rows) for c in conds):
                    v, has_x, has_z = op.value(rows[0])
                    counts[v if v is not None else ("x" if has_x else "z")] += 1
                    total += 1
            unknown = {k: counts.pop(k) for k in ("x", "z") if k in counts}
            radix = "decimal" if w <= 16 or signed else "hex"

            def show(v: int) -> str:
                return str(v) if radix == "decimal" else f"0x{v:x}"

            data: dict[str, Any] = {
                "signal": op.label,
                "clock": self._name(clk),
                "when": [c.describe() for c in conds],
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "sampled_cycles": total,
                "radix": radix,
                "unknown": unknown,
            }
            if parsed_bins:
                bin_counts = [0] * len(parsed_bins)
                other = 0
                for v, c in counts.items():
                    for k, (lo_b, hi_b, _label) in enumerate(parsed_bins):
                        if lo_b <= v <= hi_b:
                            bin_counts[k] += c
                            break
                    else:
                        other += c
                data["bins"] = {label: bin_counts[k] for k, (_lo, _hi, label) in enumerate(parsed_bins)}
                data["other"] = other
            else:
                distinct = len(counts)
                kept = dict(counts.most_common(max_values))
                data["distinct_values"] = distinct
                data["values"] = {show(v): kept[v] for v in sorted(kept)}
                if distinct > max_values:
                    data["other"] = {"distinct": distinct - max_values, "count": sum(c for v, c in counts.items() if v not in kept)}
            limitations = []
            if skipped:
                limitations.append(f"{len(skipped)} cycle(s) at the start had no pre-edge sample and were skipped")
            if total == 0:
                return ok("no_match", "No cycle matched the when-conditions in the window", data, limitations=limitations)
            return ok("ok", f"{op.label}: {total} sampled cycle(s), {len(counts)} distinct known value(s)", data, limitations=limitations)
        except Exception as exc:
            return fail("histogram_failed", str(exc))

    def _defined_clocks(self) -> list[tuple[SignalRef, str]]:
        rows = self.require().execute("SELECT DISTINCT clock_signal_id, edge_kind FROM clock_edges").fetchall()
        sigs = {s.signal_id: s for s in self._signals_by_ids(int(r[0]) for r in rows)}
        return [(sigs[int(r[0])], r[1]) for r in rows if int(r[0]) in sigs]

    def explain_time(
        self,
        time_value: str | int,
        scope: str | None = None,
        cycles: int = 2,
        clock: str | None = None,
        edge: str = "rise",
        radius: str | int | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        """What happened around one time (e.g. an assertion hit): signals in scope that changed within
        +/- cycles (or radius), nearest first, with values before and after, plus the x/z report there."""
        try:
            for level in ("changes", "runs", "edges"):
                need = self._index_required(level)
                if need:
                    return need
            con = self.require()
            t = self.parse_tick(time_value)
            bad = self._check_tick_range(t)
            if bad:
                return bad
            limit = max(1, min(int(limit), 200))
            clk: SignalRef | None = None
            clock_ids: set[int] = {s.signal_id for s, _ in self._defined_clocks()}
            if radius is None:
                if clock is not None:
                    got = self._require_clock(clock, edge)
                    if isinstance(got, dict):
                        return got
                    clk = got
                else:
                    defined = self._defined_clocks()
                    if len(defined) != 1:
                        return fail(
                            "clock_required",
                            "give radius, or a clock (define_clock first)" + ("; several clocks are defined" if defined else ""),
                            {"defined_clocks": [f"{self._name(s)} ({e})" for s, e in defined]},
                        )
                    clk, edge = defined[0]
                cycles = max(0, min(int(cycles), 1000))
                here = con.execute(
                    "SELECT cycle_index FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? AND tick<=? ORDER BY tick DESC LIMIT 1",
                    (clk.signal_id, edge, t),
                ).fetchone()
                c0 = int(here[0]) if here else 0
                lo_t = self._cycle_tick(clk, edge, max(0, c0 - cycles))
                last = con.execute(
                    "SELECT tick FROM clock_edges WHERE clock_signal_id=? AND edge_kind=? AND cycle_index<=? ORDER BY cycle_index DESC LIMIT 1",
                    (clk.signal_id, edge, c0 + cycles + 1),
                ).fetchone()
                a = min(lo_t if lo_t is not None else t, t)
                b = max(int(last[0]) - 1 if last and here else t, t)
            else:
                rad = parse_radius_to_ticks(radius, self._timescale())
                a, b = t - rad, t + rad
            a = max(self._lo(), a)
            b = min(int(self.meta.get("max_tick", 0)), b)
            sigs = self._signals_in_scope(scope)
            if isinstance(sigs, dict):
                return sigs
            sigs, subset_note = self._only_indexed(sigs)
            sigs = [s for s in sigs if s.signal_id not in clock_ids]
            by_id = {s.signal_id: s for s in sigs}
            stats: dict[int, tuple[int, int, int]] = {}
            ids = list(by_id)
            for i in range(0, len(ids), _SQL_CHUNK):
                chunk = ids[i:i + _SQL_CHUNK]
                for r in con.execute(
                    f"SELECT signal_id, COUNT(*), MIN(tick), MAX(tick) FROM changes WHERE signal_id IN ({','.join('?' * len(chunk))}) AND tick BETWEEN ? AND ? GROUP BY signal_id",
                    (*chunk, a, b),
                ):
                    stats[int(r[0])] = (int(r[1]), int(r[2]), int(r[3]))

            def distance(sid: int) -> int:
                n, first, last = stats[sid]
                if first <= t <= last:
                    # Nearest change to t inside the span.
                    row = con.execute(
                        "SELECT MIN(ABS(tick - ?)) FROM changes WHERE signal_id=? AND tick BETWEEN ? AND ?", (t, sid, a, b)
                    ).fetchone()
                    return int(row[0])
                return min(abs(first - t), abs(last - t))

            ranked = sorted(stats, key=lambda sid: (distance(sid), by_id[sid].full_path))
            shown = ranked[:limit]
            before = self._held_rows(shown, max(self._lo(), a - 1) if a > self._lo() else a)
            after = self._held_rows(shown, b)
            prefix, rel = _compact_names([self._name(by_id[sid]) for sid in shown])
            rows_out = []
            for sid, nm in zip(shown, rel):
                sig = by_id[sid]
                n, first, last = stats[sid]
                rb, ra = before.get(sid), after.get(sid)
                rows_out.append([
                    nm, n, self.format_tick(first), self.format_tick(last),
                    display_value(rb, sig.width) if rb is not None else None,
                    display_value(ra, sig.width) if ra is not None else None,
                ])
            xr = self.x_report(t, scope, 10)
            x_part: dict[str, Any] = {"unknown_count": 0}
            if xr.get("ok") and xr["data"].get("signals"):
                x_part = {
                    "unknown_count": xr["data"]["unknown_count"],
                    "columns": ["signal", "value", "unknown_since"],
                    "rows": [[e["signal"], e["value"], e["unknown_since_time"]] for e in xr["data"]["signals"]],
                }
            data: dict[str, Any] = {
                "time": self.format_tick(t),
                "window": [self.format_tick(a), self.format_tick(b)],
                "scope": scope,
                "clock": self._name(clk) if clk else None,
                "cycles": cycles if clk else None,
                "changed_count": len(stats),
                "prefix": prefix or None,
                "columns": ["signal", "changes", "first", "last", "before", "after"],
                "rows": rows_out,
                "truncated": len(stats) > limit,
                "x_report": x_part,
            }
            limitations = ["defined clocks are left out; rows are ordered by how close their nearest change is to the time", *subset_note]
            summary = f"{len(stats)} signal(s) changed between {self.format_tick(a)} and {self.format_tick(b)}"
            if x_part["unknown_count"]:
                summary += f"; {x_part['unknown_count']} hold x/z at {self.format_tick(t)}"
            return ok("ok", summary, data, limitations=limitations)
        except Exception as exc:
            return fail("explain_time_failed", str(exc))

    def first_divergence(
        self,
        other_vcd: str,
        signals: list[str] | None = None,
        scope: str | None = None,
        start: str | int | None = None,
        end: str | int | None = None,
        other_cache_dir: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Compare this waveform (run A) with another VCD (run B) and report where they first differ."""
        other: sqlite3.Connection | None = None
        try:
            limit = max(1, min(int(limit), 10000))
            setup = self._diff_setup(other_vcd, signals, scope, start, end, other_cache_dir)
            if isinstance(setup, dict):
                return setup
            other = setup.other
            other_vcd, a, b = setup.other_vcd, setup.a, setup.b
            common, only_a, only_b, width_mismatch = setup.common, setup.only_a, setup.only_b, setup.width_mismatch

            found: list[tuple[int, SignalRef, int, sqlite3.Row, sqlite3.Row]] = []
            for sig, sid_b in common:
                hit = self._first_run_difference(self.require(), sig.signal_id, other, sid_b, a, b)
                if hit is not None:
                    found.append((hit[0], sig, sid_b, hit[1], hit[2]))
            found.sort(key=lambda item: (item[0], item[1].full_path))

            def shown(row: sqlite3.Row, width: int) -> str:
                return display_value(row, width)

            entries = [
                {"signal": sig.full_path, "tick": tick, "time": self.format_tick(tick), "value_a": shown(ra, sig.width), "value_b": shown(rb, sig.width)}
                for tick, sig, _sid_b, ra, rb in found[:limit]
            ]
            data: dict[str, Any] = {
                "other_vcd": str(Path(other_vcd).expanduser().resolve()),
                "start_tick": a,
                "end_tick": b,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "compared_count": len(common),
                "diverged_count": len(found),
                "first_divergence_tick": found[0][0] if found else None,
                "first_divergence_time": self.format_tick(found[0][0]) if found else None,
                "signals": entries,
                "truncated": len(found) > limit,
                "only_in_a_count": len(only_a),
                "only_in_b_count": len(only_b),
                "only_in_a": only_a[:20],
                "only_in_b": only_b[:20],
                "width_mismatch": width_mismatch[:20],
                "context": None,
            }
            limitations = self._diff_limitations(setup)
            if data["truncated"]:
                limitations.append("signal list truncated at limit")
            if not found:
                return ok(
                    "no_match",
                    f"No divergence across {len(common)} common signal(s) between {self.format_tick(a)} and {self.format_tick(b)}",
                    data,
                    limitations=limitations,
                )
            first_tick = found[0][0]
            if first_tick > 0:
                before = first_tick - 1
                ctx = []
                for _tick, sig, sid_b, _ra, _rb in found[: min(limit, 10)]:
                    ra = self._held_row_in(self.require(), sig.signal_id, before)
                    rb = self._held_row_in(other, sid_b, before)
                    ctx.append({
                        "signal": sig.full_path,
                        "value_a": shown(ra, sig.width) if ra else None,
                        "value_b": shown(rb, sig.width) if rb else None,
                    })
                data["context"] = {"tick": before, "time": self.format_tick(before), "values": ctx}
            top = entries[0]
            summary = (
                f"First divergence at {top['time']} on {top['signal']} (A={top['value_a']}, B={top['value_b']}); "
                f"{len(found)} of {len(common)} compared signal(s) diverge by {self.format_tick(b)}"
            )
            return ok("ok", summary, data, limitations=limitations)
        except Exception as exc:
            return fail("first_divergence_failed", str(exc))
        finally:
            if other is not None:
                other.close()

    def _diff_setup(
        self,
        other_vcd: str,
        signals: list[str] | None,
        scope: str | None,
        start: str | int | None,
        end: str | int | None,
        other_cache_dir: str | None,
    ) -> "_DiffSetup | dict[str, Any]":
        """Index run B, check timescales and window, and pair signals of A with B by full path and width."""
        need = self._index_required("runs")
        if need:
            return need
        other_vcd = str(self._prepare(other_vcd, other_cache_dir or self.cache_dir)[0])
        stats = build_database(other_vcd, other_cache_dir or self.cache_dir, level="full")
        other = connect(stats.db_path, readonly=True)
        try:
            meta_b = {r["key"]: r["value"] for r in other.execute("SELECT key, value FROM meta")}
            ts_a = self._timescale()
            ts_b = Timescale(int(meta_b["timescale_number"]), meta_b["timescale_unit"])
            if ts_a != ts_b:
                return fail(
                    "timescale_mismatch",
                    f"timescales differ: {ts_a.number}{ts_a.unit} vs {ts_b.number}{ts_b.unit}; WaveQ does not convert between them",
                    {"timescale_a": f"{ts_a.number}{ts_a.unit}", "timescale_b": f"{ts_b.number}{ts_b.unit}"},
                )
            max_a = int(self.meta.get("max_tick", 0))
            max_b = int(meta_b.get("max_tick", 0))
            common_max = min(max_a, max_b)
            lo = max(self._lo(), int(meta_b.get("index_start_tick", 0)))
            a = self.parse_tick(start) if start is not None else lo
            b = self.parse_tick(end) if end is not None else common_max
            if b < a:
                return fail("bad_range", "end must be >= start")
            if a < lo or b > common_max:
                return fail(
                    "time_out_of_range",
                    f"window {self.format_tick(a)}..{self.format_tick(b)} is outside the common range {self.format_tick(lo)}..{self.format_tick(common_max)}",
                    {"start_tick": a, "end_tick": b, "min_tick": lo, "max_tick": common_max},
                )

            # Select signals in A, then find the same full paths in B.
            if signals:
                chosen: list[SignalRef] = []
                errors = []
                for name in signals:
                    sig = self.get_signal(name)
                    if isinstance(sig, dict):
                        errors.append({"signal": name, "status": sig.get("status"), "summary": sig.get("summary"), "data": sig.get("data")})
                    else:
                        chosen.append(sig)
                chosen = list({s.signal_id: s for s in chosen}.values())
                rows_b = {r["full_path"]: r for r in other.execute("SELECT * FROM signals")}
                for sig in chosen:
                    if sig.full_path not in rows_b:
                        errors.append({"signal": sig.full_path, "status": "not_in_other_run", "summary": f"{sig.full_path} is not present in {other_vcd}"})
                if errors:
                    return fail("partial_failure", "One or more signal lookups failed", {"errors": errors})
                sel_a = chosen
                paths_b = {s.full_path for s in chosen}
            elif scope:
                scoped = self._signals_in_scope(scope)
                if isinstance(scoped, dict):
                    return scoped
                sel_a = scoped
                rows_b = {r["full_path"]: r for r in other.execute("SELECT * FROM signals") if self._scope_matches(r["scope"], scope)}
                paths_b = set(rows_b)
            else:
                sel_a = [SignalRef.from_row(r) for r in self.require().execute("SELECT * FROM signals ORDER BY full_path")]
                rows_b = {r["full_path"]: r for r in other.execute("SELECT * FROM signals")}
                paths_b = set(rows_b)
            # Presence is judged on every signal in A; comparison only on the ones both runs indexed.
            paths_a = {s.full_path for s in sel_a}
            sel_a, subset_note = self._only_indexed(sel_a)
            if meta_b.get("index_subset") == "1":
                indexed_b = {int(r[0]) for r in other.execute("SELECT signal_id FROM indexed_signals")}
                rows_b = {k: v for k, v in rows_b.items() if int(v["signal_id"]) in indexed_b}
            only_a = sorted(paths_a - paths_b)
            only_b = sorted(paths_b - paths_a)
            common: list[tuple[SignalRef, int]] = []
            width_mismatch: list[str] = []
            for sig in sel_a:
                row_b = rows_b.get(sig.full_path)
                if row_b is None:
                    continue
                if int(row_b["width"]) != sig.width:
                    width_mismatch.append(sig.full_path)
                    continue
                common.append((sig, int(row_b["signal_id"])))
            if not common:
                return fail(
                    "no_common_signals",
                    "No signals with the same full path and width exist in both runs",
                    {"only_in_a_count": len(only_a), "only_in_b_count": len(only_b), "only_in_a": only_a[:20], "only_in_b": only_b[:20]},
                )
            setup = _DiffSetup(other, str(Path(other_vcd).expanduser().resolve()), a, b, common, only_a, only_b, width_mismatch, subset_note, max_a, max_b)
            other = None  # handed to the caller
            return setup
        finally:
            if other is not None:
                other.close()

    def _diff_limitations(self, setup: "_DiffSetup") -> list[str]:
        limitations: list[str] = list(setup.subset_note)
        if setup.max_a != setup.max_b:
            longer = "A" if setup.max_a > setup.max_b else "B"
            limitations.append(f"run {longer} is longer (A ends at {self.format_tick(setup.max_a)}, B at {self.format_tick(setup.max_b)}); only the common range was compared")
        if setup.only_a or setup.only_b:
            limitations.append(f"{len(setup.only_a)} signal(s) only in A and {len(setup.only_b)} only in B were not compared")
        if setup.width_mismatch:
            limitations.append(f"{len(setup.width_mismatch)} signal(s) have different widths in the two runs and were not compared")
        return limitations

    def diff_summary(
        self,
        other_vcd: str,
        signals: list[str] | None = None,
        scope: str | None = None,
        clock: str | None = None,
        edge: str = "rise",
        sample: str = "before",
        start: str | int | None = None,
        end: str | int | None = None,
        other_cache_dir: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Per signal: where run A and run B first differ and for how long (cycles with a clock, else ticks).

        Made for mutation and regression runs: one row per diverging signal, nothing else.
        """
        setup: _DiffSetup | dict[str, Any] | None = None
        try:
            limit = max(1, min(int(limit), 10000))
            if clock is not None and sample not in FIND_SAMPLES:
                return fail("bad_sample", f"sample must be one of: {', '.join(FIND_SAMPLES)}", {"allowed": list(FIND_SAMPLES)})
            clk: SignalRef | None = None
            if clock is not None:
                got = self._require_clock(clock, edge)
                if isinstance(got, dict):
                    return got
                clk = got
            setup = self._diff_setup(other_vcd, signals, scope, start, end, other_cache_dir)
            if isinstance(setup, dict):
                return setup
            a, b = setup.a, setup.b
            rows_out: list[list[Any]] = []
            if clk is None:
                for sig, sid_b in setup.common:
                    first, intervals, ticks = self._run_differences(self.require(), sig.signal_id, setup.other, sid_b, a, b)
                    if first is not None:
                        rows_out.append([self._name(sig), first, ticks, intervals])
                rows_out.sort(key=lambda r: (r[1], r[0]))
                columns = ["signal", "first_divergence", "divergent_ticks", "intervals"]
                table_rows = [[r[0], self.format_tick(r[1]), r[2], r[3]] for r in rows_out[:limit]]
                cycles_compared = None
            else:
                ids_a = [sig.signal_id for sig, _ in setup.common]
                ids_b = [sid_b for _, sid_b in setup.common]
                first_c: list[int | None] = [None] * len(ids_a)
                n_div = [0] * len(ids_a)
                runs = [0] * len(ids_a)
                prev_div = [False] * len(ids_a)
                sampler_b: Callable[[int], tuple[sqlite3.Row, ...]] | None = None
                skipped: list[int] = []
                cycles_compared = 0

                def key(row: sqlite3.Row) -> Any:
                    return row["int_value"] if row["int_value"] is not None else row["raw_value"]

                for cyc, _edge_tick, st, rows_a in self._cycle_rows(clk, edge, sample, ids_a, a, b, skipped):
                    if sampler_b is None:
                        sampler_b = self._sampler(ids_b, st, b, setup.other)
                    rows_b = sampler_b(st)
                    cycles_compared += 1
                    for i, (ra, rb) in enumerate(zip(rows_a, rows_b)):
                        div = key(ra) != key(rb)
                        if div:
                            n_div[i] += 1
                            if first_c[i] is None:
                                first_c[i] = cyc
                            if not prev_div[i]:
                                runs[i] += 1
                        prev_div[i] = div
                for i, (sig, _sid_b) in enumerate(setup.common):
                    if first_c[i] is not None:
                        rows_out.append([self._name(sig), first_c[i], n_div[i], runs[i]])
                rows_out.sort(key=lambda r: (r[1], r[0]))
                columns = ["signal", "first_divergent_cycle", "divergent_cycles", "stretches"]
                table_rows = rows_out[:limit]
            prefix, short = _compact_names([r[0] for r in table_rows])
            for r, nm in zip(table_rows, short):
                r[0] = nm
            data: dict[str, Any] = {
                "other_vcd": setup.other_vcd,
                "start_time": self.format_tick(a),
                "end_time": self.format_tick(b),
                "compared_count": len(setup.common),
                "diverged_count": len(rows_out),
                "prefix": prefix or None,
                "columns": columns,
                "rows": table_rows,
                "truncated": len(rows_out) > limit,
                "only_in_a_count": len(setup.only_a),
                "only_in_b_count": len(setup.only_b),
            }
            if clk is not None:
                data.update({"clock": self._name(clk), "edge": edge, "sample": sample, "cycles_compared": cycles_compared})
            limitations = self._diff_limitations(setup)
            if data["truncated"]:
                limitations.append("signal list truncated at limit")
            if not rows_out:
                return ok("no_match", f"No divergence across {len(setup.common)} common signal(s) between {self.format_tick(a)} and {self.format_tick(b)}", data, limitations=limitations)
            top = rows_out[0]
            where = f"cycle {top[1]}" if clk is not None else self.format_tick(top[1])
            return ok("ok", f"{len(rows_out)} of {len(setup.common)} signal(s) diverge; first: {top[0]} at {where}", data, limitations=limitations)
        except Exception as exc:
            return fail("diff_summary_failed", str(exc))
        finally:
            if setup is not None and not isinstance(setup, dict):
                setup.other.close()

    @staticmethod
    def _run_differences(
        con_a: sqlite3.Connection, sid_a: int, con_b: sqlite3.Connection, sid_b: int, a: int, b: int
    ) -> tuple[int | None, int, int]:
        """Walk both runs tables over [a, b]: (first differing tick, number of differing stretches, differing ticks)."""

        def cursor(con: sqlite3.Connection, sid: int) -> sqlite3.Cursor:
            first = con.execute(
                "SELECT start_tick FROM signal_runs WHERE signal_id=? AND start_tick<=? ORDER BY start_tick DESC LIMIT 1", (sid, a)
            ).fetchone()
            lo = int(first[0]) if first else a
            return con.execute(
                """
                SELECT r.end_tick, v.raw_value, v.int_value
                FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
                WHERE r.signal_id=? AND r.start_tick BETWEEN ? AND ? ORDER BY r.start_tick
                """,
                (sid, lo, b),
            )

        def key(row: sqlite3.Row) -> Any:
            return row["int_value"] if row["int_value"] is not None else row["raw_value"]

        cur_a, cur_b = cursor(con_a, sid_a), cursor(con_b, sid_b)
        row_a, row_b = cur_a.fetchone(), cur_b.fetchone()
        if row_a is None or row_b is None:
            raise RuntimeError("signal run data does not cover the requested window")
        t = a
        first: int | None = None
        stretches = 0
        ticks = 0
        prev_div = False
        while True:
            end_a, end_b = int(row_a["end_tick"]), int(row_b["end_tick"])
            seg_end = min(end_a, end_b, b + 1)
            div = key(row_a) != key(row_b)
            if div:
                ticks += seg_end - t
                if first is None:
                    first = t
                if not prev_div:
                    stretches += 1
            prev_div = div
            t = seg_end
            if t > b:
                return first, stretches, ticks
            if end_a == t:
                row_a = cur_a.fetchone()
            if end_b == t:
                row_b = cur_b.fetchone()
            if row_a is None or row_b is None:
                raise RuntimeError("signal run data ended before the requested window")

    @staticmethod
    def _held_row_in(con: sqlite3.Connection, signal_id: int, tick: int) -> sqlite3.Row | None:
        return con.execute(
            """
            SELECT v.raw_value, v.int_value FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
            WHERE r.signal_id=? AND r.start_tick<=? AND r.end_tick>? ORDER BY r.start_tick DESC LIMIT 1
            """,
            (signal_id, tick, tick),
        ).fetchone()

    @staticmethod
    def _first_run_difference(
        con_a: sqlite3.Connection, sid_a: int, con_b: sqlite3.Connection, sid_b: int, a: int, b: int
    ) -> tuple[int, sqlite3.Row, sqlite3.Row] | None:
        """Walk both runs tables in tandem over [a, b]; return (tick, row_a, row_b) at the first differing value."""

        def cursor(con: sqlite3.Connection, sid: int) -> sqlite3.Cursor:
            first = con.execute(
                "SELECT start_tick FROM signal_runs WHERE signal_id=? AND start_tick<=? ORDER BY start_tick DESC LIMIT 1", (sid, a)
            ).fetchone()
            lo = int(first[0]) if first else a
            return con.execute(
                """
                SELECT r.end_tick, v.raw_value, v.int_value
                FROM signal_runs r JOIN values_interned v ON v.value_id=r.value_id
                WHERE r.signal_id=? AND r.start_tick BETWEEN ? AND ? ORDER BY r.start_tick
                """,
                (sid, lo, b),
            )

        def key(row: sqlite3.Row) -> str:
            # Vectors may be written with different left-padding; the decimal value is the same.
            return row["int_value"] if row["int_value"] is not None else row["raw_value"]

        cur_a, cur_b = cursor(con_a, sid_a), cursor(con_b, sid_b)
        row_a, row_b = cur_a.fetchone(), cur_b.fetchone()
        if row_a is None or row_b is None:
            raise RuntimeError("signal run data does not cover the requested window")
        t = a
        while True:
            if key(row_a) != key(row_b):
                return t, row_a, row_b
            end_a, end_b = int(row_a["end_tick"]), int(row_b["end_tick"])
            t = min(end_a, end_b)
            if t > b:
                return None
            if end_a == t:
                row_a = cur_a.fetchone()
            if end_b == t:
                row_b = cur_b.fetchone()
            if row_a is None or row_b is None:
                raise RuntimeError("signal run data ended before the requested window")
