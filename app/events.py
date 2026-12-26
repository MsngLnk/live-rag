from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True, eq=False)
class Subscriber:
    queue: asyncio.Queue[dict[str, Any] | None]
    doc_id: str | None = None


class GraphEventBus:
    def __init__(self, max_queue_size: int = 256) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: set[Subscriber] = set()
        self._seq: int = 0
        self._closed = False

    @property
    def current_seq(self) -> int:
        return self._seq

    def subscribe(self, doc_id: str | None = None) -> Subscriber:
        sub = Subscriber(queue=asyncio.Queue(maxsize=self._max_queue_size), doc_id=doc_id)
        self._subscribers.add(sub)
        
        if self._closed:
            sub.queue.put_nowait(None)
        
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        self._subscribers.discard(sub)
        
    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Signals all open SSE streams to terminate immediately on server shutdown."""
        self._closed = True
        for sub in list(self._subscribers):
            try:
                sub.queue.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    sub.queue.get_nowait()
                    sub.queue.put_nowait(None)
                except asyncio.QueueEmpty:
                    pass

    def publish(self, event_type: str, doc_id: str | None, data: dict[str, Any]) -> int:
        """Non-blocking fan-out to all matching SSE subscribers."""
        self._seq += 1
        envelope = {
            "event_seq": self._seq,
            "event_type": event_type,
            "doc_id": doc_id,
            "ts": round(time.time(), 4),
            "data": data,
        }

        for sub in list(self._subscribers):
            if sub.doc_id is not None and doc_id is not None and sub.doc_id != doc_id:
                continue
            try:
                sub.queue.put_nowait(envelope)
            except asyncio.QueueFull:
                # Drop oldest unread event for slow client so worker stays non-blocking
                try:
                    sub.queue.get_nowait()
                    sub.queue.put_nowait(envelope)
                except asyncio.QueueEmpty:
                    pass

        return self._seq

    @staticmethod
    def format_sse(envelope: dict[str, Any]) -> str:
        payload = json.dumps(envelope, separators=(",", ":"))
        return f"id: {envelope['event_seq']}\nevent: {envelope['event_type']}\ndata: {payload}\n\n"