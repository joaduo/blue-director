"""EventBus: fans out live events to WebSocket subscribers and stores
the conversation's events.

Contract (docs/reference/event-bus.md):

- Every event has an ``id`` = UTC milliseconds × 1000 + a counter
  within that millisecond, strictly increasing (a clock step back or a
  burst of more than 1000 events per ms falls back to ``last + 1``).
  ``id // 1000`` is the UTC time in ms.
- Subscribers get **live events only** — no replay. Catching up is the
  REST endpoint's job (``GET /conversations/{ref}/events``).
- Kinds in :data:`STORED_KINDS` are part of the conversation: they
  carry the current ``ref`` and are handed to the store sink before
  being broadcast, so what REST returns has the same ids.

Thread-safe: producers may live on any thread (FastAPI threadpool,
dispatch monitor). Consumers pull from a stdlib queue (bridged to
asyncio with ``asyncio.to_thread`` in the WS handler).
"""

import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

#: Event types that belong to the conversation history.
STORED_KINDS = frozenset(
    {
        "user_message",
        "event_message",
        "agent_message",
        "turn_end",
        "tool_call",
        "tool_result",
        "journal",
        "notice",
        # A successful agent finish's inline merge-to-main offer —
        # a record in the dispatch's own conversation (the event id
        # encodes its age; status is derived on read, never stored).
        "merge_offer",
    }
)

IDS_PER_MS = 1000


def now_ms() -> int:
    """UTC wall clock in milliseconds."""
    return time.time_ns() // 1_000_000


class IdGenerator:
    """Strictly increasing, UTC-based event ids."""

    def __init__(self, last_id: int = 0, clock: Callable[[], int] = now_ms):
        self._last = int(last_id)
        self._clock = clock
        self._lock = threading.Lock()

    @property
    def last(self) -> int:
        return self._last

    def seed(self, last_id: int) -> None:
        """Never hand out an id at or below ``last_id`` (e.g. the
        newest stored id, read at startup)."""
        with self._lock:
            self._last = max(self._last, int(last_id))

    def next(self) -> int:
        with self._lock:
            candidate = self._clock() * IDS_PER_MS
            self._last = candidate if candidate > self._last else self._last + 1
            return self._last


@dataclass
class Event:
    id: int
    type: str
    payload: dict

    def to_dict(self) -> dict:
        return {"id": self.id, "type": self.type, **self.payload}


class EventBus:
    def __init__(self, ids: Optional[IdGenerator] = None) -> None:
        self._subs: "dict[queue.Queue, dict]" = {}
        self._lock = threading.Lock()
        self.ids = ids or IdGenerator()
        #: Current conversation ref, stamped on stored kinds.
        self.ref: Optional[str] = None
        #: Called with each stored event's dict before broadcast.
        self.sink: Optional[Callable[[dict], None]] = None

    def emit(self, type: str, **payload) -> Event:
        stored = type in STORED_KINDS
        with self._lock:
            if stored and "ref" not in payload and self.ref:
                payload["ref"] = self.ref
            ev = Event(id=self.ids.next(), type=type, payload=payload)
            # Under the lock: the store's order is the id order.
            if stored and self.sink is not None and payload.get("ref"):
                try:
                    self.sink(ev.to_dict())
                except Exception:  # never lose the live event
                    import logging

                    logging.getLogger(__name__).exception(
                        "storing %s failed", type
                    )
            subs = list(self._subs)
        for q in subs:
            q.put_nowait(ev)
        return ev

    def subscribe(self, meta: "Optional[dict]" = None) -> queue.Queue:
        """A queue of live events from now on. ``meta`` tags the
        subscriber (``client``/``client_id`` from the WS ``hello``) —
        presence tracking reads it."""
        q: queue.Queue = queue.Queue()
        with self._lock:
            self._subs[q] = dict(meta or {})
        return q

    def set_meta(self, q: queue.Queue, **meta) -> None:
        """Update a subscriber's identity (hello arrived post-
        subscribe)."""
        with self._lock:
            if q in self._subs:
                self._subs[q].update(meta)

    def unsubscribe(self, q: queue.Queue) -> dict:
        """Drop the subscriber; returns its meta for disconnect
        bookkeeping."""
        with self._lock:
            return self._subs.pop(q, {})

    def client_ids(self, kind: str = "web") -> "list[str]":
        """client_id of every subscriber whose meta.client == kind —
        the presence list (web renderers vs producers like
        'voice')."""
        with self._lock:
            return [
                str(m["client_id"])
                for m in self._subs.values()
                if m.get("client") == kind and m.get("client_id")
            ]

    def clients(self) -> "list[dict]":
        """A copy of every subscriber's meta, in subscription order —
        speaker selection reads ``client``/``client_id``/``focus``."""
        with self._lock:
            return [dict(m) for m in self._subs.values()]

    def connected(self, client_id: str) -> bool:
        with self._lock:
            return any(
                m.get("client_id") == client_id for m in self._subs.values()
            )
