"""RV32 instruction decode, checked against hand-assembled encodings."""
from __future__ import annotations

import unittest

from waveq.rv32 import decode_rv32


class Rv32DecodeTest(unittest.TestCase):
    def test_known_encodings(self) -> None:
        cases = {
            0x00198993: "addi s3,s3,1",
            0xE8430313: "addi t1,t1,-380",
            0xF1C412B7: "lui t0,0xf1c41",
            0x00542023: "sw t0,0(s0)",
            0x00042383: "lw t2,0(s0)",
            0x53C39AE3: "bne t2,t3,3380",
            0x008000EF: "jal ra,8",
            0x00008067: "jalr zero,0(ra)",
            0x02B50533: "mul a0,a0,a1",
            0x40B50533: "sub a0,a0,a1",
            0x00351513: "slli a0,a0,3",
            0x4035D513: "srai a0,a1,3",
            0x00000073: "ecall",
            0x00100073: "ebreak",
            0x30002573: "csrrs a0,0x300,zero",
            0x0000000F: "fence",
            0x00000013: "addi zero,zero,0",
        }
        for word, text in cases.items():
            with self.subTest(word=hex(word)):
                self.assertEqual(decode_rv32(word), text)

    def test_custom_compressed_and_illegal(self) -> None:
        self.assertEqual(decode_rv32(0x0000000B), "custom-0 0x0000000b")
        self.assertEqual(decode_rv32(0x00004501), "compressed 0x4501")
        self.assertEqual(decode_rv32(0xFFFFFFFF), "unknown 0xffffffff")


if __name__ == "__main__":
    unittest.main()
