"""Shared AST traversal infrastructure used by ast_query / find_call_sites /
find_bitfields / find_attributes.

* Cursor walking utilities (depth-first, with ``in_file_glob`` filtering).
* A small declarative JSON predicate DSL evaluated against ``clang.cindex.Cursor``.
* Project-wide dispatch: walk every TU in the compile DB, fanned out via
  threads (libclang allows concurrent per-TU work as long as TUs are distinct).
"""

from __future__ import annotations

import contextvars
import fnmatch
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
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


# Ambient base directory for canonicalizing libclang-reported file paths.
# Entries parsed with `-working-directory={entry.directory}` make libclang
# report headers resolved via relative -I flags as *relative* paths (e.g.
# `include/part_efi.h`); those must resolve against the TU entry's directory,
# never the server CWD. Per-TU scan loops install the directory via
# ``tu_base_dir`` so ``Location`` / predicates / dedupe keys pick it up without
# threading it through every signature (same pattern as ``_WALK_CONTROL``;
# ContextVars are per-thread under the walk pool).
_CURRENT_TU_DIR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "clang_mcp_tu_base_dir", default=None
)


@contextmanager
def tu_base_dir(directory: str | None) -> Iterator[None]:
    """Install ``directory`` as the ambient base for ``canonical_file_path``."""
    token = _CURRENT_TU_DIR.set(directory)
    try:
        yield
    finally:
        _CURRENT_TU_DIR.reset(token)


def canonical_file_path(name: str | None, base_dir: str | None = None) -> str | None:
    """Absolute, normalized form of a libclang-reported file path.

    Relative spellings join ``base_dir`` (default: the ambient ``tu_base_dir``,
    i.e. the compile-DB entry's ``directory`` — the base ``-working-directory``
    made libclang resolve them against). Without any base dir, fall back to the
    server CWD (legacy behavior, correct only for DBs with absolute paths).
    """
    if name is None:
        return None
    if os.path.isabs(name):
        return os.path.normpath(name)
    if base_dir is None:
        base_dir = _CURRENT_TU_DIR.get()
    if base_dir:
        return os.path.normpath(os.path.join(base_dir, name))
    return os.path.abspath(name)


@dataclass(frozen=True)
class Location:
    file: str | None
    line: int
    column: int

    @classmethod
    def from_cursor(cls, cursor: clang.cindex.Cursor) -> "Location":
        loc = cursor.location
        f = loc.file
        return cls(
            file=canonical_file_path(f.name) if f else None,
            line=loc.line,
            column=loc.column,
        )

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


def safe_kind(cursor: clang.cindex.Cursor) -> clang.cindex.CursorKind | None:
    """``cursor.kind``, or None when the id is unknown to these bindings.

    ``CursorKind.from_id`` raises ``ValueError`` for ids missing from the
    enum table, so even a plain ``cursor.kind == CursorKind.X`` comparison can
    blow up mid-walk. Route kind comparisons through this helper.
    """
    try:
        return cursor.kind
    except Exception:
        return None


def safe_kind_name(cursor: clang.cindex.Cursor) -> str:
    """``cursor.kind.name`` that cannot raise.

    Unknown enum ids (``ValueError`` from ``from_id``) and ids registered
    without a class attribute (``KeyError`` from ``BaseEnumeration.name``)
    both degrade to ``UNKNOWN_KIND_<id>``.
    """
    try:
        return cursor.kind.name
    except Exception:
        kind_id = getattr(cursor, "_kind_id", None)
        return f"UNKNOWN_KIND_{kind_id}" if kind_id is not None else "UNKNOWN_KIND"


def qualified_name(cursor: clang.cindex.Cursor) -> str:
    parts: list[str] = []
    c: clang.cindex.Cursor | None = cursor
    while c is not None and safe_kind(c) != clang.cindex.CursorKind.TRANSLATION_UNIT:
        if c.spelling:
            parts.append(c.spelling)
        c = c.semantic_parent
    return "::".join(reversed(parts)) if parts else cursor.spelling


