"""Record layout introspection for C structs and unions.

Returns size, alignment, packedness, and per-field offset/size/padding/bitfield
metadata. C++ classes-with-bases and virtuals are deferred to phase 2.
"""

from __future__ import annotations

import clang.cindex

import os

from ..ast_walker import Location, canonical_file_path, tu_base_dir, walk_tu
from ..context import ServerContext
from ..errors import AmbiguousType, FileNotInCompileDatabase, TypeNotFound


DESCRIPTION = (
    "Inspect the in-memory layout of a C struct or union: size, alignment, "
    "packing, and per-field offset / size / padding / bitfield-width. "
    "`type_name` accepts a bare tag (\"flags_t\"), a prefixed tag "
    "(\"struct flags_t\" / \"union variant_t\"), or a typedef name that "
    "resolves to a struct/union. Bitfield fields report `bit_offset` "
    "(absolute bits from the start of the struct), `byte_offset` "
    "(= bit_offset // 8), and `bit_offset_in_host` (bits relative to the "
    "naturally-aligned host integer unit the bitfield is allocated in). "
    "Flexible array members report `flexible_array: true` with size 0; fields "
    "whose offset libclang cannot resolve carry `offset_unresolved: true` and "
    "are excluded from padding computation. Optionally pin to `in_file` to "
    "disambiguate when multiple definitions exist — it accepts either a TU "
    "path from the compile DB or the header path where the wanted definition "
    "lives (e.g. taken from an ambiguous_type error's candidate list). "
    "Path semantics: absolute paths are recommended; relative TU paths "
    "resolve against the compile-DB directory, then each entry's `directory` "
    "(JSON Compilation Database spec) — never against the client's CWD."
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


_RECORD_KINDS = (
    clang.cindex.CursorKind.STRUCT_DECL,
    clang.cindex.CursorKind.UNION_DECL,
)


def _strip_tag_prefix(type_name: str) -> str:
    """Accept "struct foo" / "union foo" spellings by stripping the keyword."""
    for prefix in ("struct ", "union "):
        if type_name.startswith(prefix):
            return type_name[len(prefix) :].strip()
    return type_name


def _typedef_record_definition(
    cursor: clang.cindex.Cursor,
) -> clang.cindex.Cursor | None:
    """If ``cursor`` is a typedef whose underlying type is a record, return
    that record's definition cursor (else None)."""
    try:
        underlying = cursor.underlying_typedef_type
        decl = underlying.get_canonical().get_declaration()
    except Exception:
        return None
    if decl is None or decl.kind not in _RECORD_KINDS:
        return None
    defn = decl.get_definition()
    if defn is None and decl.is_definition():
        defn = decl
    return defn


def _location_key(cursor: clang.cindex.Cursor) -> tuple[str, int, int] | None:
    canonical = cursor.canonical or cursor
    cloc = canonical.location
    if cloc.file is None:
        return None
    # canonical_file_path (with the ambient tu_base_dir): kernel-style DBs make
    # libclang report header paths relative to the entry directory — abspath
    # would resolve them against the server CWD and corrupt dedupe/candidates.
    return (canonical_file_path(cloc.file.name), cloc.line, cloc.column)


def _find_record_decl(
    ctx: ServerContext, type_name: str, in_file: str | None
) -> tuple[clang.cindex.Cursor, str]:
    """Locate a struct or union definition by tag or typedef name.

    ``type_name`` may carry a ``struct `` / ``union `` prefix (stripped), and
    typedef names resolve to their underlying record definition when no tag
    matches directly.

    ``in_file`` accepts either a TU path from the compile DB (only that TU is
    searched) or a definition location such as a header path (all TUs are
    searched and candidates are filtered to those *defined* in that file — this
    is how callers recover from ``AmbiguousType`` using the error's candidate
    list, whose entries are usually headers, not TUs).

    Without ``in_file`` we walk every TU in the compile DB and dedupe matches
    by the *canonical* declaration location, so a header-defined type included
    by many TUs collapses to one. If multiple distinct definitions remain,
    raise ``AmbiguousType`` with the candidate locations rather than silently
    picking whichever the compile DB lists first.

    Returns ``(definition_cursor, entry_directory)`` — the directory is the
    compile-DB ``directory`` of the TU the cursor came from, needed to
    canonicalize any further locations read off the cursor (libclang reports
    relative header paths under ``-working-directory``).
    """
    bare_name = _strip_tag_prefix(type_name)

    tu_scoped: str | None = None
    if in_file:
        try:
            ctx.compile_db.get(in_file)
            tu_scoped = in_file
        except FileNotInCompileDatabase:
            # Not a TU — treat it as a definition location filter below.
            tu_scoped = None

    files = [tu_scoped] if tu_scoped else ctx.compile_db.all_files()
    Found = tuple[tuple[str, int, int], clang.cindex.Cursor, str]
    tag_found: list[Found] = []
    typedef_found: list[Found] = []
    tag_keys: set[tuple[str, int, int]] = set()
    typedef_keys: set[tuple[str, int, int]] = set()
    for f in files:
        cached = ctx.tu_cache.get(f)
        with tu_base_dir(cached.entry.directory):
            for cursor in walk_tu(cached.tu):
                if cursor.kind in _RECORD_KINDS:
                    if cursor.spelling != bare_name or not cursor.is_definition():
                        continue
                    key = _location_key(cursor)
                    if key is None or key in tag_keys:
                        continue
                    tag_keys.add(key)
                    tag_found.append((key, cursor, cached.entry.directory))
                elif cursor.kind == clang.cindex.CursorKind.TYPEDEF_DECL:
                    if cursor.spelling != bare_name:
                        continue
                    defn = _typedef_record_definition(cursor)
                    if defn is None:
                        continue
                    key = _location_key(defn)
                    if key is None or key in typedef_keys:
                        continue
                    typedef_keys.add(key)
                    typedef_found.append((key, defn, cached.entry.directory))

    # Prefer direct tag matches; fall back to typedef resolution.
    found = tag_found or typedef_found

    if in_file and tu_scoped is None and found:
        # in_file is a definition location (e.g. header) — keep only
        # candidates actually defined there. Keys are already canonical
        # absolute paths; realpath additionally levels symlink spellings.
        want = os.path.realpath(in_file)
        found = [
            entry for entry in found if os.path.realpath(entry[0][0]) == want
        ]

    if not found:
        where = f" in {in_file}" if in_file else ""
        raise TypeNotFound(
            f"Type {type_name!r}{where} not found as a struct/union definition "
            f"or a typedef of one. Accepted spellings: bare tag name "
            f"(\"flags_t\"), prefixed (\"struct flags_t\"), or a typedef name. "
            f"`in_file` may be a TU path from the compile DB or the header "
            f"where the definition lives. If the type should exist, the TU(s) "
            f"may have failed to resolve headers — run parse_diagnostics on "
            f"the defining TU, or project_info to check compile-DB health."
        )

    if len(found) > 1:
        candidates = [
            {"file": k[0], "line": k[1], "column": k[2]} for k, _, _ in found
        ]
        raise AmbiguousType(
            f"Type {type_name!r} has multiple distinct definitions: "
            f"{candidates}. Pass `in_file` to disambiguate — either a TU path "
            f"or one of the candidate definition files above."
        )

    return found[0][1], found[0][2]


def _is_flexible_array(field: clang.cindex.Cursor) -> bool:
    try:
        return (
            field.type.get_canonical().kind
            == clang.cindex.TypeKind.INCOMPLETEARRAY
        )
    except Exception:
        return False


def _field_size_bits(field: clang.cindex.Cursor) -> int:
    if field.is_bitfield():
        return int(field.get_bitfield_width())
    sz = field.type.get_size()
    if sz < 0:
        return 0
    return int(sz) * 8


def _build_field_dict(field: clang.cindex.Cursor) -> tuple[int | None, dict]:
    """Return (offset_in_bits | None, field_dict) for one field.

    Offset comes from ``Cursor.get_field_offsetof()`` which — unlike
    ``Type.get_offset(name)`` — also works for unnamed bitfields. A negative
    return is a libclang error code: the field is emitted with
    ``offset_unresolved: true`` and a ``None`` offset so callers exclude it
    from padding math instead of fabricating offset 0.
    """
    try:
        offset_bits = int(field.get_field_offsetof())
    except Exception:
        offset_bits = -1
    resolved = offset_bits >= 0

    fd: dict = {
        "name": field.spelling,
        "type": field.type.spelling,
    }
    if not resolved:
        fd["offset_unresolved"] = True

    if field.is_bitfield():
        host_size_bytes = field.type.get_size()
        host_size_bits = host_size_bytes * 8 if host_size_bytes > 0 else 0
        fd["bit_width"] = int(field.get_bitfield_width())
        fd["host_type"] = field.type.spelling
        if resolved:
            fd["bit_offset"] = offset_bits
            fd["byte_offset"] = offset_bits // 8
            fd["bit_offset_in_host"] = (
                offset_bits % host_size_bits if host_size_bits else 0
            )
    elif _is_flexible_array(field):
        fd["flexible_array"] = True
        fd["size"] = 0
        if resolved:
            fd["offset"] = offset_bits // 8
    else:
        fd["size"] = field.type.get_size()
        if resolved:
            fd["offset"] = offset_bits // 8

    return (offset_bits if resolved else None), fd


def record_layout(
    ctx: ServerContext,
    type_name: str,
    in_file: str | None = None,
) -> dict:
    cursor, entry_directory = _find_record_decl(ctx, type_name, in_file)
    record_type = cursor.type
    total_size_bytes = record_type.get_size()
    total_align_bytes = record_type.get_align()

    # Fields in source order (C guarantees non-decreasing offsets for structs;
    # union fields all sit at offset 0).
    entries: list[tuple[int | None, dict, clang.cindex.Cursor]] = []
    for child in cursor.get_children():
        if child.kind == clang.cindex.CursorKind.FIELD_DECL:
            offset_bits, fd = _build_field_dict(child)
            entries.append((offset_bits, fd, child))

    # Padding is computed only across fields with a resolved offset — an
    # unresolved field must not fabricate an overlap at offset 0.
    resolved = sorted(
        (e for e in entries if e[0] is not None), key=lambda t: t[0]
    )
    for i, (off_bits, fd, child) in enumerate(resolved):
        end_bits = off_bits + _field_size_bits(child)
        if i + 1 < len(resolved):
            next_off = resolved[i + 1][0]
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

    kind = (
        "struct"
        if cursor.kind == clang.cindex.CursorKind.STRUCT_DECL
        else "union"
    )

    # tu_base_dir: the definition may live in a header libclang reports with a
    # path relative to its TU's entry directory — canonicalize the location.
    with tu_base_dir(entry_directory):
        location = Location.from_cursor(cursor).to_dict()

    return {
        "name": cursor.spelling,
        "kind": kind,
        "size": total_size_bytes,
        "align": total_align_bytes,
        "packed": _is_packed(cursor),
        "fields": [fd for _, fd, _ in entries],
        "location": location,
    }
