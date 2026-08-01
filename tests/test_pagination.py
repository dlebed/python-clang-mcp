"""Bounded-output tests: pagination + response formats on the four list tools.

The response envelope for ``ast_query`` / ``find_call_sites`` /
``find_bitfields`` / ``find_attributes`` is
``{results, total_matches, has_more, offset}`` (inside the server's
``{ok, data}`` wrapper); ``response_format="summary"`` shrinks each result to
a minimal dict, and ``"count_by_file"`` returns only per-file counts.
"""

from __future__ import annotations

import pytest

from clang_mcp.errors import InvalidPredicate
from clang_mcp.tools.ast_query import ast_query
from clang_mcp.tools.find_attributes import find_attributes
from clang_mcp.tools.find_bitfields import find_bitfields
from clang_mcp.tools.find_call_sites import find_call_sites


_QUERY = {"kind": "FUNCTION_DECL", "in_file_glob": "*/c_project/*"}

ENVELOPE_KEYS = {"results", "total_matches", "has_more", "offset"}


def _full_ast(ctx) -> dict:
    return ast_query(ctx, _QUERY, max_results=100000)


# ---------------------------------------------------------------------------
# Envelope defaults
# ---------------------------------------------------------------------------


def test_default_envelope_shape(ctx):
    data = ast_query(ctx, _QUERY)
    assert set(data) == ENVELOPE_KEYS
    assert data["offset"] == 0
    assert isinstance(data["total_matches"], int)
    assert isinstance(data["has_more"], bool)
    # Fixture has fewer than the default 200 matches, so one page holds all.
    assert data["total_matches"] == len(data["results"])
    assert data["has_more"] is False


def test_all_four_tools_return_envelope(ctx):
    calls = [
        ast_query(ctx, _QUERY),
        find_call_sites(ctx, "malloc", in_file_glob="*/c_project/*"),
        find_bitfields(ctx, in_file_glob="*/c_project/*"),
        find_attributes(ctx, in_file_glob="*/c_project/*"),
    ]
    for data in calls:
        assert set(data) == ENVELOPE_KEYS
        assert data["total_matches"] == len(data["results"])
        assert data["has_more"] is False
        assert data["offset"] == 0


# ---------------------------------------------------------------------------
# Pagination math
# ---------------------------------------------------------------------------


def test_pagination_pages_reassemble_full_result(ctx):
    full = _full_ast(ctx)
    total = full["total_matches"]
    assert total > 3, "fixture must have enough FUNCTION_DECLs to paginate"

    page_size = 3
    reassembled: list[dict] = []
    offset = 0
    while True:
        page = ast_query(ctx, _QUERY, max_results=page_size, offset=offset)
        # total_matches is computed on the full match list, before slicing.
        assert page["total_matches"] == total
        assert page["offset"] == offset
        assert len(page["results"]) <= page_size
        reassembled.extend(page["results"])
        if page["has_more"]:
            # A page that claims more must be exactly full.
            assert len(page["results"]) == page_size
            assert offset + page_size < total
            offset += page_size
        else:
            break
    assert reassembled == full["results"]


def test_offset_beyond_total_is_empty(ctx):
    full = _full_ast(ctx)
    total = full["total_matches"]
    data = ast_query(ctx, _QUERY, max_results=10, offset=total + 50)
    assert data["results"] == []
    assert data["total_matches"] == total
    assert data["has_more"] is False
    assert data["offset"] == total + 50
    # An empty *page* of a non-empty match list is not a zero-match query:
    # the DB-health hint must not appear.
    assert "hint" not in data


def test_max_results_truncates_and_sets_has_more(ctx):
    full = _full_ast(ctx)
    data = ast_query(ctx, _QUERY, max_results=1)
    assert len(data["results"]) == 1
    assert data["results"][0] == full["results"][0]
    assert data["has_more"] is (full["total_matches"] > 1)


# ---------------------------------------------------------------------------
# summary format
# ---------------------------------------------------------------------------


def test_summary_shape_ast_query(ctx):
    full = _full_ast(ctx)["results"]
    summary = ast_query(ctx, _QUERY, max_results=100000, response_format="summary")
    assert summary["total_matches"] == len(full)
    assert len(summary["results"]) == len(full)
    for s, f in zip(summary["results"], full):
        assert set(s) == {"kind", "spelling", "file", "line"}
        assert s["kind"] == f["cursor_kind"]
        assert s["spelling"] == f["spelling"]
        assert s["file"] == f["location"]["file"]
        assert s["line"] == f["location"]["line"]


