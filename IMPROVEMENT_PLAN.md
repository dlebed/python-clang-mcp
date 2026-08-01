# python-clang-mcp — Improvement Plan

*2026-07-29. Based on the audit + live u-boot e2e testing of the same date (17-agent review, 12 confirmed findings, 0 refuted, 10 minors; all six tools exercised through the running server against a real cross-compiled qemu_arm64 u-boot compile DB). Findings evidence lives in the audit summary at the bottom.*

> **Status 2026-08-01: Workstreams 1–5 are DONE** (all 22 confirmed issues fixed; test suite 140, up from 45). The raw u-boot `gen_compile_commands.py` DB works end-to-end with no fixup script, from any CWD. One extra bug was found and fixed during final verification: under `-working-directory`, libclang reports header locations as relative paths (breaking glob matching and location usability) — all reported/matched paths are now canonicalized against each entry's directory. Remaining: the Workstream 6 feature backlog below.

## Guiding principles

1. **Just works on real DBs.** A `compile_commands.json` produced by any mainstream generator (kernel/u-boot `gen_compile_commands.py`, CMake, Meson, Bear, compiledb, hand-written) must work as-is, from any server CWD, with no preprocessing. The JSON Compilation Database spec says relative `file` paths and relative flags are resolved against each entry's `directory` — the server must implement that contract natively. `fixup_compile_db.py` is a temporary test harness and gets **deleted** when Workstream 1 lands.
2. **Never silently wrong, never mutely dead.** Every failure mode must produce a structured, actionable error that tells the agent what to check and which tool to call next. Parse diagnostics must be inspectable, not swallowed. If the server can start, it must be able to explain its own state.
3. **Bounded by default.** No tool may return an unbounded payload or run unbounded work without the caller being able to see progress, page results, or cancel.
4. **Big-project-first.** u-boot (~2k TUs) is the design target; the Linux kernel (~30k TUs) is the stress case.

---

## Workstream 1 — Compile DB: native spec-compliant handling

*Fixes criticals #1, #2; minors: mtime reload, SPL-variant collapse, relative `file` entries. Removes the need for any fixup script.*

**1.1 Entry normalization at load (`compile_db.py`)**
- Resolve `file` against `directory` when relative; store both the raw and resolved forms.
- Strip the compiler executable, `-c`, `-o`/`-MF`/`-MT`/`-MQ` (+ their args), and the **source file by realpath comparison against `directory`-resolved candidates** — never by string equality. Handle both `command` (shell-quoted) and `arguments` forms.
- Append `-working-directory=<directory>` to every entry's flags so relative `-I`, `-include`, `-isystem`, `@rspfile` resolve correctly regardless of server CWD (fix verified empirically in the audit: restores complete, correct types).
- `all_files()`: join `cmd.filename` with `directory`; return canonical absolute paths only.
- `get(file)`: accept absolute paths, paths relative to the DB directory, and paths relative to any entry's `directory`; on miss, raise `FileNotInCompileDatabase` that includes close-basename matches ("did you mean …") and points at the `project_info` tool (WS4).
- Multiple commands per file (u-boot SPL vs main): stop silently taking `cmds[0]`. Pick a deterministic default (first), but **report** `"variants": N` and the chosen variant's distinguishing flags in tool output where relevant; add an optional `variant` selector later if demand exists.
- Hot reload: compare `(mtime_ns, size)` with `!=` instead of `>`; stat *before* loading so a mid-reload rewrite can't record a new mtime against old content.

**1.2 `expand_macros` subprocess correctness (`tools/expand_macros.py`)**
- Run `clang -E` with `cwd=entry.directory` and the normalized flags.
- Add `-Qunused-arguments -Wno-unknown-warning-option`; strip flags clang's driver hard-rejects (maintain a small denylist seeded from the audit: `-fconserve-stack`, `-fno-allow-store-data-races`, `-mrecord-mcount`, GCC `-mabi=` spellings clang rejects, …). On residual failure, return the stderr excerpt in the structured error instead of a bare `parse_failed`.

