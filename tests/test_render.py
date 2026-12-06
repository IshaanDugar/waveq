"""render_waveform: a cycle-by-cycle picture of a few signals, as text or WaveDrom JSON."""
from __future__ import annotations

import pathlib
import shutil
import unittest
import uuid

from waveq.engine import WaveQEngine
from waveq.mcp_server import ENGINE, handle_message

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMPROOT = ROOT / ".tmp" / "tests"
TMPROOT.mkdir(parents=True, exist_ok=True)

# Per cycle k (values change at 10k, clock rises at 10k+5, so "before" samples cycle k's value).
VALID = ["0", "1", "1", "0", "x", "0"]
DATA = ["00000000", "00000101", "00000101", "10100000", "10100000", "11111111"]


def write_vcd(path: pathlib.Path) -> pathlib.Path:
    lines = ["$timescale 1ns $end", "$scope module tb $end", "$var wire 1 ! clk $end",
             "$var wire 1 \" valid $end", "$var wire 8 # data [7:0] $end", "$upscope $end", "$enddefinitions $end"]
    for k, (v, d) in enumerate(zip(VALID, DATA)):
        lines += [f"#{10 * k}", "0!", f"{v}\"", f"b{d} #", f"#{10 * k + 5}", "1!"]
    lines.append(f"#{10 * len(VALID)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class RenderWaveformTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TMPROOT / f"render-{uuid.uuid4().hex}"
        self.tmp.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.vcd = write_vcd(self.tmp / "r.vcd")
        self.e = WaveQEngine()
        self.addCleanup(self.e.close)
        self.assertTrue(self.e.configure(str(self.vcd), cache_dir=str(self.tmp / "c"), index="full")["ok"])
        self.assertTrue(self.e.define_clock("clk")["ok"])

    def test_wavedrom(self) -> None:
        r = self.e.render_waveform(["valid", "data"], "clk", start_cycle=0, cycles=6, format="wavedrom")
        self.assertTrue(r["ok"], r)
        wd = r["data"]["wavedrom"]
        self.assertEqual(wd["head"], {"tick": 0})
        self.assertEqual(wd["signal"][0], {"name": "clk", "wave": "p....."})
        self.assertEqual(wd["signal"][1], {"name": "valid", "wave": "01.0x0"})
        self.assertEqual(wd["signal"][2], {"name": "data", "wave": "==.=.=", "data": ["0x00", "0x05", "0xa0", "0xff"]})
        self.assertNotIn("text", r["data"])
        r = self.e.render_waveform(["data[7:4]"], "clk", start_cycle=0, cycles=6, format="wavedrom")
        self.assertEqual(r["data"]["wavedrom"]["signal"][1], {"name": "data[7:4]", "wave": "=..=.=", "data": ["0x0", "0xa", "0xf"]})

    def test_text(self) -> None:
        r = self.e.render_waveform(["valid", "data[7:4]"], "clk", start_cycle=1, cycles=4)
        self.assertTrue(r["ok"], r)
        lines = r["data"]["text"].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("cycle"))
        self.assertEqual(lines[0].split("|", 1)[1].split(), ["1", "2", "3", "4"])
        self.assertEqual(lines[1].split("|", 1)[1].split(), ["‾‾‾", "‾‾‾", "___", "xxx"])
        self.assertEqual(lines[2].split("|", 1)[1].split(), ["0x0", "...", "0xa", "..."])
        self.assertEqual((r["data"]["start_cycle"], r["data"]["end_cycle"], r["data"]["sample"]), (1, 4, "before"))

    def test_stops_at_last_cycle_and_bad_input_fails(self) -> None:
        r = self.e.render_waveform(["valid"], "clk", start_cycle=4, cycles=10, format="wavedrom")
        self.assertEqual(r["data"]["end_cycle"], 5)
        self.assertTrue(any("last" in note for note in r["limitations"]), r)
        self.assertEqual(self.e.render_waveform(["valid"], "clk", start_cycle=99)["status"], "cycle_out_of_range")
        self.assertFalse(self.e.render_waveform(["nope"], "clk", start_cycle=0)["ok"])
        self.assertEqual(self.e.render_waveform(["valid"], "clk", start_cycle=0, format="png")["status"], "bad_format")

    def test_rv32_decode(self) -> None:
        vcd = self.tmp / "cpu.vcd"
        words = [0x00198993, 0x00198993, 0x00542023, 0x0000000B]
        lines = ["$timescale 1ns $end", "$scope module tb $end", "$var wire 1 ! clk $end",
                 "$var wire 32 \" instr [31:0] $end", "$upscope $end", "$enddefinitions $end"]
        for k, w in enumerate(words):
            lines += [f"#{10 * k}", "0!", f"b{w:032b} \"", f"#{10 * k + 5}", "1!"]
        lines.append("#40")
        vcd.write_text("\n".join(lines) + "\n", encoding="utf-8")
        e = WaveQEngine()
        self.addCleanup(e.close)
        self.assertTrue(e.configure(str(vcd), cache_dir=str(self.tmp / "c2"), index="full")["ok"])
        self.assertTrue(e.define_clock("clk")["ok"])
        r = e.render_waveform(["instr"], "clk", cycles=4, format="wavedrom", decode={"instr": "rv32"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["wavedrom"]["signal"][1], {"name": "instr", "wave": "=.==", "data": ["addi s3,s3,1", "sw t0,0(s0)", "custom-0 0x0000000b"]})
        r = e.render_waveform(["instr"], "clk", cycles=2, decode={"instr": "rv32"})
        self.assertIn("addi s3,s3,1", r["data"]["text"])
        self.assertEqual(e.render_waveform(["instr"], "clk", decode={"instr": "arm"})["status"], "bad_decode")
        self.assertEqual(e.render_waveform(["instr"], "clk", decode={"pc": "rv32"})["status"], "bad_decode")

    def test_mcp(self) -> None:
        self.addCleanup(ENGINE.close)
        call = lambda name, args: handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]
        self.assertFalse(call("configure_waveform", {"vcd_path": str(self.vcd), "cache_dir": str(self.tmp / "c"), "index": "full"})["isError"])
        self.assertFalse(call("define_clock", {"signal": "clk"})["isError"])
        r = call("render_waveform", {"signals": ["valid"], "clock": "clk", "start_cycle": 0, "cycles": 3})
        self.assertFalse(r["isError"], r)
        self.assertIn("text", r["structuredContent"]["data"])


if __name__ == "__main__":
    unittest.main()
