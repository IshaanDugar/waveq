---
name: waveq
description: Debug digital simulations from VCD, EVCD or FST waveform dumps with the WaveQ MCP tools. Use when the user mentions a .vcd/.fst file, a waveform, a failing testbench, an X/Z value, a hang, a handshake, latency, or wants to know a signal's value at a time.
---

# Reading waveforms with WaveQ

WaveQ answers exact questions about a waveform dump. Never read the raw dump into context.

1. `configure_waveform(vcd_path, index="full")`. On a very large dump where only a few signals matter, pass `signals=[...]` and, for a long run, `start`/`end`.
2. `list_scopes` to see the hierarchy, `resolve_signals(query, compact=true)` for approximate names. Then `set_scope(block)` so leaf names work, and `define_alias` for names you will repeat.
3. `define_clock(clk)` before any cycle-based question.
4. Near a failure time: `explain_time(time, scope=..., cycles=2)`, or `window_digest(center_time, radius, scope=...)` for a wider view. To show the user what happened, `render_waveform(signals, clock, start_cycle, cycles)` returns a timing diagram to paste (or `format="wavedrom"`); on a RISC-V core add `decode={"<instr signal>": "rv32"}`.
5. Ask for numbers, not dumps:
   - "How often / when": `find_times(conditions, clock=..., mode="count"|"summary")`. Conditions can compare two signals (`other=`), use `< <= > >=`, `mask`, `signed`, and bit-selects like `data[7:4]`. It samples just before each clock edge by default.
   - A rule: `check_property(clock, antecedent=[...], consequent=[...], delay="##[1:4]")` or `consequent_stable=[signals]`.
   - Coverage: `histogram(signal, clock, when=[...], bins=[[lo, hi], ...])`.
6. Debug helpers:
   - `x_report(time, scope)`: what is X/Z, earliest first (likely origin).
   - `activity(ignore=[clk])`: where a hung design went quiet.
   - `state_transitions(state_signal)`: FSM transitions and time in each state.
   - `pair_events(clock, request, response, request_id=, response_id=)`: latency and requests that never completed.
   - `first_divergence(other_vcd)` / `diff_summary(other_vcd, clock=)`: where a passing and a failing (or mutant) run differ.
7. Treat `ok: false` as a failure, never as an answer. Report observations; a `check_property` pass is evidence over this dump, not a proof.
