"""Shared AST traversal infrastructure used by ast_query / find_call_sites /
find_bitfields / find_attributes.

* Cursor walking utilities (depth-first, with ``in_file_glob`` filtering).
* A small declarative JSON predicate DSL evaluated against ``clang.cindex.Cursor``.
* Project-wide dispatch: walk every TU in the compile DB, fanned out via
  threads (libclang allows concurrent per-TU work as long as TUs are distinct).
"""

from __future__ import annotations

import fnmatch
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

import clang.cindex

from .context import ServerContext
from .errors import InvalidPredicate


_LINKAGE_NAMES = {
    clang.cindex.LinkageKind.NO_LINKAGE: "no_linkage",
    clang.cindex.LinkageKind.INTERNAL: "internal",
    clang.cindex.LinkageKind.UNIQUE_EXTERNAL: "unique_external",
    clang.cindex.LinkageKind.EXTERNAL: "external",
}

_STORAGE_NAMES = {
    clang.cindex.StorageClass.NONE: "none",
    clang.cindex.StorageClass.EXTERN: "extern",
    clang.cindex.StorageClass.STATIC: "static",
    clang.cindex.StorageClass.AUTO: "auto",
    clang.cindex.StorageClass.REGISTER: "register",
    clang.cindex.StorageClass.PRIVATEEXTERN: "private_extern",
}


@dataclass(frozen=True)
class Location:
    file: str | None
    line: int
    column: int

    @classmethod
    def from_cursor(cls, cursor: clang.cindex.Cursor) -> "Location":
        loc = cursor.location
        f = loc.file
        return cls(file=f.name if f else None, line=loc.line, column=loc.column)

    def to_dict(self) -> dict:
        return {"file": self.file, "line": self.line, "column": self.column}


@dataclass
class CursorMatch:
    """Structured snapshot of a matched cursor returned by AST queries."""

    cursor_kind: str
    spelling: str
    qualified_name: str
    location: Location
    display_type: str | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d: dict = {
            "cursor_kind": self.cursor_kind,
            "spelling": self.spelling,
            "qualified_name": self.qualified_name,
            "location": self.location.to_dict(),
        }
        if self.display_type is not None:
            d["display_type"] = self.display_type
        if self.extra:
            d["extra"] = self.extra
        return d


def qualified_name(cursor: clang.cindex.Cursor) -> str:
    parts: list[str] = []
    c: clang.cindex.Cursor | None = cursor
    while c is not None and c.kind != clang.cindex.CursorKind.TRANSLATION_UNIT:
        if c.spelling:
            parts.append(c.spelling)
        c = c.semantic_parent
    return "::".join(reversed(parts)) if parts else cursor.spelling


def cursor_in_main_file(cursor: clang.cindex.Cursor, main_file: str) -> bool:
    f = cursor.location.file
    if f is None:
        return False
    return os.path.abspath(f.name) == os.path.abspath(main_file)


def cursor_file_matches_glob(cursor: clang.cindex.Cursor, glob: str) -> bool:
    f = cursor.location.file
    if f is None:
        return False
    return fnmatch.fnmatch(f.name, glob)


# ---------------------------------------------------------------------------
# Predicate DSL
# ---------------------------------------------------------------------------

_KIND_BY_NAME: dict[str, clang.cindex.CursorKind] = {
    k.name: k for k in clang.cindex.CursorKind.get_all_kinds()
}

PredicateValue = Any


_RECOGNIZED_KEYS = {
    "kind",
    "kind_in",
    "name",
    "name_regex",
    "qualified_name",
    "qualified_name_regex",
    "linkage",
    "storage",
    "is_definition",
    "is_inline",
    "at_file_scope",
    "in_file_glob",
    "returns_type_matches",
    "parameter_count",
    "has_field_named",
    "child_count",
    "underlying_type_kind",
    "points_to_kind",
    "not",
    "all_of",
    "any_of",
}


