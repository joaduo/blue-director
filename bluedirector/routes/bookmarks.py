"""Bookmark routes — ``/bookmarks/*`` (the web client's saved bubbles)."""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import bookmarks as bms
from ..app_state import state
from ..secretary import ModeConflictError

router = APIRouter()


def _emit_change() -> None:
    """Every mutation broadcasts so other clients refresh their
    bookmark views (live-only control event, never stored)."""
    if state.bus is not None:
        state.bus.emit("bookmarks_changed")


def _conflict() -> None:
    conflict = getattr(state.secretary, "mode_conflict", None)
    if conflict is not None:
        raise ModeConflictError(conflict)


def _detail(e: BaseException) -> str:
    return str(e.args[0]) if e.args else "not found"


@router.get("/bookmarks")
def list_bookmarks(
    q: str = "",
    sort: str = "date",
    order: Optional[str] = None,
    ref: Optional[str] = None,
):
    """Saved message bubbles. ``q`` greps text/context/note/title (a
    hit's ``snippet`` centers on the match); ``sort`` is
    ``date``|``conversation``|``text`` with ``order`` asc|desc
    (default: desc on date, asc elsewhere); ``ref`` scopes the list
    to one conversation. Entries flag ``dead`` when their source
    conversation or message is gone."""
    try:
        return {
            "bookmarks": bms.list_bookmarks(
                state.sessions, q, sort=sort, order=order, ref=ref
            )
        }
    except ValueError as e:
        raise HTTPException(400, str(e))


class BookmarkCreate(BaseModel):
    ref: str
    event_id: int
    note: Optional[str] = None


@router.post("/bookmarks")
def create_bookmark(req: BookmarkCreate):
    """Save a bubble — ``event_id`` is the stored journal event the
    row renders from (``frame_kind`` user_message/message only). The
    message text, its prompting user message (``context``) and the
    conversation title are snapshotted. Idempotent: re-bookmarking
    the same event returns the existing entry (``created: false``)."""
    _conflict()
    try:
        bookmark, created = bms.add_bookmark(
            state.sessions, req.ref, req.event_id, note=req.note
        )
    except KeyError as e:
        raise HTTPException(404, _detail(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    _emit_change()
    return {"bookmark": bookmark, "created": created}


class BookmarkPatch(BaseModel):
    note: Optional[str] = None


@router.patch("/bookmarks/{bid}")
def patch_bookmark(bid: str, req: BookmarkPatch):
    """Edit a bookmark's user note (blank clears it)."""
    _conflict()
    try:
        bookmark = bms.update_bookmark(state.sessions, bid, note=req.note)
    except KeyError as e:
        raise HTTPException(404, _detail(e))
    _emit_change()
    return {"bookmark": bookmark}


@router.delete("/bookmarks/{bid}")
def delete_bookmark(bid: str):
    _conflict()
    try:
        bms.remove_bookmark(state.sessions, bid)
    except KeyError as e:
        raise HTTPException(404, _detail(e))
    _emit_change()
    return {"deleted": bid}


@router.get("/bookmarks/{bid}/target")
def bookmark_target(bid: str):
    """Jump-target resolution — the conversation + message anchor
    (``ref``, ``event_id``, ``frame_kind``). 404 with structured
    ``detail`` (``code``: ``dead_bookmark``) when the source
    conversation or message is gone."""
    try:
        return bms.target(state.sessions, bid)
    except KeyError as e:
        raise HTTPException(404, _detail(e))
    except LookupError as e:
        raise HTTPException(
            404,
            detail={
                "code": "dead_bookmark",
                "message": _detail(e),
            },
        )
