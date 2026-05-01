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


def build_context(compile_db_dir: str | None = None) -> ServerContext:
    libclang_env = configure()
    db_dir = _resolve_compile_db_path(compile_db_dir)
    compile_db = CompileDatabase(
        db_dir, extra_parse_flags=libclang_env.extra_parse_flags()
    )
    index = clang.cindex.Index.create()
    tu_cache = TUCache(db=compile_db, index=index)
    return ServerContext(
        libclang_env=libclang_env,
        compile_db=compile_db,
        index=index,
        tu_cache=tu_cache,
    )
