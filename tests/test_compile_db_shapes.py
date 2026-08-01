"""Tests for spec-compliant compile DB shapes (kernel-style relative paths).

Real-world DBs (u-boot's ``gen_compile_commands.py``, kernel builds) spell the
``file`` field absolute but the source inside ``command`` relative, use relative
``-I`` flags, and have entry ``directory`` values unrelated to the server CWD.
These tests synthesize each shape against ``tests/fixtures/kernel_style_db``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

import clang.cindex

from clang_mcp.compile_db import CompileDatabase
from clang_mcp.errors import FileNotInCompileDatabase
from clang_mcp.libclang_setup import configure


FIXTURE = (Path(__file__).parent / "fixtures" / "kernel_style_db").resolve()
WIDGET_C = str((FIXTURE / "src" / "widget.c").resolve())
SPACEY_C = str((FIXTURE / "src" / "dir with space" / "spacey.c").resolve())


def _write_db(db_dir: Path, entries: list[dict]) -> CompileDatabase:
    (db_dir / "compile_commands.json").write_text(json.dumps(entries))
    return CompileDatabase(str(db_dir))


def _uboot_entry() -> dict:
    """u-boot shape: absolute ``file``, relative source + -I in ``command``."""
    return {
        "directory": str(FIXTURE),
        "file": WIDGET_C,
        "command": "cc -c -Iinclude src/widget.c -o build/widget.o",
    }


def _widget_fields(tu: clang.cindex.TranslationUnit) -> list[tuple[str, str]] | None:
    """Field (name, type) pairs of ``struct widget``'s definition, or None."""
    for cursor in tu.cursor.walk_preorder():
        if (
            cursor.kind == clang.cindex.CursorKind.STRUCT_DECL
            and cursor.spelling == "widget"
            and cursor.is_definition()
        ):
            return [(f.spelling, f.type.spelling) for f in cursor.type.get_fields()]
    return None


@pytest.fixture(scope="module")
def libclang_env():
    return configure()


def test_uboot_shape_strips_relative_source_and_output(tmp_path):
    """Absolute ``file`` + relative source in ``command``: the source must be
    stripped by realpath comparison (string equality never matches here)."""
    db = _write_db(tmp_path, [_uboot_entry()])
    entry = db.get(WIDGET_C)
    assert entry.file == WIDGET_C
    assert entry.directory == str(FIXTURE)
    assert entry.variants == 1
    assert "-Iinclude" in entry.flags
    assert f"-working-directory={FIXTURE}" in entry.flags
    # Compiler argv[0], the source spelling, -c, and -o + its arg are gone.
    for stripped in ("cc", "src/widget.c", "-c", "-o", "build/widget.o"):
        assert stripped not in entry.flags


