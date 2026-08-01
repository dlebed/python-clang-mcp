"""Tests for clang_mcp.tools.record_layout."""

from __future__ import annotations

import pytest

from clang_mcp.tools.record_layout import record_layout
from clang_mcp.errors import AmbiguousType, TypeNotFound


def test_padded_struct_layout(ctx):
    layout = record_layout(ctx, "example_t")
    assert layout["kind"] == "struct"
    # uint32_t a; uint8_t b; double c;
    # On every reasonable target: size=16, align=8, b is followed by 3 bytes of padding,
    # double c is at offset 8.
    assert layout["size"] == 16
    assert layout["align"] == 8
    assert not layout["packed"]
    fields = {f["name"]: f for f in layout["fields"]}
    assert fields["a"]["offset"] == 0
    assert fields["a"]["size"] == 4
    assert fields["b"]["offset"] == 4
    assert fields["b"]["size"] == 1
    assert fields["b"].get("padding_after") == 3
    assert fields["c"]["offset"] == 8
    assert fields["c"]["size"] == 8


def test_bitfield_struct_layout(ctx):
    layout = record_layout(ctx, "flags_t")
    # uint32_t enabled : 1, mode : 3, reserved : 4, value : 24 -- packs into one u32.
    assert layout["size"] == 4
    fields = {f["name"]: f for f in layout["fields"]}
    assert fields["enabled"]["bit_width"] == 1
    assert fields["enabled"]["bit_offset_in_host"] == 0
    assert fields["enabled"]["byte_offset"] == 0
    assert fields["mode"]["bit_width"] == 3
    assert fields["mode"]["bit_offset_in_host"] == 1
    assert fields["reserved"]["bit_width"] == 4
    assert fields["value"]["bit_width"] == 24


def test_packed_struct_detection(ctx):
    layout = record_layout(ctx, "packed_t")
    assert layout["packed"] is True
    # u8 + u32 + u16 with no padding when packed.
    assert layout["size"] == 7
    fields = {f["name"]: f for f in layout["fields"]}
    assert fields["tag"]["offset"] == 0
    assert fields["payload"]["offset"] == 1
    assert fields["crc"]["offset"] == 5


def test_aligned_struct(ctx):
    layout = record_layout(ctx, "aligned_t")
    assert layout["align"] == 16
    # Tail padding pads up to the alignment boundary.
    assert layout["size"] == 16


def test_union_layout(ctx):
    layout = record_layout(ctx, "variant_t")
    assert layout["kind"] == "union"
    # All variants share offset 0; size is the largest variant (4 bytes).
    assert layout["size"] == 4
    for f in layout["fields"]:
        assert f["offset"] == 0


def test_unnamed_bitfield_layout(ctx):
    """Regression: `int : 4;` used to be coerced to offset 0, fabricating an
    overlap and corrupting neighbours' padding. Ground truth from
    `clang -fdump-record-layouts` (LP64): a @ bit 0, unnamed @ bits 32-35,
    b @ bits 36-39, sizeof=8, align=4."""
    layout = record_layout(ctx, "unnamed_bf_t")
    assert layout["size"] == 8
    assert layout["align"] == 4
    fields = layout["fields"]
    assert [f["name"] for f in fields] == ["a", "", "b"]
    a, unnamed, b = fields

    assert a["offset"] == 0
    assert a["size"] == 4
    assert "padding_after" not in a and "padding_after_bits" not in a

    assert unnamed["bit_width"] == 4
    assert unnamed["bit_offset"] == 32
    assert unnamed["byte_offset"] == 4
    assert unnamed["bit_offset_in_host"] == 0
    assert "offset_unresolved" not in unnamed

    assert b["bit_width"] == 4
    assert b["bit_offset"] == 36
    assert b["byte_offset"] == 4
    assert b["bit_offset_in_host"] == 4
    # b ends at bit 40; struct is 64 bits → 3 bytes of tail padding.
    assert b.get("padding_after") == 3


