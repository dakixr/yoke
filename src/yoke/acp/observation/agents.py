"""Versioned ACP projection of authoritative native agent snapshots."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from yoke.http.models.agent_run import public_snapshot

type SnapshotDict = dict[str, object]
type Update = Callable[[str, dict[str, object]], Awaitable[None]]

_RETAINED_FINISHED = 256
_ACP_STATUS = {"running": "in_progress", "completed": "completed"}


def _order(info: SnapshotDict) -> tuple[str, int]:
    v = info["version"]
    return str(info["startedAt"]), v if isinstance(v, int) else 0


def _is_terminal(info: SnapshotDict) -> bool:
    return info["status"] != "running" or info["observation"] == "lost"


def _is_stale(
    info: SnapshotDict,
    previous: SnapshotDict | None,
    retired_before: tuple[str, int] | None,
) -> bool:
    if previous is None:
        return bool(
            retired_before and _order(info) <= retired_before and _is_terminal(info)
        )
    ver, prev_ver = _order(info)[1], _order(previous)[1]
    if ver < prev_ver:
        return True
    if info["runId"] != previous["runId"]:
        return _order(info) <= _order(previous)
    return ver == prev_ver and (
        previous["observation"] != "lost" or info["observation"] == "lost"
    )


class AgentRoster:
    """Keep the latest prompt run per SDK instance, not per process tool read."""

    def __init__(self, session_id: str, update: Update) -> None:
        self.session_id = session_id
        self.update = update
        self.rows: dict[str, SnapshotDict] = {}
        self._retired_before: tuple[str, int] | None = None

    async def reconcile(self, items: object) -> None:
        if not isinstance(items, list):
            raise ValueError("Invalid agent roster")
        latest = self._collect_latest(items)
        for agent_id, info in latest.items():
            if not _is_stale(info, self.rows.get(agent_id), self._retired_before):
                await self._publish(info)
        for agent_id, info in list(self.rows.items()):
            if agent_id not in latest and info["status"] == "running":
                await self._publish({**info, "observation": "lost"})
        self._trim()

    def _collect_latest(self, items: Sequence[object]) -> dict[str, SnapshotDict]:
        latest: dict[str, SnapshotDict] = {}
        for item in items:
            if not isinstance(item, dict) or item.get("sessionID") != self.session_id:
                continue
            if (info := public_snapshot(item, self.session_id)) is None:
                continue
            agent_id = str(info["agentId"])
            if agent_id not in latest or _order(info) > _order(latest[agent_id]):
                latest[agent_id] = info
        return latest

    def _trim(self) -> None:
        finished = sorted(
            (info for info in self.rows.values() if _is_terminal(info)),
            key=_order,
            reverse=True,
        )
        for info in finished[_RETAINED_FINISHED:]:
            self.rows.pop(str(info["agentId"]), None)
            order = _order(info)
            self._retired_before = max(self._retired_before or order, order)

    async def lost(self) -> None:
        for info in list(self.rows.values()):
            if info["status"] == "running":
                await self._publish({**info, "observation": "lost"})

    async def _publish(self, info: SnapshotDict) -> None:
        agent_id = str(info["agentId"])
        previous = self.rows.get(agent_id)
        if previous == info:
            return
        live = info["observation"] == "live"
        status = str(info["status"])
        text = (
            f"Agent {status}."
            if live
            else f"Agent observation is {info['observation']}; execution is unconfirmed."
        )
        await self.update(
            self.session_id,
            {
                "sessionUpdate": "tool_call"
                if previous is None
                else "tool_call_update",
                "toolCallId": f"yoke-agent:{agent_id}",
                "kind": "other",
                "title": str(info["name"] or info["provider"]),
                "status": _ACP_STATUS.get(status, "failed") if live else "failed",
                "rawOutput": {"type": "yoke_agent", **info},
                "content": [
                    {"type": "content", "content": {"type": "text", "text": text}}
                ],
            },
        )
        self.rows[agent_id] = info
