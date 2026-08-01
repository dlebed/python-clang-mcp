"""Per-file translation-unit cache.

Keyed on ``(absolute_path, mtime, compile_command_hash, detailed)``. Bounded
LRU (``CLANG_MCP_CACHE_SIZE``, default 64). Reused across queries within a
session so repeated tools don't pay the parse cost.

Two parse flavors coexist per file: the default parse skips
``PARSE_DETAILED_PROCESSING_RECORD`` (the record adds ~25% cursor-walk cost
and only macro tooling needs it); ``get(file, detailed=True)`` — used by
``expand_macros`` — parses with it so macro-instantiation cursors exist.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from dataclasses import dataclass

import clang.cindex

from .compile_db import CompileDatabase, CompileEntry
from .errors import ParseFailed

# libclang's clang_parseTranslationUnit is not thread-safe on first use: the
# CIndexer lazily initializes ResourcesPath (a plain std::string, no lock —
# llvm/llvm-project#25896), and ctypes releases the GIL around the call, so
# concurrent cold-start parses race and corrupt the heap (observed: SIGTRAP
# process death and spurious "libclang: crash detected during parsing"
# ParseFailed storms). The warm-up parse in ``context.build_context`` handles
# the cold-start case; this module-level lock is belt-and-braces that also
# serializes parses at steady state. Walking already-parsed TUs concurrently
# is fine and stays parallel — only ``Index.parse`` is held under the lock.
# NOTE: this serializes parse throughput; revisit with per-thread Indexes if
# parallel parsing is ever needed.
_PARSE_LOCK = threading.Lock()

_DEFAULT_CACHE_SIZE = 64


def _cache_size_from_env() -> int:
    """Cache capacity from ``CLANG_MCP_CACHE_SIZE``.

    A non-integer or non-positive value falls back to the default rather than
    crashing the server at startup.
    """
    raw = os.environ.get("CLANG_MCP_CACHE_SIZE")
    if raw is not None:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value >= 1:
            return value
    return _DEFAULT_CACHE_SIZE


def _parse_options(detailed: bool) -> int:
    """Parse options for one TU flavor.

    The detailed preprocessing record costs ~25% extra on every cursor walk,
    so it is opt-in (``detailed=True``, used by expand_macros).
    PARSE_SKIP_FUNCTION_BODIES_FOR_INCLUDED_FILES does not exist in the
    libclang 18 wheel — include it opportunistically when a newer wheel has it.
    """
    options = clang.cindex.TranslationUnit.PARSE_INCOMPLETE
    if hasattr(
        clang.cindex.TranslationUnit,
        "PARSE_SKIP_FUNCTION_BODIES_FOR_INCLUDED_FILES",
    ):
        options |= (
            clang.cindex.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES_FOR_INCLUDED_FILES
        )
    if detailed:
        options |= clang.cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
    return options


@dataclass(frozen=True)
class _CacheKey:
    abs_path: str
    mtime_ns: int
    flags_hash: str
    detailed: bool


@dataclass
class CachedTU:
    entry: CompileEntry
    tu: clang.cindex.TranslationUnit


class TUCache:
    """Bounded LRU cache of parsed translation units.

    Thread-safe: a per-file lock prevents two callers from parsing the same file
    twice in parallel, and the module-level ``_PARSE_LOCK`` serializes the
    underlying ``Index.parse`` calls (libclang cold-start race — see above);
    project-wide queries still fan out across files freely for cache hits and
    cursor walks.
    """

    def __init__(
        self,
        db: CompileDatabase,
        index: clang.cindex.Index,
        max_size: int | None = None,
    ) -> None:
        self._db = db
        self._index = index
        # Explicit max_size wins; otherwise the CLANG_MCP_CACHE_SIZE knob.
        self._max_size = max_size if max_size is not None else _cache_size_from_env()
        self._cache: OrderedDict[_CacheKey, CachedTU] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._file_locks: dict[str, threading.Lock] = {}
        self._file_locks_lock = threading.Lock()

    @property
    def max_size(self) -> int:
        return self._max_size

    def _file_lock(self, abs_path: str) -> threading.Lock:
        with self._file_locks_lock:
            lock = self._file_locks.get(abs_path)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[abs_path] = lock
            return lock

    def get(self, file: str, *, detailed: bool = False) -> CachedTU:
        """Return a parsed TU for ``file``. Reuses cached TU when source + flags unchanged.

        ``detailed=True`` parses with PARSE_DETAILED_PROCESSING_RECORD (macro
        cursors present; needed by expand_macros). The flag is part of the
        cache key, so detailed and default flavors coexist per file.
        """
        abs_path = os.path.abspath(file)
        try:
            mtime_ns = os.stat(abs_path).st_mtime_ns
        except FileNotFoundError as exc:
            raise ParseFailed(
                f"Source file does not exist on disk: {abs_path}. Either the "
                f"path is misspelled or the compile DB is stale (a listed file "
                f"was deleted/moved). Call project_info to see which compile "
                f"DB the server loaded, and regenerate compile_commands.json "
                f"if the build tree changed."
            ) from exc

        entry = self._db.get(abs_path)
        key = _CacheKey(
            abs_path=abs_path,
            mtime_ns=mtime_ns,
            flags_hash=entry.hash_key(),
            detailed=detailed,
        )

        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached

        # Acquire per-file lock to avoid parsing twice in parallel.
        with self._file_lock(abs_path):
            with self._cache_lock:
                cached = self._cache.get(key)
                if cached is not None:
                    self._cache.move_to_end(key)
                    return cached

            tu = self._parse(entry, detailed=detailed)
            cached = CachedTU(entry=entry, tu=tu)

            with self._cache_lock:
                self._cache[key] = cached
                self._cache.move_to_end(key)
                while len(self._cache) > self._max_size:
                    self._cache.popitem(last=False)

            return cached

    def _parse(
        self, entry: CompileEntry, *, detailed: bool = False
    ) -> clang.cindex.TranslationUnit:
        try:
            # Serialize the actual libclang parse — see _PARSE_LOCK above.
            with _PARSE_LOCK:
                tu = self._index.parse(
                    entry.file,
                    args=list(entry.flags),
                    options=_parse_options(detailed),
                )
        except clang.cindex.TranslationUnitLoadError as exc:
            raise ParseFailed(
                f"libclang failed to parse {entry.file}: {exc}. Usual causes: "
                f"wrong/stale flags in compile_commands.json or unresolvable "
                f"includes. Run parse_diagnostics on this file for the full "
                f"compiler diagnostics, and project_info to check compile-DB "
                f"and libclang health."
            ) from exc
        # We don't fail on diagnostics — diagnostics are signal, not blocker.
        # The server can expose them later via a tool if useful.
        return tu

    def invalidate(self, file: str | None = None) -> None:
        """Drop one file's cache entry (or everything when called with no arg)."""
        with self._cache_lock:
            if file is None:
                self._cache.clear()
                return
            abs_path = os.path.abspath(file)
            stale = [k for k in self._cache if k.abs_path == abs_path]
            for k in stale:
                self._cache.pop(k, None)
