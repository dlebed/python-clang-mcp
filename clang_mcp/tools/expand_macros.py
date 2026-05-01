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

from ..ast_walker import walk_tu
from ..context import ServerContext
from ..errors import FileNotInCompileDatabase, ParseFailed


DESCRIPTION = (
    "Show the recursively-expanded source at a use-site (file:line:column). "
    "Returns both the textual expansion (as the preprocessor sees it) and the "
    "list of macros transitively invoked. Use this when you need to know what "
    "a macro actually becomes here, not just its definition."
)


_LINE_DIRECTIVE = re.compile(r'^# (\d+) "([^"]+)"')

_HEADER_EXTENSIONS = (".h", ".hh", ".hpp", ".hxx", ".H", ".inc")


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
    for tu_file in db_files:
        try:
            cached = ctx.tu_cache.get(tu_file)
        except Exception:
            continue
        for inc in cached.tu.get_includes():
            included_file = inc.include
            if included_file is None:
                continue
            if os.path.abspath(included_file.name) == abs_path:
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
        if os.path.abspath(ext.start.file.name) != abs_file:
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


def _run_preprocessor(flags: list[str], file: str) -> str:
    clang_bin = shutil.which("clang") or "clang"
    # `-E -dD -fno-show-column` keeps macro definitions visible and stable line marks.
    # We deliberately don't use `-P`: we rely on the `# <n> "<file>"` directives to
    # map preprocessed output back to original source lines.
    cmd = [clang_bin, "-E", file, *flags]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise ParseFailed(
            f"clang -E failed for {file}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout


def _expansion_for_line(preprocessed: str, target_file: str, target_line: int) -> str:
    """Return the preprocessed text that maps to ``target_file:target_line``.

    Multiple expanded lines may correspond to one original line; we join them.
    """
    target_abs = os.path.abspath(target_file)
    current_file: str | None = None
    current_line = 0
    captured: list[str] = []
    for raw in preprocessed.splitlines():
        m = _LINE_DIRECTIVE.match(raw)
        if m:
            current_line = int(m.group(1))
            current_file = os.path.abspath(m.group(2))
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
    cached = ctx.tu_cache.get(tu_path)

    # Macro instantiations in libclang's preprocessing record carry the
    # original (header) file location; filter on the user-supplied path so the
    # answer reflects the use-site they asked about, not other expansions in
    # the TU.
    macros_used = _macros_at_position(cached.tu, abs_file, int(line), int(column))

    # Run the preprocessor on the TU. Its output contains `# N "header.h"`
    # directives that map the expanded text back to the original header lines.
    preprocessed = _run_preprocessor(list(cached.entry.flags), tu_path)
    expansion = _expansion_for_line(preprocessed, abs_file, int(line))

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
