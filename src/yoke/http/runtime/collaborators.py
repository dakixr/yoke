"""Collaborator bundles shared across session runtime components."""

from __future__ import annotations

import asyncio
from concurrent.futures import Executor
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yoke.http.reads.cache import SessionReadCache
    from yoke.http.reads.message_index import SessionMessageIndex
    from yoke.http.runtime.factory import SessionAgentFactory
    from yoke.http.runtime.persistence import TurnPersistence
    from yoke.http.runtime.resources import SessionRuntimeResources
    from yoke.http.runtime.status import RuntimeStatus
    from yoke.http.services.event_broker import EventService
    from yoke.http.services.pending_input_service import PendingInputService
    from yoke.session import SessionStore


@dataclass(frozen=True, slots=True)
class RuntimeServices:
    """Process-wide services and capacity that every session runtime shares."""

    store: SessionStore
    pending_inputs: PendingInputService
    events: EventService
    agent_factory: SessionAgentFactory
    read_cache: SessionReadCache
    message_index: SessionMessageIndex | None
    indexed_runtime_seed: bool
    executor: Executor
    storage_executor: Executor
    active_slots: asyncio.Semaphore


@dataclass(frozen=True, slots=True)
class SessionRuntimeCore:
    """One session's state owners, shared by its executor, finalizer and operations."""

    session_id: str
    store: SessionStore
    events: EventService
    activity: RuntimeStatus
    resources: SessionRuntimeResources
    persistence: TurnPersistence
    active_slots: asyncio.Semaphore
