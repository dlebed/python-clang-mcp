"""Regression tests: kernel-style compile DBs must never leak relative paths.

Entries parsed with ``-working-directory={entry.directory}`` make libclang
report headers resolved through relative ``-I`` flags as *relative* paths
(e.g. ``include/regmap.h``). Before canonicalization this broke the documented
"fnmatch against ABSOLUTE paths" glob contract (header globs matched nothing),
returned locations the consumer couldn't open, and resolved dedupe keys
against the server CWD. Every test here runs from an unrelated CWD so any
CWD-relative fallback fails loudly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from clang_mcp.context import build_context
from clang_mcp.tools.ast_query import ast_query
from clang_mcp.tools.expand_macros import expand_macros
from clang_mcp.tools.find_attributes import find_attributes
from clang_mcp.tools.find_bitfields import find_bitfields
from clang_mcp.tools.record_layout import record_layout


FIXTURE = (Path(__file__).parent / "fixtures" / "kernel_style_db").resolve()
REGMAP_C = str((FIXTURE / "src" / "regmap_dev.c").resolve())
REGMAP_H = str((FIXTURE / "include" / "regmap.h").resolve())
WIDGET_C = str((FIXTURE / "src" / "widget.c").resolve())
HEADER_GLOB = "*/include/regmap.h"


@pytest.fixture(scope="module")
def kernel_ctx(tmp_path_factory):
    """ServerContext over a synthesized u-boot-shaped DB: absolute ``file``,
    relative source + relative -Iinclude inside ``command``."""
    db_dir = tmp_path_factory.mktemp("kernel_db")
    entries = [
        {
            "directory": str(FIXTURE),
            "file": REGMAP_C,
            "command": "cc -c -Iinclude src/regmap_dev.c -o build/regmap_dev.o",
        },
        {
            "directory": str(FIXTURE),
            "file": WIDGET_C,
            "command": "cc -c -Iinclude src/widget.c -o build/widget.o",
        },
    ]
    (db_dir / "compile_commands.json").write_text(json.dumps(entries))
    return build_context(str(db_dir))


@pytest.fixture(autouse=True)
def unrelated_cwd(tmp_path, monkeypatch):
    """Run every test from a CWD unrelated to the fixture, so any path that
    silently resolves against the server CWD points nowhere."""
    monkeypatch.chdir(tmp_path)


def test_find_bitfields_header_glob_matches(kernel_ctx):
    out = find_bitfields(kernel_ctx, in_file_glob=HEADER_GLOB)
    names = {r["field_name"] for r in out["results"]}
    assert names == {"enable", "mode"}


def test_find_bitfields_locations_absolute_and_exist(kernel_ctx):
    out = find_bitfields(kernel_ctx, in_file_glob=HEADER_GLOB)
    assert out["results"], out.get("hint")
    for r in out["results"]:
        f = r["field_location"]["file"]
        assert os.path.isabs(f), f
        assert os.path.isfile(f), f
        assert f == REGMAP_H


def test_find_attributes_header_glob_matches_packed(kernel_ctx):
    out = find_attributes(
        kernel_ctx, attribute_name="packed", in_file_glob=HEADER_GLOB
    )
    assert out["total_matches"] == 1
    entry = out["results"][0]
    assert entry["attribute"] == "packed"
    assert entry["target"]["name"] == "regmap_frame"
    assert entry["cursor_location"]["file"] == REGMAP_H


def test_ast_query_in_file_glob_predicate_matches(kernel_ctx):
    out = ast_query(
        kernel_ctx,
        {"kind": "STRUCT_DECL", "name": "regmap_cfg", "in_file_glob": HEADER_GLOB},
    )
    assert out["total_matches"] == 1
    loc = out["results"][0]["location"]
    assert loc["file"] == REGMAP_H


def test_record_layout_location_absolute(kernel_ctx):
    out = record_layout(kernel_ctx, "regmap_frame")
    assert out["packed"] is True
    assert out["location"]["file"] == REGMAP_H
    assert os.path.isfile(out["location"]["file"])


def test_expand_macros_in_main_file_still_works(kernel_ctx):
    """Guard: canonicalization must not break main-file macro matching."""
    source = Path(REGMAP_C).read_text().splitlines()
    line = next(i for i, ln in enumerate(source, 1) if "REGMAP_MAGIC" in ln)
    column = source[line - 1].index("REGMAP_MAGIC") + 1
    out = expand_macros(kernel_ctx, REGMAP_C, line, column)
    assert "REGMAP_MAGIC" in out["macros_used"]
    assert "0x5AU" in out["expansion"]