def _validate_predicate(pred: dict) -> None:
    if not isinstance(pred, dict):
        raise InvalidPredicate(f"Predicate must be a dict, got {type(pred).__name__}")
    extra = set(pred) - _RECOGNIZED_KEYS
    if extra:
        raise InvalidPredicate(f"Unknown predicate keys: {sorted(extra)}")
    if "kind" in pred and pred["kind"] not in _KIND_BY_NAME:
        raise InvalidPredicate(
            f"Unknown cursor kind: {pred['kind']!r}. "
            f"Run clang.cindex.CursorKind.get_all_kinds() to list options."
        )
    if "kind_in" in pred:
        for k in pred["kind_in"]:
            if k not in _KIND_BY_NAME:
                raise InvalidPredicate(f"Unknown cursor kind: {k!r}")


def _functioning_return_type_spelling(cursor: clang.cindex.Cursor) -> str | None:
    try:
        rt = cursor.type.get_result()
    except Exception:
        return None
    spelling = rt.spelling
    return spelling or None


def _matches(cursor: clang.cindex.Cursor, pred: dict) -> bool:
    if "all_of" in pred:
        return all(_matches(cursor, sub) for sub in pred["all_of"])
    if "any_of" in pred:
        return any(_matches(cursor, sub) for sub in pred["any_of"])
    if "not" in pred:
        return not _matches(cursor, pred["not"])

    if "kind" in pred and cursor.kind.name != pred["kind"]:
        return False
    if "kind_in" in pred and cursor.kind.name not in set(pred["kind_in"]):
        return False
    if "name" in pred and cursor.spelling != pred["name"]:
        return False
    if "name_regex" in pred and not re.search(pred["name_regex"], cursor.spelling or ""):
        return False
    if "qualified_name" in pred and qualified_name(cursor) != pred["qualified_name"]:
        return False
    if "qualified_name_regex" in pred and not re.search(
        pred["qualified_name_regex"], qualified_name(cursor)
    ):
        return False
    if "linkage" in pred:
        if _LINKAGE_NAMES.get(cursor.linkage) != pred["linkage"]:
            return False
    if "storage" in pred:
        if _STORAGE_NAMES.get(cursor.storage_class) != pred["storage"]:
            return False
    if "is_definition" in pred and bool(cursor.is_definition()) != bool(pred["is_definition"]):
        return False
    if "is_inline" in pred:
        is_inline = False
        if hasattr(cursor, "is_inlined_function"):
            try:
                is_inline = bool(cursor.is_inlined_function())
            except Exception:
                is_inline = False
        if is_inline != bool(pred["is_inline"]):
            return False
    if "at_file_scope" in pred:
        parent = cursor.semantic_parent
        is_file_scope = (
            parent is not None
            and parent.kind == clang.cindex.CursorKind.TRANSLATION_UNIT
        )
        if is_file_scope != bool(pred["at_file_scope"]):
            return False
    if "in_file_glob" in pred and not cursor_file_matches_glob(cursor, pred["in_file_glob"]):
        return False
    if "returns_type_matches" in pred:
        rt = _functioning_return_type_spelling(cursor)
        if rt is None or not re.search(pred["returns_type_matches"], rt):
            return False
    if "parameter_count" in pred:
        if cursor.kind not in (
            clang.cindex.CursorKind.FUNCTION_DECL,
            clang.cindex.CursorKind.CXX_METHOD,
        ):
            return False
        if len(list(cursor.get_arguments())) != int(pred["parameter_count"]):
            return False
    if "has_field_named" in pred:
        target = pred["has_field_named"]
        found = any(
            ch.kind == clang.cindex.CursorKind.FIELD_DECL and ch.spelling == target
            for ch in cursor.get_children()
        )
        if not found:
            return False
    if "child_count" in pred:
        if sum(1 for _ in cursor.get_children()) != int(pred["child_count"]):
            return False
    if "underlying_type_kind" in pred:
        if cursor.kind != clang.cindex.CursorKind.TYPEDEF_DECL:
            return False
        kind_name = cursor.underlying_typedef_type.kind.name
        if kind_name != pred["underlying_type_kind"]:
            return False
    if "points_to_kind" in pred:
        t = cursor.type
        if cursor.kind == clang.cindex.CursorKind.TYPEDEF_DECL:
            t = cursor.underlying_typedef_type
        if t.kind != clang.cindex.TypeKind.POINTER:
            return False
        pointee = t.get_pointee()
        if pointee.kind.name != pred["points_to_kind"]:
            return False

    return True