**Acceptance (add as CI fixtures):** a kernel-style fixture DB with (a) relative source in `command` + absolute `file`, (b) fully relative `file`, (c) out-of-tree `directory` ≠ server CWD, (d) `command`-string form with quoted spaces, (e) a GCC-flag-laden entry — all six tools return correct data from a server launched in an unrelated CWD; raw u-boot `gen_compile_commands.py` output works with zero preprocessing.

---

## Workstream 2 — Crash and wrong-answer fixes

*Fixes criticals #3; majors #7, #8, #10; minors: unnamed-bitfield offsets, flex-array size, bitfield offset inconsistency, macro-wrapped args.*

- **2.1 CursorKind backfill (`libclang_setup.py`):** register backfilled kinds as real class attributes (`setattr(CursorKind, f"UNEXPOSED_KIND_{id}", kind)`) so `.name` works; drop the garbage-spelling probe (it registers ~600 bogus ids — instead, backfill only ids libclang reports for *actually encountered* cursors, or a curated list of known-missing attribute kinds 420-437); make the AST walkers defensive: any cursor whose kind can't be resolved is reported as `UNKNOWN_KIND_<id>` rather than aborting the walk. Rebuild `_KIND_BY_NAME` lazily so import order can't crash it.
- **2.2 Predicate DSL semantics (`ast_walker.py`):** combinators (`all_of`/`any_of`/`not`) must AND with sibling leaf keys, not replace them; validate recursively to any depth; a predicate object containing *only* unrecognized keys must be an `InvalidPredicate`, never match-everything.
- **2.3 libclang thread race (`tu_cache.py`):** perform one synchronous warm-up parse before any thread fan-out (empirically sufficient — the race is in first-parse `ResourcesPath` init), and additionally serialize `Index.parse` calls behind a parse lock or use per-thread `Index` objects. Guard against two threads walking the same TU: dedupe `all_files()` by realpath.
- **2.4 `record_layout` correctness (`tools/record_layout.py`):** use `cursor.get_field_offsetof()` (works for unnamed bitfields) instead of `record_type.get_offset(spelling)`; never coerce negative libclang error codes — skip the field or mark it `"offset_unresolved": true`; flexible array members get `"flexible_array": true, "size": 0` instead of `size: -2`; emit an absolute `bit_offset` for every bitfield alongside the (documented) `byte_offset`/`bit_offset_in_host` pair; recurse into anonymous struct/union members.
- **2.5 macro-wrapped call args (`tools/find_call_sites.py`):** when an argument's spelling location ≠ expansion location, fall back to the token spelling of the argument cursor and set `"from_macro_expansion": true` so `value`/`matches_regex` patterns either work or visibly don't apply.

---

## Workstream 3 — Scale and responsiveness

*Fixes criticals #4, #5; majors #11, #12; minor: detailed-preprocessing-record tax.*

- **3.1 Async + cancellable tools (`server.py`):** convert tools to `async def` running the walk in `anyio.to_thread`; honor MCP cancellation; report progress via FastMCP `Context.report_progress` (files done / total) so clients can reset timeouts.
- **3.2 Bounded output everywhere:** every list-returning tool gets `max_results` (default ~200), `offset` (or opaque cursor), and `response_format: "full" | "summary" | "count_by_file"`; responses carry `total_matches` and `has_more`. Defaults must keep a typical response under ~20k tokens.
- **3.3 Unified parallel walk:** route `find_call_sites` / `find_bitfields` / `find_attributes` through `walk_project`'s pool (they are serial today); make `max_workers` configurable (`CLANG_MCP_WORKERS`, default `min(8, cpus)`); when `in_file_glob` clearly targets TU sources, pre-filter the *file list*, not just result locations (and document that header-located results require parsing all TUs).
- **3.4 Cache policy:** `CLANG_MCP_CACHE_SIZE` env (default 64) + optional memory-aware cap; parse without `PARSE_DETAILED_PROCESSING_RECORD` except for `expand_macros`-serving parses (two cache flavors keyed by parse options, or re-parse on demand for macro queries).
- **3.5 (Later, large) Persistent per-file result cache** keyed `(tool, predicate-hash, file mtime, flags-hash)` so repeat queries are seconds, plus optional background pre-warm. This is the transformative one for kernel scale; design doc first.

