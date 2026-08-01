"""Tests for clang_mcp.tools.ast_query."""

from __future__ import annotations

import pytest

from clang_mcp.errors import InvalidPredicate
from clang_mcp.tools.ast_query import ast_query


def results_of(data: dict) -> list[dict]:
    """Unwrap the paginated {results, total_matches, has_more, offset} envelope."""
    assert data["total_matches"] >= len(data["results"])
    return data["results"]


def test_file_scope_statics(ctx):
    results = results_of(ast_query(
        ctx,
        {
            "kind": "VAR_DECL",
            "storage": "static",
            "at_file_scope": True,
            "in_file_glob": "*/c_project/*",
        },
    ))
    names = {r["spelling"] for r in results}
    # s_initialized + s_default_label live in sample.c; g_default_doubled is the
    # H5-regression header static. All three are file-scope statics.
    assert {"s_initialized", "s_default_label", "g_default_doubled"}.issubset(names)


def test_external_function_decls_in_header(ctx):
    results = results_of(ast_query(
        ctx,
        {
            "kind": "FUNCTION_DECL",
            "linkage": "external",
            "in_file_glob": "*/include/sample.h",
        },
    ))
    names = {r["spelling"] for r in results}
    assert {
        "log_message",
        "process_buffer",
        "process_buffer_v1",
        "process_buffer_v2",
        "fatal_error",
    }.issubset(names)


def test_function_returning_int_with_two_params(ctx):
    results = results_of(ast_query(
        ctx,
        {
            "kind": "FUNCTION_DECL",
            "returns_type_matches": r"^int$",
            "parameter_count": 2,
            "in_file_glob": "*/c_project/*",
        },
    ))
    names = {r["spelling"] for r in results}
    # process_buffer / v1 / v2 each take 2 args and return int.
    assert {"process_buffer", "process_buffer_v1", "process_buffer_v2"}.issubset(names)


def test_typedef_to_function_pointer(ctx):
    results = results_of(ast_query(
        ctx,
        {
            "kind": "TYPEDEF_DECL",
            "underlying_type_kind": "POINTER",
            "points_to_kind": "FUNCTIONPROTO",
            "in_file_glob": "*/c_project/*",
        },
    ))
    names = {r["spelling"] for r in results}
    assert "event_handler_t" in names


def test_struct_with_magic_field(ctx):
    # No struct in fixture has a `magic` field — should be empty.
    data = ast_query(
        ctx,
        {
            "kind": "STRUCT_DECL",
            "has_field_named": "magic",
            "in_file_glob": "*/c_project/*",
        },
    )
    assert data["results"] == []
    assert data["total_matches"] == 0
    assert data["has_more"] is False


def test_invalid_kind_raises(ctx):
    with pytest.raises(InvalidPredicate):
        ast_query(ctx, {"kind": "TOTALLY_FAKE_KIND"})


def test_unknown_predicate_key_raises(ctx):
    with pytest.raises(InvalidPredicate):
        ast_query(ctx, {"kind": "FUNCTION_DECL", "wibble": True})


def test_scope_file_requires_file(ctx):
    with pytest.raises(InvalidPredicate):
        ast_query(ctx, {"kind": "FUNCTION_DECL"}, scope="file")


def test_scope_file_restricts_to_main_file(ctx, fixture_main_c):
    results = results_of(ast_query(
        ctx,
        {"kind": "FUNCTION_DECL", "is_definition": True},
        scope="file",
        file=fixture_main_c,
    ))
    names = {r["spelling"] for r in results}
    # Only `main` is defined in main.c.
    assert names == {"main"}


def test_any_of_combination(ctx):
    results = results_of(ast_query(
        ctx,
        {
            "any_of": [
                {"kind": "ENUM_DECL"},
                {"kind": "UNION_DECL"},
            ],
            "in_file_glob": "*/c_project/*",
        },
    ))
    kinds = {r["cursor_kind"] for r in results}
    # any_of evaluates to OR; combined with the implicit in_file_glob filter.
    # Note: in_file_glob is at the same level as any_of, so the predicate
    # filters cursors that match (any_of) AND (in_file_glob). Verify both kinds present.
    assert "ENUM_DECL" in kinds
    assert "UNION_DECL" in kinds
