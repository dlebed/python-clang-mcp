"""Tests for predicate DSL semantics: combinators AND with sibling leaf keys,
recursive validation to arbitrary depth, and empty-predicate rejection.

Audit repros guarded here:
* ``{"kind": "FUNCTION_DECL", "all_of": [{"storage": "static"}]}`` used to
  drop the sibling ``kind`` key (early ``return`` on the combinator) and
  matched non-function cursors.
* ``{"all_of": [{"any_of": [{"nmae": "x"}]}]}`` — a typo nested two deep was
  never validated and silently matched every cursor.
"""

from __future__ import annotations

import json

import pytest

from clang_mcp.ast_walker import make_predicate
from clang_mcp.context import build_context
from clang_mcp.errors import InvalidPredicate
from clang_mcp.tools.ast_query import ast_query


COMBINATOR_SOURCE = """\
static int internal_helper(void) { return 1; }

static int s_counter = 0;

int public_entry(void) {
    s_counter += 1;
    return internal_helper();
}
"""


@pytest.fixture(scope="module")
def combo_ctx(tmp_path_factory):
    """One-TU project with a static function, a static var, and an external
    function — enough to tell AND-with-siblings apart from the old
    combinator-only early return."""
    root = tmp_path_factory.mktemp("combinator_project")
    src = root / "combo.c"
    src.write_text(COMBINATOR_SOURCE)
    db = [
        {
            "directory": str(root),
            "command": f"cc -c {src} -o combo.o",
            "file": str(src),
        }
    ]
    (root / "compile_commands.json").write_text(json.dumps(db))
    return build_context(str(root)), str(src)


def test_all_of_ands_with_sibling_kind(combo_ctx):
    ctx, src = combo_ctx
    results = ast_query(
        ctx,
        {"kind": "FUNCTION_DECL", "all_of": [{"storage": "static"}]},
        scope="file",
        file=src,
    )["results"]
    # Old behavior: `all_of` early-returned, discarding the sibling `kind`
    # conjunct, so any static-storage cursor (e.g. VAR_DECL s_counter) matched.
    assert {r["spelling"] for r in results} == {"internal_helper"}
    assert {r["cursor_kind"] for r in results} == {"FUNCTION_DECL"}


def test_any_of_ands_with_sibling_kind(combo_ctx):
    ctx, src = combo_ctx
    results = ast_query(
        ctx,
        {
            "kind": "FUNCTION_DECL",
            "any_of": [{"storage": "static"}, {"linkage": "external"}],
        },
        scope="file",
        file=src,
    )["results"]
    assert {r["spelling"] for r in results} == {"internal_helper", "public_entry"}
    assert {r["cursor_kind"] for r in results} == {"FUNCTION_DECL"}


def test_not_ands_with_sibling_kind(combo_ctx):
    ctx, src = combo_ctx
    results = ast_query(
        ctx,
        {"kind": "FUNCTION_DECL", "not": {"storage": "static"}},
        scope="file",
        file=src,
    )["results"]
    assert {r["spelling"] for r in results} == {"public_entry"}


def test_nested_typo_rejected():
    with pytest.raises(InvalidPredicate) as exc_info:
        make_predicate({"all_of": [{"any_of": [{"nmae": "x"}]}]})
    # The error must name the offending sub-predicate.
    assert "all_of[0].any_of[0]" in str(exc_info.value)
    assert "nmae" in str(exc_info.value)


def test_empty_predicate_rejected():
    with pytest.raises(InvalidPredicate, match="empty"):
        make_predicate({})


def test_nested_empty_predicate_rejected():
    with pytest.raises(InvalidPredicate, match="empty"):
        make_predicate({"all_of": [{}]})


def test_combinator_must_be_list():
    with pytest.raises(InvalidPredicate, match="must be a list"):
        make_predicate({"all_of": {"kind": "FUNCTION_DECL"}})


def test_nested_unknown_kind_rejected():
    with pytest.raises(InvalidPredicate, match="TOTALLY_FAKE_KIND"):
        make_predicate({"not": {"kind": "TOTALLY_FAKE_KIND"}})


def test_empty_predicate_rejected_via_ast_query(combo_ctx):
    ctx, _ = combo_ctx
    with pytest.raises(InvalidPredicate, match="empty"):
        ast_query(ctx, {})
