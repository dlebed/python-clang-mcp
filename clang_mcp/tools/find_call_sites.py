"""Call-site analysis with positional argument-pattern matching.

clangd's find-references locates calls; it does not filter by what's *passed*.
This tool walks ``CallExpr`` cursors targeting a named function and applies a
small per-position DSL against the argument expressions, enabling bug-pattern
audits (`malloc(0)`, `memcpy(&x, _, sizeof(_))`, etc.).
"""

from __future__ import annotations

import fnmatch
import os
import re
from typing import Iterator

import clang.cindex

from ..ast_walker import Location
from ..context import ServerContext
from ..errors import InvalidPredicate


DESCRIPTION = (
    "Find calls to `function_name` across the project, optionally filtered by "
    "a positional argument-pattern list. Each pattern is a dict matching one "
    "argument's source/structure: {is_literal: true, value: 0} for `0`, "
    "{is_address_of: true} for `&x`, {is_sizeof_expr: true} for `sizeof(...)`, "
    "{kind: \"DECL_REF_EXPR\", name: \"buf\"} for the variable buf, or "
    "{matches_regex: \"^err_\"} for source-text regex. Use null to skip a position."
)


_LITERAL_KINDS = {
    "INTEGER_LITERAL",
    "FLOATING_LITERAL",
    "IMAGINARY_LITERAL",
    "STRING_LITERAL",
    "CHARACTER_LITERAL",
    "CXX_BOOL_LITERAL_EXPR",
    "CXX_NULL_PTR_LITERAL_EXPR",
}


_RECOGNIZED_ARG_KEYS = {
    "kind",
    "name",
    "is_literal",
    "value",
    "is_address_of",
    "is_sizeof_expr",
    "matches_regex",
}


def _validate_arg_patterns(patterns: list | None) -> None:
    if patterns is None:
        return
    if not isinstance(patterns, list):
        raise InvalidPredicate("argument_patterns must be a list (or null)")
    for i, p in enumerate(patterns):
        if p is None:
            continue
        if not isinstance(p, dict):
            raise InvalidPredicate(f"argument_patterns[{i}] must be a dict or null")
        extra = set(p) - _RECOGNIZED_ARG_KEYS
        if extra:
            raise InvalidPredicate(
                f"argument_patterns[{i}] has unknown keys: {sorted(extra)}"
            )


def _walk_calls(
    cursor: clang.cindex.Cursor,
    *,
    containing: clang.cindex.Cursor | None = None,
) -> Iterator[tuple[clang.cindex.Cursor, clang.cindex.Cursor | None]]:
    """Yield (call_expr_cursor, containing_function_cursor) pairs."""
    new_containing = containing
    if cursor.kind in (
        clang.cindex.CursorKind.FUNCTION_DECL,
        clang.cindex.CursorKind.CXX_METHOD,
    ):
        new_containing = cursor
    if cursor.kind == clang.cindex.CursorKind.CALL_EXPR:
        yield cursor, containing
    for child in cursor.get_children():
        yield from _walk_calls(child, containing=new_containing)


def _callee_name(call_cursor: clang.cindex.Cursor) -> str:
    ref = call_cursor.referenced
    if ref is not None and ref.spelling:
        return ref.spelling
    for child in call_cursor.get_children():
        if child.kind == clang.cindex.CursorKind.DECL_REF_EXPR and child.spelling:
            return child.spelling
        # Sometimes the callee is wrapped (e.g. UNEXPOSED_EXPR -> DECL_REF_EXPR).
        for sub in child.walk_preorder():
            if sub.kind == clang.cindex.CursorKind.DECL_REF_EXPR and sub.spelling:
                return sub.spelling
    return ""


def _call_arguments(call_cursor: clang.cindex.Cursor) -> list[clang.cindex.Cursor]:
    """Return the argument cursors of a CallExpr (skipping the callee)."""
    if hasattr(call_cursor, "get_arguments"):
        try:
            args = list(call_cursor.get_arguments())
            if args:
                return args
        except Exception:
            pass
    children = list(call_cursor.get_children())
    return children[1:] if len(children) > 1 else []


def _unwrap_implicit(cursor: clang.cindex.Cursor) -> clang.cindex.Cursor:
    """Strip libclang's UNEXPOSED_EXPR wrapper around argument expressions.

    In C mode, libclang typically wraps each call argument in one or more
    UNEXPOSED_EXPR (often the implicit lvalue-to-rvalue conversion) before the
    real expression cursor. Unwrap so kind / spelling / literal checks operate
    on the actual argument expression.
    """
    seen: set = set()
    while cursor.kind == clang.cindex.CursorKind.UNEXPOSED_EXPR:
        children = list(cursor.get_children())
        if len(children) != 1:
            break
        next_cursor = children[0]
        # Defensive: don't loop forever on malformed AST.
        marker = (next_cursor.kind, next_cursor.location.offset if next_cursor.location.file else 0)
        if marker in seen:
            break
        seen.add(marker)
        cursor = next_cursor
    return cursor


