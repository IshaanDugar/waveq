# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Ishaan Dugar
from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any, Callable

from . import __version__
from .db import CLOCK_EDGE_KINDS, EDGE_KINDS
from .engine import CONFIGURE_INDEX_MODES, FIND_OPS, FIND_SAMPLES, OUTPUT_MODES, DECODERS, RENDER_FORMATS, WaveQEngine, fail

SERVER_INSTRUCTIONS = (
    "Use WaveQ to inspect VCD waveforms. First call configure_waveform. Large VCDs configure metadata only; call build_index before indexed queries "
    "(pass signals=[...] to index just those, and start/end to index just a time window of a long run). "
    "Name signals once: set_scope makes bare leaf names resolve inside one block; define_alias gives short names that answers then use. "
    "resolve_signals with compact=true returns one line per candidate. "
    "Ask for numbers, not dumps: find_times, pair_events, changes and edges take mode=count|summary|table|rows "
    "(MCP defaults: summary for find_times and pair_events, table for changes/changes_many/edges). "
    "find_times conditions compare a signal (or bit-select like data[7:4]) with a constant or with another signal via other=, "
    "using == != < <= > >=, with optional mask and signed. "
    "check_property checks an implication over clock cycles (antecedent |-> ##[m:n] consequent, or consequent_stable) and returns only counts and the first violations. "
    "histogram counts a signal's values per cycle (coverage). explain_time summarizes what changed around one time plus x/z there. render_waveform draws signals cycle by cycle to show the user. "
    "For debugging: list_scopes, x_report (X origin), activity (where a hang went quiet), state_transitions (FSMs), pair_events (latency, lost requests). "
    "first_divergence and diff_summary compare with a second VCD (passing vs failing run, or a mutant). "
    "Use define_clock before cycle-based queries. WaveQ reports observed waveform facts; check_property is evidence over the dump, not a formal proof."
)

ENGINE = WaveQEngine()
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


def _str(desc: str) -> dict[str, Any]:
    return {"type": "string", "description": desc}


def _scalar(desc: str) -> dict[str, Any]:
    return {"type": ["string", "integer"], "description": desc}


def _enum(desc: str, values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc}


def _int(desc: str, default: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "integer", "description": desc}
    if default is not None:
        out["default"] = default
    return out


def _bool(desc: str, default: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "boolean", "description": desc}
    if default is not None:
        out["default"] = default
    return out


def _arr(desc: str) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "description": desc}


def _mode(default: str) -> dict[str, Any]:
    return _enum(
        f"count: only the count (+first/last); summary: count, first/last, payload stats, a few examples; "
        f"table: columns + rows with short names; rows: one full object per match. Default {default}",
        OUTPUT_MODES,
    )


def _conditions(desc: str) -> dict[str, Any]:
    return {"type": "array", "minItems": 1, "description": desc, "items": _schema({
        "signal": _str("Signal (full path, unique leaf, alias, or a bit-select like data[7:4] / data[3])"),
        "op": _enum("Comparison; default ==", FIND_OPS),
        "value": _scalar("Constant: x, z, decimal, 0x-hex, or 0b-binary (negative decimals when signed)"),
        "other": _str("Compare with this signal instead of a constant (e.g. rs1 != q_rm)"),
        "mask": _scalar("Optional mask ANDed onto both sides before comparing, e.g. 0xff00"),
        "signed": _bool("Compare as two's complement", False),
    }, ["signal"])}


_CLOCK_EDGE = _enum("Clock edge; default rise", CLOCK_EDGE_KINDS)
_SAMPLE = _enum("Sample just before the edge (default, flip-flop view) or at the edge tick", FIND_SAMPLES)