def test_zero_width_bitfield_layout(ctx):
    """Ground truth (LP64): x @ bits 0-2, zero-width @ bit 8, y @ bits 8-9,
    sizeof=2, align=1."""
    layout = record_layout(ctx, "zero_width_t")
    assert layout["size"] == 2
    assert layout["align"] == 1
    fields = layout["fields"]
    assert [f["name"] for f in fields] == ["x", "", "y"]
    x, zero, y = fields

    assert x["bit_width"] == 3
    assert x["bit_offset"] == 0
    assert x["byte_offset"] == 0

    assert zero["bit_width"] == 0
    assert zero["bit_offset"] == 8

    assert y["bit_width"] == 2
    assert y["bit_offset"] == 8
    assert y["byte_offset"] == 1
    assert y["bit_offset_in_host"] == 0


def test_flexible_array_member(ctx):
    """A flexible array member must be reported as such — not leak libclang's
    -2 error code as its size."""
    layout = record_layout(ctx, "flex_t")
    assert layout["size"] == 4
    fields = {f["name"]: f for f in layout["fields"]}
    assert fields["len"]["offset"] == 0
    assert fields["len"]["size"] == 4
    data = fields["data"]
    assert data["flexible_array"] is True
    assert data["size"] == 0
    assert data["offset"] == 4


def test_struct_prefix_accepted(ctx):
    """`type_name` may be spelled with a `struct ` / `union ` prefix."""
    plain = record_layout(ctx, "example_t")
    prefixed = record_layout(ctx, "struct example_t")
    assert prefixed == plain

    union_prefixed = record_layout(ctx, "union variant_t")
    assert union_prefixed["kind"] == "union"
    assert union_prefixed["size"] == 4


def test_typedef_name_resolves_to_record(ctx):
    """A typedef of a record must resolve through to the tag's definition."""
    layout = record_layout(ctx, "point_t")
    assert layout["name"] == "point_tag"
    assert layout["kind"] == "struct"
    assert layout["size"] == 8
    fields = {f["name"]: f for f in layout["fields"]}
    assert fields["px"]["offset"] == 0
    assert fields["py"]["offset"] == 4


def test_missing_type_raises(ctx):
    with pytest.raises(TypeNotFound):
        record_layout(ctx, "nonexistent_t")


def test_ambiguous_type_raises_when_in_file_omitted(ctx, fixture_root):
    """Regression for H3: two TUs defining `struct conflict_t` with different
    shapes must produce AmbiguousType, not a silent first-hit."""
    with pytest.raises(AmbiguousType) as exc:
        record_layout(ctx, "conflict_t")
    msg = str(exc.value)
    assert "conflict_a.c" in msg
    assert "conflict_b.c" in msg


def test_ambiguous_type_resolved_by_in_file(ctx, fixture_root):
    """Passing `in_file` disambiguates between conflicting definitions."""
    a_path = str(fixture_root / "src" / "conflict_a.c")
    b_path = str(fixture_root / "src" / "conflict_b.c")
    layout_a = record_layout(ctx, "conflict_t", in_file=a_path)
    layout_b = record_layout(ctx, "conflict_t", in_file=b_path)
    # conflict_a: { int x; }  → 4 bytes
    assert layout_a["size"] == 4
    assert {f["name"] for f in layout_a["fields"]} == {"x"}
    # conflict_b: { double y; double z; }  → 16 bytes
    assert layout_b["size"] == 16
    assert {f["name"] for f in layout_b["fields"]} == {"y", "z"}


def test_header_conflict_raises_ambiguous(ctx):
    """Two headers (each included by one TU) define `struct hconflict_t`
    differently — must raise AmbiguousType listing the header locations."""
    with pytest.raises(AmbiguousType) as exc:
        record_layout(ctx, "hconflict_t")
    msg = str(exc.value)
    assert "hconflict_a.h" in msg
    assert "hconflict_b.h" in msg


def test_header_in_file_resolves_ambiguity(ctx, fixture_root):
    """`in_file` must accept a candidate DEFINITION location (a header path,
    exactly what the AmbiguousType candidate list contains) — not only a TU
    path from the compile DB."""
    a_hdr = str(fixture_root / "include" / "hconflict_a.h")
    b_hdr = str(fixture_root / "include" / "hconflict_b.h")
    layout_a = record_layout(ctx, "hconflict_t", in_file=a_hdr)
    assert layout_a["size"] == 4
    assert {f["name"] for f in layout_a["fields"]} == {"only_a"}
    layout_b = record_layout(ctx, "hconflict_t", in_file=b_hdr)
    assert layout_b["size"] == 16
    assert {f["name"] for f in layout_b["fields"]} == {"wide_a", "wide_b"}