def cursor_in_main_file(cursor: clang.cindex.Cursor, main_file: str) -> bool:
    f = cursor.location.file
    if f is None:
        return False
    return canonical_file_path(f.name) == canonical_file_path(main_file)


def cursor_file_matches_glob(cursor: clang.cindex.Cursor, glob: str) -> bool:
    """fnmatch the glob against the cursor's *canonical absolute* file path.

    Canonicalization matters for kernel-style DBs: libclang reports headers
    resolved through relative ``-I`` flags with relative paths, which would
    make documented absolute-path globs like ``*/include/foo.h`` match nothing.
    """
    f = cursor.location.file
    if f is None:
        return False
    return fnmatch.fnmatch(canonical_file_path(f.name), glob)


# ---------------------------------------------------------------------------
# Predicate DSL
# ---------------------------------------------------------------------------

_KIND_BY_NAME_CACHE: dict[str, clang.cindex.CursorKind] = {}
_KIND_BY_NAME_COUNT = -1


def _kind_by_name() -> dict[str, clang.cindex.CursorKind]:
    """Name → CursorKind map, built lazily and refreshed when kinds appear.

    Lazy on purpose: ``libclang_setup.configure()`` backfills CursorKinds the
    wheel omits, so a module-import-time dict would either crash (a registered
    kind without a class attribute raises ``KeyError`` on ``.name``) or go
    stale depending on import order relative to ``configure()``.
    """
    global _KIND_BY_NAME_CACHE, _KIND_BY_NAME_COUNT
    kinds = clang.cindex.CursorKind.get_all_kinds()
    if len(kinds) != _KIND_BY_NAME_COUNT:
        mapping: dict[str, clang.cindex.CursorKind] = {}
        for k in kinds:
            try:
                mapping[k.name] = k
            except Exception:
                continue  # id registered without a class attribute; skip
        _KIND_BY_NAME_CACHE = mapping
        _KIND_BY_NAME_COUNT = len(kinds)
    return _KIND_BY_NAME_CACHE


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


def _validate_predicate(pred: PredicateValue, *, path: str = "predicate") -> None:
    """Validate a predicate dict recursively, to arbitrary nesting depth.

    ``path`` names the offending sub-predicate in error messages
    (e.g. ``predicate.all_of[0].any_of[1]``).
    """
    if not isinstance(pred, dict):
        raise InvalidPredicate(
            f"{path} must be a dict, got {type(pred).__name__}. Predicates "
            f'are JSON objects like {{"kind": "FUNCTION_DECL"}} — see the '
            f"ast_query tool description for the DSL."
        )
    if not pred:
        raise InvalidPredicate(
            f"{path} is empty ({{}}). An empty predicate would match every "
            f"cursor in scope (unbounded output); state at least one "
            f'condition, e.g. {{"kind": "FUNCTION_DECL"}}.'
        )
    extra = set(pred) - _RECOGNIZED_KEYS
    if extra:
        raise InvalidPredicate(
            f"{path} has unknown keys: {sorted(extra)}. Recognized keys: "
            f"{sorted(_RECOGNIZED_KEYS)}. The predicate DSL is documented in "
            f"the ast_query tool description."
        )
    kind_by_name = _kind_by_name()
    if "kind" in pred and pred["kind"] not in kind_by_name:
        raise InvalidPredicate(
            f"{path}: unknown cursor kind {pred['kind']!r}. Kind names are "
            f"libclang CursorKind names such as FUNCTION_DECL, STRUCT_DECL, "
            f"VAR_DECL, TYPEDEF_DECL, CALL_EXPR — see the ast_query tool "
            f"description for the predicate DSL."
        )
    if "kind_in" in pred:
        for k in pred["kind_in"]:
            if k not in kind_by_name:
                raise InvalidPredicate(
                    f"{path}: unknown cursor kind {k!r} in kind_in. Kind "
                    f"names are libclang CursorKind names such as "
                    f"FUNCTION_DECL, STRUCT_DECL, VAR_DECL."
                )
    for combinator in ("all_of", "any_of"):
        if combinator in pred:
            subs = pred[combinator]
            if not isinstance(subs, list):
                raise InvalidPredicate(
                    f"{path}.{combinator} must be a list of predicate dicts, "
                    f"got {type(subs).__name__}"
                )
            for i, sub in enumerate(subs):
                _validate_predicate(sub, path=f"{path}.{combinator}[{i}]")
    if "not" in pred:
        _validate_predicate(pred["not"], path=f"{path}.not")


