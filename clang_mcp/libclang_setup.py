"""Locate and configure libclang for use by clang.cindex.

Resolution order:
1. ``LIBCLANG_LIBRARY_PATH`` env var pointing at libclang.{dylib,so,dll}.
2. The bundled libclang from the ``libclang`` PyPI wheel — preferred because
   its ABI is guaranteed to match the Python bindings shipped in the same wheel.
3. Platform-specific well-known paths (macOS Xcode CommandLineTools, Homebrew,
   system). These are a fallback only; a system libclang from a newer LLVM
   than the bindings will silently corrupt enum values (e.g. TemplateArgumentKind).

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


def _wheel_bundled_libclang() -> str | None:
    """Path to the libclang shared library shipped in the ``libclang`` wheel."""
    try:
        import clang  # noqa: WPS433 — locate package, no public API needed
    except ImportError:
        return None
    pkg_dir = os.path.dirname(clang.__file__)
    if platform.system() == "Darwin":
        name = "libclang.dylib"
    elif platform.system() == "Windows":
        name = "libclang.dll"
    else:
        name = "libclang.so"
    candidate = os.path.join(pkg_dir, "native", name)
    return candidate if os.path.exists(candidate) else None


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
    bundled = _wheel_bundled_libclang()
    system: list[str]
    if platform.system() == "Darwin":
        system = [_MAC_SYSTEM_LIBCLANG, *_MAC_HOMEBREW_LIBCLANG_CANDIDATES]
    elif platform.system() == "Linux":
        system = list(_LINUX_LIBCLANG_CANDIDATES)
    else:
        system = []
    return [bundled, *system] if bundled else system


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


# CXCursor ids the python-clang 18.1.1 wheel omits from its CursorKind table:
# CXCursor_NSReturnsRetained (420) .. CXCursor_FlagEnum (437), all attribute
# kinds present in libclang 18. Curated on purpose — probing arbitrary ids is
# unsafe because ``clang_getCursorKindSpelling`` echoes the spelling of an
# *existing* kind for ids libclang doesn't implement (garbage, not "Unknown").
_MISSING_CURSOR_KIND_IDS = range(420, 438)


def _backfill_cursor_kinds() -> None:
    """Register CursorKind values that libclang knows but python-clang doesn't.

    The python-clang 18.1.1 wheel ships an enum table that omits attribute
    cursor kinds 420–437 (e.g. ``CXCursor_FlagEnum`` = 437). When the AST
    walker hits such a cursor, ``cursor.kind`` calls ``CursorKind.from_id(437)``
    which raises ``ValueError`` and aborts the whole traversal — fatal for
    every tool that walks the AST.

    For each known-missing id, probe ``clang_getCursorKindSpelling`` and
    register a ``CursorKind`` **and** a matching class attribute
    (``BACKFILLED_<NAME>``). The attribute matters: ``BaseEnumeration.name``
    resolves through the class dict, so a kind registered only in ``_kinds``
    (what the plain constructor does) raises ``KeyError`` on ``.name``.

    Two garbage guards, both defensive against a non-18 libclang being loaded:
    ids the wheel already knows are skipped, and a probed spelling that
    duplicates an already-registered kind's spelling is rejected (that is the
    signature of probing an id this libclang doesn't implement).
    """
    import re as _re

    import clang.cindex

    cursor_kind_cls = clang.cindex.CursorKind
    lib = clang.cindex.conf.lib
    lib.clang_getCursorKindSpelling.restype = clang.cindex._CXString

    def _spelling_of(kind_id: int) -> str:
        return clang.cindex._CXString.from_result(
            lib.clang_getCursorKindSpelling(kind_id), None, None
        )

    known_spellings = {
        _spelling_of(k.value) for k in cursor_kind_cls.get_all_kinds()
    }

    for kind_id in _MISSING_CURSOR_KIND_IDS:
        if (
            kind_id < len(cursor_kind_cls._kinds)
            and cursor_kind_cls._kinds[kind_id] is not None
        ):
            continue  # this python-clang already knows the id (incl. re-entry)
        spelling = _spelling_of(kind_id)
        if not spelling or spelling.startswith("Unknown"):
            continue
        if spelling in known_spellings:
            continue  # garbage echo of an existing kind — id not implemented
        # "attribute(flag_enum)" -> BACKFILLED_FLAG_ENUM
        inner = _re.fullmatch(r"attribute\((.+)\)", spelling)
        base = inner.group(1) if inner else spelling
        attr_name = "BACKFILLED_" + _re.sub(r"[^A-Za-z0-9_]", "_", base).upper()
        if getattr(cursor_kind_cls, attr_name, None) is not None:
            attr_name = f"BACKFILLED_KIND_{kind_id}"
        kind = cursor_kind_cls(kind_id)  # registers the id in _kinds
        setattr(cursor_kind_cls, attr_name, kind)  # makes .name resolve
        known_spellings.add(spelling)


def configure() -> LibclangEnv:
    """Load libclang and return the parse-flag augmentation needed for system headers.

    Raises ``LibclangNotFound`` if libclang can't be loaded or used.
    """
    import clang.cindex  # imported here so missing dep gives a sane error

    library_file = _resolve_library_file()
    # set_library_file raises if the lib has already been loaded (it's a
    # one-shot in python-clang). Skip on re-entry — e.g. when an earlier
    # build_context() succeeded here but failed later at compile-DB resolution.
    if library_file and not clang.cindex.Config.loaded:
        clang.cindex.Config.set_library_file(library_file)

    try:
        clang.cindex.Index.create()
    except clang.cindex.LibclangError as exc:
        raise LibclangNotFound(
            f"libclang failed to load (tried: {library_file or 'bundled wheel'}). "
            f"Set LIBCLANG_LIBRARY_PATH to a working libclang shared library. "
            f"Underlying error: {exc}"
        ) from exc

    _backfill_cursor_kinds()

    return LibclangEnv(
        library_file=library_file,
        resource_dir=_system_clang_resource_dir(),
        sysroot=_system_macos_sdk(),
    )
