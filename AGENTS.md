# WaveQ usage guidance for AI agents

Use WaveQ for exact VCD observations, not for protocol proof.

Preferred flow:

1. Call `configure_waveform` once. Pass `index="full"` when you will run value queries, so a large file is query-ready in one call.
   On a big dump where you only need a few signals, pass `signals=[...]` (and `start`/`end` for a long run): only those signals and that window are indexed, and `signal_not_indexed` / `time_out_of_range` tell you when you asked outside them.
2. Call `waveform_info` to learn the timescale and range.
3. Find names with `list_scopes` and `resolve_signals(compact=true)`. Then name things once: `set_scope("tb.dut.u_core")` makes bare leaves like `clk` resolve there, and `define_alias({"rm": "...q_rm"})` gives short names that answers use too.
4. Call `define_clock` before cycle-based tools.
5. Ask questions whose answer is a number or a short list, not a dump:
   - `find_times(..., mode="count")` for "how often", `mode="summary"` (the MCP default) for count + first/last + payload statistics + 3 examples. Use `table` or `rows` only when you need every match.
   - Conditions can compare two signals (`{"signal": "rs1", "op": "!=", "other": "q_rm"}`), use `< <= > >=`, `mask`, `signed`, and bit-selects (`data[7:4]`).
   - `check_property` for rules: `antecedent` conditions, then `consequent` within `delay` (`##3`, `##[1:4]`, `##[1:$]`) or `consequent_stable` signals. It returns checked/violation counts and the first violations.
   - `histogram` for coverage of a value per cycle (`when=`, `bins=`).
   - `pair_events` for request→response latency and lost requests.
6. Near a failure time, start with `explain_time(time, scope=..., cycles=2)`: what changed nearest that time plus what is X there. `window_digest` gives a wider view, and `render_waveform(signals, clock, start_cycle, cycles)` draws the signals cycle by cycle (text diagram, or `format="wavedrom"` for WaveDrom JSON) when the user should see it.
   With a clock, `find_times` samples just before each edge (flip-flop view); pass `sample="at"` for the post-edge value. `values_at_cycle` reads at the edge by default; pass `sample="before"` to see what `find_times` saw.
7. Other debug helpers: `x_report` (X origin), `activity` with `ignore=[clock]` (hangs), `state_transitions` (FSMs), `first_divergence` / `diff_summary` against a second run (failing seed, mutant).
8. Treat `ok: false` as a hard failure. Do not continue as though the query succeeded.
9. `check_property` and `pair_events` are evidence over one dump, not proofs. Say what was checked (cycles, window) when you report a pass.

Good first query near a failure:

```text
explain_time(time=<failure time>, scope=<suspected block>, cycles=2)
```

Then follow up with `find_times` / `check_property` for the specific rule you suspect.
