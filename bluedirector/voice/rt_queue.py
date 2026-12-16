"""Bounded real-time queues with drop-oldest eviction.

Audio moving toward a live consumer (the STT stream) must never
accumulate: a backlog is permanent lag, a dropped block is a
momentary glitch. ``queue.Queue(maxsize=…)`` alone blocks the
producer instead — ``DropOldestQueue`` evicts the oldest item to make
room.
"""

import queue


class DropOldestQueue:
    """``queue.Queue``-shaped pipe for real-time audio, bounded by
    item count. Producers put fixed-size audio blocks plus a ``None``
    end sentinel (or an item tuple carrying ``None``); over ``maxsize``
    the oldest items are evicted. Single producer, single consumer —
    the eviction race a second producer would open is not handled.
    """

    def __init__(self, maxsize: int):
        self._q: "queue.Queue" = queue.Queue(maxsize)
        self.dropped = 0

    def put(self, item) -> int:
        """Enqueue ``item``, evicting oldest entries when full —
        except the end sentinel itself (nothing is produced after it,
        so it never sits under a fresh put). Returns how many items
        this put evicted."""
        dropped = 0
        while True:
            try:
                self._q.put_nowait(item)
                break
            except queue.Full:
                try:
                    self._q.get_nowait()
                    dropped += 1
                except queue.Empty:
                    # The consumer drained between the failed put and
                    # the evict — just retry the put.
                    continue
        self.dropped += dropped
        return dropped

    def get(self, timeout=None):
        return (
            self._q.get(timeout=timeout)
            if timeout is not None
            else self._q.get()
        )

    def qsize(self) -> int:
        return self._q.qsize()
