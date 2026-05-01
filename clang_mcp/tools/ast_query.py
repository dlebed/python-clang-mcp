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


DESCRIPTION = (
    "Run a predicate-based AST walk and return matching cursors. Predicate is "
    "a small JSON DSL: e.g. {\"kind\": \"FUNCTION_DECL\", \"linkage\": \"external\"} "
    "or {\"kind\": \"VAR_DECL\", \"storage\": \"static\", \"at_file_scope\": true}. "
    "Supported keys: kind, kind_in, name, name_regex, qualified_name, "
    "qualified_name_regex, linkage, storage, is_definition, is_inline, "
    "at_file_scope, in_file_glob, returns_type_matches, parameter_count, "
    "has_field_named, child_count, underlying_type_kind, points_to_kind, "
    "not, all_of, any_of. scope: \"project\" | \"tu\" | \"file\"."
)


_VALID_SCOPES = ("project", "tu", "file")


def ast_query(
    ctx: ServerContext,
    query: dict,
    scope: str = "project",
    file: str | None = None,
) -> list[dict]:
    if scope not in _VALID_SCOPES:
        raise InvalidPredicate(
            f"Unknown scope: {scope!r}. Must be one of {_VALID_SCOPES}."
        )
    if scope in ("tu", "file") and not file:
        raise InvalidPredicate(
            f"scope={scope!r} requires a `file` argument pointing at a source TU."
        )

    pred_fn = make_predicate(query)

    if scope == "project":
        matches = walk_project(ctx, pred_fn)
    else:
        main_only = scope == "file"
        assert file is not None
        matches = walk_file(ctx, file, pred_fn, main_file_only=main_only)

    return matches_to_dicts(matches)
