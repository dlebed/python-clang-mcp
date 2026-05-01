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
