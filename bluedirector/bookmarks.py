"""Message bookmarks — saved message bubbles across conversations.

Bookmarks persist in the session store's ``index.json`` under
``bookmarks`` (``{id: entry}``), like the prompt queues and checkout
claims: they outlive conversation archival and, flagged ``dead`` on
read, even deletion of the source conversation or message.

A bookmark anchors on the *journal* event the bubble renders from:
``event_id`` is the stored bus event id and ``frame_kind`` the agent
journal frame kind (``user_message``/``message``). The client turns
that pair back into the rendered row's anchor.
"""

import uuid
from datetime import datetime
from typing import Optional

from .search import text_hit
from .sessions import SessionStore, _meta_of

#: Journal frame kinds a bubble may be bookmarked on -> bubble role.
BOOKMARKABLE = {"user_message": "user", "message": "agent"}

#: The message text cap stored per bookmark — it is the search corpus;
#: display uses ``snippet``.
TEXT_CAP = 4000
_SNIPPET_CHARS = 160

_SORTS = ("date", "conversation", "text")
_ORDERS = ("asc", "desc")

# Prompt scaffolding stripped from stored frame text so the bookmark
# mirrors the rendered bubble (mirrors agentItems.ts' mappers):
# the resume-transcript primer marker and trailing system notes.
_PRIMER_MARK = "Reply only to what follows.]\n"
_TRAILING_NOTE = "\n\n[System note:"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _snippet(text: str, chars: int = _SNIPPET_CHARS) -> str:
    s = " ".join((text or "").split())
    return s[:chars] + ("…" if len(s) > chars else "")


def _display_text(frame_kind: str, text: str) -> str:
    """Bubble text of a journal frame — primer/system notes off."""
    if frame_kind == "user_message":
        text = text.rpartition(_TRAILING_NOTE)[0] or text
        return text.split(_PRIMER_MARK, 1)[-1].strip()
    body = (text or "").strip()
    if body.startswith("__QUIET__"):
        body = body[len("__QUIET__"):].strip()
    return body


def _event(records: list[dict], event_id: int) -> "dict | None":
    for r in records:
        if r.get("kind") == "event" and r.get("id") == event_id:
            return r
    return None


def _context(records: list[dict], event: dict) -> "str | None":
    """Snippet of the user message prompting the bookmarked reply —
    the nearest earlier ``user_message`` journal frame."""
    last_user: "dict | None" = None
    for r in records:
        if r.get("kind") != "event" or r.get("type") != "journal":
            continue
        if r.get("id") == event.get("id"):
            break
        frame = r.get("frame") or {}
        if frame.get("kind") == "user_message":
            last_user = frame
    if last_user is None:
        return None
    text = _display_text(
        "user_message", str((last_user.get("data") or {}).get("text") or "")
    )
    return _snippet(text) if text else None


def _live_event_ids(
    store: SessionStore, refs: "set[str]"
) -> "dict[str, set[int] | None]":
    """Event ids present per conversation — ``None`` when the
    conversation itself is gone (the bookmark's dead flag)."""
    out: "dict[str, set[int] | None]" = {}
    for ref in refs:
        try:
            out[ref] = {
                int(r["id"])
                for r in store.records(ref)
                if r.get("kind") == "event" and r.get("id") is not None
            }
        except KeyError:
            out[ref] = None
    return out


def _public(
    bookmark_id: str, entry: dict, snippet: str, dead: bool
) -> dict:
    return {
        **entry,
        "id": bookmark_id,
        "snippet": snippet,
        "dead": dead,
    }


def add_bookmark(
    store: SessionStore,
    ref: str,
    event_id: int,
    note: "str | None" = None,
) -> "tuple[dict, bool]":
    """Bookmark one stored journal event — ``(entry, created)``.

    Re-bookmarking the same ``(ref, event_id)`` returns the existing
    entry with ``created=False`` (the bubble toggle is idempotent).
    ``KeyError`` on an unknown conversation or event, ``ValueError``
    when the event is not a bookmarkable message frame.
    """
    canonical = store.resolve(ref)
    if canonical is None:
        raise KeyError(f"unknown conversation {ref!r}")
    event_id = int(event_id)
    records = store.records(canonical)
    ev = _event(records, event_id)
    if ev is None:
        raise KeyError(f"no event {event_id} in {canonical}")
    if ev.get("type") != "journal":
        raise ValueError("only message bubbles can be bookmarked")
    frame = ev.get("frame") or {}
    kind = frame.get("kind")
    role = BOOKMARKABLE.get(kind)
    if role is None:
        raise ValueError(f"frame kind {kind!r} is not bookmarkable")
    for bid, b in store.bookmarks().items():
        if b.get("ref") == canonical and b.get("event_id") == event_id:
            return _public(bid, b, _snippet(b.get("text") or ""), False), False
    text = _display_text(
        kind, str((frame.get("data") or {}).get("text") or "")
    )
    title, _, _ = _meta_of(records)
    entry = {
        "ref": canonical,
        "event_id": event_id,
        "frame_kind": kind,
        "role": role,
        "text": text[:TEXT_CAP],
        # The prompting question — meaningful for agent replies only.
        "context": _context(records, ev) if kind == "message" else None,
        "title": title,
        "created_at": _now(),
        "note": (note or "").strip() or None,
    }
    bid = uuid.uuid4().hex[:8]
    store.save_bookmark(bid, entry)
    return _public(bid, entry, _snippet(text), False), True


