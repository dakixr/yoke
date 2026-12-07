from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import override

import pytest

import yoke.session.legacy.importer as importer
from yoke.session import SessionStore
from yoke.session.interrupt import active_branch_entries
from yoke.session.legacy.importer import import_legacy_sessions
from yoke.session.legacy.loader import load_legacy_session
from yoke.session.repository import utils

FIXTURES = Path(__file__).parent / "fixtures" / "session_format"
STAGES = ("loaded", "patched", "navigated", "forked")


class FrozenDatetime(datetime):
    @classmethod
    @override
    def now(cls, tz=None):
        return datetime(2026, 11, 15, 12, tzinfo=UTC)


def _legacy_dir(tmp_path: Path, name: str) -> Path:
    """Lay out the committed JSONL files as a legacy session directory."""
    source = tmp_path / "legacy"
    source.mkdir()
    shutil.copyfile(FIXTURES / f"{name}.input.jsonl", source / f"{name}.jsonl")
    for stage in STAGES:
        session_id = f"{name}-fork" if stage == "forked" else f"{name}-{stage}"
        shutil.copyfile(
            FIXTURES / f"{name}.{stage}.jsonl", source / f"{session_id}.jsonl"
        )
    return source


@pytest.mark.parametrize("name", ["canonical", "legacy"])
def test_import_committed_session_formats(name: str, tmp_path: Path) -> None:
    """Every JSONL file the 6ad9e18 store wrote imports to its frozen record."""
    expected = json.loads((FIXTURES / f"{name}.records.json").read_text())
    source = _legacy_dir(tmp_path, name)
    store = SessionStore(tmp_path / "db", migrate=True)

    results = {r.session_id: r for r in import_legacy_sessions(store, source)}
    assert {r.status for r in results.values()} == {"imported"}

    assert store.load(name).model_dump(mode="json") == expected["loaded"]
    # Files written after each operation hold the same record under their own id.
    for stage in ("loaded", "patched", "navigated"):
        record = store.load(f"{name}-{stage}")
        assert record.model_dump(mode="json") == {
            **expected[stage],
            "id": f"{name}-{stage}",
        }
    fork = store.load(f"{name}-fork")
    assert fork.model_dump(mode="json") == expected["forked"]
    # The importer stores exactly what the JSONL loader returns.
    for session_id in results:
        assert (
            store.load(session_id).model_dump_json()
            == load_legacy_session(source, session_id).model_dump_json()
        )


@pytest.mark.parametrize("name", ["canonical", "legacy"])
def test_imported_session_supports_the_frozen_operations(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operations on an imported session give the records 6ad9e18 produced."""
    monkeypatch.setattr(utils, "datetime", FrozenDatetime)
    expected = json.loads((FIXTURES / f"{name}.records.json").read_text())
    source = _legacy_dir(tmp_path, name)
    store = SessionStore(tmp_path / "db", migrate=True)
    [result] = import_legacy_sessions(store, source, [name])
    assert result.status == "imported"

    record = store.load(name)
    assert record.model_dump(mode="json") == expected["loaded"]
    active = active_branch_entries(record.conversation_entries, leaf_id=record.leaf_id)
    assert [entry.id for entry in active] == ["user", "answer"]

    record = store.set_title(name, "Patched title", existing_record=record)
    record = store.set_pinned(name, True, existing_record=record)
    answer = next(item for item in record.conversation_entries if item.id == "answer")
    entry = answer.model_copy(update={"metadata": {"starred": True}})
    record = store.save_indexed_entry_metadata(name, entry, existing_record=record)
    assert store.load(name).model_dump(mode="json") == expected["patched"]

    record = store.save_indexed_tree_navigation(
        name, existing_record=record, leaf_id="alternate"
    )
    navigated = store.load(name)
    active = active_branch_entries(
        navigated.conversation_entries, leaf_id=navigated.leaf_id
    )
    assert [entry.id for entry in active] == ["user", "alternate"]
    assert store.load(name).model_dump(mode="json") == expected["navigated"]

    forked = store.fork(name, new_session_id_value=f"{name}-fork")
    assert forked.model_dump(mode="json") == expected["forked"]
    assert store.load(forked.id) == forked


def test_import_is_idempotent_and_skips_existing(tmp_path: Path) -> None:
    source = _legacy_dir(tmp_path, "canonical")
    store = SessionStore(tmp_path / "db", migrate=True)
    first = [r.status for r in import_legacy_sessions(store, source)]
    second = [r.status for r in import_legacy_sessions(store, source)]
    assert set(first) == {"imported"}
    assert set(second) == {"skipped"}


def test_import_reports_unreadable_sessions(tmp_path: Path) -> None:
    source = tmp_path / "legacy"
    source.mkdir()
    (source / "broken.jsonl").write_text("not json\n", encoding="utf-8")
    store = SessionStore(tmp_path / "db", migrate=True)
    [result] = import_legacy_sessions(store, source)
    assert result.status == "failed"
    assert not store.exists("broken")


def test_import_mismatch_rolls_back_without_deleting_newer_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _legacy_dir(tmp_path, "canonical")
    store = SessionStore(tmp_path / "db", migrate=True)
    monkeypatch.setattr(importer, "verify_imported_session", lambda *_: "mismatch")

    [result] = import_legacy_sessions(store, source, ["canonical"])

    assert result.status == "mismatch"
    assert not store.exists("canonical")
