# SPDX-License-Identifier: AGPL-3.0-or-later
"""Decode one RV32 instruction word (RV32I + M + Zicsr) to assembly text, for showing
instruction buses in waveforms. Custom opcodes and compressed words are labelled, not guessed."""
from __future__ import annotations

ABI = ("zero ra sp gp tp t0 t1 t2 s0 s1 a0 a1 a2 a3 a4 a5 a6 a7 "
       "s2 s3 s4 s5 s6 s7 s8 s9 s10 s11 t3 t4 t5 t6").split()

_CUSTOM = {0x0B: "custom-0", 0x2B: "custom-1", 0x5B: "custom-2", 0x7B: "custom-3"}
_BRANCH = {0: "beq", 1: "bne", 4: "blt", 5: "bge", 6: "bltu", 7: "bgeu"}
_LOAD = {0: "lb", 1: "lh", 2: "lw", 4: "lbu", 5: "lhu"}
_STORE = {0: "sb", 1: "sh", 2: "sw"}
_OP_IMM = {0: "addi", 2: "slti", 3: "sltiu", 4: "xori", 6: "ori", 7: "andi"}
_OP = {(0, 0): "add", (0, 0x20): "sub", (1, 0): "sll", (2, 0): "slt", (3, 0): "sltu", (4, 0): "xor",
       (5, 0): "srl", (5, 0x20): "sra", (6, 0): "or", (7, 0): "and",
       (0, 1): "mul", (1, 1): "mulh", (2, 1): "mulhsu", (3, 1): "mulhu",
       (4, 1): "div", (5, 1): "divu", (6, 1): "rem", (7, 1): "remu"}
_CSR = {1: "csrrw", 2: "csrrs", 3: "csrrc", 5: "csrrwi", 6: "csrrsi", 7: "csrrci"}


def _sext(value: int, bits: int) -> int:
    return value - (1 << bits) if value >> (bits - 1) & 1 else value


def decode_rv32(word: int) -> str:
    w = int(word) & 0xFFFFFFFF
    if w & 3 != 3:
        return f"compressed 0x{w & 0xFFFF:04x}"
    op, rd, f3 = w & 0x7F, ABI[w >> 7 & 31], w >> 12 & 7
    rs1, rs2, f7 = ABI[w >> 15 & 31], ABI[w >> 20 & 31], w >> 25
    i_imm = _sext(w >> 20, 12)
    if op in _CUSTOM:
        return f"{_CUSTOM[op]} 0x{w:08x}"
    if op == 0x37:
        return f"lui {rd},0x{w >> 12:x}"
    if op == 0x17:
        return f"auipc {rd},0x{w >> 12:x}"
    if op == 0x6F:
        imm = (w >> 31) << 20 | (w >> 12 & 0xFF) << 12 | (w >> 20 & 1) << 11 | (w >> 21 & 0x3FF) << 1
        return f"jal {rd},{_sext(imm, 21)}"
    if op == 0x67 and f3 == 0:
        return f"jalr {rd},{i_imm}({rs1})"
    if op == 0x63 and f3 in _BRANCH:
        imm = (w >> 31) << 12 | (w >> 7 & 1) << 11 | (w >> 25 & 0x3F) << 5 | (w >> 8 & 0xF) << 1
        return f"{_BRANCH[f3]} {rs1},{rs2},{_sext(imm, 13)}"
    if op == 0x03 and f3 in _LOAD:
        return f"{_LOAD[f3]} {rd},{i_imm}({rs1})"
    if op == 0x23 and f3 in _STORE:
        return f"{_STORE[f3]} {rs2},{_sext((w >> 25) << 5 | (w >> 7 & 31), 12)}({rs1})"
    if op == 0x13:
        if f3 in _OP_IMM:
            return f"{_OP_IMM[f3]} {rd},{rs1},{i_imm}"
        shamt = w >> 20 & 31
        if f3 == 1 and f7 == 0:
            return f"slli {rd},{rs1},{shamt}"
        if f3 == 5 and f7 in (0, 0x20):
            return f"{'srai' if f7 else 'srli'} {rd},{rs1},{shamt}"
    if op == 0x33 and (f3, f7) in _OP:
        return f"{_OP[(f3, f7)]} {rd},{rs1},{rs2}"
    if op == 0x0F:
        return "fence.i" if f3 == 1 else "fence"
    if op == 0x73:
        if w == 0x00000073:
            return "ecall"
        if w == 0x00100073:
            return "ebreak"
        if w == 0x30200073:
            return "mret"
        if w == 0x10500073:
            return "wfi"
        if f3 in _CSR:
            src = str(w >> 15 & 31) if f3 >= 5 else rs1
            return f"{_CSR[f3]} {rd},0x{w >> 20:03x},{src}"
    return f"unknown 0x{w:08x}"