def test_fully_relative_file_field(tmp_path, monkeypatch):
    """``file`` spelled relative to the entry directory must resolve, even
    when the server CWD is somewhere unrelated."""
    db = _write_db(
        tmp_path,
        [
            {
                "directory": str(FIXTURE),
                "file": "src/widget.c",
                "command": "cc -c -Iinclude src/widget.c",
            }
        ],
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert db.all_files() == [WIDGET_C]
    # All three accepted spellings hit the same entry.
    for spelling in (WIDGET_C, "src/widget.c"):
        entry = db.get(spelling)
        assert entry.file == WIDGET_C


def test_db_dir_relative_lookup(tmp_path, monkeypatch):
    """A path relative to the compile-DB directory must resolve."""
    proj = tmp_path / "proj"
    shutil.copytree(FIXTURE, proj)
    db = _write_db(
        proj,
        [
            {
                "directory": str(proj),
                "file": str(proj / "src" / "widget.c"),
                "command": "cc -c -Iinclude src/widget.c -o widget.o",
            }
        ],
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    entry = db.get("src/widget.c")
    assert entry.file == os.path.realpath(str(proj / "src" / "widget.c"))


def test_parse_resolves_complete_struct_from_unrelated_cwd(
    tmp_path, monkeypatch, libclang_env
):
    """End-to-end guard against silently-wrong results: with the server CWD in
    an unrelated directory, the relative -Iinclude must still resolve (via
    -working-directory) and the known struct must come back with all fields."""
    (tmp_path / "compile_commands.json").write_text(json.dumps([_uboot_entry()]))
    db = CompileDatabase(
        str(tmp_path), extra_parse_flags=libclang_env.extra_parse_flags()
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    entry = db.get(WIDGET_C)
    index = clang.cindex.Index.create()
    tu = index.parse(entry.file, args=list(entry.flags))
    errors = [
        d
        for d in tu.diagnostics
        if d.severity >= clang.cindex.Diagnostic.Error
    ]
    assert not errors, [d.spelling for d in errors]
    fields = _widget_fields(tu)
    assert fields == [
        ("id", "int"),
        ("name", "char[16]"),
        ("flags", "unsigned int"),
    ]


def test_command_with_quoted_spaces(tmp_path):
    """Quoted paths with spaces in the ``command`` string must survive shell
    splitting and be stripped as the source file / output."""
    db = _write_db(
        tmp_path,
        [
            {
                "directory": str(FIXTURE),
                "file": SPACEY_C,
                "command": 'cc -c -Iinclude "src/dir with space/spacey.c" -o "build/spacey.o"',
            }
        ],
    )
    entry = db.get(SPACEY_C)
    assert entry.file == SPACEY_C
    assert entry.flags == ("-Iinclude", f"-working-directory={FIXTURE}")


def test_arguments_array_form(tmp_path):
    """The ``arguments`` array form must normalize identically to ``command``."""
    db = _write_db(
        tmp_path,
        [
            {
                "directory": str(FIXTURE),
                "file": WIDGET_C,
                "arguments": ["cc", "-c", "-Iinclude", "src/widget.c", "-o", "widget.o"],
            }
        ],
    )
    entry = db.get(WIDGET_C)
    assert entry.flags == ("-Iinclude", f"-working-directory={FIXTURE}")


def test_two_commands_for_one_file_reports_variants(tmp_path):
    """Multiple compile commands for one file: chosen = first (deterministic),
    ``variants`` counts them all."""
    db = _write_db(
        tmp_path,
        [
            {
                "directory": str(FIXTURE),
                "file": WIDGET_C,
                "command": "cc -c -DFIRST -Iinclude src/widget.c",
            },
            {
                "directory": str(FIXTURE),
                "file": "src/widget.c",
                "command": "cc -c -DSECOND -Iinclude src/widget.c",
            },
        ],
    )
    entry = db.get(WIDGET_C)
    assert entry.variants == 2
    assert "-DFIRST" in entry.flags
    assert "-DSECOND" not in entry.flags
    # Both spellings dedupe to one canonical file.
    assert db.all_files() == [WIDGET_C]


def test_miss_lists_close_matches_and_project_info_hint(tmp_path):
    """A miss must name close basename matches and point at project_info."""
    db = _write_db(tmp_path, [_uboot_entry()])
    with pytest.raises(FileNotInCompileDatabase) as excinfo:
        db.get("/nowhere/wodget.c")
    msg = str(excinfo.value)
    assert "widget.c" in msg
    assert "project_info" in msg


def test_reload_on_same_mtime_different_size(tmp_path):
    """Hot reload must trigger on (mtime_ns, size) inequality — a rewrite that
    keeps (or rewinds) the mtime must not be missed."""
    cc = tmp_path / "compile_commands.json"
    cc.write_text("[]")
    db = CompileDatabase(str(tmp_path))
    assert db.all_files() == []
    st0 = os.stat(cc)

    cc.write_text(json.dumps([_uboot_entry()]))
    # Pin mtime back to the original value: only the size differs now.
    os.utime(cc, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    assert db.all_files() == [WIDGET_C]
