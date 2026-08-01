"""C3 scaling knobs: worker pool sizing (CLANG_MCP_WORKERS), glob-driven
parse prefiltering, the parse-option split (detailed vs default flavor), the
CLANG_MCP_CACHE_SIZE knob, and find_attributes' single-pass walk staying
faithful to the fixture's known attribute set.
"""

from __future__ import annotations

import os

import clang.cindex

import clang_mcp.ast_walker as ast_walker
from clang_mcp.ast_walker import default_max_workers, files_for_glob
from clang_mcp.tools.expand_macros import expand_macros
from clang_mcp.tools.find_attributes import find_attributes
from clang_mcp.tools.find_bitfields import find_bitfields
from clang_mcp.tools.find_call_sites import find_call_sites
from clang_mcp.tu_cache import TUCache


# ---------------------------------------------------------------------------
# CLANG_MCP_WORKERS
# ---------------------------------------------------------------------------


def test_workers_env_respected(monkeypatch):
    monkeypatch.setenv("CLANG_MCP_WORKERS", "2")
    assert default_max_workers() == 2
    monkeypatch.setenv("CLANG_MCP_WORKERS", "16")
    assert default_max_workers() == 16


def test_workers_env_invalid_falls_back(monkeypatch):
    expected = min(8, os.cpu_count() or 4)
    for bad in ("banana", "0", "-3", "", "2.5"):
        monkeypatch.setenv("CLANG_MCP_WORKERS", bad)
        assert default_max_workers() == expected, bad
    monkeypatch.delenv("CLANG_MCP_WORKERS")
    assert default_max_workers() == expected


def test_pool_sized_from_workers_env(ctx, monkeypatch):
    """The pooled walk actually builds its ThreadPoolExecutor with the knob."""
    captured: dict = {}
    real_pool = ast_walker.ThreadPoolExecutor

    class SpyPool(real_pool):
        def __init__(self, max_workers=None, **kwargs):
            captured["max_workers"] = max_workers
            super().__init__(max_workers=max_workers, **kwargs)

    monkeypatch.setattr(ast_walker, "ThreadPoolExecutor", SpyPool)
    monkeypatch.setenv("CLANG_MCP_WORKERS", "2")

    data = find_bitfields(ctx)
    assert captured["max_workers"] == 2
    assert data["total_matches"] > 0  # the spied walk still produced results


# ---------------------------------------------------------------------------
# Glob prefilter
# ---------------------------------------------------------------------------


def _spy_tu_gets(ctx, monkeypatch) -> list[str]:
    """Record every file the TU cache is asked to provide (hit or parse)."""
    calls: list[str] = []
    real_get = ctx.tu_cache.get

    def spy(file, **kwargs):
        calls.append(os.path.abspath(file))
        return real_get(file, **kwargs)

    monkeypatch.setattr(ctx.tu_cache, "get", spy)
    return calls


def test_files_for_glob_prefilters_matching_tus(ctx, fixture_main_c):
    all_files = ctx.compile_db.all_files()
    assert len(all_files) > 1
    # TU-matching glob: only the matching TU remains.
    assert files_for_glob(ctx, "*/src/main.c") == [os.path.realpath(fixture_main_c)]
    # Header-only glob matches no TU: everything is parsed.
    assert files_for_glob(ctx, "*/include/sample.h") == all_files
    # No glob: everything.
    assert files_for_glob(ctx, None) == all_files


def test_tu_glob_restricts_parsing(ctx, monkeypatch, fixture_main_c):
    calls = _spy_tu_gets(ctx, monkeypatch)
    data = find_call_sites(ctx, "malloc", in_file_glob="*/src/main.c")
    # main.c has malloc(0) and malloc(64).
    assert data["total_matches"] >= 2
    assert set(calls) == {os.path.realpath(fixture_main_c)}
    for r in data["results"]:
        assert r["location"]["file"].endswith("main.c")


