"""MCP client helpers used by server contract tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx2
from mcp import ClientSession
from mcp.client._memory import InMemoryTransport
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult

from yoke.mcp_server.results.contracts import OutcomeKind
from yoke.mcp_server.results.encoding import classify_outcome, encode_outcome
from yoke.mcp_server.results.store import ResultStore
from yoke.mcp_server.server import MCPService


@asynccontextmanager
async def memory_client(service: MCPService) -> AsyncGenerator[ClientSession]:
    """Connect one initialized SDK client without network transport."""
    async with (
        InMemoryTransport(service.server) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as client,
    ):
        await client.initialize()
        yield client


@asynccontextmanager
async def http_client(
    service: MCPService,
    *,
    token: str | None = None,
) -> AsyncGenerator[ClientSession]:
    """Connect one initialized SDK client through the real ASGI transport."""
    headers = {"Host": "localhost"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    transport = httpx2.ASGITransport(app=service.app)
    async with (
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://localhost",
            headers=headers,
        ) as http,
        streamable_http_client("http://localhost/mcp", http_client=http) as streams,
        ClientSession(*streams) as client,
    ):
        await client.initialize()
        yield client


def structured(result: object) -> dict[str, Any]:
    """Return structured content from a complete tool result."""
    complete = cast(CallToolResult, result)
    return cast(dict[str, Any], complete.structured_content)


def encode(
    result: Mapping[str, object],
    store: ResultStore,
    *,
    kind: OutcomeKind = "projected_json",
    budget: int = 32_000,
    legacy_text: bool = False,
) -> CallToolResult:
    """Classify and encode one raw tool result as the adapter does."""
    outcome = classify_outcome(
        dict(result), outcome_kind=kind, budget=budget, legacy_text=legacy_text
    )
    return encode_outcome(outcome, store)
