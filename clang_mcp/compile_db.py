"""Locate and read ``compile_commands.json`` for a project.

The DB is the source of truth for how each file should be parsed. We hot-reload
it when its mtime changes so users can rebuild without restarting the server.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass

import clang.cindex

from .errors import CompileDatabaseNotFound, FileNotInCompileDatabase


_NON_PARSE_FLAGS = {"-c", "-MD", "-MMD", "-MF", "-MT", "-MQ", "-o", "--output"}


@dataclass(frozen=True)
class CompileEntry:
    """One file's parse-ready compile flags, sourced from compile_commands.json."""

    file: str
    directory: str
    flags: tuple[str, ...]

    def hash_key(self) -> str:
        return f"{self.directory}|{'|'.join(self.flags)}"


def _strip_non_parse_args(args: list[str], source_file: str) -> list[str]:
    """Drop the compiler executable, the source file, and link/output-only flags."""
    if not args:
        return []
    out: list[str] = []
    skip_next = False
    for i, arg in enumerate(args):
        if i == 0:
            # compiler executable
            continue
        if skip_next:
            skip_next = False
            continue
        if arg == source_file:
            continue
        if arg in {"-o", "-MF", "-MT", "-MQ", "--output"}:
            skip_next = True
            continue
        if arg.startswith("-o=") or arg.startswith("--output="):
            continue
        if arg in _NON_PARSE_FLAGS:
            continue
        out.append(arg)
    return out


class CompileDatabase:
    """Wraps ``clang.cindex.CompilationDatabase`` with mtime-based hot reload.

    A single instance is shared across the server; ``get(file)`` is thread-safe.
    """

    def __init__(self, db_path: str, extra_parse_flags: list[str] | None = None) -> None:
        self._db_path = os.path.abspath(db_path)
        if not os.path.isdir(self._db_path):
            raise CompileDatabaseNotFound(f"Not a directory: {self._db_path}")
        if not os.path.isfile(os.path.join(self._db_path, "compile_commands.json")):
            raise CompileDatabaseNotFound(
                f"compile_commands.json not found in {self._db_path}"
            )
        self._extra_parse_flags = list(extra_parse_flags or [])
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._db: clang.cindex.CompilationDatabase | None = None
        self._reload()

    @property
    def directory(self) -> str:
        return self._db_path

    def _reload(self) -> None:
        path = os.path.join(self._db_path, "compile_commands.json")
        try:
            self._db = clang.cindex.CompilationDatabase.fromDirectory(self._db_path)
        except clang.cindex.CompilationDatabaseError as exc:
            raise CompileDatabaseNotFound(
                f"Failed to load compile_commands.json from {self._db_path}: {exc}"
            ) from exc
        self._mtime = os.path.getmtime(path)

    def _maybe_reload(self) -> None:
        path = os.path.join(self._db_path, "compile_commands.json")
        try:
            current_mtime = os.path.getmtime(path)
        except FileNotFoundError as exc:
            raise CompileDatabaseNotFound(
                f"compile_commands.json disappeared from {self._db_path}"
            ) from exc
        if self._mtime is None or current_mtime > self._mtime:
            self._reload()

    def get(self, file: str) -> CompileEntry:
        """Return parse-ready flags for ``file``. Raises if file not in DB."""
        with self._lock:
            self._maybe_reload()
            assert self._db is not None
            abs_file = os.path.abspath(file)
            # libclang returns None (not an empty iterable) when no commands
            # match — coerce so the comprehension doesn't raise TypeError.
            raw_cmds = self._db.getCompileCommands(abs_file)
            cmds = list(raw_cmds) if raw_cmds is not None else []
            if not cmds:
                raise FileNotInCompileDatabase(
                    f"{abs_file} is not in {self._db_path}/compile_commands.json. "
                    f"Did you regenerate the DB after adding the file?"
                )
            cmd = cmds[0]
            args = list(cmd.arguments)
            flags = _strip_non_parse_args(args, abs_file)
            return CompileEntry(
                file=abs_file,
                directory=cmd.directory,
                flags=tuple(self._extra_parse_flags) + tuple(flags),
            )

    def all_files(self) -> list[str]:
        """Return absolute paths of every file the DB has commands for."""
        with self._lock:
            self._maybe_reload()
            assert self._db is not None
            # An empty `compile_commands.json` (`[]`) makes libclang return None
            # here. Coerce so we report an empty list instead of crashing with
            # a confusing `TypeError: 'NoneType' object is not iterable`.
            raw_cmds = self._db.getAllCompileCommands()
            if raw_cmds is None:
                return []
            return sorted({cmd.filename for cmd in raw_cmds})
