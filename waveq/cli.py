# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Ishaan Dugar
from __future__ import annotations

import argparse
import json
import re
from typing import Any

from . import __version__
from .db import EDGE_KINDS
from .engine import CONFIGURE_INDEX_MODES, FIND_SAMPLES, OUTPUT_MODES, WaveQEngine


def print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=False))


_COND_RE = re.compile(r"^(.+?)(?:&(\S+?))?\s*(==|!=|<=|>=|<|>)\s*(\S+)$")


def parse_condition(text: str) -> dict[str, str]:
    """SIGNAL OP VALUE, SIGNAL OP @OTHER_SIGNAL, optionally SIGNAL&MASK OP ...; OP is == != < <= > >=."""
    m = _COND_RE.match(text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"condition must look like SIGNAL==VALUE, SIGNAL!=@OTHER or SIGNAL&0xff>=3: {text!r}")
    cond = {"signal": m.group(1).strip(), "op": m.group(3)}
    rhs = m.group(4)
    if rhs.startswith("@"):
        cond["other"] = rhs[1:]
    else:
        cond["value"] = rhs
    if m.group(2):
        cond["mask"] = m.group(2)
    return cond


def configured_engine(args: argparse.Namespace) -> tuple[WaveQEngine, dict[str, Any]]:
    eng = WaveQEngine()
    window = {}
    if args.cmd == "configure":
        window = {"signals": args.signals, "start": args.start, "end": args.end}
    result = eng.configure(args.vcd, getattr(args, "cache_dir", None), getattr(args, "rebuild", False), getattr(args, "index", "auto"), **window)
    return eng, result