def make_predicate(pred: dict) -> Callable[[clang.cindex.Cursor], bool]:
    """Compile a predicate dict into a callable. Validates the structure once."""
    _validate_predicate(pred)
    if "all_of" in pred:
        for sub in pred["all_of"]:
            _validate_predicate(sub)
    if "any_of" in pred:
        for sub in pred["any_of"]:
            _validate_predicate(sub)
    if "not" in pred:
        _validate_predicate(pred["not"])

    def fn(cursor: clang.cindex.Cursor) -> bool:
        return _matches(cursor, pred)

    return fn


# ---------------------------------------------------------------------------
# Walking
# ---------------------------------------------------------------------------


def walk_tu(
    tu: clang.cindex.TranslationUnit,
    *,
    main_file_only: bool = False,
    main_file: str | None = None,
) -> Iterator[clang.cindex.Cursor]:
    """Depth-first traversal of a TU's cursors.

    When ``main_file_only`` is True, only yield cursors located in ``main_file``
    (the source file the TU was parsed from). Filters out the noise of system
    and project headers transitively included.
    """
    target = os.path.abspath(main_file) if main_file else None

    def descend(cursor: clang.cindex.Cursor) -> Iterator[clang.cindex.Cursor]:
        for child in cursor.get_children():
            if main_file_only and target is not None and not cursor_in_main_file(child, target):
                continue
            yield child
            yield from descend(child)

    yield from descend(tu.cursor)


def walk_file(
    ctx: ServerContext,
    file: str,
    predicate: Callable[[clang.cindex.Cursor], bool],
    *,
    main_file_only: bool = False,
) -> list[CursorMatch]:
    """Walk one TU and collect cursors matching the predicate.

    By default also yields cursors that come in via ``#include`` directives.
    Set ``main_file_only=True`` to restrict to the source file of the TU.
    """
    cached = ctx.tu_cache.get(file)
    matches: list[CursorMatch] = []
    for cursor in walk_tu(cached.tu, main_file_only=main_file_only, main_file=cached.entry.file):
        if predicate(cursor):
            matches.append(_make_match(cursor))
    return matches


def walk_project(
    ctx: ServerContext,
    predicate: Callable[[clang.cindex.Cursor], bool],
    *,
    in_file_glob: str | None = None,
    max_workers: int = 4,
    main_file_only: bool = False,
) -> list[CursorMatch]:
    """Walk every TU in the compile DB in parallel; aggregate matches.

    Symbols defined in headers will appear in every TU that includes the header;
    we deduplicate the output by (file, line, column, kind, spelling) so each
    declaration is reported once.

    ``main_file_only=True`` restricts to the source file of each TU — useful when
    you want function definitions, not their declarations in headers.
    """
    files = ctx.compile_db.all_files()
    if in_file_glob:
        files = [f for f in files if fnmatch.fnmatch(f, in_file_glob)]

    matches_by_key: dict[tuple, CursorMatch] = {}
    out_lock = threading.Lock()

    def work(path: str) -> list[CursorMatch]:
        return walk_file(ctx, path, predicate, main_file_only=main_file_only)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(work, f) for f in files]
        for fut in as_completed(futs):
            res = fut.result()
            with out_lock:
                for m in res:
                    key = (
                        m.location.file,
                        m.location.line,
                        m.location.column,
                        m.cursor_kind,
                        m.spelling,
                    )
                    matches_by_key.setdefault(key, m)

    return sorted(
        matches_by_key.values(),
        key=lambda m: (m.location.file or "", m.location.line, m.location.column),
    )


def _make_match(cursor: clang.cindex.Cursor) -> CursorMatch:
    try:
        display_type = cursor.type.spelling or None
    except Exception:
        display_type = None
    return CursorMatch(
        cursor_kind=cursor.kind.name,
        spelling=cursor.spelling or "",
        qualified_name=qualified_name(cursor),
        location=Location.from_cursor(cursor),
        display_type=display_type,
    )


def matches_to_dicts(matches: Iterable[CursorMatch]) -> list[dict]:
    return [m.to_dict() for m in matches]
