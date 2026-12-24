"""Helpers for fire-and-forget asyncio tasks.

``asyncio`` keeps only weak references to tasks, so a task created and
discarded can be garbage-collected before it finishes.  ``spawn_background_task``
retains a strong reference until the task completes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")

_background_tasks: set[asyncio.Task[Any]] = set()


def spawn_background_task(
    coro: Coroutine[Any, Any, _T], *, name: str | None = None
) -> asyncio.Task[_T]:
    """Schedule ``coro`` on the running loop and retain it until done."""
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task
