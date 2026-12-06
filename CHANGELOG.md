# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `render_waveform`: draw a few signals (bit-selects allowed) over up to 128 clock cycles, sampled like `find_times`, as a fixed-width text timing diagram to show inline or as WaveDrom JSON that renders as SVG. `decode={"instr": "rv32"}` shows an instruction bus as RISC-V assembly (RV32I, M, Zicsr; custom opcodes labelled), checked against GNU objdump on 92,449 instructions
- Conditions (in `find_times`, `pair_events`, `check_property`, `histogram`) compare a signal with another signal (`{"signal": "rs1", "op": "!=", "other": "q_rm"}`), use `<`, `<=`, `>`, `>=`, an optional `mask` and `signed` compare, and bit-selects by declared index (`data[7:4]`, `data[3]`); only the selected, unmasked bits need to be known. CLI: `SIGNAL!=@OTHER`, `SIGNAL&MASK>=VALUE`
- Output modes on `find_times`, `pair_events`, `changes`, `changes_many` and `edges`: `count`, `summary` (count, first/last, per-payload distinct/min/max/top values, a few examples), `table` (columns + rows, short names) and `rows` (the previous shape). Over MCP, `find_times` and `pair_events` default to `summary` and the change/edge lists to `table`; the engine and CLI keep `rows`
- `check_property`: an offline implication over clock cycles. Whenever the antecedent holds, consequent conditions must hold within a delay window (`##3`, `##[1:4]`, `##[1:$]`) and/or `consequent_stable` signals must keep their value; returns checked, passed and violation counts with the first violations and their values. CLI `waveq check`
- `histogram`: count a signal's (or bit-select's) value on every clock cycle, filtered by `when` conditions and optionally binned. CLI `waveq hist`
- `explain_time`: signals in a scope that changed within ± N cycles of a time (or a radius), nearest change first, with values before and after, plus the x/z report there. CLI `waveq explain`
- `diff_summary`: one row per diverging signal against a second run, with the first divergence and how many cycles (or ticks and stretches) differ. CLI `waveq diffsum`
- `define_alias` and `set_scope`: aliases resolve first and name signals in answers; a default scope makes bare leaf names resolve inside one block. Both are stored in the cache and survive rebuilds
- `resolve_signals(compact=true)`: one `leaf | width | path` line per candidate
- Time-window index: `build_index(start=, end=)` and `configure_waveform(start=, end=)` index only that span (values held at the start become its first runs; parsing stops after the end); queries outside it fail with `time_out_of_range`. `configure_waveform(signals=[...])` indexes only those signals in one call
- Signal names containing `[` that are not found now say that unpacked arrays are often not dumped (xsim VCD) and how to get them
- `find_times` MCP tool and `waveq find` CLI command: find when ANDed conditions (`==`/`!=` against x, z, decimal, hex, or binary) hold, as time intervals or as clock cycles sampled just before (default) or at each edge
- `find_times` `payload`: sample extra signals (address, data, IDs) at every match in the same pass, returned as width-padded hex
- `list_scopes`: browse the hierarchy with direct and subtree signal counts; works on metadata alone, before any index build
- `x_report`: signals holding x/z at a time, ordered by when their unknown stretch began, to trace an X back to its origin
- `activity`: per-signal last-change times and idle signals in a window (with `ignore` for clocks) to locate where a hung design went quiet
- `state_transitions`: from→to transition counts with first/last times, and time spent in each value
- `pair_events`: pair request and response cycles in order (or in order per ID) and report latency stats, unmatched requests, and orphan responses
- `configure_waveform` `index` option (`auto`, `full`, `metadata`): `full` makes any file query-ready in one call
- `values_at_cycle` `sample` option: `before` reads just before the edge, matching `find_times`
- `value_at` / `values_at` results include a `hex` field for fully known vectors
- `WAVEQ_CACHE_DIR` environment variable; the default cache moves to the per-user cache directory when the VCD's folder is synced (OneDrive, Dropbox, Google Drive, iCloud) or read-only
- CLI commands `scopes`, `xreport`, `activity`, `transitions`, `pair`; `find --payload`; `--index` on every command that configures
- `build_index` `signals`: index only the named signals. The whole dump is still parsed but only their rows are stored (6x faster build, 12x smaller cache for 4 of 128 signals in the benchmark dump); queries on other signals fail with `signal_not_indexed`, scope-wide tools say how many signals they skipped, and asking for more signals rebuilds with the union
- Input formats: Extended VCD (`.evcd`, IEEE 1364 port dumps) is read natively; FST, LXT, LXT2 and VZT are converted with GTKWave's open tools (`fst2vcd`, `lxt2vcd`, `vzt2vcd`) when on PATH, cached, and reused until the source changes; GHW and closed formats get a one-line pointer to the right converter or simulator flag
- `benchmarks/realistic_vcd.py`: generates an SoC-style dump with known answers (out-of-order AXI-style reads with one hung request, an FSM, an injected X, filler registers) and checks `pair_events`, `x_report`, `state_transitions`, `activity` and `first_divergence` against them; runs in CI at small size
- Distribution: Claude Code plugin and marketplace (`/plugin install waveq --marketplace IshaanDugar/waveq`) with a waveform-debugging skill; `server.json` for the official MCP registry and a release workflow that publishes to PyPI and the registry; `uvx` one-line MCP config; site metadata (OpenGraph image, JSON-LD, `llms.txt`, sitemap)
- `first_divergence` MCP tool and `waveq diff` CLI command: compare the configured waveform with a second VCD and report the first time they differ, on which signals, and the values just before

