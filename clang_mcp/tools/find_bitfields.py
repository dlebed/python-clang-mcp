"""Bitfield audit: every bitfield with host-type, width, offset.

clangd doesn't expose bit width over LSP; this is the only path to a structured
view of register-map / protocol-header layouts.
"""

from __future__ import annotations

import fnmatch
import os

import clang.cindex

from ..ast_walker import Location, walk_tu
from ..context import ServerContext


DESCRIPTION = (
    "List every bitfield in the project (or filtered by `in_file_glob`). "
    "Each result includes the containing struct/union, field name, host type, "
    "bit width, bit offset within the host integer, byte offset within the "
    "struct, and source locations. Useful for register / protocol audits."
)


def find_bitfields(
    ctx: ServerContext,
    in_file_glob: str | None = None,
) -> list[dict]:
    files = ctx.compile_db.all_files()
    seen: set[tuple] = set()
    results: list[dict] = []

    for f in files:
        cached = ctx.tu_cache.get(f)
        for cursor in walk_tu(cached.tu):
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
            file_path = loc.file.name
            if in_file_glob and not fnmatch.fnmatch(file_path, in_file_glob):
                continue

            abs_file = os.path.abspath(file_path)
            key = (abs_file, loc.line, loc.column, cursor.spelling)
            if key in seen:
                continue
            seen.add(key)

            parent = cursor.semantic_parent
            host_type = cursor.type.spelling
            bit_width = int(cursor.get_bitfield_width())

            offset_bits = -1
            if parent is not None:
                try:
                    offset_bits = parent.type.get_offset(cursor.spelling)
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
                byte_offset = -1
                bit_offset_in_host = -1

            results.append(
                {
                    "struct_name": parent.spelling if parent else "",
                    "struct_kind": parent.kind.name if parent else "",
                    "field_name": cursor.spelling,
                    "host_type": host_type,
                    "bit_width": bit_width,
                    "bit_offset_in_host": bit_offset_in_host,
                    "byte_offset": byte_offset,
                    "struct_location": (
                        Location.from_cursor(parent).to_dict() if parent else None
                    ),
                    "field_location": Location.from_cursor(cursor).to_dict(),
                }
            )

    results.sort(
        key=lambda r: (
            r["field_location"]["file"] or "",
            r["field_location"]["line"],
            r["field_location"]["column"],
        )
    )
    return results
