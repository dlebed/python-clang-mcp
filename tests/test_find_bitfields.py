"""Tests for clang_mcp.tools.find_bitfields."""

from __future__ import annotations

from clang_mcp.tools.find_bitfields import find_bitfields


def results_of(data: dict) -> list[dict]:
    """Unwrap the paginated {results, total_matches, has_more, offset} envelope."""
    assert data["total_matches"] >= len(data["results"])
    return data["results"]


def test_finds_all_flags_t_bitfields(ctx):
    results = results_of(find_bitfields(ctx, in_file_glob="*/c_project/*"))
    flags_results = [r for r in results if r["struct_name"] == "flags_t"]
    by_field = {r["field_name"]: r for r in flags_results}
    # flags_t has four bitfields, all uint32_t.
    assert set(by_field) == {"enabled", "mode", "reserved", "value"}
    for r in flags_results:
        assert r["host_type"] == "uint32_t"

    # bit_offset_in_host = offset within the host integer.
    assert by_field["enabled"]["bit_width"] == 1
    assert by_field["enabled"]["bit_offset_in_host"] == 0
    assert by_field["mode"]["bit_width"] == 3
    assert by_field["mode"]["bit_offset_in_host"] == 1
    assert by_field["reserved"]["bit_width"] == 4
    assert by_field["reserved"]["bit_offset_in_host"] == 4
    assert by_field["value"]["bit_width"] == 24
    assert by_field["value"]["bit_offset_in_host"] == 8

    # byte_offset is where the bitfield itself starts in the struct.
    # The first three sit in the first byte; `value` spans bits 8..31, so it
    # starts at byte 1.
    assert by_field["enabled"]["byte_offset"] == 0
    assert by_field["mode"]["byte_offset"] == 0
    assert by_field["reserved"]["byte_offset"] == 0
    assert by_field["value"]["byte_offset"] == 1

    # bit_offset = absolute bits from the start of the struct.
    assert by_field["enabled"]["bit_offset"] == 0
    assert by_field["mode"]["bit_offset"] == 1
    assert by_field["reserved"]["bit_offset"] == 4
    assert by_field["value"]["bit_offset"] == 8


def test_unnamed_bitfield_offsets(ctx):
    """Unnamed bitfields (`int : 4;`) must resolve real offsets — the old
    `Type.get_offset(name)` path failed (-5) on the empty spelling.
    Ground truth (clang -fdump-record-layouts, LP64): unnamed @ bits 32-35,
    b @ bits 36-39."""
    results = results_of(find_bitfields(ctx, in_file_glob="*/c_project/*"))
    ub = {r["field_name"]: r for r in results if r["struct_name"] == "unnamed_bf_t"}
    assert set(ub) == {"", "b"}

    unnamed = ub[""]
    assert unnamed["bit_width"] == 4
    assert unnamed["bit_offset"] == 32
    assert unnamed["byte_offset"] == 4
    assert unnamed["bit_offset_in_host"] == 0

    b = ub["b"]
    assert b["bit_width"] == 4
    assert b["bit_offset"] == 36
    assert b["byte_offset"] == 4
    assert b["bit_offset_in_host"] == 4


def test_zero_width_bitfield_offsets(ctx):
    """Zero-width `:0` forces the next bitfield onto a fresh host unit.
    Ground truth (LP64): x @ bits 0-2, zero-width @ bit 8, y @ bits 8-9."""
    results = results_of(find_bitfields(ctx, in_file_glob="*/c_project/*"))
    zw = {r["field_name"]: r for r in results if r["struct_name"] == "zero_width_t"}
    assert set(zw) == {"x", "", "y"}

    assert zw["x"]["bit_width"] == 3
    assert zw["x"]["bit_offset"] == 0

    assert zw[""]["bit_width"] == 0
    assert zw[""]["bit_offset"] == 8

    assert zw["y"]["bit_width"] == 2
    assert zw["y"]["bit_offset"] == 8
    assert zw["y"]["byte_offset"] == 1
    assert zw["y"]["bit_offset_in_host"] == 0


def test_packed_bitfield_byte_offset_regression(ctx):
    """Regression for the C1 review finding: a bitfield whose byte position
    isn't aligned to its host-integer width must report the correct
    byte_offset, not the host-integer-aligned one.
    """
    results = results_of(find_bitfields(ctx, in_file_glob="*/c_project/*"))
    bf = next((r for r in results if r["struct_name"] == "packed_bf_t"), None)
    assert bf is not None, "packed_bf_t bitfield missing from results"
    # In packed_bf_t, `bf` follows a 5-byte uint8_t array, so it starts at byte 5.
    assert bf["byte_offset"] == 5
    assert bf["bit_offset"] == 40
    assert bf["bit_width"] == 7
    assert bf["host_type"] == "uint32_t"


def test_glob_excludes_everything_returns_empty(ctx):
    data = find_bitfields(ctx, in_file_glob="*/__nonexistent__/*")
    assert data["results"] == []
    assert data["total_matches"] == 0
    assert data["has_more"] is False
