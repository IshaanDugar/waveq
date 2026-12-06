"""Exact-or-fail checks: results that used to read as success while being undecided or wrong."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import unittest
import uuid

from waveq.engine import WaveQEngine
from waveq.mcp_server import ENGINE, handle_message

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMPROOT = ROOT / ".tmp" / "tests"
TMPROOT.mkdir(parents=True, exist_ok=True)


def clocked_vcd(path: pathlib.Path, req_cycles: set[int], ack_cycles: set[int], n: int) -> pathlib.Path:
    """clk period 10 (rise at 10k+5), req/ack change at 10k so they hold for cycle k."""
    lines = ["$timescale 1ns $end", "$scope module tb $end",
             "$var wire 1 ! clk $end", "$var wire 1 \" req $end", "$var wire 1 # ack $end",
             "$upscope $end", "$enddefinitions $end", "#0", "$dumpvars", "0!", "0\"", "0#", "$end"]
    for k in range(n):
        lines.append(f"#{10 * k}" if k else "")
        lines += [f"{int(k in req_cycles)}\"", f"{int(k in ack_cycles)}#"]
        lines += [f"#{10 * k + 5}", "1!", f"#{10 * k + 8}", "0!"]
    lines.append(f"#{10 * n}")
    path.write_text("\n".join(line for line in lines if line) + "\n", encoding="utf-8")
    return path


class StrictnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TMPROOT / f"strict-{uuid.uuid4().hex}"
        self.tmp.mkdir(parents=True)
        self.cache = self.tmp / "cache"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def engine_for(self, vcd: pathlib.Path) -> WaveQEngine:
        e = WaveQEngine()
        r = e.configure(str(vcd), cache_dir=str(self.cache), index="full")
        self.assertTrue(r["ok"], r)
        self.assertTrue(e.define_clock("clk")["ok"])
        self.addCleanup(e.close)
        return e

    def test_check_property_all_undecided_is_inconclusive(self) -> None:
        # Both requests are within 5 cycles of the end, so none can be decided.
        e = self.engine_for(clocked_vcd(self.tmp / "p.vcd", {17, 18}, set(), 20))
        r = e.check_property("clk", [{"signal": "req", "value": 1}], consequent=[{"signal": "ack", "value": 1}], delay="##[1:5]")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["status"], "inconclusive", r)
        self.assertEqual((r["data"]["passed"], r["data"]["unresolved_at_window_end"]), (0, 2))
        self.assertNotIn("holds", r["summary"])

    def test_check_property_partly_undecided_says_so(self) -> None:
        e = self.engine_for(clocked_vcd(self.tmp / "p.vcd", {3, 18}, {5}, 20))
        r = e.check_property("clk", [{"signal": "req", "value": 1}], consequent=[{"signal": "ack", "value": 1}], delay="##[1:5]")
        self.assertEqual(r["status"], "pass", r)
        self.assertEqual((r["data"]["passed"], r["data"]["unresolved_at_window_end"]), (1, 1))
        self.assertIn("1 undecided", r["summary"])

    def test_case_only_distinct_signals_resolve_by_exact_path(self) -> None:
        vcd = self.tmp / "case.vcd"
        vcd.write_text("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! sig $end\n$var wire 1 \" SIG $end\n"
                       "$upscope $end\n$enddefinitions $end\n#0\n0!\n1\"\n#10\n", encoding="utf-8")
        e = WaveQEngine()
        self.addCleanup(e.close)
        self.assertTrue(e.configure(str(vcd), cache_dir=str(self.cache), index="full")["ok"])
        self.assertEqual(e.value_at("tb.sig", 5)["data"]["value"], "0")
        self.assertEqual(e.value_at("tb.SIG", 5)["data"]["value"], "1")
        self.assertEqual(e.value_at("tb.sig", 5)["data"]["value"], "0")  # cached lookups stay case-exact
        self.assertEqual(e.value_at("tb.Sig", 5)["status"], "ambiguous_signal")

    def test_x_report_in_window_cache_starts_at_window(self) -> None:
        vcd = self.tmp / "x.vcd"
        vcd.write_text("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! a $end\n$upscope $end\n"
                       "$enddefinitions $end\n#0\nx!\n#100\n", encoding="utf-8")
        e = WaveQEngine()
        self.addCleanup(e.close)
        self.assertTrue(e.configure(str(vcd), cache_dir=str(self.cache), index="full", start="50ns")["ok"])
        entry = e.x_report("60ns")["data"]["signals"][0]
        self.assertEqual((entry["unknown_since_tick"], entry["unknown_since_start"]), (50, True))

    def test_x_report_flags_dumpoff(self) -> None:
        vcd = self.tmp / "off.vcd"
        vcd.write_text("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! a $end\n$upscope $end\n"
                       "$enddefinitions $end\n#0\n1!\n#10\n$dumpoff x! $end\n#20\n$dumpon 1! $end\n#30\n", encoding="utf-8")
        e = WaveQEngine()
        self.addCleanup(e.close)
        self.assertTrue(e.configure(str(vcd), cache_dir=str(self.cache), index="full")["ok"])
        r = e.x_report("15ns")
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["data"]["dumping_on"])
        self.assertTrue(r["data"]["signals"][0]["began_during_dumpoff"])
        self.assertIn("$dumpoff", r["summary"])
        self.assertTrue(e.x_report("25ns")["data"]["dumping_on"])

    def test_bit_select_on_nine_state_values(self) -> None:
        vcd = self.tmp / "nine.vcd"
        vcd.write_text("$timescale 1ns $end\n$scope module tb $end\n$var wire 4 ! d [3:0] $end\n$upscope $end\n"
                       "$enddefinitions $end\n#0\nbhl0u !\n#10\nbh1lw !\n#20\n", encoding="utf-8")
        e = WaveQEngine()
        self.addCleanup(e.close)
        self.assertTrue(e.configure(str(vcd), cache_dir=str(self.cache), index="full")["ok"])
        r = e.find_times([{"signal": "d[3:2]", "value": 2}], mode="count")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["match_count"], 1)  # h,l = 1,0 at 0ns; h,1 = 3 at 10ns
        r = e.find_times([{"signal": "d[0]", "value": "x"}], mode="count")
        self.assertEqual(r["data"]["match_count"], 1)  # u then w: one unknown interval, 0..20

    def test_bool_time_is_rejected(self) -> None:
        e = self.engine_for(clocked_vcd(self.tmp / "p.vcd", set(), set(), 3))
        r = e.value_at("tb.req", True)
        self.assertFalse(r["ok"], r)


class McpStrictnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TMPROOT / f"strict-mcp-{uuid.uuid4().hex}"
        self.tmp.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(ENGINE.close)

    def call(self, name: str, arguments: dict) -> dict:
        resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        return resp["result"]

    def test_unknown_argument_fails(self) -> None:
        vcd = clocked_vcd(self.tmp / "p.vcd", set(), set(), 3)
        r = self.call("configure_waveform", {"vcd_path": str(vcd), "cache_dir": str(self.tmp / "c"), "index": "full"})
        self.assertFalse(r["isError"], r)
        r = self.call("value_at", {"signal": "tb.req", "tiem": "5ns", "time": "5ns"})
        self.assertTrue(r["isError"], r)
        self.assertEqual(r["structuredContent"]["status"], "bad_arguments")
        self.assertIn("tiem", r["structuredContent"]["summary"])
        r = self.call("value_at", {"signal": "tb.req"})
        self.assertEqual(r["structuredContent"]["status"], "bad_arguments")

    def test_batch_array_gets_invalid_request(self) -> None:
        resp = handle_message([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        self.assertEqual(resp["error"]["code"], -32600)

    def test_stdio_is_utf8_for_non_ascii_paths(self) -> None:
        d = self.tmp / "wave_é_日本"
        d.mkdir()
        vcd = clocked_vcd(d / "p.vcd", set(), set(), 3)
        req = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
               "params": {"name": "configure_waveform", "arguments": {"vcd_path": str(vcd), "cache_dir": str(d / "c"), "index": "full"}}}
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        out = subprocess.run([sys.executable, "-m", "waveq.mcp_server"], input=(json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"),
                             capture_output=True, cwd=ROOT, env=env, timeout=60)
        resp = json.loads(out.stdout.decode("utf-8"))
        self.assertFalse(resp["result"]["isError"], resp)


if __name__ == "__main__":
    unittest.main()


class TimeFormatTest(unittest.TestCase):
    def test_format_tick_round_trips_and_is_short(self) -> None:
        import random
        from waveq.timeparse import Timescale, parse_time_to_ticks
        rnd = random.Random(1)
        for number in (1, 10, 100):
            for unit in ("fs", "ps", "ns", "us"):
                ts = Timescale(number, unit)
                ticks = [0, 1, 999, 1000, 10**6, 5 * 10**6, 4995000] + [rnd.randrange(10**12) for _ in range(300)] + [rnd.randrange(1000) * 10**k for k in range(9) for _ in range(5)]
                for t in ticks:
                    text = ts.format_tick(t)
                    self.assertEqual(parse_time_to_ticks(text, ts), t, (number, unit, t, text))
        self.assertEqual(Timescale(1, "ps").format_tick(5000000), "5us")
        self.assertEqual(Timescale(1, "ps").format_tick(4995000), "4995ns")
        self.assertEqual(Timescale(1, "ps").format_tick(0), "0ps")
