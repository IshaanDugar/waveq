"""Scenario tests modelled on a real use: verifying a multi-cycle instruction (ACCQ) in a CPU core.

The generator writes the per-cycle state it intends, so every answer is checked against ground truth:
an instruction holds E for 6 cycles (qst 0..5), latches rs1 into q_rm on its first cycle, commits on
qst==5, and on every other instruction the live rs1 changes during the hold (forwarding), so the latch
matters. One result goes X between instructions.
"""
from __future__ import annotations

import pathlib
import random
import shutil
import unittest
import uuid

from waveq.engine import WaveQEngine
from waveq.mcp_server import handle_message

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMPROOT = ROOT / ".tmp" / "tests"
TMPROOT.mkdir(parents=True, exist_ok=True)
MASK32 = (1 << 32) - 1
SIGNALS = (("clk", 1), ("is_accq", 1), ("qst", 3), ("commit", 1), ("rs1", 32), ("q_rm", 32), ("result", 32))
CODES = dict(zip((name for name, _ in SIGNALS), "!#$%&'("))


def accq_states(n_instr: int = 40, seed: int = 3, mutate: int | None = None, x_after: int = 5) -> list[dict]:
    """Per-cycle state S[k]: the value every signal holds during cycle k (sampled before rise k)."""
    rnd = random.Random(seed)
    states: list[dict] = []
    rs1, q_rm, result = 0x1000, 0, 0

    def idle(count: int, x_first: bool = False) -> None:
        nonlocal rs1, result
        for i in range(count):
            states.append({"is_accq": 0, "qst": 0, "commit": 0, "rs1": rs1, "q_rm": q_rm, "result": None if (x_first and i == 0) else result})
            rs1 = rnd.getrandbits(32)

    idle(3)
    for n in range(n_instr):
        live = n % 2 == 0
        for q in range(6):
            states.append({"is_accq": 1, "qst": q, "commit": int(q == 5), "rs1": rs1, "q_rm": q_rm, "result": result})
            if q == 0:
                q_rm = rs1
            if live and q in (1, 2):
                rs1 = rnd.getrandbits(32)
            if q == 5:
                result = (q_rm * 3 + n) & MASK32
                if mutate == n:
                    result ^= 1
        idle(rnd.randint(1, 3), x_first=(n == x_after))
    return states


def write_vcd(path: pathlib.Path, states: list[dict]) -> pathlib.Path:
    def val(name: str, width: int, v: int | None) -> str:
        code = CODES[name]
        if v is None:
            return f"bx {code}"
        return f"{v}{code}" if width == 1 else f"b{v:b} {code}"

    lines = ["$timescale 1 ns $end", "$scope module tb $end", "$scope module dut $end", "$scope module llm $end"]
    lines += [f"$var wire {w} {CODES[n]} {n}{f' [{w - 1}:0]' if w > 1 else ''} $end" for n, w in SIGNALS]
    lines += ["$upscope $end", "$upscope $end", "$upscope $end", "$enddefinitions $end", "#0", "$dumpvars", "0!"]
    widths = dict(SIGNALS)
    lines += [val(n, widths[n], states[0][n]) for n in states[0]] + ["$end"]
    prev = states[0]
    for k in range(len(states)):
        if k:
            lines += [f"#{10 * k}", "0!"]
            lines += [val(n, widths[n], states[k][n]) for n in states[k] if states[k][n] != prev[n]]
            prev = states[k]
        lines += [f"#{10 * k + 5}", "1!"]
    lines.append(f"#{10 * len(states)}")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return path


class AccqScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = TMPROOT / f"scenario_{uuid.uuid4().hex}"
        cls.tmp.mkdir(parents=True)
        cls.states = accq_states()
        cls.vcd = write_vcd(cls.tmp / "accq.vcd", cls.states)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.e = WaveQEngine()
        r = self.e.configure(str(self.vcd), cache_dir=str(self.tmp / f"cache_{uuid.uuid4().hex[:8]}"), index="full", rebuild=True)
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.e.set_scope("tb.dut.llm")["ok"])
        self.assertTrue(self.e.define_clock("clk")["ok"])

    def tearDown(self) -> None:
        self.e.close()

    def cycles_where(self, pred) -> list[int]:
        return [k for k, s in enumerate(self.states) if pred(s)]

    # ---- conditions

    def test_signal_vs_signal_count_answers_q2(self) -> None:
        conds = [{"signal": "is_accq", "value": 1}, {"signal": "qst", "value": 4}, {"signal": "rs1", "op": "!=", "other": "q_rm"}]
        r = self.e.find_times(conds, clock="clk", mode="count")
        self.assertTrue(r["ok"], r)
        want = self.cycles_where(lambda s: s["is_accq"] and s["qst"] == 4 and s["rs1"] != s["q_rm"])
        self.assertGreater(len(want), 0)
        self.assertEqual(r["data"]["match_count"], len(want))
        self.assertEqual(r["data"]["first"]["cycle_index"], want[0])
        self.assertEqual(r["data"]["last"]["cycle_index"], want[-1])
        self.assertNotIn("matches", r["data"])

    def test_summary_mode_examples_and_payload_stats(self) -> None:
        conds = [{"signal": "is_accq", "value": 1}, {"signal": "qst", "value": 4}, {"signal": "rs1", "op": "!=", "other": "q_rm"}]
        r = self.e.find_times(conds, clock="clk", mode="summary", payload=["rs1", "q_rm"], examples=2)
        self.assertTrue(r["ok"], r)
        want = self.cycles_where(lambda s: s["is_accq"] and s["qst"] == 4 and s["rs1"] != s["q_rm"])
        ex = r["data"]["examples"]
        self.assertEqual(ex["columns"], ["cycle", "time", "rs1", "q_rm"])
        self.assertEqual([row[0] for row in ex["rows"]], want[:2])
        k = want[0]
        self.assertEqual(ex["rows"][0][2:], [f"0x{self.states[k]['rs1']:08x}", f"0x{self.states[k]['q_rm']:08x}"])
        self.assertEqual(r["data"]["payload_summary"]["q_rm"]["min"], f"0x{min(self.states[k]['q_rm'] for k in want):08x}")

    def test_table_mode_is_rows_mode_compacted(self) -> None:
        conds = [{"signal": "commit", "value": 1}]
        rows = self.e.find_times(conds, clock="clk", payload=["result"], limit=5)
        table = self.e.find_times(conds, clock="clk", payload=["result"], limit=5, mode="table")
        self.assertEqual([m["cycle_index"] for m in rows["data"]["matches"]], [r[0] for r in table["data"]["rows"]])
        self.assertEqual([m["values"]["tb.dut.llm.result [31:0]"] for m in rows["data"]["matches"]], [r[2] for r in table["data"]["rows"]])
        self.assertTrue(table["data"]["truncated"])
        self.assertEqual(table["data"]["names"], {"result": "tb.dut.llm.result [31:0]"})

    def test_ordering_bitselect_mask_and_signed(self) -> None:
        def count(conds: list[dict]) -> int:
            r = self.e.find_times(conds, clock="clk", mode="count")
            self.assertTrue(r["ok"], r)
            return r["data"]["match_count"]

        self.assertEqual(count([{"signal": "qst", "op": ">=", "value": 3}, {"signal": "qst", "op": "<", "value": 5}]), len(self.cycles_where(lambda s: 3 <= s["qst"] < 5)))
        self.assertEqual(count([{"signal": "rs1[3:0]", "value": "0xa"}]), len(self.cycles_where(lambda s: s["rs1"] & 0xF == 0xA)))
        self.assertEqual(count([{"signal": "rs1[31]", "value": 1}]), len(self.cycles_where(lambda s: s["rs1"] >> 31)))
        self.assertEqual(count([{"signal": "rs1", "mask": "0xff00", "value": "0x1200"}]), len(self.cycles_where(lambda s: s["rs1"] & 0xFF00 == 0x1200)))
        self.assertEqual(count([{"signal": "rs1", "signed": True, "op": "<", "value": 0}]), len(self.cycles_where(lambda s: s["rs1"] >> 31)))
        self.assertEqual(count([{"signal": "rs1", "op": ">", "other": "q_rm"}]), len(self.cycles_where(lambda s: s["rs1"] > s["q_rm"])))
        # x in the upper bits does not make a lower bit-select unknown, and vice versa
        self.assertEqual(count([{"signal": "result", "value": "x"}]), len(self.cycles_where(lambda s: s["result"] is None)))
        self.assertEqual(count([{"signal": "result", "op": "!=", "other": "result"}]), len(self.cycles_where(lambda s: s["result"] is None)))
        bad = self.e.find_times([{"signal": "rs1[40:32]", "value": 1}], clock="clk")
        self.assertEqual(bad["status"], "bad_condition")

    def test_x_at_commit_answers_q3(self) -> None:
        r = self.e.find_times([{"signal": "commit", "value": 1}, {"signal": "result", "value": "x"}], clock="clk", mode="count")
        self.assertEqual(r["status"], "no_match")

    # ---- pair, property, histogram

    def test_pair_events_summary_answers_q1(self) -> None:
        r = self.e.pair_events("clk", [{"signal": "is_accq", "value": 1}, {"signal": "qst", "value": 0}], [{"signal": "commit", "value": 1}], mode="summary")
        self.assertTrue(r["ok"], r)
        d = r["data"]
        self.assertEqual((d["pair_count"], d["unmatched_request_count"], d["orphan_response_count"]), (40, 0, 0))
        self.assertEqual((d["latency_cycles"]["min"], d["latency_cycles"]["max"]), (5, 5))
        self.assertEqual(len(d["pairs"]["rows"]), 3)
        count = self.e.pair_events("clk", [{"signal": "qst", "value": 0}, {"signal": "is_accq", "value": 1}], [{"signal": "commit", "value": 1}], mode="count")
        self.assertNotIn("pairs", count["data"])

    def test_check_property_delay_and_violations(self) -> None:
        ante = [{"signal": "is_accq", "value": 1}, {"signal": "qst", "value": 0}]
        r = self.e.check_property("clk", ante, consequent=[{"signal": "commit", "value": 1}], delay="##5")
        self.assertEqual(r["status"], "pass", r)
        self.assertEqual((r["data"]["checked"], r["data"]["violations"]), (40, 0))
        r = self.e.check_property("clk", ante, consequent=[{"signal": "commit", "value": 1}], delay="##[1:4]", limit=2)
        self.assertEqual(r["status"], "violated")
        self.assertEqual(r["data"]["violations"], 40)
        first = self.cycles_where(lambda s: s["is_accq"] and s["qst"] == 0)[0]
        self.assertEqual([v["cycle"] for v in r["data"]["first_violations"]], [first, self.cycles_where(lambda s: s["is_accq"] and s["qst"] == 0)[1]])
        self.assertEqual(r["data"]["first_violations"][0]["window"], f"{first + 1}..{first + 4}")
        # commit only when qst == 5 (same-cycle implication)
        r = self.e.check_property("clk", [{"signal": "commit", "value": 1}], consequent=[{"signal": "qst", "value": 5}])
        self.assertEqual((r["status"], r["data"]["checked"]), ("pass", 40))

    def test_check_property_stable(self) -> None:
        hold = [{"signal": "is_accq", "value": 1}, {"signal": "qst", "op": ">=", "value": 1}, {"signal": "qst", "op": "<=", "value": 4}]
        r = self.e.check_property("clk", hold, consequent_stable=["q_rm"])
        self.assertEqual((r["status"], r["data"]["checked"]), ("pass", 160), r)
        r = self.e.check_property("clk", hold, consequent_stable=["rs1"], limit=1)
        want = [k for k in self.cycles_where(lambda s: s["is_accq"] and 1 <= s["qst"] <= 4) if self.states[k + 1]["rs1"] != self.states[k]["rs1"]]
        self.assertEqual(r["data"]["violations"], len(want))
        v = r["data"]["first_violations"][0]
        self.assertEqual((v["cycle"], v["changed_at_cycle"]), (want[0], want[0] + 1))
        self.assertEqual(v["values_at_change"]["rs1"], f"0x{self.states[want[0] + 1]['rs1']:08x}")
        vac = self.e.check_property("clk", [{"signal": "qst", "value": 7}], consequent=[{"signal": "commit", "value": 1}])
        self.assertEqual(vac["status"], "vacuous")

    def test_histogram_coverage_and_bins(self) -> None:
        r = self.e.histogram("qst", "clk", when=[{"signal": "is_accq", "value": 1}])
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["values"], {str(q): 40 for q in range(6)})
        r = self.e.histogram("rs1[3:0]", "clk", bins=[[0, 7], [8, "max"]])
        lows = len(self.cycles_where(lambda s: s["rs1"] & 0xF < 8))
        self.assertEqual(r["data"]["bins"], {"0..7": lows, "8..15": len(self.states) - lows})
        r = self.e.histogram("result", "clk", max_values=4)
        self.assertEqual(r["data"]["unknown"], {"x": 1})
        self.assertEqual(sum(r["data"]["values"].values()) + r["data"]["other"]["count"] + 1, len(self.states))

    # ---- names

    def test_aliases_name_answers_and_survive_rebuild(self) -> None:
        r = self.e.define_alias({"rm": "tb.dut.llm.q_rm", "live": "rs1"})
        self.assertTrue(r["ok"], r)
        f = self.e.find_times([{"signal": "live", "op": "!=", "other": "rm"}, {"signal": "qst", "value": 4}], clock="clk", payload=["rm"], limit=1)
        self.assertEqual(f["data"]["conditions"][0], {"signal": "live", "op": "!=", "other": "rm"})
        self.assertEqual(list(f["data"]["matches"][0]["values"]), ["rm"])
        self.assertEqual(self.e.value_at("rm", 0)["data"]["signal"], "rm")
        self.e.build_index(level="full", rebuild=True)
        self.assertEqual(self.e.value_at("rm", 0)["data"]["signal"], "rm")
        self.assertEqual(self.e.info()["data"]["default_scope"], "tb.dut.llm")
        self.assertTrue(self.e.define_alias({"rm": None})["ok"])
        self.assertEqual(self.e.value_at("rm", 0)["status"], "not_found")
        self.assertEqual(self.e.define_alias({"a.b": "rs1"})["status"], "bad_alias")

    def test_compact_resolve_and_array_hint(self) -> None:
        r = self.e.resolve_signals("llm", compact=True, limit=3)
        self.assertEqual(r["data"]["format"], "leaf | width | full_path")
        self.assertTrue(all(line.count(" | ") == 2 for line in r["data"]["matches"]))
        miss = self.e.resolve_signals("acc[3]")
        self.assertIn("Unpacked arrays", miss["summary"])

    # ---- explain and diff

    def test_explain_time_uses_the_defined_clock(self) -> None:
        x_cycle = self.cycles_where(lambda s: s["result"] is None)[0]
        r = self.e.explain_time(f"{10 * x_cycle + 4}ns", scope="llm", cycles=1)
        self.assertTrue(r["ok"], r)
        names = [row[0] for row in r["data"]["rows"]]
        self.assertIn("result", names)
        self.assertNotIn("clk", names)
        self.assertEqual(r["data"]["prefix"], "tb.dut.llm")
        self.assertEqual(r["data"]["x_report"]["rows"][0][0], "tb.dut.llm.result [31:0]")

    def test_diff_summary_finds_the_mutant(self) -> None:
        mutant = write_vcd(self.tmp / "mutant.vcd", accq_states(mutate=7))
        r = self.e.diff_summary(str(mutant), signals=["result", "q_rm", "qst"], clock="clk")
        self.assertTrue(r["ok"], r)
        good, bad = self.states, accq_states(mutate=7)
        want = [k for k in range(len(good)) if good[k]["result"] != bad[k]["result"]]
        self.assertEqual(r["data"]["rows"], [["result", want[0], len(want), 1]])
        r = self.e.diff_summary(str(mutant), signals=["result"])
        self.assertEqual(r["data"]["rows"][0][1], f"{10 * want[0]}ns")
        self.assertEqual(self.e.diff_summary(str(self.vcd), signals=["result"], clock="clk")["status"], "no_match")


