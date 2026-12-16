"""Lazy file IO — list-like JSONL access + batched JSON doc writes.

All reads/writes under ``conversations/`` funnel through this module:

- ``JsonlList`` quacks like ``list[dict]`` over an append-only JSONL
  file: ``append``, ``len``, ``[i]``, ``[-1]``, iteration, ``head``,
  ``tail``.
- ``JsonFile`` holds a whole-document JSON file (``index.json``) whose
  writes are batched through ``TimedFlusher``.
- ``TimedFlusher`` is the shared leading-edge batching primitive —
  first ``put()`` arms a fixed window, later puts merge, expiry
  flushes. NOT debounce.
"""

import collections.abc
import itertools
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_BLOCK = 8192
DEFAULT_DOC_DELAY_S = 2.0


class TimedFlusher:
    """Leading-edge write batching — NOT debounce.

    The first ``put()`` arms a ``threading.Timer``; puts during the
    window merge into the pending payload without extending it; at
    expiry ``writer(payload)`` runs. ``mode="append"`` accumulates
    payloads into a list (one write for N puts); ``mode="replace"``
    keeps only the latest payload.

    The writer is called WITHOUT the flusher lock held, so it may take
    the caller's own lock. On writer failure the payload is restored
    and retried on the next ``put()``/``flush_now()``.
    """

    def __init__(
        self,
        delay_s: float,
        writer: Callable[[object], None],
        mode: str = "append",
    ) -> None:
        if mode not in ("append", "replace"):
            raise ValueError(f"bad mode {mode!r}")
        self._delay = delay_s
        self._writer = writer
        self._mode = mode
        self._lock = threading.RLock()
        self._timer: Optional[threading.Timer] = None
        self._pending: object = [] if mode == "append" else None
        self._closed = False
        # Drains run the writer in capture order — a slow older flush
        # must never land on top of a newer payload (replace) nor
        # interleave its lines (append). ``_put_n`` counts puts so a
        # failed drain restores its payload only while it is still the
        # newest — otherwise the retry would clobber newer writes.
        self._seq = 0
        self._put_n = 0
        self._write_turn = 1
        self._write_cond = threading.Condition()

    def put(self, payload) -> None:
        """Accumulate ``payload`` and arm the window if idle."""
        with self._lock:
            if self._closed:
                raise RuntimeError("TimedFlusher closed")
            self._put_n += 1
            if self._mode == "append":
                self._pending.append(payload)
            else:
                self._pending = payload
            if self._timer is None:
                self._timer = threading.Timer(self._delay, self._expire)
                self._timer.daemon = True
                self._timer.start()

    def pending(self):
        """Unflushed payloads (list for append, object/None for replace)."""
        with self._lock:
            if self._mode == "append":
                return list(self._pending) or None
            return self._pending

    def flush_now(self) -> None:
        """Cancel the timer and flush immediately — every payload
        captured so far is written before returning."""
        with self._lock:
            self._cancel()
        self._drain()
        self._wait_writes()

    def close(self) -> None:
        """Final flush; later ``put()`` calls raise."""
        with self._lock:
            self._closed = True
            self._cancel()
        self._drain()
        # A racing ``_expire`` may still hold the last captured
        # payload mid-write — wait until every capture has landed.
        self._wait_writes()

    def _wait_writes(self) -> None:
        with self._write_cond:
            while self._write_turn <= self._seq:
                self._write_cond.wait()

    # -- internals ----------------------------------------------------

    def _cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expire(self) -> None:
        with self._lock:
            self._timer = None
        self._drain()

    def _drain(self) -> None:
        with self._lock:
            if self._mode == "append":
                if not self._pending:
                    return
                payload, self._pending = self._pending, []
            else:
                if self._pending is None:
                    return
                payload, self._pending = self._pending, None
            self._seq += 1
            seq = self._seq
            put_n = self._put_n
        with self._write_cond:
            while seq != self._write_turn:
                self._write_cond.wait()
            try:
                self._writer(payload)
            except Exception:
                logger.exception(
                    "timed flush failed; keeping pending data"
                )
                with self._lock:
                    if self._mode == "append":
                        self._pending = payload + self._pending
                    elif self._pending is None and self._put_n == put_n:
                        self._pending = payload
            finally:
                self._write_turn += 1
                self._write_cond.notify_all()


