"""Threaded stress tests for the shared Index / TUCache (B2 thread-safety).

The underlying libclang cold-start race (llvm/llvm-project#25896: unlocked
lazy init of CIndexer::ResourcesPath while ctypes releases the GIL) manifests
as heap corruption and cannot be reliably reproduced in-process. These tests
instead guard the mitigations: the warm-up parse plus the module-level parse
lock must not deadlock under fan-out, and concurrent ``tu_cache.get`` calls
must return consistent, correct results.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from clang_mcp.context import build_context

N_THREADS = 8
ITERATIONS = 3


def _fixture_sources(fixture_root: Path) -> list[str]:
    return [
        str(fixture_root / "src" / "main.c"),
        str(fixture_root / "src" / "sample.c"),
    ]


def _stress(ctx, files: list[str]) -> tuple[list[BaseException], dict[str, set[int]]]:
    """Hammer ``ctx.tu_cache.get`` from N_THREADS threads at once.

    Returns (exceptions raised in workers, {file: set of TU object ids seen}).
    """
    errors: list[BaseException] = []
    tus_seen: dict[str, set[int]] = {f: set() for f in files}
    lock = threading.Lock()
    barrier = threading.Barrier(N_THREADS)

    def worker() -> None:
        try:
            # Line all threads up so the parses actually contend.
            barrier.wait(timeout=10)
            for _ in range(ITERATIONS):
                for f in files:
                    cached = ctx.tu_cache.get(f)
                    cursor = cached.tu.cursor
                    assert cursor is not None
                    # The TU must really be for the requested file.
                    assert cursor.spelling == f
                    with lock:
                        tus_seen[f].add(id(cached.tu))
        except BaseException as exc:  # noqa: BLE001 - collect for the main thread
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(N_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "worker deadlocked"
    return errors, tus_seen


def test_concurrent_get_shared_context(ctx, fixture_root: Path):
    """8 threads through one shared context: no exceptions, one TU per file."""
    files = _fixture_sources(fixture_root)
    errors, tus_seen = _stress(ctx, files)
    assert errors == []
    # The per-file lock + cache mean every thread must observe the same TU.
    for f in files:
        assert len(tus_seen[f]) == 1


@pytest.mark.parametrize("round_", range(5))
def test_concurrent_get_cold_start(fixture_root: Path, round_: int):
    """Fan out immediately after building a fresh context (worst-case timing
    for the cold-start race the warm-up parse defuses). Repeated a few rounds
    since race windows are probabilistic."""
    fresh_ctx = build_context(str(fixture_root))
    files = _fixture_sources(fixture_root)
    errors, tus_seen = _stress(fresh_ctx, files)
    assert errors == []
    for f in files:
        assert len(tus_seen[f]) == 1


def test_concurrent_get_after_invalidate(ctx, fixture_root: Path):
    """Invalidating the cache mid-flight must not wedge or mis-key results."""
    files = _fixture_sources(fixture_root)
    ctx.tu_cache.invalidate()
    errors, _ = _stress(ctx, files)
    assert errors == []
    # And a follow-up serial get still works.
    for f in files:
        assert ctx.tu_cache.get(f).tu.cursor.spelling == f
