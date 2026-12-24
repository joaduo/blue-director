"""Conversation routes — ``/conversations/*``, ``/secretary/models``."""

import uuid
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from .. import mentions as mentions_mod
from ..app_state import state
from ..bus_runtime import _unqueue_prompt
from ..events import now_ms
from ..secretary import (
    ActiveConversationError,
    ConversationChoiceError,
    ForkError,
    ModeConflictError,
)
from ..sessions import archived_view, organize_view
from ..sidecar_client import BlueApiError

router = APIRouter()


class NewConversationRequest(BaseModel):
    title: Optional[str] = None
    #: Agent (devin | claude) + model serving the conversation —
    #: default ``agent.secretary.agent``/``model``. Fixed for the
    #: conversation's life.
    agent: Optional[str] = None
    model: Optional[str] = None
    #: False: create it without switching the server-current
    #: conversation (no ``conversation_changed``) — a decoupled
    #: client pins it locally.
    activate: bool = True
    #: Project names to file it under from record one — registry
    #: validated like a dispatch's ``project`` arg.
    projects: Optional[list[str]] = None


@router.post("/conversations/new")
def new_conversation(req: NewConversationRequest):
    """Open a fresh conversation and switch to it (``activate: false``:
    only create it). 400 with a structured ``detail`` (``code``:
    ``unknown_agent`` | ``invalid_model`` | ``unsupported_backend`` |
    ``unknown_project`` | …) when the agent/model/project choice
    can't be served."""
    extra = {} if req.activate else {"activate": False}
    try:
        return state.secretary.new_session(
            req.title,
            agent=req.agent,
            model=req.model,
            projects=req.projects,
            **extra,
        )
    except ConversationChoiceError as e:
        raise HTTPException(400, detail=e.detail)


class ConversationChoiceRequest(BaseModel):
    ref: Optional[str] = None
    agent: Optional[str] = None
    model: Optional[str] = None


@router.post("/conversations/agent")
def set_conversation_agent(req: ConversationChoiceRequest):
    """Re-pick a conversation's agent/model (``ref`` default: the
    current one) while its agent session doesn't exist yet — 400
    ``session_bound`` once it does (start a new conversation instead),
    ``invalid_model`` / ``unknown_agent`` like ``/conversations/new``."""
    try:
        return state.secretary.set_conversation_choice(
            req.ref, agent=req.agent, model=req.model
        )
    except KeyError:
        raise HTTPException(404, f"unknown conversation {req.ref!r}")
    except ConversationChoiceError as e:
        raise HTTPException(400, detail=e.detail)


@router.get("/secretary/models")
def secretary_models(agent: Optional[str] = Query(None)):
    """Models a secretary agent offers (proxy of the secagent
    sidecar's ``GET /models``) + the choosable ``agents`` and the
    configured defaults — the client's new-conversation picker.
    Blue-agent backend only (400 otherwise)."""
    try:
        return state.secretary.secretary_models(agent)
    except ConversationChoiceError as e:
        raise HTTPException(400, detail=e.detail)
    except BlueApiError as e:
        raise HTTPException(e.status_code, detail=e.detail)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"secretary sidecar unreachable: {e}")


class ResumeRequest(BaseModel):
    ref: str


@router.post("/conversations/resume")
def resume_conversation(req: ResumeRequest):
    try:
        return state.secretary.resume(req.ref)
    except KeyError:
        raise HTTPException(404, f"unknown conversation {req.ref!r}")


class RenameRequest(BaseModel):
    ref: str
    title: str


@router.post("/conversations/rename")
def rename_conversation(req: RenameRequest):
    conflict = state.secretary.mode_conflict
    if conflict is not None:
        raise ModeConflictError(conflict)
    try:
        canonical = state.sessions.rename(req.ref, req.title)
    except KeyError:
        raise HTTPException(404, f"unknown conversation {req.ref!r}")
    return {"ref": canonical, "title": req.title}


class ArchiveRequest(BaseModel):
    ref: str
    archived: bool = True


@router.post("/conversations/archive")
def archive_conversation(req: ArchiveRequest):
    """Hide/show a conversation in listings — visual only, the
    conversation keeps its data and stays resumable."""
    conflict = state.secretary.mode_conflict
    if conflict is not None:
        raise ModeConflictError(conflict)
    try:
        canonical = state.sessions.archive(req.ref, req.archived)
    except KeyError:
        raise HTTPException(404, f"unknown conversation {req.ref!r}")
    return {"ref": canonical, "archived": req.archived}


