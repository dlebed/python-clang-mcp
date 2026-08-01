"""Expose clang's own diagnostics for one translation unit.

The TU cache deliberately does not fail a parse on diagnostics — a TU with a
missing header still "parses" and yields a (possibly empty or wrong) AST. That
policy is what makes the server resilient, but it also silently swallows the
one signal that explains bad results. This tool surfaces it: the full
diagnostic list of a file's TU, parsed with exactly the flags the compile DB
prescribes.
"""

from __future__ import annotations

import clang.cindex

from ..ast_walker import canonical_file_path, tu_base_dir
from ..context import ServerContext


DESCRIPTION = (
    "Show clang's diagnostics (notes, warnings, errors, fatals) for one file's "
    "translation unit, parsed with its exact compile-DB flags. The server "
    "never fails a parse on diagnostics alone, so a file can 'parse' while a "
    "missing header quietly empties or corrupts its AST — this tool exposes "
    "what was swallowed. Returns {file, diagnostics: [{severity, file, line, "
    "column, message}], error_count, fatal_count}; any fatal (e.g. \"file not "
    "found\") means the AST for that TU is untrustworthy. Call it whenever "
    "results from a specific file look empty or wrong; call project_info for "
    "the whole-server view. Paths: absolute recommended; relative spellings "
    "resolve against the compile-DB entry directories, never the client CWD."
)


_SEVERITY_NAMES = {
    clang.cindex.Diagnostic.Ignored: "ignored",
    clang.cindex.Diagnostic.Note: "note",
    clang.cindex.Diagnostic.Warning: "warning",
    clang.cindex.Diagnostic.Error: "error",
    clang.cindex.Diagnostic.Fatal: "fatal",
}


def _severity_name(severity: int) -> str:
    return _SEVERITY_NAMES.get(severity, f"severity_{severity}")


def collect_diagnostics(
    tu: clang.cindex.TranslationUnit,
) -> tuple[list[dict], int, int]:
    """Flatten ``tu.diagnostics`` into dicts; return (diags, errors, fatals).

    All severities are included in the list; only Error and Fatal are counted
    separately (they are the "your results are untrustworthy" signal). Shared
    with project_info's health probe.
    """
    diags: list[dict] = []
    error_count = 0
    fatal_count = 0
    for diag in tu.diagnostics:
        severity = diag.severity
        if severity == clang.cindex.Diagnostic.Error:
            error_count += 1
        elif severity == clang.cindex.Diagnostic.Fatal:
            fatal_count += 1
        location = diag.location
        diags.append(
            {
                "severity": _severity_name(severity),
                # Diagnostics without a location (e.g. driver-level complaints
                # about bad flags) have no file. canonical_file_path (ambient
                # tu_base_dir) absolutizes the relative header paths libclang
                # reports under -working-directory (kernel-style DBs).
                "file": canonical_file_path(location.file.name) if location.file else None,
                "line": location.line,
                "column": location.column,
                "message": diag.spelling,
            }
        )
    return diags, error_count, fatal_count


def parse_diagnostics(ctx: ServerContext, file: str) -> dict:
    """Return the structured diagnostic list for ``file``'s TU."""
    # Resolve through the compile DB first so every accepted path spelling
    # works and a file outside the DB fails with the standard
    # FileNotInCompileDatabase error (close matches + project_info hint).
    entry = ctx.compile_db.get(file)
    cached = ctx.tu_cache.get(entry.file)
    with tu_base_dir(cached.entry.directory):
        diags, error_count, fatal_count = collect_diagnostics(cached.tu)
    return {
        "file": cached.entry.file,
        "diagnostics": diags,
        "error_count": error_count,
        "fatal_count": fatal_count,
    }