def update_bookmark(
    store: SessionStore, bookmark_id: str, note: "str | None" = None
) -> dict:
    """Edit a bookmark's user note (blank clears it)."""
    b = store.bookmarks().get(bookmark_id)
    if b is None:
        raise KeyError(f"unknown bookmark {bookmark_id!r}")
    b["note"] = (note or "").strip() or None
    store.save_bookmark(bookmark_id, b)
    ids = _live_event_ids(store, {str(b.get("ref"))}).get(
        str(b.get("ref"))
    )
    dead = ids is None or b.get("event_id") not in ids
    return _public(bookmark_id, b, _snippet(b.get("text") or ""), dead)


def remove_bookmark(store: SessionStore, bookmark_id: str) -> None:
    if bookmark_id not in store.bookmarks():
        raise KeyError(f"unknown bookmark {bookmark_id!r}")
    store.save_bookmark(bookmark_id, None)


def target(store: SessionStore, bookmark_id: str) -> dict:
    """The jump target — ``{ref, event_id, frame_kind}``.

    ``KeyError`` names an unknown bookmark; ``LookupError`` a dead
    one (source conversation or message gone).
    """
    b = store.bookmarks().get(bookmark_id)
    if b is None:
        raise KeyError(f"unknown bookmark {bookmark_id!r}")
    ref = str(b.get("ref") or "")
    event_id = int(b.get("event_id") or 0)
    try:
        records = store.records(ref)
    except KeyError:
        raise LookupError(f"conversation {ref} is gone") from None
    if _event(records, event_id) is None:
        raise LookupError(f"event {event_id} in {ref} is gone")
    return {
        "ref": ref,
        "event_id": event_id,
        "frame_kind": b.get("frame_kind"),
        "role": b.get("role"),
    }


def _cmp_key(sort: str, pos: "dict[str, int]"):
    """Sort key over a public entry; ``pos`` (the bookmark's insertion
    slot in the index map) breaks ``created_at``'s seconds-precision
    ties — a same-second pair still sorts oldest/newest correctly."""
    def p(b: dict) -> int:
        return pos.get(str(b.get("id")), 0)

    if sort == "conversation":
        return lambda b: (
            (b.get("title") or b.get("ref") or "").lower(),
            b.get("created_at") or "",
            p(b),
        )
    if sort == "text":
        return lambda b: (
            (b.get("text") or "").lower(),
            b.get("created_at") or "",
            p(b),
        )
    return lambda b: (b.get("created_at") or "", p(b))


def list_bookmarks(
    store: SessionStore,
    q: str = "",
    sort: str = "date",
    order: "str | None" = None,
    ref: "str | None" = None,
) -> list[dict]:
    """Bookmarks, newest-first by default.

    ``q`` greps text/context/note/title (a hit carries ``snippet``
    centered on the match; a flat listing snippets the text head).
    ``sort`` is ``date``|``conversation``|``text``; ``order``
    ``asc``|``desc`` (default: desc on date, asc elsewhere). ``ref``
    scopes the list to one conversation. Entries flag ``dead`` when
    their source conversation or message is gone.
    """
    if sort not in _SORTS:
        raise ValueError(f"bad sort {sort!r} (one of {', '.join(_SORTS)})")
    order = (order or ("desc" if sort == "date" else "asc")).lower()
    if order not in _ORDERS:
        raise ValueError(f"bad order {order!r}")
    bookmarks = store.bookmarks()
    if ref:
        canonical = store.resolve(ref)
        bookmarks = {
            k: v
            for k, v in bookmarks.items()
            if v.get("ref") == canonical
        }
    live = _live_event_ids(
        store, {str(b.get("ref")) for b in bookmarks.values()}
    )
    q = (q or "").strip().lower()
    out = []
    for bid, b in bookmarks.items():
        ids = live.get(str(b.get("ref")))
        dead = ids is None or b.get("event_id") not in ids
        if q:
            snippet = next(
                (
                    hit
                    for hit in (
                        text_hit(str(b.get(f) or ""), q)
                        for f in ("text", "context", "note", "title")
                    )
                    if hit
                ),
                None,
            )
            if snippet is None:
                continue
        else:
            snippet = _snippet(b.get("text") or "")
        out.append(_public(bid, b, snippet, dead))
    pos = {bid: i for i, bid in enumerate(bookmarks)}
    out.sort(key=_cmp_key(sort, pos), reverse=order == "desc")
    return out