class OrganizeRequest(BaseModel):
    ref: str
    #: ``None`` leaves the field alone; ``[]`` clears it.
    projects: Optional[list[str]] = None
    tags: Optional[list[str]] = None


@router.post("/conversations/organize")
def organize_conversation(req: OrganizeRequest):
    """File a conversation under project names and free-form tags —
    like archive in that it only changes visual grouping. Project
    names validate against the registry (400 ``unknown_project``);
    tags pass through unchecked."""
    conflict = state.secretary.mode_conflict
    if conflict is not None:
        raise ModeConflictError(conflict)
    try:
        return state.secretary.organize_conversation(
            req.ref, projects=req.projects, tags=req.tags
        )
    except KeyError:
        raise HTTPException(404, f"unknown conversation {req.ref!r}")
    except ConversationChoiceError as e:
        raise HTTPException(400, detail=e.detail)


def _with_current(
    out: dict, session, store, status=None, archived=None, view=None
) -> dict:
    """Annotate a conversations listing with the current session:
    ``current_ref`` plus an ``active`` marker — merged into the list
    even when it lives outside the listed day, as long as it belongs
    in the requested view (``archived`` mode + any ``project``/``tag``
    filters via ``view``). ``status``
    (``{ref: {busy, queued}}``) marks conversations with a turn
    running or prompts waiting."""
    for e in out.get("conversations") or []:
        st = (status or {}).get(e.get("ref"))
        if st:
            e["busy"] = bool(st.get("busy"))
            e["queued"] = int(st.get("queued") or 0)
    out["current_ref"] = session.ref if session else None
    if session is not None:
        entries = out.setdefault("conversations", [])
        hit = next(
            (e for e in entries if e.get("ref") == session.ref), None
        )
        if hit is not None:
            hit["active"] = True
        else:
            entry = store.entry(session.ref)
            if (
                entry is not None
                and archived_view([entry], archived)
                and (view is None or view([entry]))
            ):
                entry["active"] = True
                entries.insert(0, entry)
    return out


def _recent_listing(store, archived: Optional[str] = None) -> dict:
    """MRU conversations (index.json order) enriched with file meta."""
    entries = []
    for e in store.recent():
        entry = store.entry(e["ref"])
        if entry is not None:
            entry["last_used_at"] = e.get("last_used_at")
            entries.append(entry)
    return {"conversations": archived_view(entries, archived)}


@router.get("/conversations")
def list_conversations(
    date: Optional[str] = None,
    recent: bool = False,
    archived: Optional[str] = None,
    project: Optional[str] = None,
    tag: Optional[str] = None,
):
    """``project``/``tag`` filter by filing — a comma string means
    every name must sit on the conversation."""
    if recent:
        out = _recent_listing(state.sessions, archived)
    else:
        out = state.secretary._tool_list_conversations(
            date, archived
        )
    view = lambda es: organize_view(es, project=project, tags=tag)
    out["conversations"] = view(out.get("conversations") or [])
    sec = state.secretary
    status_fn = getattr(sec, "conversation_status", None)
    return _with_current(
        out,
        getattr(sec, "_session", None),
        state.sessions,
        status_fn() if status_fn is not None else None,
        archived=archived,
        view=view,
    )


@router.get("/conversations/{ref:path}/identity")
def conversation_identity(ref: str):
    """Binding fields of any conversation (``GET /session`` shape for
    ``ref``, plus ``active``) without switching to it — a decoupled
    client's identity for the conversation it shows. Its
    ``conversation_version`` is still the SERVER-CURRENT epoch."""
    fn = getattr(state.secretary, "conversation_identity", None)
    if fn is None:
        raise HTTPException(404, "identity unavailable")
    try:
        info = fn(ref)
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")
    return {**info, "server_time": now_ms()}


@router.get("/conversations/{ref:path}/events")
def conversation_events(
    ref: str,
    after: Optional[int] = None,
    before: Optional[int] = None,
    limit: int = 200,
    kinds: Optional[str] = None,
):
    """Stored events of a conversation in a range — the catch-up half
    of the bus contract (docs/reference/event-bus.md). ``ref=current`` is the
    active conversation. ``after=<id>``: oldest first from there
    (``after=0`` = everything); ``before=<id>`` (or neither): the newest
    ``limit`` below it, returned oldest first. ``kinds``: comma list."""
    if after is not None and before is not None:
        raise HTTPException(400, "use either after or before, not both")
    limit = max(0, min(int(limit), 1000))
    kind_set = (
        {k.strip() for k in kinds.split(",") if k.strip()} if kinds else None
    )
    try:
        return state.secretary.events(
            ref, after=after, before=before, limit=limit, kinds=kind_set
        )
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")


