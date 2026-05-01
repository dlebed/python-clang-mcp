"""Tests for clang_mcp.tools.expand_macros."""

from __future__ import annotations

import pytest

from clang_mcp.tools.expand_macros import expand_macros


def test_quad_macro_expansion(ctx, fixture_main_c):
    # main.c line 23: "int doubled = QUAD(buf[0]);"
    # QUAD(x) -> DOUBLE(DOUBLE(x)) -> ((((x) * 2)) * 2)
    result = expand_macros(ctx, fixture_main_c, line=23, column=19)
    expansion = result["expansion"]
    assert "((((buf[0]) * 2)) * 2)" in expansion
    # QUAD is the source-level macro use; DOUBLE is invoked from QUAD's body
    # rather than from source, so it's only visible in the textual expansion.
    assert result["macros_used"] == ["QUAD"]


def test_log_variadic_with_concat(ctx, fixture_main_c):
    # main.c line 27: 'LOG(0, "%d", CONCAT(STATUS_, OK));'
    # CONCAT pastes STATUS_ + OK -> STATUS_OK (an enum value, expands to 0).
    result = expand_macros(ctx, fixture_main_c, line=27, column=5)
    macros = set(result["macros_used"])
    assert "LOG" in macros
    assert "CONCAT" in macros
    assert "log_message" in result["expansion"]


def test_max_macro_no_caller_at_definition_site(ctx, fixture_main_c):
    # No macro use on a code-but-no-macro line.
    # main.c line 7: "int main(void) {"
    result = expand_macros(ctx, fixture_main_c, line=7, column=1)
    assert result["macros_used"] == []


def test_expand_macros_in_header_resolves_to_including_tu(ctx, fixture_sample_h):
    """Regression for H5: passing a header path used to surface as
    parse_failed because the header isn't a TU. expand_macros now resolves
    to a TU that includes it.
    """
    # sample.h line 22:
    #   static const int g_default_doubled = DOUBLE(DEFAULT_BUFFER_SIZE);
    # DOUBLE(DEFAULT_BUFFER_SIZE) -> ((64) * 2)
    result = expand_macros(ctx, fixture_sample_h, line=22, column=38)
    assert "((64) * 2)" in result["expansion"]
    assert "DOUBLE" in result["macros_used"]
    # The result records which TU was used so the caller can verify resolution.
    assert result["translation_unit"].endswith(".c")


def test_expand_macros_unknown_file_raises_clear_error(ctx, tmp_path):
    """Passing a file that isn't in the DB and isn't included by any TU must
    raise FileNotInCompileDatabase with a helpful message — not parse_failed.
    """
    from clang_mcp.errors import FileNotInCompileDatabase

    orphan = tmp_path / "orphan.h"
    orphan.write_text("#define FOO 1\n")
    with pytest.raises(FileNotInCompileDatabase) as exc:
        expand_macros(ctx, str(orphan), line=1, column=1)
    assert "header" in str(exc.value).lower() or "compile_commands" in str(exc.value).lower()
