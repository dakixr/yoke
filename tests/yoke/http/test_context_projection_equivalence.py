from __future__ import annotations

from pathlib import Path

from yoke.agent.models import (
    Message,
    MessageImageURL,
    MessageImageURLContentPart,
    MessageLocalImageContentPart,
    MessageTextContentPart,
    ToolCall,
    ToolFunction,
)
from yoke.agent.session_tree import SessionTree
from yoke.http.reads.message_index import SessionMessageIndex
from yoke.http.services.projectors import project_tree
from yoke.http.services.session_service import SessionService
from yoke.session import SessionStore


def _representative_tree() -> SessionTree:
    retained_image = Message.user(
        [
            MessageTextContentPart(text="retained request"),
            MessageLocalImageContentPart(
                path="/private/worktree/retained.png",
                label="retained image",
            ),
        ]
    )
    tree = SessionTree.from_messages(
        [
            Message.system("base instruction"),
            retained_image,
            Message.assistant("historical answer"),
        ]
    )
    branch_point = tree.current
    assert branch_point is not None
    tree.append_system_event(Message.system("abandoned skill"))
    tree.append_message(Message.assistant("abandoned branch"))
    tree.checkout(branch_point)
    tree.append_system_event(Message.system("active review skill"))
    tree.append_message(Message.user("pre-checkpoint request"))
    tree.append_checkpoint(
        "compacted state",
        retained_messages=[retained_image, Message.user("handoff request")],
    )
    call = ToolCall(
        id="read-1",
        function=ToolFunction(name="read", arguments='{"path":"README.md"}'),
    )
    tree.append_message(
        Message(
            role="assistant",
            content="checking",
            tool_calls=[call],
            phase="commentary",
        )
    )
    tree.append_message(Message.tool(call.id, '{"result":"ok"}'))
    tree.append_tool_context(
        Message.user(
            [
                MessageTextContentPart(text="tool verification"),
                MessageImageURLContentPart(
                    image_url=MessageImageURL(url="data:image/png;base64,VERIFICATION"),
                    label="verification image",
                ),
            ]
        ),
        metadata={"tool_name": "read", "tool_call_id": call.id},
    )
    tree.append_message(Message.assistant("final answer", phase="final_answer"))
    return tree


def _save_tree(store: SessionStore, session_id: str, tree: SessionTree, root: Path):
    exported = tree.export_for_persistence()
    return store.save(
        session_id,
        [entry.message for entry in exported.entries if entry.message is not None],
        conversation_entries=list(exported.entries),
        leaf_id=exported.leaf_id,
        root=root,
    )


def test_truncated_cold_context_reads_index_without_full_load(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    messages = [
        message
        for index in range(100)
        for message in (
            Message.user(f"user {index}"),
            Message.assistant(f"assistant {index}"),
        )
    ]
    store.save("cold-context", messages, root=tmp_path)
    service = SessionService(store, message_index=SessionMessageIndex(store))

    def fail(*_args, **_kwargs):
        raise AssertionError("cold bounded Context must not load the full session")

    monkeypatch.setattr(store, "load", fail)
    try:
        response = service.context(
            "cold-context",
            include_system=False,
            include_tool_results=True,
            limit=2,
            max_chars=10_000,
        )
    finally:
        service.close()

    assert [
        part.text
        for message in response.data.messages
        for part in message.content
        if part.type == "text"
    ] == ["user 99", "assistant 99"]
    assert response.data.total_entries == 200
    assert response.data.retained_entries == 2
    assert response.data.truncated is True


def test_indexed_tree_and_navigation_match_canonical_projection(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    record = _save_tree(store, "tree-read-model", _representative_tree(), tmp_path)
    service = SessionService(store, message_index=SessionMessageIndex(store))
    try:
        actual = service.tree(record.id, limit=200, cursor=None).data.entries
        expected = project_tree(record.conversation_entries, record.leaf_id)
        assert [item.model_dump() for item in actual] == [
            item.model_dump() for item in expected
        ]
        target = next(
            entry for entry in record.conversation_entries if entry.kind == "user"
        )
        preview = service.navigation_preview(
            record.id, target_id=target.id, include_abandoned=True
        ).data
        assert preview.target_id == target.id
        assert preview.abandoned_total > 0
    finally:
        service.close()
