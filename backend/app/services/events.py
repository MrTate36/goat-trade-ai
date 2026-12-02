"""In-process pub/sub hub feeding the dashboard WebSocket.

Thread-safe: engines running in worker threads call `publish`, which hands the
event to the asyncio loop. With multiple API replicas use Redis pub/sub instead
(see docs/DEPLOYMENT.md) - the interface stays the same.
"""
from __future__ import annotations

import asyncio
import json
import threading
from collections import defaultdict

_loop: asyncio.AbstractEventLoop | None = None
_subs: dict[str, set[asyncio.Queue]] = defaultdict(set)
_lock = threading.Lock()


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def subscribe(user_id: str) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=500)
    with _lock:
        _subs[user_id].add(q)
    return q


def unsubscribe(user_id: str, q: asyncio.Queue) -> None:
    with _lock:
        _subs[user_id].discard(q)


def _put(q: asyncio.Queue, msg: str) -> None:
    try:
        q.put_nowait(msg)
    except asyncio.QueueFull:
        pass


def publish(user_id: str | None, event: str, data: dict) -> None:
    """user_id=None broadcasts to everyone (e.g. market ticks)."""
    if _loop is None:
        return
    msg = json.dumps({"event": event, "data": data}, default=str)
    with _lock:
        targets = [q for uid, qs in _subs.items() if user_id is None or uid == user_id for q in qs]
    for q in targets:
        try:
            _loop.call_soon_threadsafe(_put, q, msg)
        except RuntimeError:
            pass
