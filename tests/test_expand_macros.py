"""Tests for clang_mcp.tools.expand_macros."""

from __future__ import annotations

import json
import subprocess

import pytest

import clang_mcp.tools.expand_macros as expand_macros_mod
from clang_mcp.compile_db import CompileEntry
from clang_mcp.context import build_context
from clang_mcp.errors import FileNotInCompileDatabase, ParseFailed
from clang_mcp.tools.expand_macros import (
    _run_preprocessor,
    _stderr_excerpt,
    _strip_driver_rejected_flags,
    expand_macros,
)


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
    orphan = tmp_path / "orphan.h"
    orphan.write_text("#define FOO 1\n")
    with pytest.raises(FileNotInCompileDatabase) as exc:
        expand_macros(ctx, str(orphan), line=1, column=1)
    assert "header" in str(exc.value).lower() or "compile_commands" in str(exc.value).lower()


def test_expand_macros_with_gcc_only_flags_in_db(tmp_path):
    """A DB entry carrying GCC-only flags clang's driver hard-rejects
    (kernel/u-boot builds: -fconserve-stack etc.) must still expand macros:
    the flags are stripped before `clang -E` runs.
    """
    src = tmp_path / "main.c"
    src.write_text("#define DOUBLE(x) ((x) * 2)\nint value = DOUBLE(21);\n")
    (tmp_path / "compile_commands.json").write_text(
        json.dumps(
            [
                {
                    "directory": str(tmp_path),
                    "file": "main.c",
                    "command": (
                        "cc -fconserve-stack -mrecord-mcount "
                        "-fno-allow-store-data-races -c -o main.o main.c"
                    ),
                }
            ]
        )
    )
    local_ctx = build_context(str(tmp_path))
    result = expand_macros(local_ctx, str(src), line=2, column=13)
    assert "((21) * 2)" in result["expansion"]
    assert result["macros_used"] == ["DOUBLE"]


def test_strip_driver_rejected_flags_mabi_target_sensitive():
    # aarch64 (and target-less) entries: GCC's -mabi=lp64 is rejected by clang.
    stripped = _strip_driver_rejected_flags(
        ["--target=aarch64-linux-gnu", "-mabi=lp64", "-fconserve-stack", "-O2"]
    )
    assert stripped == ["--target=aarch64-linux-gnu", "-O2"]
    # riscv entries: clang accepts (requires) -mabi= — keep it.
    kept = _strip_driver_rejected_flags(
        ["--target=riscv64-linux-gnu", "-mabi=lp64d", "-O2"]
    )
    assert kept == ["--target=riscv64-linux-gnu", "-mabi=lp64d", "-O2"]
    # separate-argument -target spelling resolves the target too.
    kept2 = _strip_driver_rejected_flags(["-target", "riscv32-unknown-elf", "-mabi=ilp32"])
    assert kept2 == ["-target", "riscv32-unknown-elf", "-mabi=ilp32"]


def test_run_preprocessor_failure_includes_stderr(tmp_path):
    """A residual hard driver error must surface WHY: the ParseFailed message
    carries the first stderr lines, not a bare 'clang -E failed'.
    """
    src = tmp_path / "broken.c"
    src.write_text("int x;\n")
    entry = CompileEntry(
        file=str(src),
        directory=str(tmp_path),
        flags=("-fdefinitely-not-a-real-clang-flag",),
    )
    with pytest.raises(ParseFailed) as exc:
        _run_preprocessor(entry, str(src))
    msg = str(exc.value)
    assert "clang -E failed" in msg
    assert "exit" in msg
    # The driver's own diagnostic (naming the offending flag) is included.
    assert "-fdefinitely-not-a-real-clang-flag" in msg


def test_stderr_excerpt_filters_macos_xcrun_noise():
    proc = subprocess.CompletedProcess(
        args=["clang"],
        returncode=1,
        stdout="",
        stderr=(
            "couldn't create cache file /var/folders/xx (errno=1) xcrun\n"
            "clang: error: unknown argument: '-fbogus'\n"
            "\n"
            "line2\nline3\nline4\nline5\nline6-over-cap\n"
        ),
    )
    excerpt = _stderr_excerpt(proc)
    lines = excerpt.splitlines()
    assert lines[0] == "clang: error: unknown argument: '-fbogus'"
    assert "couldn't create cache file" not in excerpt
    assert len(lines) <= 5
    assert "line6-over-cap" not in excerpt


def test_header_scan_cap_error_is_actionable(ctx, tmp_path, monkeypatch):
    """With the TU-scan cap exceeded, the error tells the caller to pass the
    including TU instead of silently parsing the whole project.
    """
    monkeypatch.setattr(expand_macros_mod, "_HEADER_SCAN_TU_CAP", 1)
    orphan = tmp_path / "unreachable.h"
    orphan.write_text("#define FOO 1\n")
    with pytest.raises(FileNotInCompileDatabase) as exc:
        expand_macros(ctx, str(orphan), line=1, column=1)
    msg = str(exc.value)
    assert "not reachable within 1 scanned TU" in msg
    assert ".c/.cpp TU that includes it" in msg
