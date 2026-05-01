"""Per-file translation-unit cache.

Keyed on ``(absolute_path, mtime, compile_command_hash)``. Bounded LRU. Reused
across queries within a session so repeated tools don't pay the parse cost.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from dataclasses import dataclass

import clang.cindex

from .compile_db import CompileDatabase, CompileEntry
from .errors import ParseFailed


@dataclass(frozen=True)
class _CacheKey:
    abs_path: str
    mtime_ns: int
    flags_hash: str


@dataclass
class CachedTU:
    entry: CompileEntry
    tu: clang.cindex.TranslationUnit


class TUCache:
    """Bounded LRU cache of parsed translation units.

    Thread-safe: a per-file lock prevents two callers from parsing the same file
    twice in parallel; project-wide queries fan out across files freely.
    """

    def __init__(
        self,
        db: CompileDatabase,
        index: clang.cindex.Index,
        max_size: int = 64,
        parse_options: int | None = None,
    ) -> None:
        self._db = db
        self._index = index
        self._max_size = max_size
        # Always include detailed preprocessing record so expand_macros has data.
        if parse_options is None:
            parse_options = (
                clang.cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
                | clang.cindex.TranslationUnit.PARSE_INCOMPLETE
                | clang.cindex.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES_FOR_INCLUDED_FILES
                if hasattr(
                    clang.cindex.TranslationUnit,
                    "PARSE_SKIP_FUNCTION_BODIES_FOR_INCLUDED_FILES",
                )
                else clang.cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
                | clang.cindex.TranslationUnit.PARSE_INCOMPLETE
            )
        self._parse_options = parse_options
        self._cache: OrderedDict[_CacheKey, CachedTU] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._file_locks: dict[str, threading.Lock] = {}
        self._file_locks_lock = threading.Lock()

    def _file_lock(self, abs_path: str) -> threading.Lock:
        with self._file_locks_lock:
            lock = self._file_locks.get(abs_path)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[abs_path] = lock
            return lock

    def get(self, file: str) -> CachedTU:
        """Return a parsed TU for ``file``. Reuses cached TU when source + flags unchanged."""
        abs_path = os.path.abspath(file)
        try:
            mtime_ns = os.stat(abs_path).st_mtime_ns
        except FileNotFoundError as exc:
            raise ParseFailed(f"Source file does not exist: {abs_path}") from exc

        entry = self._db.get(abs_path)
        key = _CacheKey(
            abs_path=abs_path,
            mtime_ns=mtime_ns,
            flags_hash=entry.hash_key(),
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

            tu = self._parse(entry)
            cached = CachedTU(entry=entry, tu=tu)

            with self._cache_lock:
                self._cache[key] = cached
                self._cache.move_to_end(key)
                while len(self._cache) > self._max_size:
                    self._cache.popitem(last=False)

            return cached

    def _parse(self, entry: CompileEntry) -> clang.cindex.TranslationUnit:
        try:
            tu = self._index.parse(
                entry.file,
                args=list(entry.flags),
                options=self._parse_options,
            )
        except clang.cindex.TranslationUnitLoadError as exc:
            raise ParseFailed(f"libclang failed to parse {entry.file}: {exc}") from exc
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
