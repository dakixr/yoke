"""Revision-aware pending-image actions for the prompt-toolkit CLI."""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from yoke.cli.backend.daemon import DaemonActiveSession
from yoke.cli.backend.daemon.queue import (
    PromptQueueRevisionConflict,
    commit_prompt_queue,
)
from yoke.cli.image_input import ImageAttachment
from yoke.cli.interactive.common import PromptCliState
from yoke.cli.interactive.queue.snapshot import (
    queue_ensure_session,
    queue_refresh_if_changed,
    queue_reload,
)
from yoke.session.queue import remove_occurrences


def attach_pending_image(
    *,
    state: PromptCliState,
    state_lock: Lock,
    active_session: DaemonActiveSession,
    attachment: ImageAttachment,
) -> None:
    """Persist one image append without replacing stale prompt values."""
    del state_lock  # Shared mutation signature; image edits serialize on queue_lock.
    with state.queue_lock:
        queue_ensure_session(state, active_session)
        while True:
            images = [*state.pending_images, attachment]
            if _persist_images(state, active_session, images):
                state.pending_images = images
                return
            queue_reload(state, active_session)


def remove_pending_image(
    *,
    state: PromptCliState,
    state_lock: Lock,
    active_session: DaemonActiveSession,
    index: int = -1,
) -> ImageAttachment | None:
    """Persist removal of the selected image while preserving queue items."""
    del state_lock  # Shared mutation signature; image edits serialize on queue_lock.
    with state.queue_lock:
        queue_ensure_session(state, active_session)
        queue_refresh_if_changed(state, active_session)
        if not state.pending_images:
            return None
        normalized_index = index if index >= 0 else len(state.pending_images) + index
        if normalized_index < 0 or normalized_index >= len(state.pending_images):
            return None
        target = state.pending_images[normalized_index]
        occurrence = sum(
            image.path == target.path
            for image in state.pending_images[: normalized_index + 1]
        )
        while True:
            remote_index = _path_occurrence_index(
                state.pending_images,
                target.path,
                occurrence,
            )
            if remote_index is None:
                return None
            images = [
                image
                for candidate_index, image in enumerate(state.pending_images)
                if candidate_index != remote_index
            ]
            if _persist_images(state, active_session, images):
                state.pending_images = images
                return target
            queue_reload(state, active_session)


def consume_pending_images(
    *,
    state: PromptCliState,
    state_lock: Lock,
    active_session: DaemonActiveSession,
    images: list[ImageAttachment] | None = None,
) -> list[ImageAttachment]:
    """Persist consumption of one submission's stable image snapshot."""
    del state_lock  # Shared mutation signature; image edits serialize on queue_lock.
    with state.queue_lock:
        queue_ensure_session(state, active_session)
        queue_refresh_if_changed(state, active_session)
        consumed = list(state.pending_images if images is None else images)
        if not consumed:
            return []
        consumed_paths = [image.path for image in consumed]
        while True:
            remaining = remove_occurrences(
                state.pending_images, consumed_paths, key=lambda image: image.path
            )
            if _persist_images(state, active_session, remaining):
                state.pending_images = remaining
                return consumed
            queue_reload(state, active_session)


def _persist_images(
    state: PromptCliState,
    active_session: DaemonActiveSession,
    images: list[ImageAttachment],
) -> bool:
    try:
        state.queue_revision = commit_prompt_queue(
            active_session,
            state.pending_prompts,
            images,
            expected_revision=state.queue_revision,
        )
    except PromptQueueRevisionConflict:
        return False
    return True


def _path_occurrence_index(
    images: list[ImageAttachment],
    path: Path,
    occurrence: int,
) -> int | None:
    seen = 0
    for index, image in enumerate(images):
        if image.path != path:
            continue
        seen += 1
        if seen == occurrence:
            return index
    return None