TOOLS: dict[str, tuple[str, dict[str, Any], Callable[[dict[str, Any]], dict[str, Any]]]] = {
    "configure_waveform": (
        "Configure metadata/cache for a waveform (.vcd, .vcd.gz, .evcd; .fst/.lxt/.vzt are converted). index=auto (default) fully indexes files under 10 MB "
        "and is metadata-only above; index=full makes any file query-ready in this one call; index=metadata never parses the dump body. "
        "signals and start/end index only those signals / that time window (fast on very large dumps).",
        _schema({
            "vcd_path": _str("Path to the waveform"),
            "cache_dir": _str("Optional cache directory"),
            "rebuild": _bool("Force rebuild", False),
            "index": _enum("auto, full, or metadata; default auto", CONFIGURE_INDEX_MODES),
            "signals": _arr("Optional: index only these signals"),
            "start": _str("Optional: index only from this time"),
            "end": _str("Optional: index only up to this time (parsing stops there)"),
        }, ["vcd_path"]),
        lambda a: ENGINE.configure(a["vcd_path"], a.get("cache_dir"), bool(a.get("rebuild", False)), a.get("index", "auto"), a.get("signals"), a.get("start"), a.get("end")),
    ),
    "index_status": (
        "Check cache/index readiness without rebuilding and without fully parsing the VCD.",
        _schema({"vcd_path": _str("Optional path to the waveform"), "cache_dir": _str("Optional cache directory")}),
        lambda a: ENGINE.index_status(a.get("vcd_path"), a.get("cache_dir")),
    ),
    "build_index": (
        "Explicitly build indexes. Levels: changes, runs, edges, full. Pass signals to index only those (much faster on big dumps); "
        "queries on other signals then fail with signal_not_indexed, and a later call with more signals grows the subset. "
        "Pass start/end to index only a time window: parsing stops at end, and queries outside the window fail with time_out_of_range.",
        _schema({
            "vcd_path": _str("Optional path to the waveform"),
            "cache_dir": _str("Optional cache directory"),
            "level": _enum("Index level; default full", ("changes", "runs", "edges", "full")),
            "signals": _arr("Optional signals to index (names resolve like queries); omit for every signal"),
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "rebuild": _bool("Force rebuild", False),
        }),
        lambda a: ENGINE.build_index(a.get("vcd_path"), a.get("cache_dir"), a.get("level", "full"), a.get("signals"), bool(a.get("rebuild", False)), a.get("start"), a.get("end")),
    ),
    "waveform_info": ("Return loaded waveform metadata: timescale, signal count, change count, time range, aliases and default scope.", _schema({}), lambda a: ENGINE.info()),
    "set_scope": (
        "Make bare names resolve inside one scope first (e.g. set_scope tb.dut.core.alu, then clk means tb.dut.core.alu.clk). Empty clears it. Stored with the cache.",
        _schema({"scope": _str("Scope path, or a unique trailing part of one; empty to clear")}, ["scope"]),
        lambda a: ENGINE.set_scope(a.get("scope")),
    ),
    "define_alias": (
        "Give signals short names, e.g. {\"q_rm\": \"tb.dut.core.q_rm\"}. Aliases resolve first everywhere and answers name the signal by its alias. "
        "A null or empty target removes an alias. Stored with the cache.",
        _schema({
            "aliases": {"type": "object", "additionalProperties": {"type": ["string", "null"]}, "description": "alias -> signal"},
            "replace": _bool("Drop all existing aliases first", False),
        }, ["aliases"]),
        lambda a: ENGINE.define_alias(a["aliases"], bool(a.get("replace", False))),
    ),
    "resolve_signals": (
        "Find candidate signals by exact, leaf, substring, or token match. Use before querying ambiguous names. compact=true returns one 'leaf | width | path' line each.",
        _schema({"query": _str("Signal name or tokens"), "scope_hint": _str("Optional scope substring"), "limit": _int("Maximum matches", 10), "compact": _bool("One line per match", False)}, ["query"]),
        lambda a: ENGINE.resolve_signals(a["query"], a.get("scope_hint"), int(a.get("limit", 10)), bool(a.get("compact", False))),
    ),
    "value_at": (
        "Return one signal's exact held value at a time. Time may be a raw tick or unit string like 25ns.",
        _schema({"signal": _str("Exact full path, unique leaf, or alias"), "time": _str("Raw tick or exact unit time")}, ["signal", "time"]),
        lambda a: ENGINE.value_at(a["signal"], a["time"]),
    ),
    "values_at": (
        "Batch value_at for multiple signals at one time. Prefer this over repeated value_at calls.",
        _schema({"signals": _arr("Signal full paths, unique leaf names, or aliases"), "time": _str("Raw tick or exact unit time")}, ["signals", "time"]),
        lambda a: ENGINE.values_at(list(a["signals"]), a["time"]),
    ),
    "changes": (
        "Return changes for one signal in an inclusive time window.",
        _schema({"signal": _str("Signal"), "start": _str("Window start"), "end": _str("Window end"), "limit": _int("Max rows", 200), "mode": _mode("table")}, ["signal", "start", "end"]),
        lambda a: ENGINE.changes(a["signal"], a["start"], a["end"], int(a.get("limit", 200)), a.get("mode", "table")),
    ),
    "changes_many": (
        "Batch changes for multiple signals in one time window.",
        _schema({"signals": _arr("Signals"), "start": _str("Window start"), "end": _str("Window end"), "limit_per_signal": _int("Max rows per signal", 200), "mode": _mode("table")}, ["signals", "start", "end"]),
        lambda a: ENGINE.changes_many(list(a["signals"]), a["start"], a["end"], int(a.get("limit_per_signal", 200)), a.get("mode", "table")),
    ),
    "edges": (
        "Return precomputed signal edges. Kinds: rise, fall, x_enter, x_exit, z_enter, z_exit, scalar_change, vector_change.",
        _schema({"signal": _str("Signal"), "kind": _enum("Optional edge kind", EDGE_KINDS), "start": _str("Optional start"), "end": _str("Optional end"), "limit": _int("Max rows", 200), "mode": _mode("table")}, ["signal"]),
        lambda a: ENGINE.edges(a["signal"], a.get("kind"), a.get("start"), a.get("end"), int(a.get("limit", 200)), a.get("mode", "table")),
    ),
    "first_edge_after": (
        "Return the first edge of a given kind after a time.",
        _schema({"signal": _str("Signal"), "kind": _enum("Edge kind", EDGE_KINDS), "time": _str("Reference time")}, ["signal", "kind", "time"]),
        lambda a: ENGINE.first_edge_after(a["signal"], a["kind"], a["time"]),
    ),
    "stable_between": (
        "Check whether a signal changed between two times.",
        _schema({"signal": _str("Signal"), "start": _str("Start time"), "end": _str("End time")}, ["signal", "start", "end"]),
        lambda a: ENGINE.stable_between(a["signal"], a["start"], a["end"]),
    ),
    "window_digest": (
        "Summarize what changed around a time without dumping raw VCD text. Good first debug query near a failure.",
        _schema({"center_time": _str("Center time"), "radius": _str("Half-window radius"), "signals": _arr("Optional selected signals"), "scope": _str("Optional scope (segment match, includes sub-scopes)"), "max_signals": _int("Maximum signals", 30)}, ["center_time", "radius"]),
        lambda a: ENGINE.window_digest(a["center_time"], a["radius"], a.get("signals"), a.get("scope"), int(a.get("max_signals", 30))),
    ),
    "explain_time": (
        "What happened around one time (an assertion message, a crash): signals in scope that changed within +/- cycles of a defined clock "
        "(or radius), nearest change first, with values before and after, plus which signals hold x/z there. Defined clocks are left out.",
        _schema({
            "time": _str("The time to explain, e.g. 1397245ns"),
            "scope": _str("Optional scope (segment match)"),
            "cycles": _int("Cycles either side (needs a defined clock)", 2),
            "clock": _str("Optional clock; default: the one defined clock"),
            "edge": _CLOCK_EDGE,
            "radius": _str("Optional time radius instead of cycles"),
            "limit": _int("Max signals listed", 15),
        }, ["time"]),
        lambda a: ENGINE.explain_time(a["time"], a.get("scope"), int(a.get("cycles", 2)), a.get("clock"), a.get("edge", "rise"), a.get("radius"), int(a.get("limit", 15))),
    ),
    "find_times": (
        "Find when all conditions hold (ANDed). Without clock: time intervals. With clock (define_clock first): the cycles whose edge satisfies them, "
        "sampled just before the edge by default. Conditions compare with a constant (value) or another signal (other), with == != < <= > >=, mask, signed, "
        "and bit-selects (data[7:4]). payload signals are sampled at each match. Default mode=summary returns the count, first/last match, payload "
        "statistics and 3 examples; use mode=table or rows for every match, count for just the number. No match is ok with status no_match.",
        _schema({
            "conditions": _conditions("Conditions that must all hold"),
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "clock": _str("Optional clock signal; switches to per-cycle matching"),
            "edge": _CLOCK_EDGE,
            "sample": _SAMPLE,
            "limit": _int("Max matches for table/rows", 100),
            "payload": _arr("Optional signals to sample at each match, e.g. address/data of a handshake"),
            "mode": _mode("summary"),
            "examples": _int("Examples in summary mode", 3),
        }, ["conditions"]),
        lambda a: ENGINE.find_times(
            list(a["conditions"]), a.get("start"), a.get("end"), a.get("clock"), a.get("edge", "rise"), a.get("sample", "before"),
            int(a.get("limit", 100)), a.get("payload"), a.get("mode", "summary"), int(a.get("examples", 3)),
        ),
    ),
    "check_property": (
        "Offline assertion over clock cycles. Whenever all antecedent conditions hold on a cycle, the consequent must follow: consequent conditions "
        "hold on some cycle in the delay window (SVA |-> ##[m:n]; delay 3, ##3, ##[1:3], ##[1:$]; default 0 = same cycle), and/or consequent_stable "
        "signals keep their antecedent-cycle value through cycle +n (default 1 = next cycle). Returns checked/violation counts and the first violations "
        "with values; status pass, violated, inconclusive (every window runs past the dump end), or vacuous. Call define_clock first.",
        _schema({
            "clock": _str("Clock signal"),
            "antecedent": _conditions("Conditions that trigger the check"),
            "consequent": {**_conditions("Conditions that must hold within the delay window"), "minItems": 0},
            "consequent_stable": _arr("Signals that must not change through the delay window"),
            "delay": _scalar("3, ##3, ##[1:3] or ##[1:$]"),
            "edge": _CLOCK_EDGE,
            "sample": _SAMPLE,
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "limit": _int("Violations listed", 3),
        }, ["clock", "antecedent"]),
        lambda a: ENGINE.check_property(
            a["clock"], list(a["antecedent"]), a.get("consequent"), a.get("consequent_stable"), a.get("delay"), a.get("edge", "rise"),
            a.get("sample", "before"), a.get("start"), a.get("end"), int(a.get("limit", 3)),
        ),
    ),
    "histogram": (
        "Coverage from the waveform: count a signal's (or bit-select's) value on every clock cycle, optionally only where when-conditions hold, "
        "optionally into bins like [[1,31],[32,\"max\"]]. Rare values beyond max_values are summed as other.",
        _schema({
            "signal": _str("Signal or bit-select to count"),
            "clock": _str("Clock signal (define_clock first)"),
            "when": {**_conditions("Optional conditions a cycle must meet to be counted"), "minItems": 0},
            "bins": {"type": "array", "items": {"type": "array", "items": {"type": ["string", "integer"]}, "minItems": 2, "maxItems": 2}, "description": "Optional [lo, hi] bins; hi may be \"max\""},
            "edge": _CLOCK_EDGE,
            "sample": _SAMPLE,
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "signed": _bool("Count as two's complement", False),
            "max_values": _int("Distinct values listed before the rest become other", 64),
        }, ["signal", "clock"]),
        lambda a: ENGINE.histogram(
            a["signal"], a["clock"], a.get("when"), a.get("bins"), a.get("edge", "rise"), a.get("sample", "before"), a.get("start"), a.get("end"),
            bool(a.get("signed", False)), int(a.get("max_values", 64)),
        ),
    ),
    "define_clock": (
        "Build a cycle index from one signal's edge events. Call before cycle-based tools.",
        _schema({"signal": _str("Clock signal"), "edge": _CLOCK_EDGE}, ["signal"]),
        lambda a: ENGINE.define_clock(a["signal"], a.get("edge", "rise")),
    ),
    "time_to_cycle": (
        "Map a time to the latest clock cycle at or before that time.",
        _schema({"clock": _str("Clock signal"), "time": _str("Query time"), "edge": _CLOCK_EDGE}, ["clock", "time"]),
        lambda a: ENGINE.time_to_cycle(a["clock"], a["time"], a.get("edge", "rise")),
    ),
    "cycle_to_time": (
        "Map a clock cycle index to its time.",
        _schema({"clock": _str("Clock signal"), "cycle_index": _int("Cycle index"), "edge": _CLOCK_EDGE}, ["clock", "cycle_index"]),
        lambda a: ENGINE.cycle_to_time(a["clock"], int(a["cycle_index"]), a.get("edge", "rise")),
    ),
    "values_at_cycle": (
        "Batch values_at for several signals at a clock cycle. sample=at (default) reads at the edge tick (post-edge); "
        "sample=before reads just before the edge, matching what find_times sees for that cycle.",
        _schema({"signals": _arr("Signals"), "clock": _str("Clock signal"), "cycle_index": _int("Cycle index"), "edge": _CLOCK_EDGE, "sample": _enum("at (default) or before the edge", FIND_SAMPLES)}, ["signals", "clock", "cycle_index"]),
        lambda a: ENGINE.values_at_cycle(list(a["signals"]), a["clock"], int(a["cycle_index"]), a.get("edge", "rise"), a.get("sample", "at")),
    ),
    "render_waveform": (
        "Show a waveform: a few signals over consecutive clock cycles, one value per cycle (sampled before each edge by default, like find_times). "
        "format=text gives a fixed-width timing diagram to paste in your answer; wavedrom gives WaveDrom JSON that renders as SVG; both gives both. "
        "Signals may be bit-selects (data[7:4]); decode={\"instr\": \"rv32\"} shows an instruction bus as RISC-V assembly. Up to 128 cycles per call; page with start_cycle. Call define_clock first.",
        _schema({"signals": _arr("Signals to draw (up to 32)"), "clock": _str("Clock signal"), "start_cycle": _int("First cycle index", 0),
                 "cycles": _int("Number of cycles (max 128)", 32), "edge": _CLOCK_EDGE, "sample": _enum("before (default) or at the edge", FIND_SAMPLES),
                 "format": _enum("text (default), wavedrom or both", RENDER_FORMATS),
                 "decode": {"type": "object", "additionalProperties": {"type": "string", "enum": list(DECODERS)},
                            "description": "Show a signal's values decoded, keyed by its name in signals: {\"instr\": \"rv32\"} shows RISC-V assembly (RV32IM + Zicsr)"}}, ["signals", "clock"]),
        lambda a: ENGINE.render_waveform(list(a["signals"]), a["clock"], int(a.get("start_cycle", 0)), int(a.get("cycles", 32)), a.get("edge", "rise"), a.get("sample", "before"), a.get("format", "text"), a.get("decode")),
    ),
    "changes_by_cycle": (
        "Return one signal's changes between two clock cycle indices.",
        _schema({"signal": _str("Signal"), "clock": _str("Clock signal"), "start_cycle": _int("Start cycle"), "end_cycle": _int("End cycle"), "edge": _CLOCK_EDGE, "limit": _int("Max rows", 200)}, ["signal", "clock", "start_cycle", "end_cycle"]),
        lambda a: ENGINE.changes_by_cycle(a["signal"], a["clock"], int(a["start_cycle"]), int(a["end_cycle"]), a.get("edge", "rise"), int(a.get("limit", 200))),
    ),
    "list_scopes": (
        "Browse the design hierarchy: scopes with direct and subtree signal counts, plus the signals of a single matched scope. "
        "Works right after configure_waveform, before any index build.",
        _schema({"prefix": _str("Optional scope path or trailing part of one, e.g. u_core or tb.u_core"), "max_depth": _int("Levels below each matched scope", 1), "limit": _int("Max scopes", 200)}),
        lambda a: ENGINE.list_scopes(a.get("prefix"), int(a.get("max_depth", 1)), int(a.get("limit", 200))),
    ),
    "x_report": (
        "List signals holding x/z at a time (default: end of simulation), earliest-to-go-unknown first, which usually points at the X source.",
        _schema({"time": _str("Optional time; default end of simulation"), "scope": _str("Optional scope (segment match, includes sub-scopes)"), "limit": _int("Max signals", 100)}),
        lambda a: ENGINE.x_report(a.get("time"), a.get("scope"), int(a.get("limit", 100))),
    ),
    "activity": (
        "Per-signal change counts and last-change times after start, plus idle signals. Use to find where a hung design went quiet; "
        "pass free-running clocks in ignore.",
        _schema({"start": _str("Optional window start (changes strictly after it count)"), "end": _str("Optional window end"), "scope": _str("Optional scope"), "ignore": _arr("Signals to exclude, e.g. clocks"), "limit": _int("Max signals per list", 20)}),
        lambda a: ENGINE.activity(a.get("start"), a.get("end"), a.get("scope"), a.get("ignore"), int(a.get("limit", 20))),
    ),
    "state_transitions": (
        "FSM-style summary of one signal: from->to transition counts with first/last times, and time spent in each value.",
        _schema({"signal": _str("Signal"), "start": _str("Optional start"), "end": _str("Optional end"), "limit": _int("Max rows per list", 50)}, ["signal"]),
        lambda a: ENGINE.state_transitions(a["signal"], a.get("start"), a.get("end"), int(a.get("limit", 50))),
    ),
    "pair_events": (
        "Pair request cycles with later response cycles on a defined clock (in order, or in order per ID) and report latency stats, "
        "unmatched requests (hangs, lost transactions), and orphan responses. Default mode=summary lists 3 examples per list. Call define_clock first.",
        _schema({
            "clock": _str("Clock signal (define_clock first)"),
            "request": _conditions("Conditions marking a request cycle, e.g. arvalid==1, arready==1"),
            "response": _conditions("Conditions marking a response cycle, e.g. rvalid==1, rready==1, rlast==1"),
            "edge": _CLOCK_EDGE,
            "sample": _SAMPLE,
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "request_id": _str("Optional ID signal sampled on requests (e.g. arid)"),
            "response_id": _str("Optional ID signal sampled on responses (e.g. rid)"),
            "allow_same_cycle": _bool("Let a response complete a request from the same cycle", False),
            "limit": _int("Max rows per list (table/rows)", 100),
            "mode": _mode("summary"),
            "examples": _int("Examples per list in summary mode", 3),
        }, ["clock", "request", "response"]),
        lambda a: ENGINE.pair_events(
            a["clock"], list(a["request"]), list(a["response"]), a.get("edge", "rise"), a.get("sample", "before"), a.get("start"), a.get("end"),
            a.get("request_id"), a.get("response_id"), bool(a.get("allow_same_cycle", False)), int(a.get("limit", 100)),
            a.get("mode", "summary"), int(a.get("examples", 3)),
        ),
    ),
    "first_divergence": (
        "Compare the configured waveform (run A) with a second VCD (run B) and report the earliest time they differ and on which signals "
        "(e.g. passing vs failing seed, or two RTL revisions). Signals match by exact full path; both runs need the same timescale. "
        "No difference is ok with status no_match.",
        _schema({
            "other_vcd_path": _str("Path to the second waveform"),
            "signals": _arr("Optional signals to compare (names in run A)"),
            "scope": _str("Optional scope filter"),
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "other_cache_dir": _str("Optional cache directory for the second VCD; defaults to the first one's"),
            "limit": _int("Max diverging signals listed", 20),
        }, ["other_vcd_path"]),
        lambda a: ENGINE.first_divergence(a["other_vcd_path"], a.get("signals"), a.get("scope"), a.get("start"), a.get("end"), a.get("other_cache_dir"), int(a.get("limit", 20))),
    ),
    "diff_summary": (
        "Compare with a second VCD (a mutant, another seed) and return one row per diverging signal: first divergence and how much differs "
        "(divergent cycles with a clock, else ticks and stretches). Nothing else.",
        _schema({
            "other_vcd_path": _str("Path to the second waveform"),
            "signals": _arr("Optional signals to compare (names in run A)"),
            "scope": _str("Optional scope filter"),
            "clock": _str("Optional clock defined in run A; compares per cycle"),
            "edge": _CLOCK_EDGE,
            "sample": _SAMPLE,
            "start": _str("Optional window start"),
            "end": _str("Optional window end"),
            "other_cache_dir": _str("Optional cache directory for the second VCD"),
            "limit": _int("Max rows", 50),
        }, ["other_vcd_path"]),
        lambda a: ENGINE.diff_summary(
            a["other_vcd_path"], a.get("signals"), a.get("scope"), a.get("clock"), a.get("edge", "rise"), a.get("sample", "before"),
            a.get("start"), a.get("end"), a.get("other_cache_dir"), int(a.get("limit", 50)),
        ),
    ),
}


