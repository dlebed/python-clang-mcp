# python-clang-mcp

A Claude Code plugin that exposes [libclang](https://clang.llvm.org/docs/LibClang.html) over MCP, providing C/C++ code introspection that **clangd-via-LSP cannot offer**.

This plugin is gap-filling, not a clangd replacement. It targets capabilities clangd does not expose: macro expansion at a use-site, record layout, predicate-based bulk AST queries, bitfield audits, attribute audits, and call-site argument-pattern matching.

## Status

Phase 1 (C-first MVP). Six tools, 32 passing tests. C++-specific extensions (templates, classes-with-bases, virtual-method layout, namespaces) are deferred to phase 2.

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
Predicate-based AST walk with a small JSON DSL. Supported keys: `kind`, `kind_in`, `name`, `name_regex`, `qualified_name`, `qualified_name_regex`, `linkage`, `storage`, `is_definition`, `is_inline`, `at_file_scope`, `in_file_glob`, `returns_type_matches`, `parameter_count`, `has_field_named`, `child_count`, `underlying_type_kind`, `points_to_kind`, `not`, `all_of`, `any_of`. Scopes: `project` (default), `tu`, `file`.

### `find_call_sites(function_name, argument_patterns?, in_file_glob?)`
Calls to a function, optionally filtered by a positional argument-pattern list. Patterns: `{is_literal, value}`, `{is_address_of}`, `{is_sizeof_expr}`, `{kind, name}`, `{matches_regex}`. `null` skips a position.

### `find_bitfields(in_file_glob?)`
Every bitfield with host type, bit width, bit offset within the host integer, byte offset within the struct, and source locations.

### `find_attributes(attribute_name?, in_file_glob?)`
Every site with a GCC/Clang attribute (`__attribute__`, `__declspec`, `[[...]]`). System-header attributes are excluded automatically.

## Installation

### 1. libclang

The plugin needs a libclang shared library. Auto-detected on common paths; override with `LIBCLANG_LIBRARY_PATH`.

**macOS:** Xcode Command Line Tools provides one at `/Library/Developer/CommandLineTools/usr/lib/libclang.dylib`.
```bash
xcode-select --install
```
Or via Homebrew:
```bash
brew install llvm
export LIBCLANG_LIBRARY_PATH="$(brew --prefix llvm)/lib/libclang.dylib"
```

**Linux (Debian/Ubuntu):**
```bash
sudo apt install libclang-18-dev
```

**Linux (Fedora):**
```bash
sudo dnf install clang-libs
```

### 2. Python packages

```bash
pip install mcp libclang
```

If installed via `pip install -e ".[dev]"` from this repo, both are in the project's venv.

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

## Environment variables

| Variable | Purpose |
|---|---|
| `LIBCLANG_LIBRARY_PATH` | Path to libclang shared library (auto-detected if unset) |
| `CLANG_MCP_COMPILE_DB` | Directory containing `compile_commands.json` (defaults to cwd) |

## Running

As a Claude Code plugin, the `.mcp.json` declares the stdio server — Claude Code launches it automatically once the plugin is installed and `compile_commands.json` is reachable.

Standalone:
```bash
cd /path/to/your/project   # has compile_commands.json
python -m clang_mcp.server
```

## Reliability notes

- The plugin is only as accurate as `compile_commands.json`. Out-of-date DB → stale answers.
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