**Acceptance:** on the 524-TU u-boot DB — scoped query < 10 s; unscoped survey returns page 1 < 25k tokens without client timeout; a second identical query is near-instant (3.5) or at minimum doesn't re-pay parses below the cache cap (3.4); server answers pings during a long walk and honors cancellation.

---

## Workstream 4 — Observability and agent UX ("clearly state expectations")

*Fixes critical-class packaging blindness; minors: path docs, typedef resolution, AmbiguousType dead-end, error actionability.*

- **4.1 New tool `project_info` (the "doctor"):** returns DB path + entry count + variant stats, detected target triple(s) and key `-D`s, libclang version + resource dir in use, server CWD, TU cache stats, and a **health probe**: parse one representative TU and report its fatal/error diagnostic count. First place an agent (or human) looks when results seem wrong — makes a misconfigured server self-explaining instead of dead.
- **4.2 New tool `parse_diagnostics(file)`:** the currently swallowed diagnostics, structured (severity, location, message). Cross-reference it from `ParseFailed` and empty-result responses ("0 matches; note: this TU has 3 fatal diagnostics — run parse_diagnostics").
- **4.3 Error message contract:** every `ClangMcpError` names the failing input, the likely cause, and the concrete next step (which tool to call / what to fix). `AmbiguousType` must accept any of its own candidate locations as `in_file` (match against definition locations, not just TU paths).
- **4.4 Tool descriptions:** document path semantics (absolute recommended; relative resolved against the DB directory), glob semantics (fnmatch against absolute paths — `*/drivers/serial/*` works, `drivers/*.c` does not), `record_layout` name rules (tag name; `struct ` prefix auto-stripped; typedefs auto-resolved — implement both), and the DSL combinator rules from 2.2.
- **4.5 README truth-sync:** test count, the path/CWD contract, the "expectations from the agent" section (what the server needs: a compile DB, where it looks for it, what it does when entries are relative).

---

## Workstream 5 — Packaging: the server must start everywhere

*Fixes critical #6.*