def tool_descriptions() -> list[dict[str, Any]]:
    # No outputSchema: it was the same generic envelope on every tool (~2.3k tokens per session) and told
    # clients nothing; every result is {ok, status, summary, data, confidence, limitations}.
    return [{"name": name, "description": desc, "inputSchema": input_schema} for name, (desc, input_schema, _handler) in TOOLS.items()]


def to_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(result, separators=(",", ":"), ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "structuredContent": result, "isError": not bool(result.get("ok"))}


def _argument_error(name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """A misspelled or missing argument must fail, not fall back to a default."""
    schema = TOOLS[name][1]
    unknown = sorted(set(arguments) - set(schema["properties"]))
    missing = [k for k in schema["required"] if k not in arguments]
    if not unknown and not missing:
        return None
    parts = ([f"unknown argument(s) {', '.join(unknown)}"] if unknown else []) + ([f"missing required {', '.join(missing)}"] if missing else [])
    return fail("bad_arguments", f"{name}: {'; '.join(parts)}", {"unknown": unknown, "missing": missing, "allowed": sorted(schema["properties"])})


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request: expected one JSON-RPC object (batches are not supported)"}}
    if "id" not in msg:
        return None
    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            # Echo the client's version when we speak it; otherwise offer our latest and let the client decide.
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "waveq", "version": __version__}, "instructions": SERVER_INSTRUCTIONS}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tool_descriptions()}}
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name not in TOOLS:
                return {"jsonrpc": "2.0", "id": msg_id, "result": to_tool_result(fail("unknown_tool", f"unknown tool: {name}"))}
            bad = _argument_error(name, arguments)
            if bad:
                return {"jsonrpc": "2.0", "id": msg_id, "result": to_tool_result(bad)}
            try:
                result = TOOLS[name][2](arguments)
            except Exception as exc:
                result = fail("tool_exception", str(exc), {"traceback": traceback.format_exc(limit=5)})
            return {"jsonrpc": "2.0", "id": msg_id, "result": to_tool_result(result)}
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": str(exc)}}


def serve() -> int:
    # MCP stdio is UTF-8; the Windows default (cp1252) mangles non-ASCII paths and can fail on output.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
            response = handle_message(msg)
        except json.JSONDecodeError as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        if response is None:
            continue
        sys.stdout.write(json.dumps(response, separators=(",", ":"), ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WaveQ MCP server over stdio")
    parser.add_argument("--version", action="version", version=f"waveq {__version__}")
    parser.parse_args(argv)
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
