"""Tests for clang_mcp.tools.find_attributes."""

from __future__ import annotations

from clang_mcp.tools.find_attributes import find_attributes


def test_finds_packed(ctx):
    results = find_attributes(ctx, attribute_name="packed")
    # Two packed structs in the fixture: packed_t and packed_bf_t.
    targets = sorted(r["target"]["name"] for r in results)
    assert targets == ["packed_bf_t", "packed_t"]
    for r in results:
        assert r["attribute"] == "packed"
        assert r["attribute_args"] == []
        assert r["target"]["kind"] == "STRUCT_DECL"


def test_finds_aligned_with_args(ctx):
    results = find_attributes(ctx, attribute_name="aligned")
    assert len(results) == 1
    r = results[0]
    assert r["attribute"] == "aligned"
    assert r["attribute_args"] == ["16"]
    assert r["target"]["name"] == "aligned_t"


def test_finds_deprecated_with_message(ctx):
    results = find_attributes(ctx, attribute_name="deprecated")
    # process_buffer_v1 declared once in header; libclang may report twice (decl + def);
    # we dedupe by location.
    assert len(results) == 1
    r = results[0]
    assert r["attribute"] == "deprecated"
    # The message arg is a string literal; tokens preserve quotes.
    assert any('process_buffer_v2' in a for a in r["attribute_args"])
    assert r["target"]["name"] == "process_buffer_v1"


def test_unfiltered_returns_all_user_attrs(ctx):
    results = find_attributes(ctx, in_file_glob="*/c_project/*")
    names = sorted({r["attribute"] for r in results})
    # System headers excluded, only user attributes remain.
    assert {"packed", "aligned", "deprecated"}.issubset(set(names))
    # No system-header artifacts (no path containing /Library, /usr).
    for r in results:
        assert "/Library/" not in (r["cursor_location"]["file"] or "")
        assert "/usr/" not in (r["cursor_location"]["file"] or "")


def test_glob_excludes_returns_empty(ctx):
    results = find_attributes(ctx, attribute_name="packed", in_file_glob="*/__missing__/*")
    assert results == []


def test_finds_noreturn_via_token_scan(ctx):
    """Regression for the C2 review finding: libclang doesn't materialize
    `__attribute__((noreturn))` as an attribute child cursor in C mode, so
    find_attributes must token-scan the declaration to surface it.
    """
    results = find_attributes(ctx, attribute_name="noreturn")
    targets = [r["target"]["name"] for r in results]
    assert "fatal_error" in targets, (
        f"noreturn on fatal_error not found in {targets}"
    )
    fatal = next(r for r in results if r["target"]["name"] == "fatal_error")
    assert fatal["attribute_args"] == []
    assert fatal["target"]["kind"] == "FUNCTION_DECL"


def test_token_scan_does_not_duplicate_cursor_attrs(ctx):
    """packed / aligned / deprecated are visible via the cursor walk *and* via
    the token scan. Verify each target+attr pair appears exactly once.
    """
    for name in ("packed", "aligned", "deprecated"):
        results = find_attributes(ctx, attribute_name=name)
        keys = [
            (r["target"]["name"], r["target"]["location"]["line"], r["attribute"])
            for r in results
        ]
        assert len(keys) == len(set(keys)), (
            f"{name} attribute reported twice: {keys}"
        )
