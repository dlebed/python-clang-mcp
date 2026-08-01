"""Tests for the observability tools: project_info and parse_diagnostics.

Covers the healthy path against the c_project fixture and the unhealthy path
against a synthesized DB whose only TU has a broken include (a fatal "file not
found" — the class of problem TUCache._parse deliberately never fails on, and
these tools exist to expose).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clang_mcp.context import build_context
from clang_mcp.errors import FileNotInCompileDatabase
from clang_mcp.tools.parse_diagnostics import parse_diagnostics
from clang_mcp.tools.project_info import project_info


@pytest.fixture()
def broken_ctx(tmp_path: Path):
    """A context whose compile DB has one TU with an unresolvable include."""
    src = tmp_path / "broken.c"
    src.write_text('#include "no_such_header_anywhere.h"\n\nint broken_global;\n')
    entries = [
        {
            "directory": str(tmp_path),
            "file": str(src),
            "command": f"cc -c {src.name} -o broken.o",
        }
    ]
    (tmp_path / "compile_commands.json").write_text(json.dumps(entries))
    return build_context(str(tmp_path))


# ---------------------------------------------------------------------------
# project_info
# ---------------------------------------------------------------------------


def test_project_info_healthy_fixture(ctx, fixture_root):
    info = project_info(ctx)

    db = info["compile_db"]
    assert db["path"].endswith("compile_commands.json")
    assert db["file_count"] >= 2  # main.c + sample.c
    assert db["entry_count"] >= db["file_count"]
    assert db["files_with_multiple_commands"] == 0
    assert db["sampled_entries"] == db["file_count"]

    targets = info["targets"]
    assert isinstance(targets["triples"], list)
    assert isinstance(targets["sample_defines"], list)

    lib = info["libclang"]
    assert set(lib) == {
        "library_file",
        "resource_dir",
        "sysroot",
        "python_bindings_version",
    }
    assert lib["library_file"]  # resolved on this machine (wheel or system)

    server = info["server"]
    assert server["cwd"]
    assert isinstance(server["workers"], int) and server["workers"] >= 1
    assert server["cache_capacity"] == ctx.tu_cache.max_size
    assert isinstance(server["env"], dict)

    cache = info["cache"]
    assert cache["capacity"] == ctx.tu_cache.max_size
    assert 0 <= cache["size"] <= cache["capacity"]

    health = info["health"]
    assert health["parsed"] is True
    assert health["probed_file"] == ctx.compile_db.all_files()[0]
    assert health["fatal_count"] == 0
    assert health["error_count"] == 0
    assert health["first_messages"] == []


def test_project_info_health_probe_reports_broken_include(broken_ctx):
    """The probe must surface the fatal, not raise and not hide it."""
    info = project_info(broken_ctx)

    assert info["compile_db"]["file_count"] == 1
    health = info["health"]
    assert health["parsed"] is True  # a TU object exists — but it is broken
    assert health["fatal_count"] >= 1
    assert health["first_messages"], "fatal must produce a probe message"
    assert len(health["first_messages"]) <= 3
    joined = " ".join(health["first_messages"])
    assert "no_such_header_anywhere.h" in joined
    assert "fatal" in joined


def test_project_info_reports_env_knobs(ctx, monkeypatch):
    monkeypatch.setenv("CLANG_MCP_WORKERS", "3")
    monkeypatch.setenv("CLANG_MCP_COMPILE_DB", "/nonexistent/for-display-only")
    info = project_info(ctx)
    assert info["server"]["workers"] == 3
    env = info["server"]["env"]
    assert env["CLANG_MCP_WORKERS"] == "3"
    assert env["CLANG_MCP_COMPILE_DB"] == "/nonexistent/for-display-only"


# ---------------------------------------------------------------------------
# parse_diagnostics
# ---------------------------------------------------------------------------


def test_parse_diagnostics_clean_fixture_tu(ctx, fixture_main_c):
    result = parse_diagnostics(ctx, fixture_main_c)
    assert result["file"].endswith("main.c")
    assert result["fatal_count"] == 0
    assert result["error_count"] == 0
    assert isinstance(result["diagnostics"], list)
    for diag in result["diagnostics"]:
        assert set(diag) == {"severity", "file", "line", "column", "message"}


def test_parse_diagnostics_reports_missing_header_fatal(broken_ctx, tmp_path):
    result = parse_diagnostics(broken_ctx, str(tmp_path / "broken.c"))
    assert result["fatal_count"] >= 1
    fatals = [d for d in result["diagnostics"] if d["severity"] == "fatal"]
    assert fatals
    fatal = fatals[0]
    assert "no_such_header_anywhere.h" in fatal["message"]
    assert fatal["file"].endswith("broken.c")
    assert fatal["line"] == 1
    assert isinstance(fatal["column"], int)


def test_parse_diagnostics_file_not_in_db(broken_ctx, tmp_path):
    other = tmp_path / "not_in_db.c"
    other.write_text("int other;\n")
    with pytest.raises(FileNotInCompileDatabase) as excinfo:
        parse_diagnostics(broken_ctx, str(other))
    assert "project_info" in str(excinfo.value)