def _functioning_return_type_spelling(cursor: clang.cindex.Cursor) -> str | None:
    try:
        rt = cursor.type.get_result()
    except Exception:
        return None
    spelling = rt.spelling
    return spelling or None


def _matches(cursor: clang.cindex.Cursor, pred: dict) -> bool:
    # Combinators are conjuncts alongside sibling leaf keys, not replacements
    # for them: {"kind": "FUNCTION_DECL", "all_of": [{"storage": "static"}]}
    # means kind==FUNCTION_DECL AND storage==static. (An early `return` here
    # used to silently discard the sibling keys.)
    if "all_of" in pred and not all(_matches(cursor, sub) for sub in pred["all_of"]):
        return False
    if "any_of" in pred and not any(_matches(cursor, sub) for sub in pred["any_of"]):
        return False
    if "not" in pred and _matches(cursor, pred["not"]):
        return False

    if "kind" in pred and safe_kind_name(cursor) != pred["kind"]:
        return False
    if "kind_in" in pred and safe_kind_name(cursor) not in set(pred["kind_in"]):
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
            and safe_kind(parent) == clang.cindex.CursorKind.TRANSLATION_UNIT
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
        if safe_kind(cursor) not in (
            clang.cindex.CursorKind.FUNCTION_DECL,
            clang.cindex.CursorKind.CXX_METHOD,
        ):
            return False
        if len(list(cursor.get_arguments())) != int(pred["parameter_count"]):
            return False
    if "has_field_named" in pred:
        target = pred["has_field_named"]
        found = any(
            safe_kind(ch) == clang.cindex.CursorKind.FIELD_DECL and ch.spelling == target
            for ch in cursor.get_children()
        )
        if not found:
            return False
    if "child_count" in pred:
        if sum(1 for _ in cursor.get_children()) != int(pred["child_count"]):
            return False
    if "underlying_type_kind" in pred:
        if safe_kind(cursor) != clang.cindex.CursorKind.TYPEDEF_DECL:
            return False
        try:
            kind_name = cursor.underlying_typedef_type.kind.name
        except Exception:
            return False
        if kind_name != pred["underlying_type_kind"]:
            return False
    if "points_to_kind" in pred:
        t = cursor.type
        if safe_kind(cursor) == clang.cindex.CursorKind.TYPEDEF_DECL:
            t = cursor.underlying_typedef_type
        try:
            if t.kind != clang.cindex.TypeKind.POINTER:
                return False
            pointee_kind_name = t.get_pointee().kind.name
        except Exception:
            return False
        if pointee_kind_name != pred["points_to_kind"]:
            return False

    return True


def make_predicate(pred: dict) -> Callable[[clang.cindex.Cursor], bool]:
    """Compile a predicate dict into a callable.

    Validates the whole predicate tree once, up front — including arbitrarily
    nested ``all_of`` / ``any_of`` / ``not`` sub-predicates. Empty predicates
    are rejected (an unconstrained match-all is a footgun at project scope).
    """
    _validate_predicate(pred)

    def fn(cursor: clang.cindex.Cursor) -> bool:
        return _matches(cursor, pred)

    return fn


# ---------------------------------------------------------------------------
# Walking
# ---------------------------------------------------------------------------


class WalkAborted(Exception):
    """Internal: a walk observed its abort signal and stopped early.

    Never surfaces to MCP clients — the async tool wrappers in ``server.py``
    only request aborts after the surrounding request was already cancelled,
    at which point the worker thread's result is discarded.
    """


