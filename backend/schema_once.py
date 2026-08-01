"""
schema_once.py
==============
Run idempotent schema-migration helpers once per process.

Many modules historically called ensure_* on every API request, re-issuing
dozens of ALTER TABLE / CREATE INDEX statements over a remote Supabase link.
That cost dominates page-load latency. These migrations only need to succeed
once after process start (api_server also runs them at startup).

Failures are NOT cached — a transient DB error can be retried on the next call.
"""

from __future__ import annotations

import threading
from functools import wraps
from typing import Callable, TypeVar

F = TypeVar("F", bound=Callable)


def once_per_process(fn: F) -> F:
    """Decorator: run fn once per process; later calls return the cached result."""
    lock = threading.Lock()
    state = {"done": False, "result": None}

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if state["done"]:
            return state["result"]
        with lock:
            if state["done"]:
                return state["result"]
            result = fn(*args, **kwargs)
            state["result"] = result
            state["done"] = True
            return result

    return wrapper  # type: ignore[return-value]