def _arg_source_text(cursor: clang.cindex.Cursor) -> str:
    ext = cursor.extent
    f = ext.start.file
    if f is None:
        return " ".join(t.spelling for t in cursor.get_tokens()).strip()
    try:
        with open(f.name, "rb") as fp:
            fp.seek(ext.start.offset)
            raw = fp.read(ext.end.offset - ext.start.offset)
        return raw.decode("utf-8", errors="replace").strip()
    except OSError:
        return " ".join(t.spelling for t in cursor.get_tokens()).strip()


def _is_literal(cursor: clang.cindex.Cursor) -> bool:
    return cursor.kind.name in _LITERAL_KINDS


def _is_address_of(cursor: clang.cindex.Cursor) -> bool:
    """True iff `cursor` is a unary `&x` operator. Cursor must already be
    unwrapped past UNEXPOSED_EXPR by the caller."""
    if cursor.kind != clang.cindex.CursorKind.UNARY_OPERATOR:
        return False
    toks = list(cursor.get_tokens())
    return bool(toks) and toks[0].spelling == "&"


def _is_sizeof_expr(cursor: clang.cindex.Cursor) -> bool:
    """True iff `cursor` is a sizeof / alignof / _Alignof unary expression.

    Source-text fallback was previously open-ended and false-positived on
    string literals containing the substring "sizeof". The fallback is now
    guarded against literals — and only consulted at all when the cursor kind
    isn't itself a unary expr.
    """
    if cursor.kind.name in {"CXX_UNARY_EXPR", "UNARY_EXPR", "UNARY_OPERATOR"}:
        toks = list(cursor.get_tokens())
        if toks and toks[0].spelling in {"sizeof", "alignof", "_Alignof"}:
            return True
        return False
    if _is_literal(cursor):
        return False
    text = _arg_source_text(cursor)
    return text.startswith("sizeof") or text.startswith("alignof")


def _match_arg(arg: clang.cindex.Cursor, pat: dict) -> bool:
    text = _arg_source_text(arg)
    arg = _unwrap_implicit(arg)
    if "kind" in pat and arg.kind.name != pat["kind"]:
        return False
    if "name" in pat and arg.spelling != pat["name"]:
        return False
    if "is_literal" in pat and _is_literal(arg) != bool(pat["is_literal"]):
        return False
    if "value" in pat:
        if not _is_literal(arg) and "sizeof" not in text:
            return False
        if text != str(pat["value"]):
            return False
    if "is_address_of" in pat and _is_address_of(arg) != bool(pat["is_address_of"]):
        return False
    if "is_sizeof_expr" in pat and _is_sizeof_expr(arg) != bool(pat["is_sizeof_expr"]):
        return False
    if "matches_regex" in pat and not re.search(pat["matches_regex"], text):
        return False
    return True


def _match_args(args: list[clang.cindex.Cursor], patterns: list) -> bool:
    if len(args) != len(patterns):
        return False
    for arg, pat in zip(args, patterns):
        if pat is None:
            continue
        if not _match_arg(arg, pat):
            return False
    return True


def find_call_sites(
    ctx: ServerContext,
    function_name: str,
    argument_patterns: list | None = None,
    in_file_glob: str | None = None,
) -> list[dict]:
    _validate_arg_patterns(argument_patterns)

    files = ctx.compile_db.all_files()
    seen: set[tuple] = set()
    results: list[dict] = []

    for f in files:
        cached = ctx.tu_cache.get(f)
        for call, containing in _walk_calls(cached.tu.cursor):
            if _callee_name(call) != function_name:
                continue
            loc = call.location
            if loc.file is None:
                continue
            if loc.is_in_system_header:
                continue
            file_path = loc.file.name
            if in_file_glob and not fnmatch.fnmatch(file_path, in_file_glob):
                continue

            args = _call_arguments(call)
            if argument_patterns is not None and not _match_args(args, argument_patterns):
                continue

            abs_file = os.path.abspath(file_path)
            key = (abs_file, loc.line, loc.column)
            if key in seen:
                continue
            seen.add(key)

            results.append(
                {
                    "location": Location.from_cursor(call).to_dict(),
                    "arguments": [_arg_source_text(a) for a in args],
                    "containing_function": (
                        containing.spelling if containing is not None else None
                    ),
                }
            )

    results.sort(
        key=lambda r: (r["location"]["file"] or "", r["location"]["line"], r["location"]["column"])
    )
    return results
