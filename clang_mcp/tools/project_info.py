"""Server self-description: configuration, compile DB shape, parse health.

The "misconfigured server explains itself" tool. Everything here is cheap,
read-only inspection of the live ``ServerContext`` — except the health probe,
which parses one representative TU through the shared cache (a healthy probe
therefore also warms the cache) and reports the diagnostics that
``TUCache._parse`` deliberately never fails on.
"""

from __future__ import annotations

import importlib.metadata
import os

from ..ast_walker import default_max_workers, tu_base_dir
from ..context import ServerContext
from ..errors import ClangMcpError
from .parse_diagnostics import collect_diagnostics


DESCRIPTION = (
    "Describe what this clang-mcp server can see and whether it can parse: "
    "compile-DB path and entry/file counts, detected target triples and "
    "notable defines, libclang setup (library, resource dir, sysroot), server "
    "CWD and env knobs in effect, TU-cache usage, and a health probe that "
    "parses one representative TU and reports its error/fatal diagnostics. "
    "Call this FIRST when results look wrong or empty — it explains what the "
    "server can see: the wrong compile DB, an unparseable project, or a "
    "missing sysroot all show up here before they show up as baffling query "
    "results. Follow up with parse_diagnostics(file) for one file's full "
    "diagnostic list. Takes no parameters."
)


# Target triples/defines are gathered from a bounded prefix of the DB so the
# tool stays fast on kernel-scale databases; a homogeneous build (the common
# case) reveals its triple in entry one.
_ENTRY_SAMPLE_LIMIT = 200
# -D flags reported from the first entry, capped to keep output bounded.
_DEFINE_SAMPLE_LIMIT = 20
_HEALTH_MESSAGE_LIMIT = 3

_ENV_KNOBS = (
    "CLANG_MCP_COMPILE_DB",
    "CLANG_MCP_WORKERS",
    "CLANG_MCP_CACHE_SIZE",
    "LIBCLANG_LIBRARY_PATH",
)


def _scan_entries(ctx: ServerContext, files: list[str]) -> tuple[list, int, int]:
    """Walk every DB file once; return (sampled entries, entry_count, multi).

    ``entry_count`` and the multi-variant count are exact (per-file lookup is
    dict work, cheap even at kernel scale); only the entry list kept for
    target/define sampling is bounded by ``_ENTRY_SAMPLE_LIMIT``.
    """
    entries = []
    entry_count = 0
    multi_variant = 0
    for file in files:
        try:
            entry = ctx.compile_db.get(file)
        except ClangMcpError:
            # A file that vanished between all_files() and get() must not
            # break the overview tool.
            continue
        entry_count += entry.variants
        if entry.variants > 1:
            multi_variant += 1
        if len(entries) < _ENTRY_SAMPLE_LIMIT:
            entries.append(entry)
    return entries, entry_count, multi_variant


def _detect_targets(entries: list) -> list[str]:
    """Distinct --target=/-target values across the sampled entries, DB order."""
    targets: list[str] = []
    for entry in entries:
        flags = entry.flags
        for i, flag in enumerate(flags):
            if flag.startswith("--target="):
                value = flag[len("--target=") :]
            elif flag in ("-target", "--target") and i + 1 < len(flags):
                value = flags[i + 1]
            else:
                continue
            if value and value not in targets:
                targets.append(value)
    return targets


def _sample_defines(entries: list) -> list[str]:
    """-D flags of the first entry (joined-arg and separate-arg forms), capped."""
    if not entries:
        return []
    flags = entries[0].flags
    defines: list[str] = []
    for i, flag in enumerate(flags):
        if flag == "-D" and i + 1 < len(flags):
            defines.append(f"-D{flags[i + 1]}")
        elif flag.startswith("-D") and flag != "-D":
            defines.append(flag)
    return defines[:_DEFINE_SAMPLE_LIMIT]


def _libclang_info(ctx: ServerContext) -> dict:
    env = ctx.libclang_env
    try:
        wheel_version = importlib.metadata.version("libclang")
    except importlib.metadata.PackageNotFoundError:
        wheel_version = None
    return {
        "library_file": env.library_file,
        "resource_dir": env.resource_dir,
        "sysroot": env.sysroot,
        "python_bindings_version": wheel_version,
    }


def _cache_info(ctx: ServerContext) -> dict:
    cache = ctx.tu_cache
    # TUCache exposes no public size; peek under its lock rather than growing
    # its API for a single observability consumer.
    with cache._cache_lock:  # noqa: SLF001
        size = len(cache._cache)  # noqa: SLF001
    return {"size": size, "capacity": cache.max_size}


def _format_probe_message(diag: dict) -> str:
    where = diag["file"] or "<no file>"
    return f"{diag['severity']}: {where}:{diag['line']}:{diag['column']}: {diag['message']}"


def _health_probe(ctx: ServerContext, files: list[str]) -> dict:
    """Parse one representative TU and report what clang thinks of it.

    Never raises: a probe failure is exactly the situation this tool exists to
    explain, so a ClangMcpError becomes a reported parse failure instead.
    """
    if not files:
        return {
            "probed_file": None,
            "parsed": False,
            "error_count": 0,
            "fatal_count": 0,
            "first_messages": [
                "compile database has no entries — nothing can be parsed"
            ],
        }
    probed_file = files[0]
    try:
        cached = ctx.tu_cache.get(probed_file)
    except ClangMcpError as exc:
        return {
            "probed_file": probed_file,
            "parsed": False,
            "error_count": 0,
            "fatal_count": 0,
            "first_messages": [f"{exc.code}: {exc}"],
        }
    with tu_base_dir(cached.entry.directory):
        diags, error_count, fatal_count = collect_diagnostics(cached.tu)
    messages = [
        _format_probe_message(d)
        for d in diags
        if d["severity"] in ("error", "fatal")
    ]
    return {
        "probed_file": probed_file,
        "parsed": True,
        "error_count": error_count,
        "fatal_count": fatal_count,
        "first_messages": messages[:_HEALTH_MESSAGE_LIMIT],
    }


def project_info(ctx: ServerContext) -> dict:
    """Snapshot of server configuration, compile-DB shape, and parse health."""
    files = ctx.compile_db.all_files()
    entries, entry_count, multi_variant = _scan_entries(ctx, files)
    env_in_effect = {k: os.environ[k] for k in _ENV_KNOBS if k in os.environ}
    return {
        "compile_db": {
            "path": os.path.join(ctx.compile_db.directory, "compile_commands.json"),
            "file_count": len(files),
            "entry_count": entry_count,
            "files_with_multiple_commands": multi_variant,
            "sampled_entries": len(entries),
        },
        "targets": {
            "triples": _detect_targets(entries),
            "sample_defines": _sample_defines(entries),
        },
        "libclang": _libclang_info(ctx),
        "server": {
            "cwd": os.getcwd(),
            "workers": default_max_workers(),
            "cache_capacity": ctx.tu_cache.max_size,
            "env": env_in_effect,
        },
        "cache": _cache_info(ctx),
        "health": _health_probe(ctx, files),
    }
