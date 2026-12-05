"""
OpenModelHub - In-Memory Active Generation Manager (Task 106 Phase 2B)

Tracks active in-flight generation operations to provide scoped cancellation
signals across HTTP streaming requests and explicit cancellation endpoints.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import threading


@dataclass
class ActiveGeneration:
    conversation_id: str
    operation_id: str
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    accumulated_content: str = ""
    is_cancelled_by_user: bool = False


_active_generations: dict[str, ActiveGeneration] = {}
_lock = threading.Lock()


def register_active_generation(
    conversation_id: str,
    operation_id: str,
) -> ActiveGeneration:
    """Register a new in-flight generation operation."""
    with _lock:
        generation = ActiveGeneration(
            conversation_id=conversation_id,
            operation_id=operation_id,
            cancel_event=asyncio.Event(),
        )
        _active_generations[operation_id] = generation
        return generation


def unregister_active_generation(operation_id: str) -> None:
    """Unregister an in-flight generation operation upon completion or termination."""
    with _lock:
        _active_generations.pop(operation_id, None)


def get_active_generation(operation_id: str) -> ActiveGeneration | None:
    """Retrieve an active generation by operation ID."""
    with _lock:
        return _active_generations.get(operation_id)


def signal_cancellation(conversation_id: str, operation_id: str) -> bool:
    """
    Signal cancellation to an active generation operation.

    Returns True if an active in-flight generation was found and signaled;
    returns False if the operation was already completed or not active.
    """
    with _lock:
        gen = _active_generations.get(operation_id)
        if gen and gen.conversation_id == conversation_id:
            gen.is_cancelled_by_user = True
            gen.cancel_event.set()
            return True
        return False