### Performance

- Index build about 7 to 29% faster and the cache about 15% smaller: the parse loop keeps value ids instead of strings and inlines change recording, and the unused unique index on interned values is gone. Stored rows and query plans are unchanged
- Index builds about 10% faster: value ids are looked up once per change, batches are checked once per timestep, and scalar and vector values are canonicalised by table lookup
- `window_digest` gathers values and counts for all signals in a fixed number of batched queries instead of several per signal (~5x faster in the benchmark)
- `values_at` reads all held values in one query
- Index builds write the temporary database without journaling or fsync (it is renamed into place only when complete) and classify edges from per-value x/z flags computed once: full builds ~2x faster in the benchmark
- Dropped four indexes that duplicated `WITHOUT ROWID` primary keys or were never used: caches ~40% smaller
- Resolved signal names and defined clocks are memoized per open cache; cycle tools no longer count every clock cycle on each call
- Query connection uses a larger page cache and memory-mapped reads
- New values are interned in batches with ids assigned in Python, instead of one INSERT per new value (matters for random data buses)

### Fixed

- `check_property` no longer reports `pass` when no antecedent could be decided: if every window runs past the end of the dump the status is `inconclusive`, and a `pass` summary now counts only decided cycles and says how many were undecided
- MCP tool calls with an unknown or missing argument fail with `bad_arguments` instead of silently using a default (a typo such as `mdoe` used to fall back to the default mode)
- A boolean time (`true`) is rejected instead of being read as tick 1
- Signals whose names differ only in case (`tb.sig`, `tb.SIG`) resolve by their exact path; a case-insensitive match to both stays `ambiguous_signal`
- The MCP server reads and writes UTF-8 on stdio, so non-ASCII paths work on Windows
- JSON-RPC batch arrays get a `-32600` error instead of no response
- `x_report` on a time-window cache reports an unknown stretch as starting at the window start, not 0
- VCD body parsing is token-based: several value changes on one line, and a `$dumpvars ... $end` block on one line, are no longer dropped
- Every trigger of an `event` variable is recorded, not only the first
- Vector values shorter than the declared width are left-extended (IEEE 1364), so `b0` and `b00000000` are the same value instead of a change
- String (`s`) values keep their case and are never flagged x/z
- VHDL 9-state values (`u w l h -`) are kept: `u`, `w` and `-` count as unknown, `l`/`h` as 0/1, including in bit-select conditions
- A timestamp that goes backwards fails with `time_not_monotonic` instead of building a wrong cache
- A value change for an id code no `$var` declares fails with `unknown_id_code` instead of being dropped; a string value with unescaped spaces is kept whole (the id code is the next declared one), and one with no id code fails with `malformed_value`
- `$dumpoff` periods are recorded; `x_report` says when dumping was off (`dumping_on`, `began_during_dumpoff`) instead of presenting the placeholder x values as real unknowns
- Cache schema version 4: existing caches rebuild automatically
- The MCP tool table listed `define_clock`, `time_to_cycle`, `cycle_to_time`, `values_at_cycle` and `changes_by_cycle` twice; the second copy of `values_at_cycle` dropped the `sample` option, so MCP clients never saw it
- MCP `initialize` negotiates the protocol version: it echoes a version it supports and otherwise answers with its latest, instead of echoing anything
- `window_digest` matches `scope` on whole path segments like the other scope tools (`u_apb` no longer matches `u_apb2`), and an unknown scope fails with `scope_not_found`
- Unknown edge kinds (e.g. `posedge`) now fail with `bad_edge_kind` instead of returning zero results; MCP schemas and the CLI advertise the valid kinds
- `define_clock` fails with `no_clock_edges` when the signal has no edges of the requested kind instead of defining a 0-cycle clock
- `window_digest`, `changes`, `changes_many`, `stable_between`, `edges`, `first_edge_after`, and `time_to_cycle` reject times outside the waveform with `time_out_of_range`
- Cycle tools distinguish `clock_not_defined`, `cycle_out_of_range`, and `before_first_cycle`
- Vector signals resolve by path without their range (`tb.u_apb.paddr`) and with unspaced ranges (`tb.u_apb.paddr[7:0]`)
- Re-dumps of an unchanged value (`$dumpall`, redundant writes) are no longer stored as changes, so `stable_between` and change counts are accurate
- Clocks defined with `define_clock` survive `build_index(rebuild=True)`
- Text inside multi-line `$comment` blocks in the dump body is no longer parsed as value changes
- Header directives may now span multiple lines or share a line (multi-line `$var`, `$scope`); a missing `$enddefinitions` is reported as an error
- Cache metadata records the real package version

