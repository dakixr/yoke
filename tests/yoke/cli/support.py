from __future__ import annotations

import io
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, override

from tests.yoke.session_support import StoredSession
from yoke.agent.context import ContextManager
from yoke.agent.loop import AgentResult
from yoke.agent.models import Message, ToolCall, ToolFunction
from yoke.ai.providers.base import ProviderDefaults
from yoke.cli.bootstrap.types import ToolLoadReport
from yoke.session import SessionStore
from yoke.session.repository import new_session_id


@dataclass
class FakeAgent:
    supports_message_history = True
    supports_user_message = False

    outputs: list[str] = field(default_factory=lambda: ["synthetic response"])
    seen_history_lengths: list[int] = field(default_factory=list)
    tool_report: ToolLoadReport | None = None
    provider: Any = None
    context_manager: ContextManager | None = None

    def run(
        self,
        prompt: str,
        messages: Sequence[Message] | None = None,
        *,
        on_event: Any = None,
        stop_requested: Any = None,
    ) -> AgentResult:
        del on_event, stop_requested
        self.seen_history_lengths.append(len(messages or []))
        output = self.outputs[
            min(len(self.seen_history_lengths) - 1, len(self.outputs) - 1)
        ]
        conversation = list(messages or [])
        conversation.append(Message.user(prompt))
        conversation.append(Message.assistant(output))
        return AgentResult(output=output, messages=conversation, iterations=1)


@dataclass
class ImageAwareAgent:
    supports_message_history = True
    supports_user_message = True

    seen_user_messages: list[Message] = field(default_factory=list)

    def run(
        self,
        prompt: str,
        messages: Sequence[Message] | None = None,
        *,
        user_message: Message | None = None,
        on_event: Any = None,
        stop_requested: Any = None,
    ) -> AgentResult:
        del on_event, stop_requested
        message = user_message or Message.user(prompt)
        self.seen_user_messages.append(message.model_copy(deep=True))
        conversation = list(messages or [])
        conversation.append(message.model_copy(deep=True))
        conversation.append(Message.assistant("image response"))
        return AgentResult(
            output="image response",
            messages=conversation,
            iterations=1,
        )


class ProviderConfig:
    model = "gpt-test"


class FakeProvider:
    config = ProviderConfig()
    supports_image_inputs = False
    max_images_per_message = None


class CaptureStream(io.StringIO):
    @override
    def isatty(self) -> bool:
        return False


def active_session_for(root: Path):
    store = SessionStore()
    record = store.load(new_session_id())
    return StoredSession(record.id, root, store, record)


@dataclass
class RecordingProvider(ProviderDefaults):
    supports_image_inputs = True
    max_images_per_message = None
    requests: list[tuple[list[str], list[dict[str, object]]]] = field(
        default_factory=list
    )
    use_tool: bool = False
    step: int = 0

    @override
    def fork_for_turn(self):
        return RecordingProvider(requests=self.requests, use_tool=self.use_tool)

    def complete(self, messages, tools):
        self.requests.append(
            ([message.model_dump_json() for message in messages], tools)
        )
        self.step += 1
        if self.use_tool and self.step == 1:
            return Message(
                role="assistant",
                content=None,
                tool_calls=[
                    ToolCall(
                        id="projection-call",
                        function=ToolFunction(name="projection_echo", arguments="{}"),
                    )
                ],
            )
        return Message.assistant("projection complete")
