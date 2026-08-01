"""Bitfield audit: every bitfield with host-type, width, offset.

clangd doesn't expose bit width over LSP; this is the only path to a structured
view of register-map / protocol-header layouts.
"""

from __future__ import annotations

import fnmatch

import clang.cindex

from ..ast_walker import (
    Location,
    canonical_file_path,
    files_for_glob,
    tu_base_dir,
    walk_project_files,
    walk_tu,
)
from ..context import ServerContext
from ._paging import (
    EMPTY_RESULT_HINT,
    GLOB_DESCRIPTION,
    PAGING_DESCRIPTION,
    shape_results,
    validate_paging,
)


DESCRIPTION = (
    "List every bitfield in the project (or filtered by `in_file_glob`). "
    "Each result includes the containing struct/union, field name, host type, "
    "bit width, and three offsets: `bit_offset` (absolute bits from the start "
    "of the struct), `byte_offset` (= bit_offset // 8), and "
    "`bit_offset_in_host` (bits relative to the naturally-aligned host "
    "integer unit the bitfield is allocated in). Offsets are -1 when libclang "
    "cannot resolve them. Useful for register / protocol audits. "
    "`in_file_glob` filters result locations and also prefilters parsing: a "
    "glob matching .c TU paths in the compile DB restricts which TUs are "
    "parsed (fast); a header-only glob matches no TU path, so every TU must "
    "be parsed to find header-located results (slow)."
    + GLOB_DESCRIPTION
    + PAGING_DESCRIPTION
)


def _safe_kind_name(cursor: clang.cindex.Cursor) -> str:
    """Cursor kind name that never raises on enum ids missing from the wheel."""
    try:
        return cursor.kind.name
    except Exception:
        try:
            return f"UNKNOWN_KIND_{cursor._kind_id}"
        except Exception:
            return "UNKNOWN_KIND"


def _summarize(r: dict) -> dict:
    return {
        "struct_name": r["struct_name"],
        "field_name": r["field_name"],
        "bit_width": r["bit_width"],
        "file": r["field_location"]["file"],
        "line": r["field_location"]["line"],
    }


def _scan_tu(
    ctx: ServerContext, file: str, in_file_glob: str | None
) -> list[tuple[tuple, dict]]:
    """Collect (dedupe_key, result) pairs for the bitfields in one TU.

    Runs under ``tu_base_dir(entry.directory)`` so glob matching, dedupe keys,
    and reported locations all use canonical absolute paths even when libclang
    reports header paths relative to the entry directory (kernel-style DBs).
    """
    cached = ctx.tu_cache.get(file)
    with tu_base_dir(cached.entry.directory):
        return _scan_cursors(cached.tu, in_file_glob)


def _scan_cursors(
    tu: clang.cindex.TranslationUnit, in_file_glob: str | None
) -> list[tuple[tuple, dict]]:
    out: list[tuple[tuple, dict]] = []
    for cursor in walk_tu(tu):
        if cursor.kind != clang.cindex.CursorKind.FIELD_DECL:
            continue
        try:
            if not cursor.is_bitfield():
                continue
        except Exception:
            continue
        loc = cursor.location
        if loc.file is None:
            continue
        file_path = canonical_file_path(loc.file.name)
        if in_file_glob and not fnmatch.fnmatch(file_path, in_file_glob):
            continue

        key = (file_path, loc.line, loc.column, cursor.spelling)

        parent = cursor.semantic_parent
        host_type = cursor.type.spelling
        bit_width = int(cursor.get_bitfield_width())

        # Cursor.get_field_offsetof() (unlike Type.get_offset(name)) also
        # resolves unnamed bitfields such as `int : 4;`. Negative = libclang
        # error code — surface -1, never a fabricated offset.
        try:
            offset_bits = int(cursor.get_field_offsetof())
        except Exception:
            offset_bits = -1

        host_size_bytes = cursor.type.get_size()
        host_size_bits = host_size_bytes * 8 if host_size_bytes > 0 else 0
        if offset_bits >= 0:
            # byte_offset is the byte where the bitfield itself begins
            # within the struct (consistent with record_layout). The previous
            # formula `offset_bits // host_size_bits * host_size_bytes` only
            # worked when bitfields started at host-integer boundaries —
            # wrong for e.g. `uint8_t pre[5]; uint32_t bf:7;` (packed) where
            # bf starts at byte 5, not byte 4.
            byte_offset = offset_bits // 8
            bit_offset_in_host = (
                offset_bits % host_size_bits if host_size_bits > 0 else -1
            )
        else:
            offset_bits = -1
            byte_offset = -1
            bit_offset_in_host = -1

        out.append(
            (
                key,
                {
                    "struct_name": parent.spelling if parent else "",
                    "struct_kind": _safe_kind_name(parent) if parent else "",
                    "field_name": cursor.spelling,
                    "host_type": host_type,
                    "bit_width": bit_width,
                    "bit_offset": offset_bits,
                    "bit_offset_in_host": bit_offset_in_host,
                    "byte_offset": byte_offset,
                    "struct_location": (
                        Location.from_cursor(parent).to_dict() if parent else None
                    ),
                    "field_location": Location.from_cursor(cursor).to_dict(),
                },
            )
        )
    return out


def find_bitfields(
    ctx: ServerContext,
    in_file_glob: str | None = None,
    max_results: int = 200,
    offset: int = 0,
    response_format: str = "full",
) -> dict:
    validate_paging(max_results, offset, response_format)

    files = files_for_glob(ctx, in_file_glob)
    raw = walk_project_files(ctx, files, lambda f: _scan_tu(ctx, f, in_file_glob))

    # Dedupe by field location AFTER aggregation (a header-located bitfield
    # appears once per including TU), then sort — pagination determinism
    # requires sorted output.
    seen: set[tuple] = set()
    results: list[dict] = []
    for key, r in raw:
        if key in seen:
            continue
        seen.add(key)
        results.append(r)

    results.sort(
        key=lambda r: (
            r["field_location"]["file"] or "",
            r["field_location"]["line"],
            r["field_location"]["column"],
        )
    )
    return shape_results(
        results,
        max_results=max_results,
        offset=offset,
        response_format=response_format,
        summarize=_summarize,
        file_of=lambda r: r["field_location"]["file"],
        empty_hint=EMPTY_RESULT_HINT,
    )
