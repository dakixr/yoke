"""Helper API injected as yoke_mcp into managed Python subprocesses."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Awaitable, Mapping, Sequence
from typing import cast

_address = ""
_token = ""


def configure(address: str, token: str) -> None:
    global _address, _token
    _address, _token = address, token


def _request(operation: str, arguments: Mapping[str, object]) -> dict[str, object]:
    payload = (
        json.dumps(
            {"token": _token, "operation": operation, "arguments": dict(arguments)}
        ).encode()
        + b"\n"
    )
    if len(payload) > 4 * 1024 * 1024:
        raise ValueError("Bridge request exceeds 4 MiB")
    local_tcp = _address.startswith("tcp:")
    family = socket.AF_INET if local_tcp else socket.AF_UNIX
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        connection.settimeout(180)
        connection.connect(("127.0.0.1", int(_address[4:])) if local_tcp else _address)
        connection.sendall(payload)
        with connection.makefile("rb") as reader:
            raw = reader.readline(8 * 1024 * 1024 + 1)
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise RuntimeError("Bridge returned a non-object response")
    typed = cast(dict[str, object], result)
    if typed.get("bridge_error"):
        raise RuntimeError(str(typed["bridge_error"]))
    return typed


class Result:
    def __init__(self, payload: dict[str, object]) -> None:
        self.data = payload
        self.status = "ok" if payload.get("ok", True) else "error"
        self.error = payload.get("error")


class Tools:
    async def call(self, name: str, arguments: Mapping[str, object]) -> Result:
        return Result(
            await asyncio.to_thread(
                _request, "call", {"name": name, "arguments": dict(arguments)}
            )
        )

    async def mcp(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, object],
        *,
        schema_hash: str | None = None,
    ) -> Result:
        return Result(
            await asyncio.to_thread(
                _request,
                "mcp",
                {
                    "server": server,
                    "tool": tool,
                    "arguments": dict(arguments),
                    "schema_hash": schema_hash,
                },
            )
        )

    async def gather(self, calls: Sequence[Awaitable[Result]]) -> list[Result]:
        return list(await asyncio.gather(*calls))


class Output:
    def emit(self, value: object) -> dict[str, object]:
        result = _request("emit", {"data": value})
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return result


tools = Tools()
output = Output()
