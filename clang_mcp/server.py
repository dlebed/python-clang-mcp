"""MCP stdio server entry point for clang-mcp.

Tool implementations live in ``clang_mcp.tools.*`` as plain functions taking a
``ServerContext`` plus tool-specific parameters. This module is just the wiring:
build the context lazily, register each tool with FastMCP, and translate
``ClangMcpError`` into structured responses.

Run with: ``python -m clang_mcp.server``
"""

from __future__ import annotations

import json
import sys
import threading
from typing import Any

from mcp.server.fastmcp import FastMCP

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

    @_mcp.tool(description=_record_layout.DESCRIPTION)
    def record_layout(type_name: str, in_file: str | None = None) -> dict:
        try:
            return _ok(_record_layout.record_layout(_get_context(), type_name, in_file))
        except ClangMcpError as exc:
            return _error_response(exc)

    @_mcp.tool(description=_expand_macros.DESCRIPTION)
    def expand_macros(file: str, line: int, column: int) -> dict:
        try:
            return _ok(_expand_macros.expand_macros(_get_context(), file, line, column))
        except ClangMcpError as exc:
            return _error_response(exc)

    @_mcp.tool(description=_ast_query.DESCRIPTION)
    def ast_query(
        query: dict,
        scope: str = "project",
        file: str | None = None,
    ) -> dict:
        try:
            return _ok(_ast_query.ast_query(_get_context(), query, scope=scope, file=file))
        except ClangMcpError as exc:
            return _error_response(exc)

    @_mcp.tool(description=_find_call_sites.DESCRIPTION)
    def find_call_sites(
        function_name: str,
        argument_patterns: list | None = None,
        in_file_glob: str | None = None,
    ) -> dict:
        try:
            return _ok(
                _find_call_sites.find_call_sites(
                    _get_context(),
                    function_name,
                    argument_patterns=argument_patterns,
                    in_file_glob=in_file_glob,
                )
            )
        except ClangMcpError as exc:
            return _error_response(exc)

    @_mcp.tool(description=_find_bitfields.DESCRIPTION)
    def find_bitfields(in_file_glob: str | None = None) -> dict:
        try:
            return _ok(
                _find_bitfields.find_bitfields(_get_context(), in_file_glob=in_file_glob)
            )
        except ClangMcpError as exc:
            return _error_response(exc)

    @_mcp.tool(description=_find_attributes.DESCRIPTION)
    def find_attributes(
        attribute_name: str | None = None,
        in_file_glob: str | None = None,
    ) -> dict:
        try:
            return _ok(
                _find_attributes.find_attributes(
                    _get_context(),
                    attribute_name=attribute_name,
                    in_file_glob=in_file_glob,
                )
            )
        except ClangMcpError as exc:
            return _error_response(exc)


def main() -> None:
    _register_tools()
    _mcp.run()


if __name__ == "__main__":
    main()
