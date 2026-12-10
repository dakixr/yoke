"""ACP projection of compaction activity and per-prompt token usage."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast

from yoke.acp.bridge import YokeAcpAgent
from yoke.acp.notifications import SessionNotifications
from yoke.acp.usage import TurnUsage


def _notifications() -> tuple[SessionNotifications, list[dict[str, object]]]:
    updates: list[dict[str, object]] = []

    async def update(_session_id: str, payload: dict[str, object]) -> None:
        updates.append(payload)

    agent = cast(YokeAcpAgent, SimpleNamespace(update=update))
    return SessionNotifications(agent), updates


def _run(notifications: SessionNotifications, events: list[tuple[str, dict]]) -> None:
    async def scenario() -> None:
        for kind, data in events:
            await notifications.event("s", kind, data)

    asyncio.run(scenario())


def test_automatic_compactions_in_one_input_are_separate_tool_calls() -> None:
    notifications, updates = _notifications()
    cycle = [
        ("session.compaction.summary.started", {"inputID": "in-1"}),
        ("session.compaction.summary.ended", {"inputID": "in-1", "ok": True}),
        ("session.context.compacted", {"inputID": "in-1"}),
    ]
    _run(notifications, cycle + cycle)

    ids = {update["toolCallId"] for update in updates}
    assert len(ids) == 2
    assert [update["sessionUpdate"] for update in updates] == [
        "tool_call",
        "tool_call_update",
        "tool_call_update",
    ] * 2


def test_automatic_compaction_completes_when_checkpoint_is_applied() -> None:
    notifications, updates = _notifications()
    _run(
        notifications,
        [
            ("session.compaction.summary.started", {"inputID": "in-1"}),
            ("session.compaction.summary.ended", {"inputID": "in-1", "ok": True}),
        ],
    )
    assert [update["status"] for update in updates] == ["in_progress", "in_progress"]

    _run(notifications, [("session.context.compacted", {"inputID": "in-1"})])
    assert updates[-1]["status"] == "completed"
    assert updates[-1]["toolCallId"] == updates[0]["toolCallId"]
    assert notifications.compactions == {}


def test_failed_summary_fails_the_compaction() -> None:
    notifications, updates = _notifications()
    _run(
        notifications,
        [
            ("session.compaction.summary.started", {"inputID": "in-1"}),
            (
                "session.compaction.summary.ended",
                {"inputID": "in-1", "ok": False, "error": "boom"},
            ),
        ],
    )
    assert updates[-1]["status"] == "failed"
    assert notifications.compactions == {}


def test_terminal_compaction_event_without_a_start_is_ignored() -> None:
    notifications, updates = _notifications()
    _run(notifications, [("session.context.compacted", {"inputID": "in-1"})])
    assert updates == []


def test_turn_usage_sums_every_model_response() -> None:
    usage = TurnUsage()
    assert usage.acp() is None
    usage.add_model_end({"content": "no usage reported"})
    assert usage.acp() is None

    usage.add_model_end(
        {
            "usage": {
                "input_tokens": 1_000,
                "output_tokens": 100,
                "total_tokens": 1_100,
                "reasoning_tokens": 40,
                "cached_input_tokens": 600,
            }
        }
    )
    usage.add_model_end({"usage": {"input_tokens": 2_000, "output_tokens": 50}})

    block = usage.acp()
    assert block is not None
    assert (block.input_tokens, block.output_tokens, block.total_tokens) == (
        3_000,
        150,
        3_150,
    )
    assert block.thought_tokens == 40
    assert block.cached_read_tokens == 600
    assert block.cached_write_tokens is None
