"""VCD body-parser edge cases that used to return ok:true with wrong or missing data."""
from __future__ import annotations

import json
import pathlib
import shutil
import sqlite3
import unittest
import uuid

from waveq.engine import WaveQEngine

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMPROOT = ROOT / ".tmp" / "tests"
TMPROOT.mkdir(parents=True, exist_ok=True)

HEADER = """$timescale 1ns $end
$scope module tb $end
$var wire 1 ! a $end
$var wire 1 % b $end
$var wire 8 " data [7:0] $end
$var event 1 # ev $end
$var string 1 $ msg $end
$var wire 1 ( s9 $end
$var wire 4 ) v9 [3:0] $end
$upscope $end
$enddefinitions $end
"""


class ParserEdgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TMPROOT / f"case_{uuid.uuid4().hex}"
        self.tmp.mkdir(parents=True)
        self.engine = WaveQEngine()

    def tearDown(self) -> None:
        self.engine.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load(self, body: str) -> dict:
        path = self.tmp / "t.vcd"
        path.write_text(HEADER + body, encoding="utf-8")
        return self.engine.configure(str(path), cache_dir=str(self.tmp / "cache"), rebuild=True, index="full")

    def loaded(self, body: str) -> dict:
        r = self.load(body)
        self.assertTrue(r["ok"], r)
        return r

    def change_values(self, signal: str) -> list[tuple[int, str]]:
        r = self.engine.changes(signal, 0, self.engine.info()["data"]["max_tick"])
        self.assertTrue(r["ok"], r)
        return [(c["tick"], c["value"]) for c in r["data"]["changes"]]

    def raw_at(self, signal: str, tick: int) -> dict:
        r = self.engine.value_at(signal, tick)
        self.assertTrue(r["ok"], r)
        return r["data"]

    # 1. several value changes on one line, and $dumpvars ... $end on one line
    def test_multiple_changes_on_one_line(self) -> None:
        self.loaded("#0\n0! 0%\n#10\n1! 1% b101 \"\n#20 0! #30 1%\n")
        self.assertEqual(self.change_values("tb.a"), [(0, "0"), (10, "1"), (20, "0")])
        self.assertEqual(self.change_values("tb.b"), [(0, "0"), (10, "1")])
        self.assertEqual(self.raw_at("tb.b", 30)["value"], "1")
        self.assertEqual(self.raw_at("tb.data", 15)["int_value"], "5")

    def test_dumpvars_on_one_line_keeps_initial_values(self) -> None:
        self.loaded("#0\n$dumpvars 0! 1% b0 \" $end\n#10\n1!\n")
        self.assertEqual(self.raw_at("tb.a", 5)["value"], "0")
        self.assertEqual(self.raw_at("tb.b", 5)["value"], "1")
        self.assertEqual(self.raw_at("tb.data", 5)["int_value"], "0")

    def test_comment_on_body_line_is_skipped(self) -> None:
        self.loaded("#0\n0!\n$comment 1! 1% $end 1%\n#10\n$comment spans\n1! lines $end\n")
        self.assertEqual(self.change_values("tb.a"), [(0, "0")])
        self.assertEqual(self.change_values("tb.b"), [(0, "1")])

    # 2. event variables
    def test_event_keeps_every_trigger(self) -> None:
        self.loaded("#0\n0!\n#10\n1#\n#20\n1#\n#30\n1#\n")
        self.assertEqual([t for t, _ in self.change_values("tb.ev")], [10, 20, 30])

    # 3. vector canonicalisation
    def test_short_and_full_width_vectors_are_one_value(self) -> None:
        self.loaded("#0\nb0 \"\n#10\nb00000000 \"\n#20\nb1 \"\n#30\nb00000001 \"\n#40\nbx \"\n#50\nbxxxxxxxx \"\n#60\nbz1 \"\n")
        self.assertEqual(self.change_values("tb.data"), [(0, "b00000000"), (20, "b00000001"), (40, "bxxxxxxxx"), (60, "bzzzzzzz1")])
        r = self.engine.stable_between("tb.data", 0, 15)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["data"]["stable"], r)
        r = self.engine.edges("tb.data")
        self.assertTrue(r["ok"], r)
        self.assertEqual([e["tick"] for e in r["data"]["edges"]], [0, 20, 40, 60])

    # 4. strings
    def test_string_values_are_verbatim_and_not_unknown(self) -> None:
        self.loaded("#0\nsHello $\n#10\nsXyz $\n")
        d = self.raw_at("tb.msg", 10)
        self.assertEqual(d["value"], "sXyz")
        self.assertFalse(d["has_x"], d)
        self.assertFalse(d["has_z"], d)
        self.assertEqual(self.change_values("tb.msg"), [(0, "sHello"), (10, "sXyz")])

    def test_string_with_spaces_is_kept(self) -> None:
        # Unescaped spaces: the id code is the next token that names a declared signal.
        self.loaded("#0\nsHello big World $ 1!\n#10\nsbye $\n")
        self.assertEqual(self.change_values("tb.msg"), [(0, "sHello big World"), (10, "sbye")])
        self.assertEqual(self.change_values("tb.a"), [(0, "1")])

    def test_string_with_no_id_code_fails(self) -> None:
        r = self.load("#0\nsHello World\n")
        self.assertFalse(r["ok"], r)
        self.assertIn("malformed_value", r["summary"])

    def test_change_to_undeclared_id_code_fails(self) -> None:
        r = self.load("#0\n1?\n")
        self.assertFalse(r["ok"], r)
        self.assertIn("unknown_id_code", r["summary"])

    # 5. 9-state (VHDL std_logic) values
    def test_nine_state_values_are_kept(self) -> None:
        self.loaded("#0\n0(\nb0000 )\n#10\nU(\nbUUUU )\n#20\nh(\nb01hl )\n#30\n-(\nbw-01 )\n")
        self.assertEqual([v for _, v in self.change_values("tb.s9")], ["0", "u", "h", "-"])
        self.assertEqual([v for _, v in self.change_values("tb.v9")], ["b0000", "buuuu", "b01hl", "bw-01"])
        u = self.raw_at("tb.s9", 15)
        self.assertTrue(u["has_x"], u)  # uninitialized reads as unknown
        h = self.raw_at("tb.v9", 25)
        self.assertFalse(h["has_x"], h)
        self.assertEqual(h["int_value"], "6")  # weak high/low read as 1/0
        self.assertTrue(self.raw_at("tb.v9", 30)["has_x"])

    # 6. $dumpoff
    def test_dumpoff_intervals_are_recorded(self) -> None:
        r = self.loaded("#0\n1!\n#40\n$dumpoff\nx!\n$end\n#50\n$dumpon\n1!\n$end\n#70\n$dumpoff x! $end\n")
        con = sqlite3.connect(r["data"]["db_path"])
        try:
            row = con.execute("SELECT value FROM meta WHERE key='dumpoff_intervals'").fetchone()
        finally:
            con.close()
        self.assertIsNotNone(row)
        self.assertEqual(json.loads(row[0]), [[40, 50], [70, None]])

    # 7. timestamps that go backwards
    def test_backward_timestamp_fails(self) -> None:
        r = self.load("#0\n0!\n#20\n1!\n#10\n0!\n")
        self.assertFalse(r["ok"], r)
        self.assertIn("time_not_monotonic", r["summary"])
        self.assertIn("#10", r["summary"])

    def test_repeated_timestamp_is_allowed(self) -> None:
        self.loaded("#0\n0!\n#10\n1!\n#10\n0%\n")
        self.assertEqual(self.change_values("tb.b"), [(10, "0")])


if __name__ == "__main__":
    unittest.main()