def test_summary_shape_other_tools(ctx):
    calls = find_call_sites(
        ctx, "malloc", in_file_glob="*/c_project/*", response_format="summary"
    )
    assert calls["total_matches"] > 0
    for s in calls["results"]:
        assert set(s) == {"kind", "containing_function", "file", "line"}
        assert s["kind"] == "CALL_EXPR"

    bits = find_bitfields(ctx, in_file_glob="*/c_project/*", response_format="summary")
    assert bits["total_matches"] > 0
    for s in bits["results"]:
        assert set(s) == {"struct_name", "field_name", "bit_width", "file", "line"}

    attrs = find_attributes(
        ctx, in_file_glob="*/c_project/*", response_format="summary"
    )
    assert attrs["total_matches"] > 0
    for s in attrs["results"]:
        assert set(s) == {"attribute", "target_kind", "target_name", "file", "line"}


def test_summary_respects_pagination(ctx):
    total = _full_ast(ctx)["total_matches"]
    page = ast_query(ctx, _QUERY, max_results=2, offset=1, response_format="summary")
    assert page["total_matches"] == total
    assert len(page["results"]) == min(2, total - 1)
    assert page["offset"] == 1


# ---------------------------------------------------------------------------
# count_by_file format
# ---------------------------------------------------------------------------


def test_count_by_file_totals_match_full(ctx):
    tool_calls = [
        (lambda **kw: ast_query(ctx, _QUERY, **kw)),
        (lambda **kw: find_call_sites(ctx, "malloc", in_file_glob="*/c_project/*", **kw)),
        (lambda **kw: find_bitfields(ctx, in_file_glob="*/c_project/*", **kw)),
        (lambda **kw: find_attributes(ctx, in_file_glob="*/c_project/*", **kw)),
    ]
    for call in tool_calls:
        full = call(max_results=100000)
        counts = call(response_format="count_by_file")
        # No results array — only counts + total.
        assert set(counts) == {"counts", "total_matches"}
        assert counts["total_matches"] == full["total_matches"]
        assert sum(counts["counts"].values()) == full["total_matches"]


def test_count_by_file_ignores_pagination_params(ctx):
    full = _full_ast(ctx)
    counts = ast_query(
        ctx, _QUERY, max_results=1, offset=5, response_format="count_by_file"
    )
    assert counts["total_matches"] == full["total_matches"]
    assert sum(counts["counts"].values()) == full["total_matches"]


# ---------------------------------------------------------------------------
# Empty-result hint (project scope)
# ---------------------------------------------------------------------------


_NO_MATCH_QUERY = {
    "kind": "STRUCT_DECL",
    "has_field_named": "no_such_field_anywhere_xyz",
    "in_file_glob": "*/c_project/*",
}


def test_empty_project_scope_results_include_hint(ctx):
    """Zero project-scope matches carry a hint pointing at the observability
    tools — 0 matches is indistinguishable from a silently-broken DB."""
    calls = [
        ast_query(ctx, _NO_MATCH_QUERY),
        find_call_sites(ctx, "no_such_function_xyz", in_file_glob="*/c_project/*"),
        find_bitfields(ctx, in_file_glob="*/c_project/*no_such_suffix_xyz.c"),
        find_attributes(
            ctx, attribute_name="no_such_attr_xyz", in_file_glob="*/c_project/*"
        ),
    ]
    for data in calls:
        assert data["total_matches"] == 0
        assert set(data) == ENVELOPE_KEYS | {"hint"}
        assert "parse_diagnostics" in data["hint"]
        assert "project_info" in data["hint"]


def test_empty_count_by_file_includes_hint(ctx):
    counts = ast_query(ctx, _NO_MATCH_QUERY, response_format="count_by_file")
    assert counts["total_matches"] == 0
    assert set(counts) == {"counts", "total_matches", "hint"}


def test_file_scope_empty_results_have_no_hint(ctx):
    """The DB-health hint is a project-scope aid; single-TU scopes stay clean."""
    tu = ctx.compile_db.all_files()[0]
    data = ast_query(ctx, _NO_MATCH_QUERY, scope="file", file=tu)
    assert data["total_matches"] == 0
    assert "hint" not in data


# ---------------------------------------------------------------------------
# Parameter validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda ctx, **kw: ast_query(ctx, _QUERY, **kw),
        lambda ctx, **kw: find_call_sites(ctx, "malloc", **kw),
        lambda ctx, **kw: find_bitfields(ctx, **kw),
        lambda ctx, **kw: find_attributes(ctx, **kw),
    ],
    ids=["ast_query", "find_call_sites", "find_bitfields", "find_attributes"],
)
def test_invalid_response_format_rejected(ctx, call):
    with pytest.raises(InvalidPredicate) as exc_info:
        call(ctx, response_format="csv")
    assert "response_format" in str(exc_info.value)


def test_invalid_paging_values_rejected(ctx):
    with pytest.raises(InvalidPredicate):
        ast_query(ctx, _QUERY, max_results=0)
    with pytest.raises(InvalidPredicate):
        ast_query(ctx, _QUERY, max_results=-5)
    with pytest.raises(InvalidPredicate):
        ast_query(ctx, _QUERY, offset=-1)
