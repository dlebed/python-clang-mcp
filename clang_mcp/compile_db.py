"""Locate and read ``compile_commands.json`` for a project.

The DB is the source of truth for how each file should be parsed. We hot-reload
it when its (mtime, size) changes so users can rebuild without restarting the
server.

Path semantics follow the JSON Compilation Database spec: relative ``file``
spellings and relative source paths inside ``command`` resolve against each
entry's ``directory`` — never against the server's CWD. To make relative
``-I``/``-include`` flags resolve the same way at parse time, every entry's
flags get ``-working-directory={directory}`` appended.
"""

from __future__ import annotations

import difflib
import os
import threading
from dataclasses import dataclass

import clang.cindex

from .errors import CompileDatabaseNotFound, FileNotInCompileDatabase


_NON_PARSE_FLAGS = {"-c", "-MD", "-MMD"}
# Flags whose *next* argument is output-only and must be dropped with them.
_NON_PARSE_FLAGS_WITH_ARG = {"-o", "-MF", "-MT", "-MQ", "--output"}


@dataclass(frozen=True)
class CompileEntry:
    """One file's parse-ready compile flags, sourced from compile_commands.json."""

    file: str
    directory: str
    flags: tuple[str, ...]
    # How many compile commands the DB listed for this file. When > 1 we
    # deterministically use the first; project_info can surface the rest.
    variants: int = 1

    def hash_key(self) -> str:
        return f"{self.directory}|{'|'.join(self.flags)}"


@dataclass(frozen=True)
class _RawCommand:
    """A compile command copied out of libclang so it outlives DB reloads."""

    directory: str
    filename: str
    arguments: tuple[str, ...]


def _resolve_against(path: str, directory: str) -> str:
    """Canonical absolute path: relative spellings join the entry directory."""
    if not os.path.isabs(path):
        path = os.path.join(directory, path)
    return os.path.realpath(path)


def _strip_non_parse_args(args: list[str], source_file: str, directory: str) -> list[str]:
    """Drop the compiler executable, the source file, and link/output-only flags.

    The source file is matched by realpath after joining candidates with the
    entry ``directory`` — kernel-style DBs list an absolute ``file`` but spell
    the source relatively inside ``command``, so string equality never matches.
    """
    if not args:
        return []
    source_real = _resolve_against(source_file, directory)
    out: list[str] = []
    skip_next = False
    for i, arg in enumerate(args):
        if i == 0:
            # compiler executable
            continue
        if skip_next:
            skip_next = False
            continue
        if arg in _NON_PARSE_FLAGS_WITH_ARG:
            skip_next = True
            continue
        if arg.startswith("-o=") or arg.startswith("--output="):
            continue
        if arg in _NON_PARSE_FLAGS:
            continue
        if not arg.startswith("-") and _resolve_against(arg, directory) == source_real:
            # the source file itself, however it is spelled
            continue
        out.append(arg)
    return out