@dataclass
class WalkControl:
    """Ambient cancellation/progress hooks for walks started by a tool call.

    Installed by the async tool wrappers in ``server.py`` via ``walk_control()``
    so tool implementations don't have to thread the callbacks through their
    own signatures. ``walk_project`` / ``walk_file`` fall back to the ambient
    control when no explicit hooks are passed.
    """

    should_abort: Callable[[], bool] | None = None
    progress_cb: Callable[[int, int], None] | None = None


_WALK_CONTROL: contextvars.ContextVar[WalkControl | None] = contextvars.ContextVar(
    "clang_mcp_walk_control", default=None
)

# Cursors between should_abort() polls inside one TU. Coarse on purpose: the
# poll is nearly free, but there is no need to check it on every cursor.
_ABORT_CHECK_EVERY = 64

# Fallback worker count when CLANG_MCP_WORKERS is unset or invalid.
_DEFAULT_MAX_WORKERS = min(8, os.cpu_count() or 4)


def default_max_workers() -> int:
    """Worker-thread count for project-wide walks.

    ``CLANG_MCP_WORKERS`` overrides the default of
    ``min(8, os.cpu_count() or 4)``; a non-integer or non-positive value falls
    back to the default rather than crashing.
    """
    raw = os.environ.get("CLANG_MCP_WORKERS")
    if raw is not None:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value >= 1:
            return value
    return _DEFAULT_MAX_WORKERS


def files_for_glob(ctx: ServerContext, in_file_glob: str | None) -> list[str]:
    """TU source paths that must be parsed for a glob-filtered project query.

    When ``in_file_glob`` matches at least one TU source in the compile DB,
    results located in matching files can only come from parsing those TUs, so
    parsing is restricted to them (fast path). A glob that matches no DB file
    (typically a header-targeting glob) gives no such guarantee — header
    cursors surface through whichever TUs include the header — so every TU is
    parsed, exactly as with no glob at all. Callers must still apply the glob
    to result locations.
    """
    files = ctx.compile_db.all_files()
    if not in_file_glob:
        return files
    matching = [f for f in files if fnmatch.fnmatch(f, in_file_glob)]
    return matching if matching else files


@contextmanager
def walk_control(control: WalkControl) -> Iterator[None]:
    """Install ``control`` as the ambient WalkControl for the current context."""
    token = _WALK_CONTROL.set(control)
    try:
        yield
    finally:
        _WALK_CONTROL.reset(token)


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
    target = canonical_file_path(main_file) if main_file else None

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
    should_abort: Callable[[], bool] | None = None,
) -> list[CursorMatch]:
    """Walk one TU and collect cursors matching the predicate.

    By default also yields cursors that come in via ``#include`` directives.
    Set ``main_file_only=True`` to restrict to the source file of the TU.

    ``should_abort`` (default: the ambient ``walk_control``, if any) is polled
    before the parse and every ``_ABORT_CHECK_EVERY`` cursors; when it returns
    True the walk raises ``WalkAborted``.
    """
    if should_abort is None:
        control = _WALK_CONTROL.get()
        if control is not None:
            should_abort = control.should_abort
    if should_abort is not None and should_abort():
        raise WalkAborted(file)
    cached = ctx.tu_cache.get(file)
    matches: list[CursorMatch] = []
    with tu_base_dir(cached.entry.directory):
        for i, cursor in enumerate(
            walk_tu(cached.tu, main_file_only=main_file_only, main_file=cached.entry.file)
        ):
            if should_abort is not None and i % _ABORT_CHECK_EVERY == 0 and should_abort():
                raise WalkAborted(file)
            if predicate(cursor):
                matches.append(_make_match(cursor))
    return matches


