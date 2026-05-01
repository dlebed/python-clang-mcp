"""Structured error types for the MCP server.

Tools must raise one of these (or its subclasses) instead of silently degrading.
The server layer translates these into structured MCP responses.
"""

from __future__ import annotations


class ClangMcpError(Exception):
    """Base class for all clang-mcp errors. The MCP server surfaces these to the client."""

    code: str = "clang_mcp_error"

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": str(self)}}


class LibclangNotFound(ClangMcpError):
    code = "libclang_not_found"


class CompileDatabaseNotFound(ClangMcpError):
    code = "compile_database_not_found"


class FileNotInCompileDatabase(ClangMcpError):
    code = "file_not_in_compile_database"


class ParseFailed(ClangMcpError):
    code = "parse_failed"


class TypeNotFound(ClangMcpError):
    code = "type_not_found"


class AmbiguousType(ClangMcpError):
    code = "ambiguous_type"


class InvalidPredicate(ClangMcpError):
    code = "invalid_predicate"
