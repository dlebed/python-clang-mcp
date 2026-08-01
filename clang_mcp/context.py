"""Shared per-server context: configured libclang, compile DB, TU cache.

A single ``ServerContext`` is created at startup and threaded through tool calls.
Tools never construct their own Index or CompileDatabase.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import clang.cindex

from .compile_db import CompileDatabase
from .errors import CompileDatabaseNotFound
from .libclang_setup import LibclangEnv, configure
from .tu_cache import TUCache


@dataclass
class ServerContext:
    libclang_env: LibclangEnv
    compile_db: CompileDatabase
    index: clang.cindex.Index
    tu_cache: TUCache


def _resolve_compile_db_path(explicit: str | None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("CLANG_MCP_COMPILE_DB")
    if env:
        return env
    cwd = os.getcwd()
    if os.path.isfile(os.path.join(cwd, "compile_commands.json")):
        return cwd
    raise CompileDatabaseNotFound(
        "No compile_commands.json found. Set CLANG_MCP_COMPILE_DB to the directory "
        "containing it, or run the server from a directory that has one."
    )


def _warm_up_index(index: clang.cindex.Index) -> None:
    """Synchronously parse one trivial in-memory TU through ``index``.

    libclang lazily initializes CIndexer::ResourcesPath (a plain std::string
    with no lock — llvm/llvm-project#25896) on the first parse, and ctypes
    releases the GIL around clang_parseTranslationUnit, so a cold-start thread
    fan-out (e.g. ``walk_project``) races on that init and corrupts the heap
    (observed: SIGTRAP process death, spurious ParseFailed storms). Paying one
    cheap parse here, before any threads exist, makes every later first-parse
    a read of already-initialized state. Best-effort: a warm-up failure must
    never kill context build — the parse lock in ``tu_cache`` still guards us.
    """
    try:
        index.parse(
            "clang_mcp_warmup.c",
            args=[],
            unsaved_files=[("clang_mcp_warmup.c", "int _clang_mcp_warmup;")],
        )
    except Exception:
        pass


def build_context(compile_db_dir: str | None = None) -> ServerContext:
    libclang_env = configure()
    db_dir = _resolve_compile_db_path(compile_db_dir)
    compile_db = CompileDatabase(
        db_dir, extra_parse_flags=libclang_env.extra_parse_flags()
    )
    index = clang.cindex.Index.create()
    tu_cache = TUCache(db=compile_db, index=index)
    _warm_up_index(index)
    return ServerContext(
        libclang_env=libclang_env,
        compile_db=compile_db,
        index=index,
        tu_cache=tu_cache,
    )