- Replace `python3 -m clang_mcp.server` in `.mcp.json` with a `uv`-based launch (`uv run --with mcp --with libclang python -m clang_mcp.server`) or a `bin/clang-mcp` bootstrap script that creates/uses a private venv under the plugin root on first run and re-execs. Fail with a clear stderr message (visible in Claude Code's MCP logs) naming the missing dependency and the one-line fix. Verify on a machine whose default `python3` has neither `mcp` nor `libclang` (this machine reproduces that today).

---

## Workstream 6 — Differentiating features (post-stabilization)

Ranked by value-for-effort from the competitive research (no other MCP server offers any of the six existing tools; the ceiling is CLI tools like clang-query/pahole/undertaker/cscope):

| Feature | Why | Effort |
|---|---|---|
| pahole-parity in `record_layout` (holes/sum_holes, cacheline straddling, nested recursion) | pure output enrichment, data already available | S |
| Saved query templates (`unchecked-malloc`, `packed-structs-with-holes`, …) | one-call effectiveness for cold agents | S |
| Config-aware dead-code via `clang_getSkippedRanges` + guarding `#if` text | THE u-boot/kernel-specific win; defconfig-aware for free; unserved by anything | M |
| Relational predicates (`has_descendant`, `has_ancestor`, `calls`, `is_expanded_from_macro`, operator/literal matchers) | closes the clang-query expressiveness gap | M |
| Ops-struct dispatch audit (which fns fill `.probe` of `struct driver`; `udevice_id.compatible` extraction) | dispatch tables defeat LSP call hierarchy entirely | M |
| Write-access classification on references (read/write/address-taken) | "who mutates gd->flags" — cscope can, LSP can't | M |
| Macro cross-reference (all expansion sites of M with expanded text) | bulk inverse of `expand_macros`, machinery exists | M |
| Include-graph tools (reverse includes, include chains) | u-boot header archaeology | M |

## Sequencing

1. **Phase 1 = WS1 + WS2.1–2.3 + WS5** (~2–3 days): raw u-boot DB works from any CWD, no crashes, server starts for fresh users. *Exit test: point `CLANG_MCP_COMPILE_DB` at raw `gen_compile_commands.py` output → all six tools correct, no fixup, from an unrelated CWD.*
2. **Phase 2 = WS3.1–3.4 + WS4** (~3–5 days): survives scale, self-explains, bounded output.
3. **Phase 3 = WS2.4–2.5 + remaining minors + README** (~1–2 days).
4. **Phase 4 = WS3.5 + WS6 picks** (1–2 weeks, appetite-driven).

Every workstream lands with regression fixtures (kernel-style DB shapes, GCC cross flags, `flag_enum` TU, unnamed bitfields, out-of-tree build dir) — the current suite (45 tests, CMake fixture only) never exercised any of the shapes that broke.

---

## Appendix: audit findings ↔ fixes traceability

| # | Finding (severity) | Fix |
|---|---|---|
| 1 | Relative source in `command` never stripped → 100% parse failure on u-boot DBs (crit) | WS1.1 |
| 2 | `directory` ignored → CWD-dependent wrong/empty results, swallowed fatals (crit) | WS1.1, WS4.2 |
| 3 | CursorKind backfill KeyError aborts every walker (crit) | WS2.1 |
| 4 | LRU-64 thrash: zero cross-query reuse >128 TUs (crit) | WS3.4, WS3.5 |
| 5 | Sync unbounded calls → MCP timeout, server wedges, no cancel (crit) | WS3.1, WS3.2 |
| 6 | `.mcp.json` bare `python3` → server can't start for fresh users (crit) | WS5 |
| 7 | DSL combinators drop sibling keys; shallow validation (maj) | WS2.2 |
| 8 | Shared Index first-parse race → process death (maj, reproduced) | WS2.3 |
| 9 | `expand_macros` hard-fails on GCC-only flags (maj) | WS1.2 |
| 10 | Unnamed-bitfield offset fabrication in `record_layout` (maj) | WS2.4 |
| 11 | Serial walks in 3 tools; glob doesn't pre-filter; workers hardcoded (maj) | WS3.3 |
| 12 | Multi-GB RSS at 64 kernel TUs, count-only eviction (maj) | WS3.4 |
| m1 | AmbiguousType suggests `in_file` values it then rejects | WS4.3 |
| m2 | Shared-TU concurrent traversal possible via duplicate DB spellings | WS2.3 |
| m3 | mtime reload misses same-second/backwards changes; stat-after-load race | WS1.1 |
| m4 | SPL/main duplicate commands silently collapsed | WS1.1 |
| m5 | Detailed-preprocessing-record ~25% walk tax for non-macro tools | WS3.4 |
| m6 | `record_layout` typedef/`struct ` prefix UX + misleading error | WS4.4 |
| m7 | Path-vs-CWD resolution undocumented everywhere | WS4.4 |
| m8 | `byte_offset`/`bit_offset_in_host` inconsistent bases | WS2.4 |
| m9 | Flexible array member leaks `size: -2` | WS2.4 |
| m10 | Macro-wrapped call args unmatchable by patterns | WS2.5 |

*Supporting evidence — live e2e: raw u-boot DB → 100% `parse_failed` through the running server; fixed DB → all six tools correct on ARM64 (`struct udevice` = 152 B, correct GPT bitfield map, `malloc(sizeof(...))` audit, `log_debug` expansion). Perf: project query 13.6 s cold / 13.8 s warm on 52 TUs (walk-dominated → cache useless for project scans); one subset `find_bitfields` ≈ 15k tokens vs ~25k client cap. Build recipe for regenerating the u-boot example DB on macOS is preserved in the git history of this file (2026-07-29 version) and in project memory.*
