"""Locate and configure libclang for use by clang.cindex.

Resolution order:
1. ``LIBCLANG_LIBRARY_PATH`` env var pointing at libclang.{dylib,so,dll}.
2. Platform-specific well-known paths (macOS Xcode CommandLineTools, Homebrew, system).
3. The bundled libclang from the ``libclang`` PyPI wheel (default).

Once configured, ``clang.cindex.Index.create()`` is callable.

Resource-dir and sysroot detection helps when the bundled libclang doesn't ship
matching system headers (the common macOS case): we sniff the system clang's
``-print-resource-dir`` and ``--show-sdk-path`` and pass them on every parse.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass

from .errors import LibclangNotFound


_MAC_SYSTEM_LIBCLANG = "/Library/Developer/CommandLineTools/usr/lib/libclang.dylib"
_MAC_HOMEBREW_LIBCLANG_CANDIDATES = [
    "/opt/homebrew/opt/llvm/lib/libclang.dylib",
    "/usr/local/opt/llvm/lib/libclang.dylib",
]
_LINUX_LIBCLANG_CANDIDATES = [
    "/usr/lib/x86_64-linux-gnu/libclang-18.so",
    "/usr/lib/x86_64-linux-gnu/libclang.so",
    "/usr/lib/llvm-18/lib/libclang.so",
    "/usr/lib/libclang.so",
]


@dataclass(frozen=True)
class LibclangEnv:
    library_file: str | None
    resource_dir: str | None
    sysroot: str | None

    def extra_parse_flags(self) -> list[str]:
        flags: list[str] = []
        if self.resource_dir:
            flags.append(f"-resource-dir={self.resource_dir}")
        if self.sysroot:
            flags.extend(["-isysroot", self.sysroot])
        return flags


def _candidates() -> list[str]:
    env = os.environ.get("LIBCLANG_LIBRARY_PATH")
    if env:
        return [env]
    if platform.system() == "Darwin":
        return [_MAC_SYSTEM_LIBCLANG, *_MAC_HOMEBREW_LIBCLANG_CANDIDATES]
    if platform.system() == "Linux":
        return _LINUX_LIBCLANG_CANDIDATES
    return []


def _resolve_library_file() -> str | None:
    for path in _candidates():
        if path and os.path.exists(path):
            return path
    return None


def _system_clang_resource_dir() -> str | None:
    clang = shutil.which("clang")
    if not clang:
        return None
    try:
        out = subprocess.run(
            [clang, "-print-resource-dir"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return out or None


def _system_macos_sdk() -> str | None:
    if platform.system() != "Darwin":
        return None
    xcrun = shutil.which("xcrun")
    if not xcrun:
        return None
    try:
        out = subprocess.run(
            [xcrun, "--show-sdk-path"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return out or None


def configure() -> LibclangEnv:
    """Load libclang and return the parse-flag augmentation needed for system headers.

    Raises ``LibclangNotFound`` if libclang can't be loaded or used.
    """
    import clang.cindex  # imported here so missing dep gives a sane error

    library_file = _resolve_library_file()
    if library_file:
        clang.cindex.Config.set_library_file(library_file)

    try:
        clang.cindex.Index.create()
    except clang.cindex.LibclangError as exc:
        raise LibclangNotFound(
            f"libclang failed to load (tried: {library_file or 'bundled wheel'}). "
            f"Set LIBCLANG_LIBRARY_PATH to a working libclang shared library. "
            f"Underlying error: {exc}"
        ) from exc

    return LibclangEnv(
        library_file=library_file,
        resource_dir=_system_clang_resource_dir(),
        sysroot=_system_macos_sdk(),
    )