def walk_project_files(
    ctx: ServerContext,
    files: list[str],
    per_file_fn: Callable[[str], list],
    *,
    max_workers: int | None = None,
    should_abort: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> list:
    """Fan ``per_file_fn`` out over ``files`` on a thread pool; aggregate.

    The building block under every project-scope tool. Handles worker sizing
    (``max_workers``; default from ``CLANG_MCP_WORKERS`` via
    ``default_max_workers``), ambient abort/progress hooks (``walk_control``),
    and deterministic aggregation: per-file result lists are concatenated in
    ``files`` order regardless of completion order, so downstream
    dedupe-then-sort logic behaves exactly like a serial loop over ``files``.

    ``per_file_fn(path)`` runs on a worker thread and returns a list of
    arbitrary items; it may raise ``WalkAborted`` to stop the whole walk. The
    abort signal is also polled before each file starts and between
    completions. ``progress_cb`` is invoked as
    ``progress_cb(files_done, files_total)`` after each TU completes,
    best-effort — a failing callback never fails the walk.
    """
    control = _WALK_CONTROL.get()
    if control is not None:
        should_abort = should_abort or control.should_abort
        progress_cb = progress_cb or control.progress_cb
    if max_workers is None:
        max_workers = default_max_workers()

    total = len(files)
    results_by_file: dict[str, list] = {}

    def work(path: str) -> list:
        if should_abort is not None and should_abort():
            raise WalkAborted(path)
        return per_file_fn(path)

    aborted = False
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_to_file = {pool.submit(work, f): f for f in files}
        try:
            for fut in as_completed(fut_to_file):
                try:
                    res = fut.result()
                except WalkAborted:
                    aborted = True
                    break
                done += 1
                if progress_cb is not None:
                    try:
                        progress_cb(done, total)
                    except Exception:
                        pass  # progress is strictly best-effort
                results_by_file[fut_to_file[fut]] = res
        finally:
            # Any early exit (abort, per-file error) drops queued TUs;
            # already-running per-file calls observe should_abort themselves,
            # so pool shutdown stays quick. cancel() on done futures no-ops.
            if should_abort is not None and should_abort():
                aborted = True
            if aborted:
                for fut in fut_to_file:
                    fut.cancel()

    if aborted:
        raise WalkAborted("project walk aborted")

    out: list = []
    for f in files:
        out.extend(results_by_file.get(f, ()))
    return out


def walk_project(
    ctx: ServerContext,
    predicate: Callable[[clang.cindex.Cursor], bool],
    *,
    in_file_glob: str | None = None,
    max_workers: int | None = None,
    main_file_only: bool = False,
    should_abort: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> list[CursorMatch]:
    """Walk every TU in the compile DB in parallel; aggregate matches.

    Symbols defined in headers will appear in every TU that includes the header;
    we deduplicate the output by (file, line, column, kind, spelling) so each
    declaration is reported once.

    ``main_file_only=True`` restricts to the source file of each TU — useful when
    you want function definitions, not their declarations in headers.

    ``max_workers`` defaults to ``default_max_workers()`` (the
    ``CLANG_MCP_WORKERS`` knob). ``should_abort`` / ``progress_cb`` (default:
    the ambient ``walk_control``, if any): the abort signal is checked between
    files (and coarsely inside each TU via ``walk_file``) and raises
    ``WalkAborted``; ``progress_cb`` is invoked as
    ``progress_cb(files_done, files_total)`` after each TU completes.
    """
    control = _WALK_CONTROL.get()
    if control is not None:
        should_abort = should_abort or control.should_abort
        progress_cb = progress_cb or control.progress_cb

    files = ctx.compile_db.all_files()
    if in_file_glob:
        files = [f for f in files if fnmatch.fnmatch(f, in_file_glob)]

    def per_file(path: str) -> list[CursorMatch]:
        return walk_file(
            ctx, path, predicate, main_file_only=main_file_only, should_abort=should_abort
        )

    raw = walk_project_files(
        ctx,
        files,
        per_file,
        max_workers=max_workers,
        should_abort=should_abort,
        progress_cb=progress_cb,
    )

    matches_by_key: dict[tuple, CursorMatch] = {}
    for m in raw:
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
        cursor_kind=safe_kind_name(cursor),
        spelling=cursor.spelling or "",
        qualified_name=qualified_name(cursor),
        location=Location.from_cursor(cursor),
        display_type=display_type,
    )


def matches_to_dicts(matches: Iterable[CursorMatch]) -> list[dict]:
    return [m.to_dict() for m in matches]
