"""Shared pytest fixtures: a ServerContext bound to the C test fixture project."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from clang_mcp.context import build_context


FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "c_project"


def _ensure_compile_commands() -> None:
    """Configure the CMake fixture once so compile_commands.json exists."""
    cc = FIXTURE_ROOT / "compile_commands.json"
    if cc.exists() or (FIXTURE_ROOT / "build" / "compile_commands.json").exists():
        return
    build_dir = FIXTURE_ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    subprocess.run(
        ["cmake", str(FIXTURE_ROOT)],
        cwd=str(build_dir),
        check=True,
        capture_output=True,
    )
    # Symlink for clangd convenience.
    if not cc.exists():
        os.symlink("build/compile_commands.json", str(cc))


@pytest.fixture(scope="session")
def fixture_root() -> Path:
    _ensure_compile_commands()
    return FIXTURE_ROOT


@pytest.fixture(scope="session")
def ctx(fixture_root: Path):
    return build_context(str(fixture_root))


@pytest.fixture(scope="session")
def fixture_main_c(fixture_root: Path) -> str:
    return str(fixture_root / "src" / "main.c")


@pytest.fixture(scope="session")
def fixture_sample_c(fixture_root: Path) -> str:
    return str(fixture_root / "src" / "sample.c")


@pytest.fixture(scope="session")
def fixture_sample_h(fixture_root: Path) -> str:
    return str(fixture_root / "include" / "sample.h")
