"""Macro expansion at a use-site.

Combines two sources:
* ``libclang`` MacroExpansion cursors at the requested position give the macro
  identifiers in play (including transitively-invoked macros).
* ``clang -E`` (the preprocessor itself) gives the textual expansion. We map
  the original line back through the ``# <line> "<file>"`` directives that
  ``clang -E`` emits so the expansion we return is exactly what the compiler
  sees.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import clang.cindex

from ..ast_walker import canonical_file_path, tu_base_dir, walk_tu
from ..compile_db import CompileEntry
from ..context import ServerContext
from ..errors import FileNotInCompileDatabase, ParseFailed


DESCRIPTION = (
    "Show the recursively-expanded source at a use-site (file:line:column). "
    "Returns both the textual expansion (as the preprocessor sees it) and the "
    "list of macros transitively invoked. Use this when you need to know what "
    "a macro actually becomes here, not just its definition. "
    "Path semantics: pass an absolute path (relative paths resolve against "
    "the server's working directory, not the client's). `file` may be a "
    ".c/.cpp TU listed in the compile DB (fastest) or a header — for headers "
    "the server scans TUs (bounded) for one that includes it; pass the "
    "including TU directly to skip the scan."
)


_LINE_DIRECTIVE = re.compile(r'^# (\d+) "([^"]+)"')

_HEADER_EXTENSIONS = (".h", ".hh", ".hpp", ".hxx", ".H", ".inc")

# GCC-only flags clang's *driver* hard-rejects ("unknown argument"). libclang's
# in-process parse tolerates them (they surface as diagnostics), but a
# `clang -E` subprocess exits nonzero, so strip them before invoking. Seeded
# from kernel-style builds (Linux/u-boot Makefiles).
_DRIVER_REJECTED_FLAGS = frozenset(
    {
        "-fconserve-stack",
        "-fno-allow-store-data-races",
        "-mrecord-mcount",
        "-fno-toplevel-reorder",
    }
)

# When scanning TUs to find one that includes a requested header, stop after
# this many parses — a full scan is a full-project parse on kernel-scale DBs.
_HEADER_SCAN_TU_CAP = 200

# How many stderr lines to surface when `clang -E` fails.
_MAX_STDERR_LINES = 5

# macOS sandbox noise emitted by xcrun; harmless, never part of the real error.
_STDERR_NOISE_MARKERS = ("couldn't create cache file",)


def _resolve_tu_for_path(ctx: ServerContext, file: str) -> str:
    """Map ``file`` to a TU source file the compile DB knows about.

    If ``file`` is itself a TU listed in compile_commands.json, returns it.
    If it's a header (or otherwise not a TU), walk every TU looking for one
    that includes ``file`` transitively and return that TU's source path.
    Raises ``FileNotInCompileDatabase`` with a clear message if neither path
    works — guides the caller to either add the file to the build or pass a
    .c/.cpp source instead of a bare header.
    """
    abs_path = os.path.abspath(file)
    db_files = ctx.compile_db.all_files()
    if abs_path in db_files:
        return abs_path

    is_header = abs_path.lower().endswith(
        tuple(ext.lower() for ext in _HEADER_EXTENSIONS)
    )
    scanned = 0
    for tu_file in db_files:
        if scanned >= _HEADER_SCAN_TU_CAP:
            raise FileNotInCompileDatabase(
                f"{abs_path}: header not reachable within {scanned} scanned TUs "
                f"(cap reached; the compile DB has {len(db_files)}); pass the "
                f".c/.cpp TU that includes it instead."
            )
        scanned += 1
        try:
            # detailed=True: the matching TU is re-used below by expand_macros
            # proper, which needs the detailed preprocessing record — parsing
            # the detailed flavor here turns that lookup into a cache hit.
            cached = ctx.tu_cache.get(tu_file, detailed=True)
        except Exception:
            continue
        for inc in cached.tu.get_includes():
            included_file = inc.include
            if included_file is None:
                continue
            # canonical_file_path with the entry directory: headers pulled in
            # through relative -I flags are reported relative under
            # -working-directory (kernel-style DBs).
            if canonical_file_path(included_file.name, cached.entry.directory) == abs_path:
                return tu_file

    hint = (
        " If it's a header, ensure some .c/.cpp in the project includes it, "
        "or pass the source TU instead."
        if is_header
        else " Add it to compile_commands.json (regenerate the build DB)."
    )
    raise FileNotInCompileDatabase(
        f"{abs_path} is not a TU in compile_commands.json and no TU was found "
        f"that includes it.{hint}"
    )


def _position_in_extent(
    extent: clang.cindex.SourceRange, line: int, column: int
) -> bool:
    if extent.start.line > line or extent.end.line < line:
        return False
    if extent.start.line < line < extent.end.line:
        return True
    if extent.start.line == line and extent.end.line == line:
        return extent.start.column <= column <= extent.end.column
    if extent.start.line == line:
        return column >= extent.start.column
    if extent.end.line == line:
        return column <= extent.end.column
    return False


def _extent_contains(
    outer: clang.cindex.SourceRange, inner: clang.cindex.SourceRange
) -> bool:
    if (outer.start.line, outer.start.column) > (inner.start.line, inner.start.column):
        return False
    if (outer.end.line, outer.end.column) < (inner.end.line, inner.end.column):
        return False
    return True


def _macros_at_position(
    tu: clang.cindex.TranslationUnit,
    abs_file: str,
    line: int,
    column: int,
) -> list[str]:
    """Return source-level macro names whose extent contains the position OR is
    nested inside any macro that contains the position.

    We only report *source-level* macro uses here. Macros invoked from inside
    another macro's body (e.g., ``DOUBLE`` referenced by ``QUAD``'s definition)
    don't appear as MacroInstantiation cursors at the use-site; the textual
    expansion captures their effect instead.
    """
    file_macros: list[clang.cindex.Cursor] = []
    for cursor in walk_tu(tu):
        # libclang exposes macro use-sites as MACRO_INSTANTIATION (a synonym
        # for MacroExpansion in the C API).
        if cursor.kind != clang.cindex.CursorKind.MACRO_INSTANTIATION:
            continue
        ext = cursor.extent
        if ext.start.file is None:
            continue
        # canonical_file_path (ambient tu_base_dir): use-sites in headers
        # resolved via relative -I flags carry relative paths (kernel DBs).
        if canonical_file_path(ext.start.file.name) != canonical_file_path(abs_file):
            continue
        file_macros.append(cursor)

    direct = [c for c in file_macros if _position_in_extent(c.extent, line, column)]
    nested: list[clang.cindex.Cursor] = []
    for c in file_macros:
        if c in direct:
            continue
        if any(_extent_contains(d.extent, c.extent) for d in direct):
            nested.append(c)

    seen: set[str] = set()
    out: list[str] = []
    for c in [*direct, *nested]:
        if c.spelling in seen:
            continue
        seen.add(c.spelling)
        out.append(c.spelling)
    return out


def _strip_driver_rejected_flags(flags: list[str]) -> list[str]:
    """Drop flags clang's driver refuses outright (GCC-only kernel flags).

    ``-mabi=`` values are target-specific: clang accepts them for RISC-V but
    rejects e.g. ``-mabi=lp64`` for aarch64, where GCC requires it — so strip
    them unless the entry targets riscv.
    """
    target = ""
    for i, flag in enumerate(flags):
        if flag.startswith("--target="):
            target = flag.split("=", 1)[1]
        elif flag in ("-target", "--target") and i + 1 < len(flags):
            target = flags[i + 1]
    out: list[str] = []
    for flag in flags:
        if flag in _DRIVER_REJECTED_FLAGS:
            continue
        if flag.startswith("-mabi=") and "riscv" not in target:
            continue
        out.append(flag)
    return out


def _stderr_excerpt(proc: subprocess.CompletedProcess) -> str:
    """First few meaningful stderr lines, minus macOS sandbox/xcrun noise."""
    lines = [
        ln
        for ln in (proc.stderr or "").splitlines()
        if ln.strip() and not any(marker in ln for marker in _STDERR_NOISE_MARKERS)
    ]
    return "\n".join(lines[:_MAX_STDERR_LINES]) or (proc.stdout or "").strip()[:500]


def _run_preprocessor(entry: CompileEntry, file: str) -> str:
    clang_bin = shutil.which("clang") or "clang"
    # We deliberately don't use `-P`: we rely on the `# <n> "<file>"` directives to
    # map preprocessed output back to original source lines.
    # `-Qunused-arguments -Wno-unknown-warning-option` silence GCC-style noise
    # from kernel compile DBs; flags clang hard-rejects are stripped up front.
    flags = _strip_driver_rejected_flags(list(entry.flags))
    cmd = [
        clang_bin,
        "-E",
        file,
        *flags,
        "-Qunused-arguments",
        "-Wno-unknown-warning-option",
    ]
    # cwd = the entry's directory, belt-and-braces alongside the
    # `-working-directory=` flag already present in normalized entry flags
    # (clang -E honors both): relative -I/-include resolve per the compile DB
    # spec regardless of the server's CWD.
    proc = subprocess.run(
        cmd, capture_output=True, text=True, check=False, cwd=entry.directory
    )
    if proc.returncode != 0:
        raise ParseFailed(
            f"clang -E failed for {file} (exit {proc.returncode}). "
            f"First stderr lines:\n{_stderr_excerpt(proc)}\n"
            f"If the flags look wrong, inspect the compile DB entry via "
            f"project_info; parse_diagnostics on this file shows what "
            f"libclang itself makes of it."
        )
    return proc.stdout


def _expansion_for_line(
    preprocessed: str, target_file: str, target_line: int, base_dir: str | None = None
) -> str:
    """Return the preprocessed text that maps to ``target_file:target_line``.

    Multiple expanded lines may correspond to one original line; we join them.
    ``base_dir`` (the compile-DB entry directory) canonicalizes the relative
    paths ``clang -E`` emits in ``# <n> "<file>"`` directives when run with
    ``cwd=entry.directory`` — abspath would resolve them against the server
    CWD and never match the target.
    """
    target_abs = canonical_file_path(target_file, base_dir)
    current_file: str | None = None
    current_line = 0
    captured: list[str] = []
    for raw in preprocessed.splitlines():
        m = _LINE_DIRECTIVE.match(raw)
        if m:
            current_line = int(m.group(1))
            current_file = canonical_file_path(m.group(2), base_dir)
            continue
        if current_file == target_abs and current_line == target_line:
            if raw.strip():
                captured.append(raw)
        if current_file is not None:
            current_line += 1
    return "\n".join(captured)


def expand_macros(
    ctx: ServerContext,
    file: str,
    line: int,
    column: int,
) -> dict:
    abs_file = os.path.abspath(file)
    # Headers aren't directly in the compile DB; resolve to a TU that includes
    # them so the preprocessor sees the right context.
    tu_path = _resolve_tu_for_path(ctx, abs_file)
    # detailed=True: macro-instantiation cursors only exist when the TU is
    # parsed with PARSE_DETAILED_PROCESSING_RECORD; the default (cheaper)
    # parse flavor used by the other tools omits it.
    cached = ctx.tu_cache.get(tu_path, detailed=True)

    # Macro instantiations in libclang's preprocessing record carry the
    # original (header) file location; filter on the user-supplied path so the
    # answer reflects the use-site they asked about, not other expansions in
    # the TU. tu_base_dir canonicalizes the relative paths libclang reports
    # for headers resolved via relative -I flags (kernel-style DBs).
    with tu_base_dir(cached.entry.directory):
        macros_used = _macros_at_position(cached.tu, abs_file, int(line), int(column))

    # Run the preprocessor on the TU. Its output contains `# N "header.h"`
    # directives that map the expanded text back to the original header lines.
    preprocessed = _run_preprocessor(cached.entry, tu_path)
    expansion = _expansion_for_line(
        preprocessed, abs_file, int(line), base_dir=cached.entry.directory
    )

    return {
        "expansion": expansion,
        "macros_used": macros_used,
        "original_range": {
            "file": abs_file,
            "line": int(line),
            "column": int(column),
        },
        "translation_unit": tu_path,
    }
