from __future__ import annotations

import httpx

from yoke.agent.models import Message
from yoke.ai.providers.responses.client import ResponsesRequestConfig, complete_response


def test_responses_skips_reasoning_with_null_content() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output": [
                    {"type": "reasoning", "content": None},
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "answer"}],
                    },
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = complete_response(
            ResponsesRequestConfig(
                client, "https://example.test/responses", "unused", "demo", "model"
            ),
            [Message.user("hello")],
            [],
            cancel_requested=lambda: False,
            sleep=lambda _delay: None,
        )

    assert result.content == "answer"
