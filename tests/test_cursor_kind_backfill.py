"""Tests for the curated CursorKind backfill (libclang_setup) and the
defensive kind access in ast_walker (safe_kind / safe_kind_name).

Regression target: walking a TU containing an attribute cursor whose kind id
the python-clang wheel omits (e.g. ``flag_enum`` = CXCursor id 437) used to
abort every AST-walking tool — ``CursorKind.from_id`` raised ``ValueError``,
or, with the old probe-to-1000 backfill, ``.name`` raised ``KeyError``.
"""

from __future__ import annotations

import json
from pathlib import Path

import clang.cindex
import pytest

from clang_mcp.ast_walker import safe_kind, safe_kind_name
from clang_mcp.context import build_context
from clang_mcp.libclang_setup import _MISSING_CURSOR_KIND_IDS, configure
from clang_mcp.tools.ast_query import ast_query


FLAG_ENUM_SOURCE = """\
enum __attribute__((flag_enum)) flags {
    FLAG_A = 1,
    FLAG_B = 2,
};

int uses_flags(void) {
    return FLAG_A | FLAG_B;
}
"""


@pytest.fixture(scope="module")
def flag_enum_ctx(tmp_path_factory):
    """A ServerContext over a one-TU project exercising a backfilled kind."""
    root = tmp_path_factory.mktemp("flag_enum_project")
    src = root / "flag_enum.c"
    src.write_text(FLAG_ENUM_SOURCE)
    db = [
        {
            "directory": str(root),
            "command": f"cc -c {src} -o flag_enum.o",
            "file": str(src),
        }
    ]
    (root / "compile_commands.json").write_text(json.dumps(db))
    return build_context(str(root)), str(src)


def test_walk_over_backfilled_attribute_kind_does_not_raise(flag_enum_ctx):
    ctx, src = flag_enum_ctx
    results = ast_query(ctx, {"kind": "ENUM_DECL"}, scope="file", file=src)["results"]
    assert {r["spelling"] for r in results} == {"flags"}


def test_backfilled_kinds_are_registered_with_working_names():
    configure()
    ck = clang.cindex.CursorKind
    for kind_id in _MISSING_CURSOR_KIND_IDS:
        kind = ck.from_id(kind_id)  # must not raise ValueError
        assert isinstance(kind.name, str)  # must not raise KeyError
        assert kind.name.startswith("BACKFILLED_")
    assert ck.from_id(437).name == "BACKFILLED_FLAG_ENUM"


def test_backfill_registers_no_bogus_kinds():
    """The old probe-to-1000 backfill registered ~600 garbage ids whose
    ``.name`` raised KeyError. Every registered kind must have a usable name,
    and nothing beyond the real end of the clang 18 enum may be registered."""
    configure()
    kinds = clang.cindex.CursorKind.get_all_kinds()
    for kind in kinds:
        assert isinstance(kind.name, str)
    assert max(k.value for k in kinds) <= 700  # CXCursor_OverloadCandidate


def test_backfilled_kind_usable_in_predicates(flag_enum_ctx):
    """_kind_by_name is built lazily, so kinds backfilled by configure() are
    accepted as predicate `kind` values regardless of import order."""
    ctx, src = flag_enum_ctx
    results = ast_query(
        ctx, {"kind": "BACKFILLED_FLAG_ENUM"}, scope="tu", file=src
    )["results"]
    assert len(results) == 1
    assert results[0]["cursor_kind"] == "BACKFILLED_FLAG_ENUM"


def test_backfill_is_reentrant():
    configure()
    configure()  # second run must not raise "value already loaded"


class _RaisingKindCursor:
    """Stub mimicking a cursor whose kind id the bindings don't know."""

    _kind_id = 999

    @property
    def kind(self):
        raise ValueError("Unknown template argument kind 999")


def test_safe_kind_name_degrades_to_unknown():
    assert safe_kind_name(_RaisingKindCursor()) == "UNKNOWN_KIND_999"
    assert safe_kind(_RaisingKindCursor()) is None


def test_safe_kind_name_on_real_cursor(flag_enum_ctx):
    ctx, src = flag_enum_ctx
    tu = ctx.tu_cache.get(src).tu
    assert safe_kind_name(tu.cursor) == "TRANSLATION_UNIT"
