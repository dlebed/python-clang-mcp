"""Tests for clang_mcp.compile_db edge cases."""

from __future__ import annotations

import json

import pytest

from clang_mcp.compile_db import CompileDatabase
from clang_mcp.errors import CompileDatabaseNotFound, FileNotInCompileDatabase


def test_empty_compile_db_returns_empty_files(tmp_path):
    """Regression for H4: an empty compile_commands.json must not raise
    TypeError on `all_files()` — it must return an empty list."""
    (tmp_path / "compile_commands.json").write_text("[]")
    db = CompileDatabase(str(tmp_path))
    assert db.all_files() == []


def test_empty_compile_db_unknown_file_raises_structured_error(tmp_path):
    """Looking up a file in an empty DB must raise FileNotInCompileDatabase
    rather than crashing with a NoneType error."""
    (tmp_path / "compile_commands.json").write_text("[]")
    db = CompileDatabase(str(tmp_path))
    with pytest.raises(FileNotInCompileDatabase):
        db.get(str(tmp_path / "missing.c"))


def test_missing_compile_db_raises_structured_error(tmp_path):
    """Pointing at a directory without compile_commands.json must surface a
    CompileDatabaseNotFound error, not blow up."""
    with pytest.raises(CompileDatabaseNotFound):
        CompileDatabase(str(tmp_path))


def test_compile_db_hot_reload_picks_up_new_entries(tmp_path):
    """After adding a file to compile_commands.json, the DB should pick it up
    on the next call without restarting the server."""
    cc = tmp_path / "compile_commands.json"
    cc.write_text("[]")
    src = tmp_path / "x.c"
    src.write_text("int x;\n")

    db = CompileDatabase(str(tmp_path))
    assert db.all_files() == []

    cc.write_text(
        json.dumps(
            [
                {
                    "directory": str(tmp_path),
                    "command": f"cc -c {src}",
                    "file": str(src),
                }
            ]
        )
    )
    # Force mtime to advance — file write may share the same mtime second.
    import os
    import time

    new_mtime = os.path.getmtime(cc) + 1
    os.utime(cc, (new_mtime, new_mtime))

    files = db.all_files()
    assert str(src) in files