def parse_bins(items: list[str] | None) -> list[list[str]] | None:
    if not items:
        return None
    out = []
    for item in items:
        lo, sep, hi = item.partition(":")
        if not sep:
            raise SystemExit(f"bin must look like LO:HI or LO:max, got {item!r}")
        out.append([lo, hi])
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="waveq", description="Query VCD waveforms through a SQLite cache")
    p.add_argument("--version", action="version", version=f"waveq {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("vcd", help="Path to .vcd or .vcd.gz")
        sp.add_argument("--cache-dir", default=None, help="Optional cache directory")
        sp.add_argument("--rebuild", action="store_true", help="Force cache rebuild")
        sp.add_argument("--index", choices=CONFIGURE_INDEX_MODES, default="auto", help="auto: full index under 10 MB; full: always; metadata: never")

    def add_window(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--signals", nargs="*", help="Index only these signals")
        sp.add_argument("--start", help="Index only from this time")
        sp.add_argument("--end", help="Index only up to this time (parsing stops there)")

    def add_clocked(sp: argparse.ArgumentParser, required: bool = True) -> None:
        sp.add_argument("--clock", required=required, help="Clock signal (its cycle index is built automatically)")
        sp.add_argument("--edge", choices=["rise", "fall"], default="rise")
        sp.add_argument("--sample", choices=FIND_SAMPLES, default="before")

    sp = sub.add_parser("configure", help="Configure metadata/cache for a VCD"); add_common(sp); add_window(sp)
    sp = sub.add_parser("index-status", help="Check cache/index readiness without rebuilding"); sp.add_argument("vcd", help="Path to .vcd or .vcd.gz"); sp.add_argument("--cache-dir", default=None, help="Optional cache directory")
    sp = sub.add_parser("build-index", help="Build explicit indexes"); add_common(sp); sp.add_argument("--level", choices=["changes", "runs", "edges", "full"], default="full"); add_window(sp)
    sp = sub.add_parser("info", help="Load a VCD and print metadata"); add_common(sp)
    sp = sub.add_parser("resolve", help="Resolve signal names"); add_common(sp); sp.add_argument("query"); sp.add_argument("--scope-hint"); sp.add_argument("--limit", type=int, default=10); sp.add_argument("--compact", action="store_true", help="One 'leaf | width | path' line per match")
    sp = sub.add_parser("value", help="Read one signal value at a time"); add_common(sp); sp.add_argument("signal"); sp.add_argument("time")
    sp = sub.add_parser("values", help="Read multiple signal values at a time"); add_common(sp); sp.add_argument("time"); sp.add_argument("signals", nargs="+")
    sp = sub.add_parser("changes", help="List changes for a signal in a time window"); add_common(sp); sp.add_argument("signal"); sp.add_argument("start"); sp.add_argument("end"); sp.add_argument("--limit", type=int, default=200); sp.add_argument("--mode", choices=OUTPUT_MODES, default="rows")
    sp = sub.add_parser("edges", help="List precomputed edges"); add_common(sp); sp.add_argument("signal"); sp.add_argument("--kind", choices=EDGE_KINDS); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--limit", type=int, default=200); sp.add_argument("--mode", choices=OUTPUT_MODES, default="rows")
    sp = sub.add_parser("digest", help="Summarize a window around a time"); add_common(sp); sp.add_argument("center_time"); sp.add_argument("radius"); sp.add_argument("--signals", nargs="*"); sp.add_argument("--scope"); sp.add_argument("--max-signals", type=int, default=30)
    sp = sub.add_parser("find", help="Find when conditions hold (ANDed), as intervals or clock cycles"); add_common(sp); sp.add_argument("conditions", nargs="+", type=parse_condition, metavar="SIGNAL==VALUE"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--clock", help="Match per clock edge instead of returning intervals"); sp.add_argument("--edge", choices=["rise", "fall"], default="rise"); sp.add_argument("--sample", choices=FIND_SAMPLES, default="before"); sp.add_argument("--limit", type=int, default=100); sp.add_argument("--payload", nargs="*", help="Signals to sample at each match"); sp.add_argument("--mode", choices=OUTPUT_MODES, default="rows"); sp.add_argument("--examples", type=int, default=3)
    sp = sub.add_parser("scopes", help="Browse the scope hierarchy"); add_common(sp); sp.add_argument("prefix", nargs="?"); sp.add_argument("--max-depth", type=int, default=1); sp.add_argument("--limit", type=int, default=200)
    sp = sub.add_parser("xreport", help="Signals holding x/z at a time, earliest first"); add_common(sp); sp.add_argument("--time"); sp.add_argument("--scope"); sp.add_argument("--limit", type=int, default=100)
    sp = sub.add_parser("activity", help="Last change per signal and idle signals in a window"); add_common(sp); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--scope"); sp.add_argument("--ignore", nargs="*"); sp.add_argument("--limit", type=int, default=50)
    sp = sub.add_parser("transitions", help="FSM transition counts and time per value"); add_common(sp); sp.add_argument("signal"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--limit", type=int, default=50)
    sp = sub.add_parser("pair", help="Pair request/response cycles and report latency and unmatched requests"); add_common(sp); sp.add_argument("--clock", required=True); sp.add_argument("--request", nargs="+", type=parse_condition, required=True, metavar="SIGNAL==VALUE"); sp.add_argument("--response", nargs="+", type=parse_condition, required=True, metavar="SIGNAL==VALUE"); sp.add_argument("--edge", choices=["rise", "fall"], default="rise"); sp.add_argument("--sample", choices=FIND_SAMPLES, default="before"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--request-id"); sp.add_argument("--response-id"); sp.add_argument("--allow-same-cycle", action="store_true"); sp.add_argument("--limit", type=int, default=100); sp.add_argument("--mode", choices=OUTPUT_MODES, default="rows")
    sp = sub.add_parser("diff", help="Find where two VCD runs first differ"); add_common(sp); sp.add_argument("other", help="Second .vcd or .vcd.gz to compare against"); sp.add_argument("--signals", nargs="*"); sp.add_argument("--scope"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--limit", type=int, default=20); sp.add_argument("--other-cache-dir", default=None, help="Optional cache directory for the second VCD")
    sp = sub.add_parser("check", help="Check an implication over clock cycles (antecedent |-> ##delay consequent / stable)"); add_common(sp); add_clocked(sp)
    sp.add_argument("--if", dest="antecedent", nargs="+", type=parse_condition, required=True, metavar="COND"); sp.add_argument("--then", dest="consequent", nargs="*", type=parse_condition, metavar="COND")
    sp.add_argument("--stable", nargs="*", help="Signals that must not change through the delay window"); sp.add_argument("--delay", help="3, ##3, ##[1:3] or ##[1:$]"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--limit", type=int, default=3)
    sp = sub.add_parser("hist", help="Count a signal's values per clock cycle (coverage)"); add_common(sp); add_clocked(sp); sp.add_argument("signal"); sp.add_argument("--when", nargs="*", type=parse_condition, metavar="COND"); sp.add_argument("--bins", nargs="*", metavar="LO:HI", help="e.g. 1:31 32:max"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--signed", action="store_true"); sp.add_argument("--max-values", type=int, default=64)
    sp = sub.add_parser("explain", help="What changed around one time, plus x/z there"); add_common(sp); sp.add_argument("time"); sp.add_argument("--scope"); sp.add_argument("--clock"); sp.add_argument("--edge", choices=["rise", "fall"], default="rise"); sp.add_argument("--cycles", type=int, default=2); sp.add_argument("--radius"); sp.add_argument("--limit", type=int, default=15)
    sp = sub.add_parser("diffsum", help="Per-signal first divergence and divergence count against a second run"); add_common(sp); add_clocked(sp, required=False); sp.add_argument("other"); sp.add_argument("--signals", nargs="*"); sp.add_argument("--scope"); sp.add_argument("--start"); sp.add_argument("--end"); sp.add_argument("--limit", type=int, default=50); sp.add_argument("--other-cache-dir", default=None)
    sub.add_parser("mcp", help="Run the MCP stdio server")

    args = p.parse_args(argv)
    if args.cmd == "mcp":
        from .mcp_server import main as mcp_main
        return mcp_main([])

    if args.cmd == "index-status":
        eng = WaveQEngine()
        result = eng.index_status(args.vcd, args.cache_dir)
        print_json(result)
        return 0 if result.get("ok") else 1

    if args.cmd == "build-index":
        eng = WaveQEngine()
        result = eng.build_index(args.vcd, args.cache_dir, args.level, args.signals, args.rebuild, args.start, args.end)
        print_json(result)
        return 0 if result.get("ok") else 1

    eng, load_result = configured_engine(args)
    if args.cmd == "configure":
        print_json(load_result)
        return 0 if load_result.get("ok") else 1
    if not load_result.get("ok"):
        print_json(load_result)
        return 1

    if args.cmd == "info": result = eng.info()
    elif args.cmd == "resolve": result = eng.resolve_signals(args.query, args.scope_hint, args.limit, args.compact)
    elif args.cmd == "value": result = eng.value_at(args.signal, args.time)
    elif args.cmd == "values": result = eng.values_at(args.signals, args.time)
    elif args.cmd == "changes": result = eng.changes(args.signal, args.start, args.end, args.limit, args.mode)
    elif args.cmd == "edges": result = eng.edges(args.signal, args.kind, args.start, args.end, args.limit, args.mode)
    elif args.cmd == "digest": result = eng.window_digest(args.center_time, args.radius, args.signals, args.scope, args.max_signals)
    elif args.cmd == "find":
        result = None
        if args.clock:
            clk = eng.define_clock(args.clock, args.edge)
            if not clk.get("ok"):
                result = clk
        if result is None:
            result = eng.find_times(args.conditions, args.start, args.end, args.clock, args.edge, args.sample, args.limit, args.payload, args.mode, args.examples)
    elif args.cmd == "scopes": result = eng.list_scopes(args.prefix, args.max_depth, args.limit)
    elif args.cmd == "xreport": result = eng.x_report(args.time, args.scope, args.limit)
    elif args.cmd == "activity": result = eng.activity(args.start, args.end, args.scope, args.ignore, args.limit)
    elif args.cmd == "transitions": result = eng.state_transitions(args.signal, args.start, args.end, args.limit)
    elif args.cmd == "pair":
        result = eng.define_clock(args.clock, args.edge)
        if result.get("ok"):
            result = eng.pair_events(args.clock, args.request, args.response, args.edge, args.sample, args.start, args.end, args.request_id, args.response_id, args.allow_same_cycle, args.limit, args.mode)
    elif args.cmd in ("check", "hist"):
        result = eng.define_clock(args.clock, args.edge)
        if result.get("ok") and args.cmd == "check":
            result = eng.check_property(args.clock, args.antecedent, args.consequent, args.stable, args.delay, args.edge, args.sample, args.start, args.end, args.limit)
        elif result.get("ok"):
            result = eng.histogram(args.signal, args.clock, args.when, parse_bins(args.bins), args.edge, args.sample, args.start, args.end, args.signed, args.max_values)
    elif args.cmd == "explain":
        result = eng.define_clock(args.clock, args.edge) if args.clock else {"ok": True}
        if result.get("ok"):
            result = eng.explain_time(args.time, args.scope, args.cycles, args.clock, args.edge, args.radius, args.limit)
    elif args.cmd == "diffsum":
        result = eng.define_clock(args.clock, args.edge) if args.clock else {"ok": True}
        if result.get("ok"):
            result = eng.diff_summary(args.other, args.signals, args.scope, args.clock, args.edge, args.sample, args.start, args.end, args.other_cache_dir, args.limit)
    elif args.cmd == "diff":
        result = None
        if eng.meta.get("ready_runs") != "1":
            built = eng.build_index(args.vcd, args.cache_dir, "full")
            if not built.get("ok"):
                result = built
        if result is None:
            result = eng.first_divergence(args.other, args.signals, args.scope, args.start, args.end, args.other_cache_dir, args.limit)
    else: raise AssertionError(args.cmd)
    print_json(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
