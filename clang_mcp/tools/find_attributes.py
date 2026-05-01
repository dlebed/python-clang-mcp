"""Attribute audit: every site with __attribute__/__declspec/[[...]] in user code.

System-header attributes are filtered out by default — limit to user code via
``in_file_glob`` for additional precision.
"""

from __future__ import annotations

import fnmatch
import os
from typing import Iterator

import clang.cindex

from ..ast_walker import Location
from ..context import ServerContext


DESCRIPTION = (
    "Find every attribute applied in the project's source: "
    "`__attribute__((packed))`, `__attribute__((aligned(16)))`, "
    "`__attribute__((deprecated(\"msg\")))`, `[[noreturn]]`, etc. "
    "Filter by `attribute_name` to find only one (e.g. \"packed\"), and by "
    "`in_file_glob` to scope to specific files. System-header attributes are "
    "excluded automatically."
)


def _walk_with_parent(
    cursor: clang.cindex.Cursor,
) -> Iterator[tuple[clang.cindex.Cursor, clang.cindex.Cursor | None]]:
    """Depth-first walk that emits (cursor, lexical_parent_decl)."""
    stack: list[tuple[clang.cindex.Cursor, clang.cindex.Cursor | None]] = [
        (cursor, None)
    ]
    while stack:
        cur, parent = stack.pop()
        yield cur, parent
        for child in cur.get_children():
            new_parent = cur if cur.kind != clang.cindex.CursorKind.TRANSLATION_UNIT else None
            stack.append((child, new_parent))


def _split_attr_args(arg_tokens: list) -> list[str]:
    """Split a paren-balanced token list into top-level comma-separated args."""
    if not arg_tokens:
        return []
    args: list[str] = []
    current: list[str] = []
    depth = 0
    for spelling in arg_tokens:
        if spelling in ("(", "[", "{"):
            depth += 1
            current.append(spelling)
        elif spelling in (")", "]", "}"):
            depth -= 1
            current.append(spelling)
        elif spelling == "," and depth == 0:
            if current:
                args.append(" ".join(current).strip())
            current = []
        else:
            current.append(spelling)
    if current:
        args.append(" ".join(current).strip())
    return args


def _normalize_attr_name(name: str) -> str:
    """Strip the GNU `__name__` form to plain `name` for consistent matching."""
    if name.startswith("__") and name.endswith("__") and len(name) > 4:
        return name[2:-2]
    return name


def _split_attribute_list(tokens: list) -> list[dict]:
    """Parse the inner content of `__attribute__((...))` or `[[...]]` into
    individual attribute records ``[{name, args}, ...]``.

    `tokens` must be the spellings between the outermost paren/bracket pair.
    """
    if not tokens:
        return []
    groups: list[list[str]] = []
    current: list[str] = []
    depth = 0
    for spelling in tokens:
        if spelling == "(":
            depth += 1
            current.append(spelling)
        elif spelling == ")":
            depth -= 1
            current.append(spelling)
        elif spelling == "," and depth == 0:
            if current:
                groups.append(current)
            current = []
        else:
            current.append(spelling)
    if current:
        groups.append(current)

    out: list[dict] = []
    for grp in groups:
        if not grp:
            continue
        name = _normalize_attr_name(grp[0])
        args: list[str] = []
        if len(grp) >= 3 and grp[1] == "(" and grp[-1] == ")":
            args = _split_attr_args(grp[2:-1])
        out.append({"name": name, "args": args})
    return out


