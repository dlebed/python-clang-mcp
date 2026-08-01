"""Generic predicate-based AST walk.

The predicate DSL is a small JSON dict — see ``ast_walker._matches`` for the
fields. ``scope`` is ``"project"`` (walk every TU in the compile DB), ``"tu"``
(one TU plus its included headers), or ``"file"`` (one TU, restricted to the
source file of that TU only).
"""

from __future__ import annotations

from ..ast_walker import make_predicate, matches_to_dicts, walk_file, walk_project
from ..context import ServerContext
from ..errors import InvalidPredicate
from ._paging import (
    EMPTY_RESULT_HINT,
    GLOB_DESCRIPTION,
    PAGING_DESCRIPTION,
    shape_results,
    validate_paging,
)


DESCRIPTION = (
    "Run a predicate-based AST walk and return matching cursors. Predicate is "
    "a small JSON DSL: e.g. {\"kind\": \"FUNCTION_DECL\", \"linkage\": \"external\"} "
    "or {\"kind\": \"VAR_DECL\", \"storage\": \"static\", \"at_file_scope\": true}. "
    "Supported keys: kind, kind_in, name, name_regex, qualified_name, "
    "qualified_name_regex, linkage, storage, is_definition, is_inline, "
    "at_file_scope, in_file_glob, returns_type_matches, parameter_count, "
    "has_field_named, child_count, underlying_type_kind, points_to_kind, "
    "not, all_of, any_of. Combinator semantics: all_of (AND of "
    "sub-predicates), any_of (OR), not (negation) each combine by AND with "
    "any sibling leaf keys in the same dict — "
    "{\"kind\": \"FUNCTION_DECL\", \"all_of\": [{\"storage\": \"static\"}]} matches "
    "only static function declarations. Predicates are validated recursively; "
    "unknown keys and empty {} predicates (match-all, unbounded output) are "
    "rejected. Scope semantics: \"project\" (default) walks every TU in the "
    "compile DB; \"tu\" walks one TU plus everything it #includes; \"file\" "
    "walks one TU but keeps only cursors located in that source file itself. "
    "\"tu\" and \"file\" require `file`, a TU source listed in the compile DB. "
    "Path semantics: absolute paths are recommended; relative paths resolve "
    "against the compile-DB directory, then each entry's `directory` (JSON "
    "Compilation Database spec) — never against the client's CWD."
    + GLOB_DESCRIPTION
    + PAGING_DESCRIPTION
)


_VALID_SCOPES = ("project", "tu", "file")


def _summarize(r: dict) -> dict:
    return {
        "kind": r["cursor_kind"],
        "spelling": r["spelling"],
        "file": r["location"]["file"],
        "line": r["location"]["line"],
    }


def ast_query(
    ctx: ServerContext,
    query: dict,
    scope: str = "project",
    file: str | None = None,
    max_results: int = 200,
    offset: int = 0,
    response_format: str = "full",
) -> dict:
    validate_paging(max_results, offset, response_format)
    if scope not in _VALID_SCOPES:
        raise InvalidPredicate(
            f"Unknown scope: {scope!r}. Must be one of {_VALID_SCOPES}: "
            f"'project' walks every TU in the compile DB, 'tu' walks one TU "
            f"plus its includes, 'file' restricts to that TU's own source file."
        )
    if scope in ("tu", "file") and not file:
        raise InvalidPredicate(
            f"scope={scope!r} requires a `file` argument naming a TU source "
            f"listed in the compile DB (a .c/.cpp path, not a header). Pass "
            f"`file`, or use scope='project' to walk every TU."
        )

    pred_fn = make_predicate(query)

    if scope == "project":
        matches = walk_project(ctx, pred_fn)
    else:
        main_only = scope == "file"
        assert file is not None
        matches = walk_file(ctx, file, pred_fn, main_file_only=main_only)

    return shape_results(
        matches_to_dicts(matches),
        max_results=max_results,
        offset=offset,
        response_format=response_format,
        summarize=_summarize,
        file_of=lambda r: r["location"]["file"],
        empty_hint=EMPTY_RESULT_HINT if scope == "project" else None,
    )
