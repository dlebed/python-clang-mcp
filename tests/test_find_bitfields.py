"""Tests for clang_mcp.tools.find_bitfields."""

from __future__ import annotations

from clang_mcp.tools.find_bitfields import find_bitfields


def test_finds_all_flags_t_bitfields(ctx):
    results = find_bitfields(ctx, in_file_glob="*/c_project/*")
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


def test_packed_bitfield_byte_offset_regression(ctx):
    """Regression for the C1 review finding: a bitfield whose byte position
    isn't aligned to its host-integer width must report the correct
    byte_offset, not the host-integer-aligned one.
    """
    results = find_bitfields(ctx, in_file_glob="*/c_project/*")
    bf = next((r for r in results if r["struct_name"] == "packed_bf_t"), None)
    assert bf is not None, "packed_bf_t bitfield missing from results"
    # In packed_bf_t, `bf` follows a 5-byte uint8_t array, so it starts at byte 5.
    assert bf["byte_offset"] == 5
    assert bf["bit_width"] == 7
    assert bf["host_type"] == "uint32_t"


def test_glob_excludes_everything_returns_empty(ctx):
    results = find_bitfields(ctx, in_file_glob="*/__nonexistent__/*")
    assert results == []
