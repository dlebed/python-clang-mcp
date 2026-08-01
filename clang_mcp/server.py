"""MCP stdio server entry point for clang-mcp.

Tool implementations live in ``clang_mcp.tools.*`` as plain functions taking a
``ServerContext`` plus tool-specific parameters. This module is just the wiring:
build the context lazily, register each tool with FastMCP, and translate
``ClangMcpError`` into structured responses.

The tool wrappers are ``async`` and run the (synchronous, libclang-bound) tool
bodies in a worker thread via ``anyio.to_thread.run_sync``. FastMCP 1.x runs
sync tools inline on the event loop, so a long project walk would otherwise
block ping and cancellation processing entirely. The thread hop also lets a
client cancel land while a walk is in flight, and progress notifications flow
out via ``Context.report_progress``.

Run with: ``python -m clang_mcp.server``
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import anyio
import anyio.from_thread
import anyio.to_thread

from mcp.server.fastmcp import Context, FastMCP

from .ast_walker import WalkAborted, WalkControl, walk_control
from .context import ServerContext, build_context
from .errors import ClangMcpError


_mcp = FastMCP("clang-mcp")
_ctx_lock = threading.Lock()
_ctx: ServerContext | None = None


def _get_context() -> ServerContext:
    """Build the shared context on first use; reuse afterwards.

    Lazy so that import-time failures don't kill the server before MCP can ack
    the handshake; a missing compile_commands.json should surface as a tool-call
    error, not a server-init crash.
    """
    global _ctx
    if _ctx is not None:
        return _ctx
    with _ctx_lock:
        if _ctx is None:
            _ctx = build_context()
        return _ctx


def _error_response(exc: ClangMcpError) -> dict[str, Any]:
    return {"ok": False, **exc.to_dict()}


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


# ---------------------------------------------------------------------------
# Async plumbing — thread offload, cancellation, progress
# ---------------------------------------------------------------------------

_PROGRESS_INTERVAL_S = 1.0


class _ProgressReporter:
    """Bridge from thread-side walk progress to ``Context.report_progress``.

    Called from the worker thread as ``progress_cb(files_done, files_total)``;
    hops back onto the event loop via ``anyio.from_thread.run``. Reports are
    throttled to roughly one per second (the final ``done == total`` report
    always goes out) and are strictly best-effort: any failure to deliver a
    notification — no progress token, closed session, cancelled request — is
    swallowed so progress can never fail a tool.
    """

    def __init__(self, mcp_ctx: Context | None) -> None:
        self._mcp_ctx = mcp_ctx
        self._last = 0.0

    def __call__(self, done: int, total: int) -> None:
        if self._mcp_ctx is None:
            return
        now = time.monotonic()
        if done < total and now - self._last < _PROGRESS_INTERVAL_S:
            return
        self._last = now
        try:
            anyio.from_thread.run(
                self._mcp_ctx.report_progress, float(done), float(total)
            )
        except BaseException:  # noqa: BLE001 — includes loop-side cancellation
            pass


async def _run_tool(mcp_ctx: Context | None, body: Callable[[], Any]) -> dict[str, Any]:
    """Run a sync tool body in a worker thread with cancel + progress wiring.

    Cancellation: a client cancel reaches us as anyio cancellation while we
    await the thread. ``abandon_on_cancel=True`` lets the await actually be
    interrupted (with the default ``False`` the await is shielded until the
    thread finishes, i.e. the whole walk would run to completion first); the
    ``cancel_event`` we set on the way out is what makes the abandoned thread
    stop parsing — walk loops poll it between TUs and every few cursors, so
    the thread winds down promptly instead of leaking a running walk.
    """
    cancel_event = threading.Event()
    control = WalkControl(
        should_abort=cancel_event.is_set,
        progress_cb=_ProgressReporter(mcp_ctx),
    )

    def worker() -> dict[str, Any]:
        try:
            with walk_control(control):
                return _ok(body())
        except ClangMcpError as exc:
            return _error_response(exc)
        except WalkAborted:
            # Only reachable after the request was cancelled; the thread was
            # abandoned and this result is discarded. Return a dict rather
            # than raising into the abandoned thread.
            return {"ok": False, "error": {"code": "cancelled", "message": "cancelled"}}

    try:
        return await anyio.to_thread.run_sync(worker, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        cancel_event.set()
        raise


# ---------------------------------------------------------------------------
# Tool registrations — each is a thin wrapper over clang_mcp.tools.*
# ---------------------------------------------------------------------------

# Tools are registered via _register_tools() so that pytest can import the
# module without spinning up the MCP runtime.


def _register_tools() -> None:
    from .tools import record_layout as _record_layout  # noqa: WPS433
    from .tools import expand_macros as _expand_macros  # noqa: WPS433
    from .tools import ast_query as _ast_query  # noqa: WPS433
    from .tools import find_call_sites as _find_call_sites  # noqa: WPS433
    from .tools import find_bitfields as _find_bitfields  # noqa: WPS433
    from .tools import find_attributes as _find_attributes  # noqa: WPS433
    from .tools import project_info as _project_info  # noqa: WPS433
    from .tools import parse_diagnostics as _parse_diagnostics  # noqa: WPS433

    @_mcp.tool(description=_record_layout.DESCRIPTION)
    async def record_layout(
        type_name: str,
        in_file: str | None = None,
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _record_layout.record_layout(_get_context(), type_name, in_file),
        )

    @_mcp.tool(description=_expand_macros.DESCRIPTION)
    async def expand_macros(
        file: str,
        line: int,
        column: int,
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _expand_macros.expand_macros(_get_context(), file, line, column),
        )

    @_mcp.tool(description=_ast_query.DESCRIPTION)
    async def ast_query(
        query: dict,
        scope: str = "project",
        file: str | None = None,
        max_results: int = 200,
        offset: int = 0,
        response_format: str = "full",
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _ast_query.ast_query(
                _get_context(),
                query,
                scope=scope,
                file=file,
                max_results=max_results,
                offset=offset,
                response_format=response_format,
            ),
        )

    @_mcp.tool(description=_find_call_sites.DESCRIPTION)
    async def find_call_sites(
        function_name: str,
        argument_patterns: list | None = None,
        in_file_glob: str | None = None,
        max_results: int = 200,
        offset: int = 0,
        response_format: str = "full",
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _find_call_sites.find_call_sites(
                _get_context(),
                function_name,
                argument_patterns=argument_patterns,
                in_file_glob=in_file_glob,
                max_results=max_results,
                offset=offset,
                response_format=response_format,
            ),
        )

    @_mcp.tool(description=_find_bitfields.DESCRIPTION)
    async def find_bitfields(
        in_file_glob: str | None = None,
        max_results: int = 200,
        offset: int = 0,
        response_format: str = "full",
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _find_bitfields.find_bitfields(
                _get_context(),
                in_file_glob=in_file_glob,
                max_results=max_results,
                offset=offset,
                response_format=response_format,
            ),
        )

    @_mcp.tool(description=_find_attributes.DESCRIPTION)
    async def find_attributes(
        attribute_name: str | None = None,
        in_file_glob: str | None = None,
        max_results: int = 200,
        offset: int = 0,
        response_format: str = "full",
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _find_attributes.find_attributes(
                _get_context(),
                attribute_name=attribute_name,
                in_file_glob=in_file_glob,
                max_results=max_results,
                offset=offset,
                response_format=response_format,
            ),
        )

    @_mcp.tool(description=_project_info.DESCRIPTION)
    async def project_info(ctx: Context | None = None) -> dict:
        return await _run_tool(
            ctx,
            lambda: _project_info.project_info(_get_context()),
        )

    @_mcp.tool(description=_parse_diagnostics.DESCRIPTION)
    async def parse_diagnostics(
        file: str,
        ctx: Context | None = None,
    ) -> dict:
        return await _run_tool(
            ctx,
            lambda: _parse_diagnostics.parse_diagnostics(_get_context(), file),
        )


def main() -> None:
    _register_tools()
    _mcp.run()


if __name__ == "__main__":
    main()