class PromptRequest(BaseModel):
    text: str
    source: str = "cli"
    turn_id: Optional[str] = None
    # Structured file references (the web composer's mention chips) —
    # same contract as the bus prompt's `mentions`.
    mentions: Optional[list] = None


@router.post("/conversations/{ref:path}/prompt")
def prompt_conversation(ref: str, req: PromptRequest):
    """Send a prompt to conversation ``ref`` without switching to it:
    runs now when it is free, else waits in its queue (``queued``,
    ``position``). The reply plays out on the bus, tagged with
    ``ref``; a background conversation's turn is not spoken."""
    if not req.text.strip():
        raise HTTPException(400, "empty text")
    secretary = state.secretary
    turn_id = req.turn_id or uuid.uuid4().hex[:8]
    mentions = mentions_mod.normalize_mentions(req.mentions)
    try:
        return secretary.submit(
            req.text,
            req.source,
            turn_id=turn_id,
            conversation=ref,
            extra={"mentions": mentions} if mentions else None,
        )
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")


@router.delete("/conversations/{ref:path}/queued/{turn_id}")
def unqueue_prompt(ref: str, turn_id: str):
    """REST twin of the bus ``unqueue``: take a waiting prompt out of
    ``ref``'s queue. 404 when it is not waiting there (already started,
    or unknown)."""
    if _unqueue_prompt(turn_id, ref) is None:
        raise HTTPException(404, f"prompt {turn_id!r} is not queued in {ref!r}")
    return {"ref": ref, "turn_id": turn_id, "unqueued": True}


@router.get("/conversations/{ref:path}/fork/messages")
def fork_messages(ref: str):
    """Quotable messages of a conversation — the fork picker's range
    list: every user/agent message with the stored ``journal`` event
    id its bubble anchors to (``event_id`` null = not forkable)."""
    try:
        return state.secretary.fork_messages(ref)
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")


class ForkRequest(BaseModel):
    #: ``quote`` copies a message range onto a fresh agent session;
    #: ``full`` forks the bound agent session at the anchor's step and
    #: carries everything up to it (falls back to a ``[0, anchor]``
    #: quote when the session can't fork).
    mode: str = "quote"
    #: Stored event id anchoring the slice — a ``journal`` bubble's
    #: event id (``fork/messages`` lists them).
    anchor_event_id: int
    #: Messages before/after the anchor for a quote — clamped to 50.
    before: int = 0
    after: int = 0
    title: Optional[str] = None
    activate: bool = True


@router.post("/conversations/{ref:path}/fork")
def fork_conversation(ref: str, req: ForkRequest):
    """Create a NEW conversation seeded from a slice of ``ref`` — the
    source stays untouched. 404 unknown ref, 409 while the source has
    a turn running (full fork only), 400 with a structured
    ``ForkError`` detail (``code``: ``unknown_anchor`` |
    ``empty_history`` | ``invalid_mode`` | …) otherwise. A degraded
    full fork reports ``fallback: "quote"``."""
    try:
        return state.secretary.fork_conversation(
            ref,
            mode=req.mode,
            anchor_event_id=req.anchor_event_id,
            before=req.before,
            after=req.after,
            title=req.title,
            activate=req.activate,
        )
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")
    except ForkError as e:
        raise HTTPException(
            409 if e.detail.get("code") == "conversation_busy" else 400,
            detail=e.detail,
        )


@router.delete("/conversations/{ref:path}")
def delete_conversation(ref: str, preview: bool = Query(False)):
    """Delete a stored conversation: pending plans move to Archive
    General, realized plans are deleted and their agent sessions
    purged. Deleting the current one switches first (next MRU, else a
    new untitled one); ``current`` in the answer is the conversation
    bound afterwards. ``?preview=true`` returns the classification
    summary without deleting. 409 while the conversation has a turn
    running, prompts queued, or a linked session can't be purged."""
    try:
        return state.secretary.delete_conversation(
            ref, confirm=not preview
        )
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")
    except ActiveConversationError as e:
        raise HTTPException(409, str(e))


@router.get("/conversations/{ref:path}")
def get_conversation_records(ref: str):
    """Records of a stored conversation; ref may be ``latest``, a bare
    number, ``YYYY-MM-DD/NNN``, ``YYYY-MM-DD%23NNN`` or a title."""
    store = state.sessions
    try:
        records = store.read(ref)
    except KeyError:
        raise HTTPException(404, f"unknown conversation {ref!r}")
    return {"ref": store.resolve(ref), "records": records}