def test_header_glob_parses_all_tus(ctx, monkeypatch):
    calls = _spy_tu_gets(ctx, monkeypatch)
    data = find_bitfields(ctx, in_file_glob="*/include/sample.h")
    assert data["total_matches"] > 0  # flags_t etc. live in sample.h
    assert set(calls) == set(ctx.compile_db.all_files())
    for r in data["results"]:
        assert r["field_location"]["file"].endswith("sample.h")


# ---------------------------------------------------------------------------
# Parse-option split: detailed (macro cursors) vs default (cheap) flavor
# ---------------------------------------------------------------------------


def _top_level_macro_cursors(tu) -> list:
    out = []
    for c in tu.cursor.get_children():
        try:
            kind = c.kind
        except Exception:
            continue
        if kind in (
            clang.cindex.CursorKind.MACRO_INSTANTIATION,
            clang.cindex.CursorKind.MACRO_DEFINITION,
        ):
            out.append(c)
    return out


def test_default_parse_lacks_macro_cursors(ctx, fixture_main_c):
    cached = ctx.tu_cache.get(fixture_main_c)
    assert _top_level_macro_cursors(cached.tu) == []


def test_detailed_parse_has_macro_cursors(ctx, fixture_main_c):
    cached = ctx.tu_cache.get(fixture_main_c, detailed=True)
    spellings = {c.spelling for c in _top_level_macro_cursors(cached.tu)}
    assert "QUAD" in spellings  # main.c: int doubled = QUAD(buf[0]);


def test_both_flavors_coexist_in_cache(ctx, fixture_main_c):
    plain = ctx.tu_cache.get(fixture_main_c)
    detailed = ctx.tu_cache.get(fixture_main_c, detailed=True)
    assert plain.tu is not detailed.tu
    # Requesting each flavor again hits the cache instead of clobbering.
    assert ctx.tu_cache.get(fixture_main_c).tu is plain.tu
    assert ctx.tu_cache.get(fixture_main_c, detailed=True).tu is detailed.tu


def test_expand_macros_still_finds_macros(ctx, fixture_main_c):
    with open(fixture_main_c) as fp:
        lines = fp.read().splitlines()
    line = next(i for i, ln in enumerate(lines, start=1) if "QUAD(" in ln)
    col = lines[line - 1].index("QUAD") + 1
    result = expand_macros(ctx, fixture_main_c, line, col)
    assert "QUAD" in result["macros_used"]
    assert result["expansion"]


# ---------------------------------------------------------------------------
# CLANG_MCP_CACHE_SIZE
# ---------------------------------------------------------------------------


def test_cache_size_env_respected(ctx, monkeypatch):
    monkeypatch.setenv("CLANG_MCP_CACHE_SIZE", "7")
    assert TUCache(db=ctx.compile_db, index=ctx.index).max_size == 7


def test_cache_size_env_invalid_falls_back(ctx, monkeypatch):
    for bad in ("not-a-number", "0", "-5", ""):
        monkeypatch.setenv("CLANG_MCP_CACHE_SIZE", bad)
        assert TUCache(db=ctx.compile_db, index=ctx.index).max_size == 64, bad
    monkeypatch.delenv("CLANG_MCP_CACHE_SIZE")
    assert TUCache(db=ctx.compile_db, index=ctx.index).max_size == 64


def test_cache_size_explicit_arg_wins(ctx, monkeypatch):
    monkeypatch.setenv("CLANG_MCP_CACHE_SIZE", "7")
    assert TUCache(db=ctx.compile_db, index=ctx.index, max_size=3).max_size == 3


# ---------------------------------------------------------------------------
# find_attributes single-pass: results unchanged vs the fixture's known set
# ---------------------------------------------------------------------------


def test_find_attributes_fixture_set_unchanged(ctx):
    data = find_attributes(ctx, in_file_glob="*/c_project/*")
    by_attr: dict[str, set] = {}
    for r in data["results"]:
        target = r.get("target")
        by_attr.setdefault(r["attribute"], set()).add(
            target["name"] if target else None
        )
    assert by_attr["packed"] == {"packed_t", "packed_bf_t"}
    assert by_attr["aligned"] == {"aligned_t"}
    assert by_attr["deprecated"] == {"process_buffer_v1"}
