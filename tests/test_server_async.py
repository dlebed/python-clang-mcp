"""End-to-end tests for the async tool wrappers in ``clang_mcp.server``.

Uses mcp 1.x's in-process memory transport: a real ``ClientSession`` talks to
the real FastMCP server over memory streams, exercising the full async path —
thread offload (the event loop must stay responsive during a walk), progress
notifications, and cancellation stopping an in-flight walk early.
"""

from __future__ import annotations

import json
import threading
import time

import anyio
import pytest

import mcp.types as types
from mcp.shared.memory import create_connected_server_and_client_session

import clang_mcp.server as server_mod
import clang_mcp.tools.ast_query as ast_query_mod


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


_registered = False


@pytest.fixture
def mcp_server(ctx, monkeypatch):
    """The module-level FastMCP server, bound to the fixture ServerContext."""
    global _registered
    if not _registered:
        server_mod._register_tools()
        _registered = True
    monkeypatch.setattr(server_mod, "_ctx", ctx)
    return server_mod._mcp


def _payload(result: types.CallToolResult) -> dict:
    """Unwrap a tool result into the {ok, data} envelope dict."""
    assert not result.isError, result.content
    if result.structuredContent is not None:
        # FastMCP may nest unstructured dicts under "result".
        sc = result.structuredContent
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(result.content[0].text)


class _CountingPredicateFactory:
    """Drop-in for ``ast_query.make_predicate`` that counts / slows visits.

    ``per_visit_delay`` sleeps on each cursor visit; ``gate`` (a
    ``threading.Event``) blocks every visit until set (with a timeout so a
    broken test can't hang the walk forever). The predicate never matches.
    """

    def __init__(
        self,
        per_visit_delay: float = 0.0,
        gate: threading.Event | None = None,
    ) -> None:
        self.visits = 0
        self._lock = threading.Lock()
        self._per_visit_delay = per_visit_delay
        self._gate = gate

    def __call__(self, pred_dict: dict):
        def predicate(cursor) -> bool:
            with self._lock:
                self.visits += 1
            if self._gate is not None:
                self._gate.wait(timeout=15.0)
            if self._per_visit_delay:
                time.sleep(self._per_visit_delay)
            return False

        return predicate


async def test_tool_call_succeeds_through_async_path(mcp_server):
    async with create_connected_server_and_client_session(mcp_server) as session:
        result = await session.call_tool("record_layout", {"type_name": "example_t"})
        payload = _payload(result)
        assert payload["ok"] is True
        assert payload["data"]["kind"] == "struct"


async def test_error_envelope_preserved_through_async_path(mcp_server):
    async with create_connected_server_and_client_session(mcp_server) as session:
        result = await session.call_tool(
            "record_layout", {"type_name": "no_such_type_anywhere"}
        )
        payload = _payload(result)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "type_not_found"


async def test_concurrent_call_served_while_walk_in_flight(mcp_server, monkeypatch):
    """A second tool call completes while a slow walk is provably still running.

    Before the async conversion FastMCP ran sync tools inline on the event
    loop, so the second request could not even be dispatched until the walk
    finished — this test would time out.
    """
    gate = threading.Event()
    factory = _CountingPredicateFactory(gate=gate)
    monkeypatch.setattr(ast_query_mod, "make_predicate", factory)

    async with create_connected_server_and_client_session(mcp_server) as session:
        results: dict[str, types.CallToolResult] = {}

        async with anyio.create_task_group() as tg:

            async def slow_call() -> None:
                results["slow"] = await session.call_tool(
                    "ast_query",
                    {"query": {"kind": "FUNCTION_DECL"}, "scope": "project"},
                )

            tg.start_soon(slow_call)
            try:
                # Wait until the walk has actually started (worker threads are
                # now parked on the gate inside the predicate).
                with anyio.fail_after(15):
                    while factory.visits == 0:
                        await anyio.sleep(0.01)

                with anyio.fail_after(15):
                    results["fast"] = await session.call_tool(
                        "record_layout", {"type_name": "example_t"}
                    )
                # The fast call finished while the slow walk was still gated.
                assert "slow" not in results
            finally:
                gate.set()

        assert _payload(results["fast"])["ok"] is True
        assert _payload(results["slow"])["ok"] is True


async def test_progress_notifications_during_project_walk(mcp_server):
    updates: list[tuple[float, float | None]] = []

    async def on_progress(progress: float, total: float | None, message) -> None:
        updates.append((progress, total))

    async with create_connected_server_and_client_session(mcp_server) as session:
        result = await session.call_tool(
            "ast_query",
            {"query": {"kind": "STRUCT_DECL"}, "scope": "project"},
            progress_callback=on_progress,
        )
        assert _payload(result)["ok"] is True

    assert updates, "expected at least one progress notification"
    done, total = updates[-1]
    assert total is not None and total > 0
    assert done == total  # final files_done == files_total report always sent


async def test_cancellation_stops_walk_early(mcp_server, monkeypatch):
    # Baseline: how many cursors does this project walk visit in full?
    baseline = _CountingPredicateFactory()
    monkeypatch.setattr(ast_query_mod, "make_predicate", baseline)
    query = {"query": {"kind": "FUNCTION_DECL"}, "scope": "project"}

    async with create_connected_server_and_client_session(mcp_server) as session:
        result = await session.call_tool("ast_query", query)
        assert _payload(result)["ok"] is True
    total_visits = baseline.visits
    assert total_visits > 200  # sanity: the walk is big enough to cancel mid-flight

    # Cancelled run: slow the walk down, cancel once it is under way.
    factory = _CountingPredicateFactory(per_visit_delay=0.002)
    monkeypatch.setattr(ast_query_mod, "make_predicate", factory)

    async with create_connected_server_and_client_session(mcp_server) as session:
        outcome: dict[str, object] = {}

        async with anyio.create_task_group() as tg:
            request_id = session._request_id  # id the next send_request will use

            async def slow_call() -> None:
                try:
                    outcome["result"] = await session.call_tool("ast_query", query)
                except Exception as exc:  # noqa: BLE001 — expect McpError
                    outcome["error"] = exc

            tg.start_soon(slow_call)
            with anyio.fail_after(15):
                while factory.visits == 0:
                    await anyio.sleep(0.01)

            await session.send_notification(
                types.ClientNotification(
                    types.CancelledNotification(
                        params=types.CancelledNotificationParams(requestId=request_id)
                    )
                )
            )

        # The cancelled request must not have produced a normal result.
        assert "error" in outcome, outcome

        # The worker thread observes the abort signal between files / every few
        # cursors; wait for the visit counter to go quiet, then check it
        # stopped well short of a full walk.
        with anyio.fail_after(15):
            while True:
                snapshot = factory.visits
                await anyio.sleep(1.0)
                if factory.visits == snapshot:
                    break
        assert factory.visits < total_visits, (
            f"walk ran to completion despite cancellation "
            f"({factory.visits} >= {total_visits} visits)"
        )
        assert factory.visits < total_visits * 0.5, (
            f"walk barely slowed by cancellation: {factory.visits}/{total_visits}"
        )
