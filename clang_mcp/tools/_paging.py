"""Shared pagination / response-format shaping for the list-returning tools.

``ast_query``, ``find_call_sites``, ``find_bitfields`` and ``find_attributes``
can produce unbounded output (a kernel-scale survey is tens of MB), while MCP
clients cap tool output around ~25k tokens. Every list tool therefore bounds
its response: ``max_results``/``offset`` page through matches, and
``response_format`` trades detail for size. ``total_matches`` is always
computed on the *full* match list, before slicing, so pagination math stays
correct across pages.
"""

from __future__ import annotations

from typing import Callable

from ..errors import InvalidPredicate


RESPONSE_FORMATS = ("full", "summary", "count_by_file")

# Added to the response envelope when a project-scope query matches nothing:
# zero matches is indistinguishable from "the TUs never parsed usably", so
# point the caller at the observability tools instead of letting them trust
# a silently-broken DB.
EMPTY_RESULT_HINT = (
    "0 matches can also mean the TU(s) failed to resolve headers - run "
    "parse_diagnostics on a relevant file or project_info to check DB health"
)

# Shared DESCRIPTION fragment for tools taking `in_file_glob`.
GLOB_DESCRIPTION = (
    " Glob semantics: `in_file_glob` is an fnmatch pattern tested against "
    "ABSOLUTE file paths — `*/drivers/serial/*` works, but a relative-looking "
    "pattern like `drivers/*.c` matches nothing (anchor it as "
    "`*/drivers/*.c`)."
)

# Shared DESCRIPTION tail appended by each list tool.
PAGING_DESCRIPTION = (
    " Output is bounded: `max_results` (default 200 — keeps responses within "
    "MCP client output caps) and `offset` page through the sorted match list. "
    "The response is {results, total_matches, has_more, offset}; "
    "total_matches counts all matches, results holds only the requested "
    "page. `response_format` selects detail: \"full\" (default, complete "
    "records), \"summary\" (minimal per-match dict: kind/name + file + "
    "line), or \"count_by_file\" ({counts: {file: n}, total_matches} — no "
    "results array, pagination params ignored; use it to survey before "
    "drilling in)."
)


def validate_paging(max_results: int, offset: int, response_format: str) -> None:
    """Reject bad paging parameters with a structured error."""
    if response_format not in RESPONSE_FORMATS:
        raise InvalidPredicate(
            f"Unknown response_format: {response_format!r}. "
            f"Must be one of {RESPONSE_FORMATS}."
        )
    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
        raise InvalidPredicate(
            f"max_results must be a positive integer, got {max_results!r}."
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise InvalidPredicate(
            f"offset must be a non-negative integer, got {offset!r}."
        )


def shape_results(
    results: list[dict],
    *,
    max_results: int,
    offset: int,
    response_format: str,
    summarize: Callable[[dict], dict],
    file_of: Callable[[dict], str | None],
    empty_hint: str | None = None,
) -> dict:
    """Shape a full (already sorted) match list into the bounded response.

    ``summarize`` maps one full result to its "summary" form; ``file_of``
    extracts the result's file path for "count_by_file" bucketing.
    ``empty_hint`` (typically ``EMPTY_RESULT_HINT``) is added as ``hint`` when
    the query matched nothing at all — the envelope shape is otherwise
    unchanged.
    """
    total = len(results)
    if response_format == "count_by_file":
        counts: dict[str, int] = {}
        for r in results:
            key = file_of(r) or ""
            counts[key] = counts.get(key, 0) + 1
        out: dict = {"counts": counts, "total_matches": total}
    else:
        page = results[offset : offset + max_results]
        if response_format == "summary":
            page = [summarize(r) for r in page]
        out = {
            "results": page,
            "total_matches": total,
            "has_more": offset + len(page) < total,
            "offset": offset,
        }
    if total == 0 and empty_hint:
        out["hint"] = empty_hint
    return out