def _scan_decl_attribute_tokens(
    cursor: clang.cindex.Cursor,
) -> list[dict]:
    """Scan a declaration cursor's *leading* tokens for attribute syntax.

    libclang exposes some attributes as child cursors (PACKED, ALIGNED, the
    UNEXPOSED form for deprecated, etc.) but flag-only attributes such as
    ``noreturn``, ``pure``, ``const``, ``nothrow`` aren't materialized in the
    cursor tree on libclang ≥ 18 in C mode. Token-scanning the declaration's
    leading tokens fills the gap.

    Each returned dict carries the parsed attribute name, args, and the
    location of the introducing keyword (``__attribute__`` or the first ``[``).

    Bounded to *leading* tokens only (everything before the cursor's spelling
    appears) so we don't pick up unrelated attributes inside function bodies.
    """
    name = cursor.spelling
    raw_tokens = list(cursor.get_tokens())
    if not raw_tokens:
        return []
    if name:
        end_idx = next(
            (i for i, t in enumerate(raw_tokens) if t.spelling == name),
            len(raw_tokens),
        )
    else:
        end_idx = min(30, len(raw_tokens))
    leading = raw_tokens[:end_idx]
    spellings = [t.spelling for t in leading]

    out: list[dict] = []
    i = 0
    while i < len(leading):
        spelling = spellings[i]
        if (
            spelling == "__attribute__"
            and i + 2 < len(leading)
            and spellings[i + 1] == "("
            and spellings[i + 2] == "("
        ):
            depth = 0
            j = i + 1
            while j < len(leading):
                if spellings[j] == "(":
                    depth += 1
                elif spellings[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= len(leading):
                break
            inner = spellings[i + 3 : j - 1]
            for attr in _split_attribute_list(inner):
                attr["location"] = leading[i].location
                out.append(attr)
            i = j + 1
            continue
        if spelling == "[" and i + 1 < len(leading) and spellings[i + 1] == "[":
            j = i + 2
            depth = 0
            inner_start = j
            while j < len(leading):
                if spellings[j] == "[":
                    depth += 1
                elif spellings[j] == "]":
                    if depth == 0 and j + 1 < len(leading) and spellings[j + 1] == "]":
                        break
                    depth -= 1
                j += 1
            if j >= len(leading):
                break
            inner = spellings[inner_start:j]
            for attr in _split_attribute_list(inner):
                attr["location"] = leading[i].location
                out.append(attr)
            i = j + 2
            continue
        i += 1
    return out


def _extract_attr_info(cursor: clang.cindex.Cursor) -> tuple[str, list[str]]:
    """Extract (name, args) from an attribute cursor.

    libclang gives us the attribute name in ``spelling`` for some kinds
    (PACKED_ATTR), and an empty spelling for others (ALIGNED_ATTR, UNEXPOSED).
    Tokens reliably carry ``name [ '(' arg (',' arg)* ')' ]``.
    """
    tokens = [t.spelling for t in cursor.get_tokens()]
    if not tokens:
        # Some attributes (e.g. noreturn on certain libclang versions) emit no
        # tokens; fall back to spelling, which can be empty.
        return cursor.spelling or "", []
    name = cursor.spelling or tokens[0]
    args: list[str] = []
    if len(tokens) >= 3 and tokens[1] == "(":
        depth = 1
        i = 2
        current: list[str] = []
        while i < len(tokens) and depth > 0:
            tok = tokens[i]
            if tok == "(":
                depth += 1
                current.append(tok)
            elif tok == ")":
                depth -= 1
                if depth == 0:
                    if current:
                        args.append(" ".join(current).strip())
                    break
                current.append(tok)
            elif tok == "," and depth == 1:
                if current:
                    args.append(" ".join(current).strip())
                current = []
            else:
                current.append(tok)
            i += 1
    return name, args


def _target_dedup_key(
    target: clang.cindex.Cursor | None, attr_name: str
) -> tuple:
    """Stable identity of (declaration, attribute) for dedup across both the
    cursor-walk and token-scan paths, *and* across decl/def pairs.

    Two pitfalls without canonicalization:
      1. Cursor-walk reports the position of the keyword inside the parens
         (``packed``); token-scan reports the position of ``__attribute__``.
         Keying on the target instead of the attribute cursor reconciles both.
      2. When parsing a TU that includes a header, libclang lists the same
         attribute twice — once under the header's declaration cursor and once
         under the source file's definition cursor. ``cursor.canonical`` maps
         both to the canonical (first) declaration, so dedup collapses them.
    """
    if target is None:
        return (None, None, None, attr_name)
    canonical = target.canonical if target.canonical is not None else target
    loc = canonical.location
    f = loc.file.name if loc.file else None
    return (
        os.path.abspath(f) if f else None,
        loc.line,
        loc.column,
        canonical.kind.name,
        attr_name,
    )


def _normalize_cursor_attr_name(cursor: clang.cindex.Cursor, raw_name: str) -> str:
    """Bring cursor-walk attribute names into the same shape as token-scan ones."""
    return _normalize_attr_name(raw_name) if raw_name else ""


def find_attributes(
    ctx: ServerContext,
    attribute_name: str | None = None,
    in_file_glob: str | None = None,
) -> list[dict]:
    files = ctx.compile_db.all_files()
    seen: set[tuple] = set()
    results: list[dict] = []

    def _emit(entry: dict, target: clang.cindex.Cursor | None) -> None:
        key = _target_dedup_key(target, entry["attribute"])
        if key in seen:
            return
        seen.add(key)
        results.append(entry)

    for f in files:
        cached = ctx.tu_cache.get(f)
        # Path A — attribute child cursors (PACKED_ATTR, ALIGNED_ATTR, UNEXPOSED_ATTR…).
        for cursor, parent in _walk_with_parent(cached.tu.cursor):
            if not cursor.kind.is_attribute():
                continue
            loc = cursor.location
            if loc.file is None or loc.is_in_system_header:
                continue
            file_path = loc.file.name
            if in_file_glob and not fnmatch.fnmatch(file_path, in_file_glob):
                continue

            attr_name_raw, attr_args = _extract_attr_info(cursor)
            attr_name = _normalize_cursor_attr_name(cursor, attr_name_raw)
            if attribute_name and attr_name != attribute_name:
                continue

            entry: dict = {
                "attribute": attr_name,
                "attribute_args": attr_args,
                "cursor_kind": cursor.kind.name,
                "cursor_location": Location.from_cursor(cursor).to_dict(),
            }
            if parent is not None:
                entry["target"] = {
                    "kind": parent.kind.name,
                    "name": parent.spelling,
                    "location": Location.from_cursor(parent).to_dict(),
                }
            _emit(entry, parent)

        # Path B — token-scan declaration cursors for flag-only attributes
        # (`noreturn`, `pure`, `const`, `nothrow`, etc.) that libclang doesn't
        # surface as child cursors.
        for cursor, _ in _walk_with_parent(cached.tu.cursor):
            if not cursor.kind.is_declaration():
                continue
            if cursor.kind in (
                clang.cindex.CursorKind.TRANSLATION_UNIT,
                clang.cindex.CursorKind.PARM_DECL,
                clang.cindex.CursorKind.FIELD_DECL,
            ):
                continue
            loc = cursor.location
            if loc.file is None or loc.is_in_system_header:
                continue
            file_path = loc.file.name
            if in_file_glob and not fnmatch.fnmatch(file_path, in_file_glob):
                continue

            for attr in _scan_decl_attribute_tokens(cursor):
                attr_name = attr["name"]
                if attribute_name and attr_name != attribute_name:
                    continue
                attr_loc = attr["location"]
                attr_file = (
                    attr_loc.file.name if attr_loc.file else file_path
                )
                entry = {
                    "attribute": attr_name,
                    "attribute_args": attr["args"],
                    "cursor_kind": "TOKEN_DERIVED",
                    "cursor_location": {
                        "file": os.path.abspath(attr_file) if attr_file else None,
                        "line": attr_loc.line,
                        "column": attr_loc.column,
                    },
                    "target": {
                        "kind": cursor.kind.name,
                        "name": cursor.spelling,
                        "location": Location.from_cursor(cursor).to_dict(),
                    },
                }
                _emit(entry, cursor)

    results.sort(
        key=lambda r: (
            r["cursor_location"]["file"] or "",
            r["cursor_location"]["line"],
            r["cursor_location"]["column"],
            r["attribute"],
        )
    )
    return results
