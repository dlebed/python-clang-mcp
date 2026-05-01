"""Record layout introspection for C structs and unions.

Returns size, alignment, packedness, and per-field offset/size/padding/bitfield
metadata. C++ classes-with-bases and virtuals are deferred to phase 2.
"""

from __future__ import annotations

import clang.cindex

import os

from ..ast_walker import Location, walk_tu
from ..context import ServerContext
from ..errors import AmbiguousType, TypeNotFound


DESCRIPTION = (
    "Inspect the in-memory layout of a C struct or union: size, alignment, "
    "packing, and per-field offset / size / padding / bitfield-width. "
    "Pass `type_name` (e.g. \"flags_t\"); optionally pin to `in_file` to "
    "disambiguate when multiple TUs declare the same name."
)


def _is_packed(cursor: clang.cindex.Cursor) -> bool:
    for child in cursor.get_children():
        # libclang exposes packed via PACKED_ATTR cursor kind on most versions.
        if child.kind.name == "PACKED_ATTR":
            return True
        # Some toolchains surface attributes through ANNOTATE_ATTR with spelling="packed".
        if child.kind.name == "ANNOTATE_ATTR" and child.spelling == "packed":
            return True
    return False


def _find_record_decl(
    ctx: ServerContext, type_name: str, in_file: str | None
) -> clang.cindex.Cursor:
    """Locate a struct or union definition by tag name.

    When ``in_file`` is given, only that TU is searched. Otherwise we walk
    every TU in the compile DB and dedupe matches by the *canonical*
    declaration location, so a header-defined type included by many TUs
    collapses to one.

    If multiple distinct definitions exist (different files / different
    canonical locations) and the caller hasn't disambiguated, raise
    ``AmbiguousType`` with the candidate locations rather than silently
    picking whichever the compile DB lists first.
    """
    files = [in_file] if in_file else ctx.compile_db.all_files()
    found: list[tuple[tuple[str, int, int], clang.cindex.Cursor]] = []
    seen_keys: set[tuple[str, int, int]] = set()
    for f in files:
        cached = ctx.tu_cache.get(f)
        for cursor in walk_tu(cached.tu):
            if cursor.kind not in (
                clang.cindex.CursorKind.STRUCT_DECL,
                clang.cindex.CursorKind.UNION_DECL,
            ):
                continue
            if cursor.spelling != type_name or not cursor.is_definition():
                continue
            canonical = cursor.canonical or cursor
            cloc = canonical.location
            if cloc.file is None:
                continue
            key = (os.path.abspath(cloc.file.name), cloc.line, cloc.column)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            found.append((key, cursor))

    if not found:
        where = f" in {in_file}" if in_file else ""
        raise TypeNotFound(
            f"Type {type_name!r}{where} not found as a struct or union definition. "
            f"Did you mean a typedef? Pass the underlying tag name."
        )

    if len(found) > 1 and not in_file:
        candidates = [
            {"file": k[0], "line": k[1], "column": k[2]} for k, _ in found
        ]
        raise AmbiguousType(
            f"Type {type_name!r} has multiple distinct definitions: "
            f"{candidates}. Pass `in_file` to disambiguate."
        )

    return found[0][1]


def _field_size_bits(field: clang.cindex.Cursor) -> int:
    if field.is_bitfield():
        return int(field.get_bitfield_width())
    sz = field.type.get_size()
    if sz < 0:
        return 0
    return int(sz) * 8


def _build_field_dict(
    record_type: clang.cindex.Type,
    field: clang.cindex.Cursor,
) -> tuple[int, dict]:
    """Return (offset_in_bits, field_dict) for one field."""
    offset_bits = record_type.get_offset(field.spelling)
    if offset_bits < 0:
        # libclang couldn't resolve (anonymous bitfield padding etc.). Skip cleanly.
        offset_bits = 0
    fd: dict = {
        "name": field.spelling,
        "type": field.type.spelling,
    }
    if field.is_bitfield():
        bit_width = int(field.get_bitfield_width())
        host_size_bits = field.type.get_size() * 8 if field.type.get_size() > 0 else 0
        fd["bit_width"] = bit_width
        fd["bit_offset_in_host"] = offset_bits % host_size_bits if host_size_bits else 0
        fd["byte_offset"] = offset_bits // 8
        fd["host_type"] = field.type.spelling
    else:
        fd["offset"] = offset_bits // 8
        fd["size"] = field.type.get_size()
    return offset_bits, fd


def record_layout(
    ctx: ServerContext,
    type_name: str,
    in_file: str | None = None,
) -> dict:
    cursor = _find_record_decl(ctx, type_name, in_file)
    record_type = cursor.type
    total_size_bytes = record_type.get_size()
    total_align_bytes = record_type.get_align()

    fields_with_offsets: list[tuple[int, dict, clang.cindex.Cursor]] = []
    for child in cursor.get_children():
        if child.kind == clang.cindex.CursorKind.FIELD_DECL:
            offset_bits, fd = _build_field_dict(record_type, child)
            fields_with_offsets.append((offset_bits, fd, child))

    # Sort by offset to compute padding between consecutive fields.
    fields_with_offsets.sort(key=lambda t: t[0])

    out_fields: list[dict] = []
    for i, (off_bits, fd, child) in enumerate(fields_with_offsets):
        end_bits = off_bits + _field_size_bits(child)
        if i + 1 < len(fields_with_offsets):
            next_off = fields_with_offsets[i + 1][0]
        else:
            next_off = max(total_size_bytes, 0) * 8
        gap_bits = next_off - end_bits
        # For unions, fields overlap so gap can be negative — clamp to 0.
        gap_bits = max(gap_bits, 0)
        if gap_bits == 0:
            pass
        elif gap_bits % 8 == 0:
            fd["padding_after"] = gap_bits // 8
        else:
            fd["padding_after_bits"] = gap_bits
        out_fields.append(fd)

    kind = (
        "struct"
        if cursor.kind == clang.cindex.CursorKind.STRUCT_DECL
        else "union"
    )

    return {
        "name": cursor.spelling,
        "kind": kind,
        "size": total_size_bytes,
        "align": total_align_bytes,
        "packed": _is_packed(cursor),
        "fields": out_fields,
        "location": Location.from_cursor(cursor).to_dict(),
    }
