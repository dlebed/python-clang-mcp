"""Tests for clang_mcp.tools.find_call_sites."""

from __future__ import annotations

import pytest

from clang_mcp.errors import InvalidPredicate
from clang_mcp.tools.find_call_sites import find_call_sites


def results_of(data: dict) -> list[dict]:
    """Unwrap the paginated {results, total_matches, has_more, offset} envelope."""
    assert data["total_matches"] >= len(data["results"])
    return data["results"]


def test_finds_all_malloc_calls(ctx):
    results = results_of(find_call_sites(ctx, "malloc", in_file_glob="*/c_project/*"))
    assert len(results) >= 2  # malloc(0) in main + malloc(len) in sample.c + malloc(64) in main
    args_seen = sorted(tuple(r["arguments"]) for r in results)
    assert ("0",) in args_seen
    assert ("64",) in args_seen
    assert ("len",) in args_seen


def test_malloc_zero_pattern(ctx):
    results = results_of(find_call_sites(
        ctx,
        "malloc",
        argument_patterns=[{"is_literal": True, "value": 0}],
        in_file_glob="*/c_project/*",
    ))
    # Only the bug-pattern call matches.
    assert len(results) == 1
    r = results[0]
    assert r["arguments"] == ["0"]
    assert r["containing_function"] == "main"


def test_memcpy_with_address_of_and_sizeof(ctx):
    # memcpy(&dst, &src, sizeof(src))
    results = results_of(find_call_sites(
        ctx,
        "memcpy",
        argument_patterns=[
            {"is_address_of": True},
            {"is_address_of": True},
            {"is_sizeof_expr": True},
        ],
        in_file_glob="*/c_project/*",
    ))
    assert len(results) == 1
    r = results[0]
    assert r["containing_function"] == "main"
    assert r["arguments"][0].startswith("&")
    assert r["arguments"][1].startswith("&")
    assert "sizeof" in r["arguments"][2]


def test_pattern_length_mismatch_excludes(ctx):
    # malloc takes 1 arg; a 2-arg pattern should match nothing.
    results = results_of(find_call_sites(
        ctx,
        "malloc",
        argument_patterns=[None, None],
        in_file_glob="*/c_project/*",
    ))
    assert results == []


def test_null_pattern_matches_any(ctx):
    # [null] pattern matches every malloc call.
    results = results_of(find_call_sites(
        ctx,
        "malloc",
        argument_patterns=[None],
        in_file_glob="*/c_project/*",
    ))
    assert len(results) >= 2


def test_invalid_arg_pattern_key_raises(ctx):
    with pytest.raises(InvalidPredicate):
        find_call_sites(
            ctx,
            "malloc",
            argument_patterns=[{"wibble": True}],
            in_file_glob="*/c_project/*",
        )


def test_sizeof_pattern_does_not_match_string_with_sizeof(ctx):
    """Regression for H1: a string literal containing the substring "sizeof"
    used to false-positive against `is_sizeof_expr`. Must not.
    """
    # log_message(0, "uses sizeof internally") — second arg is a string literal.
    results = results_of(find_call_sites(
        ctx,
        "log_message",
        argument_patterns=[None, {"is_sizeof_expr": True}],
        in_file_glob="*/c_project/*",
    ))
    assert results == []


def test_address_of_pattern_rejects_non_address_args(ctx):
    """Regression for H2: only AST `UNARY_OPERATOR &x` should match.

    `process_buffer(buf, 64)` — first arg is a plain `buf` reference, second is
    an integer literal. Neither should match `is_address_of`.
    """
    results = results_of(find_call_sites(
        ctx,
        "process_buffer",
        argument_patterns=[{"is_address_of": True}, None],
        in_file_glob="*/c_project/*",
    ))
    assert results == []