class JsonlList(collections.abc.Sequence):
    """List-like view over an append-only JSONL file of dict records.

    The file opens lazily on first use and stays open. Reads grow two
    lazily-filled structures: ``_offsets`` (byte offset per disk line)
    and ``_cache`` (parsed records). An unterminated trailing line —
    a torn write after a crash — is invisible to every read.

    ``write_delay_s == 0`` (default): each ``append`` is written and
    flushed at EOF immediately. ``> 0``: appends go through a
    ``TimedFlusher`` in ``"append"`` mode; buffered lines are still
    visible to all reads.
    """

    def __init__(self, path: str | Path, write_delay_s: float = 0) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._open_lock = threading.Lock()
        self._f = None
        self._closed = False
        self._offsets: list[int] = []
        self._scan_end = 0
        self._cache: dict[int, dict] = {}
        self._flusher: Optional[TimedFlusher] = (
            TimedFlusher(write_delay_s, self._write_lines, mode="append")
            if write_delay_s > 0
            else None
        )

    # -- public API ----------------------------------------------------

    def append(self, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._lock:
            if self._closed:
                raise RuntimeError("JsonlList closed")
            if self._flusher is not None:
                self._flusher.put(line)
            else:
                f = self._file()
                f.write(line.encode("utf-8"))
                f.flush()

    def __len__(self) -> int:
        with self._lock:
            return self._disk_lines() + len(self._pending())

    def __getitem__(self, i):
        if isinstance(i, slice):
            return list(self)[i]
        with self._lock:
            pend = self._pending()
            if i < 0:
                k = -i
                if k <= len(pend):
                    return self._parse(pend[-k])
                raws = self._tail_raw(k - len(pend))
                if len(raws) < k - len(pend):
                    raise IndexError(i)
                return self._parse(raws[0])
            d = self._disk_lines()
            if i >= d + len(pend):
                raise IndexError(i)
            if i >= d:
                return self._parse(pend[i - d])
            if i in self._cache:
                return self._cache[i]
            obj = self._parse(self._raw_at(i))
            self._cache[i] = obj
            return obj

    def __iter__(self):
        i = 0
        while True:
            try:
                yield self[i]
            except IndexError:
                return
            i += 1

    def head(self, n: int) -> list[dict]:
        """First ``n`` records; never reads past them."""
        return list(itertools.islice(self, n))

    def tail(self, n: int) -> list[dict]:
        """Last ``n`` records, pending-buffer-aware."""
        if n <= 0:
            return []
        with self._lock:
            pend = self._pending()
            take = min(n, len(pend))
            objs = [self._parse(l) for l in pend[-take:]] if take else []
            need = n - take
            if need:
                objs = [self._parse(r) for r in self._tail_raw(need)] + objs
            return objs

    def flush_now(self) -> None:
        if self._flusher is not None:
            self._flusher.flush_now()

    def close(self) -> None:
        """Final flush, then close the fd."""
        if self._flusher is not None:
            self._flusher.close()
        with self._lock:
            self._closed = True
            if self._f is not None:
                self._f.close()
                self._f = None

    # -- internals ----------------------------------------------------

    def _file(self):
        if self._f is None:
            with self._open_lock:
                if self._f is None:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    self._f = open(self._path, "a+b")
        return self._f

    def _write_lines(self, lines: list) -> None:
        """TimedFlusher writer: one write for all buffered lines.

        Called outside the flusher lock; O_APPEND writes land at EOF
        regardless of the read position, so no read lock is needed —
        only fd creation is guarded.
        """
        f = self._file()
        f.write("".join(lines).encode("utf-8"))
        f.flush()

    @staticmethod
    def _parse(raw) -> dict:
        return json.loads(raw)

    def _pending(self) -> list:
        if self._flusher is None:
            return []
        return self._flusher.pending() or []

    def _scan_to(self, i: int) -> None:
        """Grow ``_offsets`` until line ``i`` is indexed or EOF/torn tail."""
        f = self._file()
        while i >= len(self._offsets):
            f.seek(self._scan_end)
            raw = f.readline()
            if not raw.endswith(b"\n"):
                return  # EOF or unterminated trailing line
            self._offsets.append(self._scan_end)
            self._scan_end = f.tell()

    def _disk_lines(self) -> int:
        self._scan_to(sys.maxsize)
        return len(self._offsets)

    def _raw_at(self, i: int) -> bytes:
        self._scan_to(i)
        if i >= len(self._offsets):
            raise IndexError(i)
        f = self._file()
        f.seek(self._offsets[i])
        return f.readline()

    def _tail_raw(self, n: int) -> list[bytes]:
        """Last ``n`` complete on-disk lines via backward block reads."""
        f = self._file()
        f.seek(0, os.SEEK_END)
        end = f.tell()
        buf = b""
        while end > 0 and buf.count(b"\n") <= n:
            start = max(0, end - _BLOCK)
            f.seek(start)
            buf = f.read(end - start) + buf
            end = start
        pieces = buf.split(b"\n")
        pieces.pop()  # empty piece after final \n, or unterminated tail
        if end > 0 and pieces:
            pieces.pop(0)  # buf began mid-line
        return pieces[-n:]

    def _invalidate_scan(self) -> None:
        self._offsets.clear()
        self._scan_end = 0
        self._cache.clear()


class JsonFile:
    """Whole-file JSON document with batched timed writes.

    ``data()`` lazy-loads the file once and returns the live cached
    doc; mutations are persisted via ``update(fn)`` or ``touch()``
    (after mutating ``data()`` directly). Writes go through a
    ``TimedFlusher`` in ``"replace"`` mode — N updates inside a window
    produce a single atomic write (tmp file + ``os.replace``).
    """

    def __init__(self, path: str | Path, delay_s: float = DEFAULT_DOC_DELAY_S):
        self._path = Path(path)
        self._lock = threading.RLock()
        self._doc: Optional[dict] = None
        self._closed = False
        self._flusher = TimedFlusher(delay_s, self._write_doc, mode="replace")

    def data(self) -> dict:
        """Live document — mutations persist only via update()/touch()."""
        with self._lock:
            if self._doc is None:
                self._doc = self._read()
            return self._doc

    def update(self, mut: Callable[[dict], None]) -> dict:
        """Apply ``mut(doc)`` and schedule a batched write."""
        with self._lock:
            mut(self.data())
            self._mark()
            return self._doc

    def touch(self) -> None:
        """Schedule a write after mutating ``data()`` directly."""
        with self._lock:
            self.data()
            self._mark()

    def flush_now(self) -> None:
        self._flusher.flush_now()

    def close(self) -> None:
        """Final flush; later update()/touch() calls raise."""
        self._flusher.close()
        with self._lock:
            self._closed = True

    # -- internals ----------------------------------------------------

    def _mark(self) -> None:
        if self._closed:
            raise RuntimeError("JsonFile closed")
        self._flusher.put(
            json.dumps(self._doc, ensure_ascii=False, indent=2) + "\n"
        )

    def _read(self) -> dict:
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            logger.warning("corrupt %s; starting empty", self._path)
            return {}

    def _write_doc(self, text: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self._path)