class WindowIndexTests(unittest.TestCase):
    """build_index(start=, end=) must answer exactly like a full index inside the window."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = TMPROOT / f"window_{uuid.uuid4().hex}"
        cls.tmp.mkdir(parents=True)
        cls.vcd = write_vcd(cls.tmp / "accq.vcd", accq_states())
        cls.full = WaveQEngine()
        assert cls.full.configure(str(cls.vcd), cache_dir=str(cls.tmp / "full"), index="full")["ok"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.full.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.win = WaveQEngine()
        r = self.win.configure(str(self.vcd), cache_dir=str(self.tmp / f"w_{uuid.uuid4().hex[:8]}"), start="1003ns", end="2000ns")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["data"]["index_window"]["stopped_early"])

    def tearDown(self) -> None:
        self.win.close()

    def test_values_and_intervals_match_full_index(self) -> None:
        names = [f"tb.dut.llm.{n}" for n, _ in SIGNALS]
        for tick in range(1003, 2001, 7):
            a = self.full.values_at(names, tick)["data"]["values"]
            b = self.win.values_at(names, tick)["data"]["values"]
            self.assertEqual([v["value"] for v in a], [v["value"] for v in b], tick)
        conds = [{"signal": "tb.dut.llm.rs1", "op": "!=", "other": "tb.dut.llm.q_rm"}]
        a = self.full.find_times(conds, start="1003ns", end="2000ns", limit=10000)["data"]["matches"]
        b = self.win.find_times(conds, limit=10000)["data"]["matches"]
        self.assertEqual([(m["start_tick"], m["end_tick_exclusive"]) for m in a], [(m["start_tick"], m["end_tick_exclusive"]) for m in b])
        self.assertTrue(b[0]["may_start_earlier"] if b[0]["start_tick"] == 1003 else True)

    def test_clocked_queries_and_bounds(self) -> None:
        for e in (self.full, self.win):
            self.assertTrue(e.define_clock("tb.dut.llm.clk")["ok"])
        cond = [{"signal": "tb.dut.llm.commit", "value": 1}]
        a = self.full.find_times(cond, clock="tb.dut.llm.clk", start="1003ns", end="2000ns", mode="table")["data"]["rows"]
        b = self.win.find_times(cond, clock="tb.dut.llm.clk", mode="table")["data"]["rows"]
        self.assertEqual([r[1] for r in a], [r[1] for r in b])
        self.assertEqual(self.win.value_at("tb.dut.llm.qst", "1000ns")["status"], "time_out_of_range")
        self.assertEqual(self.win.value_at("tb.dut.llm.qst", "2001ns")["status"], "time_out_of_range")

    def test_window_with_signal_subset_and_bad_window(self) -> None:
        e = WaveQEngine()
        try:
            r = e.configure(str(self.vcd), cache_dir=str(self.tmp / "sub"), signals=["tb.dut.llm.qst"], end="500ns")
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["data"]["indexed_signal_count"], 1)
            self.assertEqual(e.value_at("tb.dut.llm.qst", "499ns")["data"]["value"], self.full.value_at("tb.dut.llm.qst", "499ns")["data"]["value"])
            self.assertEqual(e.value_at("tb.dut.llm.rs1", "10ns")["status"], "signal_not_indexed")
            # A full request replaces the partial cache.
            self.assertTrue(e.configure(str(self.vcd), cache_dir=str(self.tmp / "sub"), index="full")["ok"])
            self.assertIsNone(e.info()["data"]["index_window"])
            bad = e.build_index(start="10us", rebuild=True)
            self.assertEqual(bad["status"], "build_index_failed")
        finally:
            e.close()


class AccqMCPTests(unittest.TestCase):
    def test_mcp_defaults_are_compact(self) -> None:
        tmp = TMPROOT / f"scenario_{uuid.uuid4().hex}"
        tmp.mkdir(parents=True)
        try:
            vcd = write_vcd(tmp / "accq.vcd", accq_states(n_instr=6))

            def call(name: str, arguments: dict) -> dict:
                msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
                return handle_message(msg)["result"]["structuredContent"]

            self.assertTrue(call("configure_waveform", {"vcd_path": str(vcd), "cache_dir": str(tmp / "c"), "index": "full", "rebuild": True})["ok"])
            self.assertTrue(call("set_scope", {"scope": "llm"})["ok"])
            self.assertTrue(call("define_clock", {"signal": "clk"})["ok"])
            r = call("find_times", {"conditions": [{"signal": "commit", "value": "1"}], "clock": "clk", "payload": ["result"]})
            self.assertEqual(r["data"]["output"], "summary")
            self.assertEqual(r["data"]["match_count"], 6)
            r = call("check_property", {"clock": "clk", "antecedent": [{"signal": "qst", "value": "0"}, {"signal": "is_accq", "value": "1"}], "consequent": [{"signal": "commit", "value": "1"}], "delay": "##5"})
            self.assertEqual(r["status"], "pass")
            r = call("histogram", {"signal": "qst", "clock": "clk", "when": [{"signal": "is_accq", "value": "1"}]})
            self.assertEqual(r["data"]["values"]["5"], 6)
            r = call("changes", {"signal": "qst", "start": "0", "end": "200ns"})
            self.assertEqual(r["data"]["columns"], ["time", "value"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
