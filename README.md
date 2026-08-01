# python-clang-mcp

A Claude Code plugin that exposes [libclang](https://clang.llvm.org/docs/LibClang.html) over MCP, providing C/C++ code introspection that **clangd-via-LSP cannot offer**.

This plugin is gap-filling, not a clangd replacement. It targets capabilities clangd does not expose: macro expansion at a use-site, record layout, predicate-based bulk AST queries, bitfield audits, attribute audits, and call-site argument-pattern matching.

## Status

Phase 1 (C-first). Six analysis tools plus two observability tools (`project_info`, `parse_diagnostics`); 125+ passing tests, including a kernel-style compile-DB regression suite (raw u-boot `gen_compile_commands.py` output). C++-specific extensions (templates, classes-with-bases, virtual-method layout, namespaces) are deferred to phase 2.

## Why this and not clangd?

Use [`clangd-lsp`](../clangd-lsp) for navigation: go-to-definition, hover, find-references, completion, diagnostics, rename, call/type hierarchy. It is faster and continuously indexed.

Reach for this plugin when the question doesn't fit a single LSP request:

| Need | This plugin | clangd-via-LSP |
|---|---|---|
| What does `FOO(x)` actually expand to here? | `expand_macros` ✓ | hover shows the macro definition only |
| `sizeof`, alignment, field offsets, padding | `record_layout` ✓ | not exposed |
| Bit width / bit offset of every bitfield | `find_bitfields` ✓ | not in any LSP response |
| Every site with `__attribute__((packed))` | `find_attributes` ✓ | not exposed |
| Every `malloc(0)` (or any arg-pattern audit) | `find_call_sites` ✓ | find-refs doesn't filter by argument |
| Bulk predicate queries: "all virtual methods missing override" | `ast_query` ✓ | per-position only, requires many round trips |

## Tools

### `expand_macros(file, line, column)`
Recursively-expanded source at a use-site, plus the source-level macros invoked.

### `record_layout(type_name, in_file?)`
Size, alignment, packed flag, and per-field offset / size / padding / bitfield width for a C struct or union.

### `ast_query(query, scope, file?)`
Predicate-based AST walk with a small JSON DSL. Supported keys: `kind`, `kind_in`, `name`, `name_regex`, `qualified_name`, `qualified_name_regex`, `linkage`, `storage`, `is_definition`, `is_inline`, `at_file_scope`, `in_file_glob`, `returns_type_matches`, `parameter_count`, `has_field_named`, `child_count`, `underlying_type_kind`, `points_to_kind`, `not`, `all_of`, `any_of`. Scopes: `project` (default, every TU in the compile DB), `tu` (one TU plus its includes), `file` (one TU, its own source file only).

### `find_call_sites(function_name, argument_patterns?, in_file_glob?)`
Calls to a function, optionally filtered by a positional argument-pattern list. Patterns: `{is_literal, value}`, `{is_address_of}`, `{is_sizeof_expr}`, `{kind, name}`, `{matches_regex}`. `null` skips a position.

### `find_bitfields(in_file_glob?)`
Every bitfield with host type, bit width, absolute bit offset from the start of the struct, byte offset within the struct, bit offset within the host integer unit, and source locations.

### `find_attributes(attribute_name?, in_file_glob?)`
Every site with a GCC/Clang attribute (`__attribute__`, `__declspec`, `[[...]]`). System-header attributes are excluded automatically.

### `project_info()` / `parse_diagnostics(file)`
The debugging entry points. `project_info` reports the compile DB in use (path, entry count, multi-variant entries), the libclang binding, server knobs in effect, and a health probe that parses one representative TU. `parse_diagnostics` returns the structured compiler diagnostics for one file — the first thing to run when a query returns 0 matches or `parse_failed`.

The four list tools (`ast_query`, `find_call_sites`, `find_bitfields`, `find_attributes`) return bounded output: `max_results` (default 200) / `offset` page through the sorted match list, and `response_format` (`full` | `summary` | `count_by_file`) trades detail for size. `in_file_glob` patterns are matched with `fnmatch` against **absolute** paths — `*/drivers/serial/*` works, `drivers/*.c` matches nothing. Zero-match project queries include a `hint` reminding you that an unparseable TU also produces 0 matches.

## Installation

### 1. uv

The plugin's `.mcp.json` launches the server through [uv](https://docs.astral.sh/uv/):

```json
{"command": "uv", "args": ["run", "--with", "mcp<2", "--with", "libclang", "python", "-m", "clang_mcp.server"]}
```

`uv run --with` builds an ephemeral, cached environment containing the `mcp` SDK and the `libclang` wheel — nothing is installed into your system Python, and the wheel bundles its own `libclang.dylib`/`.so`, so no system LLVM install is required either. All you need on `PATH` is `uv`:

```bash
brew install uv          # macOS
# or: curl -LsSf https://astral.sh/uv/install.sh | sh
```

The `mcp<2` pin matters: `mcp` 2.0 removed `mcp.server.fastmcp`, which this server uses.

**Fallback without uv:** if you already have a Python on `PATH` with `mcp` and `libclang` importable (e.g. this repo's `.venv`), edit `.mcp.json` to launch it directly:

```json
{"command": "python3", "args": ["-m", "clang_mcp.server"]}
```

### 2. libclang override (optional)

The `libclang` wheel's bundled library is auto-detected and preferred. To force a specific system libclang instead (e.g. Homebrew LLVM), set:

```bash
export LIBCLANG_LIBRARY_PATH="$(brew --prefix llvm)/lib/libclang.dylib"
```

### 3. compile_commands.json

The plugin reads compile flags from `compile_commands.json` in the project root, or wherever `CLANG_MCP_COMPILE_DB` points. Generation:

**CMake:**
```bash
cmake -B build -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
ln -s build/compile_commands.json compile_commands.json
```

**Make:** use [Bear](https://github.com/rizsotto/Bear):
```bash
bear -- make
```

**Other build systems:** [compiledb](https://pypi.org/project/compiledb/) or hand-write the JSON.

## What the server expects

How the server finds and interprets the compile DB — if a query surprises you, check these rules first (or just call `project_info`):

- **DB location, in resolution order:** an explicit directory passed to `build_context`, else the `CLANG_MCP_COMPILE_DB` environment variable, else the server's working directory (which must contain `compile_commands.json`).
- **Spec-compliant relative paths:** per the [JSON Compilation Database spec](https://clang.llvm.org/docs/JSONCompilationDatabase.html), a relative `file` and relative source/`-I`/`-include` spellings inside `command` resolve against that entry's `directory` — never against the server's CWD. Kernel-style DBs (raw u-boot/Linux `gen_compile_commands.py` output) work as-is, with no fixup step. Internally the server appends `-working-directory=<directory>` to each entry's flags so libclang resolves relative includes the same way.
- **File lookups accept any spelling:** absolute paths (recommended), paths relative to the DB directory, or paths relative to an entry's `directory` — all are canonicalized via realpath before lookup.
- **Multiple commands for one file:** the first entry wins, deterministically; the entry records how many variants existed (surfaced by `project_info`).
- **Hot reload:** the DB is re-read whenever its `(mtime, size)` changes — rebuild or repoint the symlink and the next query uses the new DB, no server restart needed.

## Environment variables

| Variable | Purpose |
|---|---|
| `LIBCLANG_LIBRARY_PATH` | Path to libclang shared library (auto-detected if unset) |
| `CLANG_MCP_COMPILE_DB` | Directory containing `compile_commands.json` (defaults to cwd) |
| `CLANG_MCP_WORKERS` | Worker threads for project-wide walks (default `min(8, cpu_count)`) |
| `CLANG_MCP_CACHE_SIZE` | Max parsed TUs kept in the LRU cache (default 64) |

## Running

As a Claude Code plugin, the `.mcp.json` declares the stdio server — Claude Code launches it automatically (via `uv run`) once the plugin is installed and `compile_commands.json` is reachable.

Standalone:
```bash
cd /path/to/your/project   # has compile_commands.json
PYTHONPATH=/path/to/python-clang-mcp uv run --with 'mcp<2' --with libclang python -m clang_mcp.server
```

### When the server fails to start

Check `/mcp` inside Claude Code for the server status, and the MCP logs on disk: `~/Library/Caches/claude-cli-nodejs/<escaped-project-path>/mcp-logs-clang/` on macOS (`~/.cache/claude-cli-nodejs/...` on Linux).

Common causes and one-line remedies:

| Symptom in the log | Remedy |
|---|---|
| `uv: command not found` / `spawn uv ENOENT` | `brew install uv` (or edit `.mcp.json` to the Python fallback above) |
| `No module named 'mcp.server.fastmcp'` | the `--with mcp<2` pin is missing from `.mcp.json` — restore it (`mcp` 2.0 dropped FastMCP) |
| `No module named 'clang_mcp'` | `PYTHONPATH` must point at the plugin root — the shipped `.mcp.json` sets it to `${CLAUDE_PLUGIN_ROOT}` |
| first launch is slow / network errors | `uv` downloads wheels once, then serves from its cache; retry on a working connection |

## Walkthrough: a cross-compiled u-boot tree

Kernel-style compile DBs work raw — no path-fixup step:

```bash
cd /path/to/u-boot
make CROSS_COMPILE=aarch64-linux-gnu- qemu_arm64_defconfig all   # your usual build
python3 scripts/gen_compile_commands.py    # writes compile_commands.json as-is
```

The generated DB has an absolute `directory`, relative source paths and relative `-I`/`-include` flags inside each `command` — the server resolves all of them against the entry's `directory`, per the spec. Point it there (`CLANG_MCP_COMPILE_DB=/path/to/u-boot`, or run from that directory) and query:

- `project_info()` — confirm the entry count and a healthy parse probe before anything else.
- `record_layout("struct udevice", in_file="…/drivers/core/device.c")` — target-ABI sizes/offsets (aarch64 here, because the DB's flags say so).
- `find_bitfields(in_file_glob="*/include/part_efi.h")` — GPT attribute bits with absolute bit offsets.
- `find_call_sites("malloc", [{"is_sizeof_expr": true}])` — an argument-pattern audit across 500+ TUs, paginated.

If a query returns 0 matches or `parse_failed`, run `parse_diagnostics` on the file involved — it shows exactly what libclang saw.

## Reliability notes

- The plugin is only as accurate as `compile_commands.json`. Out-of-date DB → stale answers.
- `project_info` and `parse_diagnostics` are the debugging entry points: a misconfigured server explains itself through them instead of failing mutely.
- `record_layout` results are target-ABI specific. Cross-compiling? Make sure the DB reflects the target.
- macOS `_FORTIFY_SOURCE=1` rewrites `memcpy` / `strcpy` to `__builtin_*_chk`. Disable in your build (or test against the rewritten name) for `find_call_sites` to match the spelled name.
- `find_template_instantiations` and other C++-specific introspection: phase 2.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```

The test suite uses a CMake-based C fixture under `tests/fixtures/c_project/` that exercises every tool (macros with token-pasting / variadic / nesting, struct padding, bitfields, packed/aligned/deprecated attributes, and call-site argument patterns).

## License

MIT.