class CompileDatabase:
    """Wraps ``clang.cindex.CompilationDatabase`` with (mtime, size) hot reload.

    A single instance is shared across the server; ``get(file)`` is thread-safe.
    Lookups go through an index keyed on canonical realpaths so any spelling of
    a file (absolute, DB-dir-relative, entry-directory-relative) resolves.
    """

    def __init__(self, db_path: str, extra_parse_flags: list[str] | None = None) -> None:
        self._db_path = os.path.abspath(db_path)
        if not os.path.isdir(self._db_path):
            raise CompileDatabaseNotFound(
                f"Compile DB path is not a directory: {self._db_path}. Point "
                f"CLANG_MCP_COMPILE_DB at the directory that contains "
                f"compile_commands.json (not at the file itself)."
            )
        if not os.path.isfile(os.path.join(self._db_path, "compile_commands.json")):
            raise CompileDatabaseNotFound(
                f"compile_commands.json not found in {self._db_path}. "
                f"Generate one (CMake: -DCMAKE_EXPORT_COMPILE_COMMANDS=ON; "
                f"Make: `bear -- make`; kernel-style trees: "
                f"scripts/gen_compile_commands.py) or set CLANG_MCP_COMPILE_DB "
                f"to the directory that has it."
            )
        self._extra_parse_flags = list(extra_parse_flags or [])
        self._lock = threading.Lock()
        self._stat: tuple[int, int] | None = None  # (mtime_ns, size)
        self._db: clang.cindex.CompilationDatabase | None = None
        # realpath -> commands in DB order (first = the one we parse with).
        self._index: dict[str, list[_RawCommand]] = {}
        # Distinct entry directories, in DB order — used to resolve
        # entry-directory-relative lookups.
        self._directories: tuple[str, ...] = ()
        self._reload()

    @property
    def directory(self) -> str:
        return self._db_path

    def _reload(self) -> None:
        path = os.path.join(self._db_path, "compile_commands.json")
        # Stat BEFORE loading: if the file is rewritten while libclang reads
        # it, the stored stat is stale and the next call reloads again —
        # never the other way around.
        try:
            st = os.stat(path)
        except FileNotFoundError as exc:
            raise CompileDatabaseNotFound(
                f"compile_commands.json disappeared from {self._db_path} "
                f"(deleted after the server loaded it — likely a clean/rebuild "
                f"in progress). Regenerate it and retry; the server hot-reloads "
                f"without a restart."
            ) from exc
        try:
            self._db = clang.cindex.CompilationDatabase.fromDirectory(self._db_path)
        except clang.cindex.CompilationDatabaseError as exc:
            raise CompileDatabaseNotFound(
                f"Failed to load compile_commands.json from {self._db_path}: "
                f"{exc}. The file is likely malformed JSON (e.g. a partial "
                f"write during a rebuild) — regenerate it and retry; the "
                f"server hot-reloads without a restart."
            ) from exc
        self._index = {}
        directories: list[str] = []
        # An empty `compile_commands.json` (`[]`) makes libclang return None
        # here. Coerce so we build an empty index instead of crashing with a
        # confusing `TypeError: 'NoneType' object is not iterable`.
        raw_cmds = self._db.getAllCompileCommands()
        for cmd in raw_cmds or []:
            raw = _RawCommand(
                directory=cmd.directory,
                filename=cmd.filename,
                arguments=tuple(cmd.arguments),
            )
            real = _resolve_against(raw.filename, raw.directory)
            self._index.setdefault(real, []).append(raw)
            if raw.directory not in directories:
                directories.append(raw.directory)
        self._directories = tuple(directories)
        self._stat = (st.st_mtime_ns, st.st_size)

    def _maybe_reload(self) -> None:
        path = os.path.join(self._db_path, "compile_commands.json")
        try:
            st = os.stat(path)
        except FileNotFoundError as exc:
            raise CompileDatabaseNotFound(
                f"compile_commands.json disappeared from {self._db_path} "
                f"(deleted after the server loaded it — likely a clean/rebuild "
                f"in progress). Regenerate it and retry; the server hot-reloads "
                f"without a restart."
            ) from exc
        # `!=` (not `>`): catches same-second rewrites via size and
        # backwards mtime changes (e.g. build systems restoring a file).
        if self._stat is None or (st.st_mtime_ns, st.st_size) != self._stat:
            self._reload()

    def _lookup(self, file: str) -> list[_RawCommand] | None:
        """Resolve any accepted spelling of ``file`` to its DB commands."""
        candidates: list[str] = []
        if os.path.isabs(file):
            candidates.append(file)
        else:
            # Spec order: DB-dir-relative, then entry-directory-relative.
            candidates.append(os.path.join(self._db_path, file))
            candidates.extend(os.path.join(d, file) for d in self._directories)
            # Last resort: relative to the server's CWD.
            candidates.append(os.path.abspath(file))
        for cand in candidates:
            cmds = self._index.get(os.path.realpath(cand))
            if cmds:
                return cmds
        return None

    def _close_matches(self, file: str) -> list[str]:
        """Up to 5 DB files whose basename is close to ``file``'s basename."""
        wanted = os.path.basename(file)
        by_basename: dict[str, list[str]] = {}
        for f in sorted(self._index):
            by_basename.setdefault(os.path.basename(f), []).append(f)
        close = difflib.get_close_matches(wanted, by_basename, n=5, cutoff=0.6)
        matches = [f for name in close for f in by_basename[name]]
        return matches[:5]

    def get(self, file: str) -> CompileEntry:
        """Return parse-ready flags for ``file``. Raises if file not in DB."""
        with self._lock:
            self._maybe_reload()
            cmds = self._lookup(file)
            if not cmds:
                matches = self._close_matches(file)
                hint = (
                    f" Close matches in the DB: {', '.join(matches)}." if matches else ""
                )
                raise FileNotInCompileDatabase(
                    f"{file} is not in {self._db_path}/compile_commands.json.{hint} "
                    f"Call project_info to inspect the compile DB, or regenerate "
                    f"the DB if the file was added recently."
                )
            cmd = cmds[0]
            flags = _strip_non_parse_args(list(cmd.arguments), cmd.filename, cmd.directory)
            # Make relative -I/-include/... resolve against the entry's
            # directory (spec behavior) regardless of the server's CWD.
            flags.append(f"-working-directory={cmd.directory}")
            return CompileEntry(
                file=_resolve_against(cmd.filename, cmd.directory),
                directory=cmd.directory,
                flags=tuple(self._extra_parse_flags) + tuple(flags),
                variants=len(cmds),
            )

    def all_files(self) -> list[str]:
        """Return canonical (realpath) absolute paths of every file in the DB, deduped."""
        with self._lock:
            self._maybe_reload()
            return sorted(self._index)