### Changed

- Fewer tokens per answer, same exact information:
  - times print in the largest unit that keeps them exact integers (`5us`, `4995ns`, not `5000000ps`); every form still parses back to the same tick
  - `value_at` / `values_at` give one exact `value` (0/1/x/z, `0x` hex for a known vector, else the raw VCD text) plus `int_value` for known vectors; the separate `hex` and the duplicate `held_*_tick` fields are gone, and `values_at` items no longer repeat the query time. `window_digest` start/end values use the same form
  - `window_digest` and `activity` rows drop the tick copies of their times; MCP `activity` lists 20 signals by default (was 50)
  - `tools/list` no longer repeats the same generic `outputSchema` on every tool (about 2,300 tokens per session)
- Licensed under the GNU AGPL-3.0-or-later
- Cache schema version bumped to 3; existing caches are rebuilt automatically on next use

## [3.0.0] - 2026-07-14

### Added

- Local MCP server with 18 waveform query tools over stdio JSON-RPC
- CLI (`waveq`) for configure, index, resolve, value, changes, edges, and digest commands
- SQLite-backed VCD indexer with size-aware configure behavior
- Signal run and edge precomputation for fast `value_at`, `stable_between`, and edge queries
- Clock cycle index via `define_clock` and cycle-based query tools
- Exact rational timescale conversion — rejects non-integral unit times
- Strict `ok: false` semantics for missing signals, ambiguous names, bad times, and partial batch failures
- `window_digest` for compact local debug summaries
- Unit tests and synthetic VCD benchmark suite

### Notes

- Zero runtime dependencies (Python 3.10+ stdlib only)
- Supports `.vcd` and `.vcd.gz`

[3.0.0]: https://github.com/IshaanDugar/waveq/releases/tag/v3.0.0
