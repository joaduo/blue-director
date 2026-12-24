"""Bus protocol + turn plumbing — the ``/events`` peer layer.

The contract lives in docs/reference/event-bus.md. In short:

Client → server WS messages:
  {type:"hello", client:"web"|"voice"|"mobile"|"other", client_id,
   focus?:{conversation}}
  {type:"focus", conversation:<ref>|null, current?:<ref>}
                                           — pin / re-couple (§11)
  {type:"prompt", text, turn_id?, conversation?, on_behalf_of?}  —
      fire and forget, queued per conversation (default: the current
      one); on_behalf_of honored only from voice peers (kept for
      compat — director-side takes submit first-party now)
  {type:"system_note", text, turn_id?, conversation?}  —
      producer kinds only: an infrastructure event that runs as an
      automated turn, never a user prompt
  {type:"interrupt", conversation?}
  {type:"emit", event:{type, ...}}            — internal producers
  {type:"speak_mute", muted}
Server → client: hello_ack (state snapshot, always first), then live
events only — no replay; history is GET /conversations/{ref}/events.

Every turn has a source (who/what started it) and a source_kind:
"user" (a client, the Mac button "voice-server", an HTTP caller) or
"automation" (task, agent, …). The server picks ONE speaker per turn
(speech_assign.target); clients may still decline by source_kind.
Speaker selection ignores message content: an `agent_message` with
`quiet: true` (the agent's `__QUIET__` / `__WAIT_ON__` directives,
bluedirector/directives.py) is never spoken by anyone — a turn whose
only output is quiet resolves a speaker that stays silent, the same
shape as `target: none`. A bare `__QUIET__` emits nothing at all.

State lives on ``app_state.state`` (``api.state``) — everything here
is a module-level helper so the lifespan wiring, the WS handler and
the REST routes share it.
"""

import logging
import threading
import uuid
from collections import OrderedDict
from typing import Optional

from . import directives
from . import mentions as mentions_mod
from .app_state import state
from .events import now_ms

logger = logging.getLogger(__name__)

AUTOMATION = "automation"
USER = "user"


def _presence() -> dict:
    bus = state.bus
    return {
        "web": len(bus.client_ids("web")),
        "voice": len(bus.client_ids("voice")),
        "mobile": len(bus.client_ids("mobile")),
    }


def _emit_presence() -> None:
    state.bus.emit(
        "client_presence",
        last_active=state.last_active,
        **_presence(),
    )


def _session_stamp(ref: Optional[str] = None) -> dict:
    """The turn's conversation ``ref`` (default: the active one) + the
    ACTIVE conversation's version — stamped on live control payloads
    so clients can tell a missed switch (newer version) from a turn
    running in a background conversation (same version, other ref)
    (docs/reference/event-bus.md)."""
    out = {}
    ref = ref or state.bus.ref
    if ref:
        out["ref"] = ref
    version = getattr(state.secretary, "conversation_version", None)
    if version is not None:
        out["conversation_version"] = version
    return out


# -- per-client focus (docs/reference/event-bus.md §11) ------------------------
# Every web/mobile client has a nullable *pinned* focus ref: None =
# coupled (it follows the server-current conversation), a ref =
# decoupled (it shows that conversation whatever the server-current
# one is). In memory only, keyed by the client's stamped identity —
# clients re-announce it in every ``hello``. Bounded LRU maps, so
# ephemeral web ids can't grow them forever.

FOCUS_MAX = 512
ACTIVITY_REFS_MAX = 256
FOLLOWER_KINDS = ("web", "mobile")


def _bounded_set(
    m: "OrderedDict", key, value, limit: Optional[int] = None
) -> None:
    limit = FOCUS_MAX if limit is None else limit
    m[key] = value
    m.move_to_end(key)
    while len(m) > limit:
        m.popitem(last=False)


def _client_key(meta: dict) -> Optional[str]:
    """The identity a web/mobile client is spoken to by — the same
    string its turns' ``source``/``speech_assign.target`` carry."""
    if meta.get("client") not in FOLLOWER_KINDS or not meta.get("client_id"):
        return None
    return _stamped_source(meta)


def _effective_focus(key: str) -> Optional[str]:
    """The conversation client ``key`` shows: its pinned ref, else the
    server-current one."""
    return state.client_focus.get(key) or state.bus.ref


def pinned_focus(key: Optional[str]) -> Optional[str]:
    """The pinned focus of client ``key`` (a stamped turn source), or
    None when coupled or unknown — the tool layer's decoupled check:
    a new/resume_conversation call from a turn a pinned client started
    stays off the global conversation (docs/reference/event-bus.md §11)."""
    if not key:
        return None
    return state.client_focus.get(key)


def _followers(
    ref: Optional[str], kinds: "tuple[str, ...]" = FOLLOWER_KINDS
) -> "list[str]":
    """Connected clients of ``kinds`` whose effective focus is ``ref``,
    in connection order."""
    out: "list[str]" = []
    for m in state.bus.clients():
        if m.get("client") not in kinds:
            continue
        key = _client_key(m)
        if key and key not in out and _effective_focus(key) == ref:
            out.append(key)
    return out


def _note_activity(client: str, ref: Optional[str]) -> None:
    """``client`` started a user turn in ``ref`` — ranks it first
    among that conversation's followers for automated turns."""
    ts = now_ms()
    _bounded_set(state.client_activity, client, ts)
    if ref:
        conv = state.conversation_activity
        per = conv.get(ref)
        if per is None:
            per = OrderedDict()
        _bounded_set(per, client, ts, limit=64)
        _bounded_set(conv, ref, per, limit=ACTIVITY_REFS_MAX)


def _pick_follower(followers: "list[str]", ref: Optional[str]) -> str:
    """The follower most recently active in ``ref``, then the most
    recently active overall (then the global last active), then the
    first connected — deterministic."""
    per = state.conversation_activity.get(ref) or {}
    overall = state.client_activity
    last = state.last_active
    ranked = sorted(
        enumerate(followers),
        key=lambda p: (
            per.get(p[1], 0),
            overall.get(p[1], 0),
            p[1] == last,
            -p[0],
        ),
        reverse=True,
    )
    return ranked[0][1]


def _automation_fallback() -> str:
    """Speaker of an automated turn when no client follows its
    conversation: ``speech.automation_fallback`` (none | voice-server).
    ``voice-server`` clamps to none while the satellite is absent."""
    value = str(state.speech_cfg.get("automation_fallback") or "none")
    if value == "voice-server" and not _voice_speaks():
        return "none"
    return value if value in ("none", "voice-server") else "none"


def _resolve_speaker(
    source: str,
    source_kind: str,
    submitter: Optional[str],
    ref: Optional[str] = None,
) -> str:
    """Who speaks this turn: a client_id, "voice-server" (the Mac
    speaker) or "none" (docs/reference/event-bus.md, "Who speaks"). ``ref`` is
    the turn's conversation (default: the server-current one).

    - muted → none
    - a client's own turn → that client, whatever conversation it is
      in (even if it dropped: it catches up on reconnect); the client
      itself stays silent while it looks at another conversation
    - automation → a connected web/mobile client focused on ``ref``
      (most recently active there first), else the configured
      fallback when ``ref`` is server-current, else none
    - Mac button / mic (source "voice-server") → a connected web
      client focused on ``ref``, else the Mac speaker
    - anything else (HTTP callers) → none; they render their response
    """
    bus = state.bus
    if state.speak_muted:
        return "none"
    ref = ref or bus.ref
    if source_kind == AUTOMATION:
        followers = _followers(ref)
        if followers:
            return _pick_follower(followers, ref)
        if not ref or ref == bus.ref:
            return _automation_fallback()
        return "none"
    if source == "voice-server":
        webs = _followers(ref, ("web",))
        if webs:
            return _pick_follower(webs, ref)
        return "voice-server" if _voice_speaks() else "none"
    if submitter:
        return submitter
    return "none"


def _voice_speaks() -> bool:
    """The voice satellite is an optional speaker now — a bus client
    hellod as ``client: "voice"`` or nothing says "voice-server"."""
    return bool(state.bus.client_ids("voice"))


def _announce_turn(
    turn_id: str,
    source: str,
    submitter: Optional[str],
    source_kind: str = USER,
    ref: Optional[str] = None,
    stt: Optional[dict] = None,
) -> str:
    """Resolve + emit this turn's speech assignment before content
    starts streaming, and remember it for the snapshot and for
    reassignment. A user turn from a client makes that client the
    last active one (globally and in ``ref``). ``ref`` is the
    conversation the turn is bound to (default: the server-current
    one). ``stt`` is a forwarded take's engine identity
    (``stt_client_fields``) — echoed on ``speech_assign`` and kept in
    the assignment so the turn's ``turn_end`` close carries it too."""
    ref = ref or state.bus.ref
    if source_kind == USER and (submitter or source == "voice-server"):
        state.last_active = submitter or source
        if submitter:
            _note_activity(submitter, ref)
    target = _resolve_speaker(source, source_kind, submitter, ref)
    state.assignments[turn_id] = {
        "target": target,
        "source": source,
        "source_kind": source_kind,
        "submitter": submitter,
        "started_id": state.bus.ids.last,
        "ref": ref,
        **({"stt": stt} if stt else {}),
    }
    state.bus.emit(
        "speech_assign",
        turn_id=turn_id,
        target=target,
        source=source,
        source_kind=source_kind,
        **({"stt": stt} if stt else {}),
        **_session_stamp(ref),
    )
    return target


def _end_turn(
    turn_id: str,
    interrupted: bool = False,
    error: Optional[str] = None,
) -> None:
    a = state.assignments.pop(turn_id, None) or {}
    state.bus.emit(
        "turn_end",
        turn_id=turn_id,
        interrupted=interrupted,
        # Stored in the turn's own conversation, not the active one.
        **({"ref": a["ref"]} if a.get("ref") else {}),
        **({"source": a["source"]} if a.get("source") else {}),
        **({"source_kind": a["source_kind"]} if a.get("source_kind") else {}),
        **({"error": error} if error else {}),
        **({"stt": a["stt"]} if a.get("stt") else {}),
    )


def _retargetable(a: dict) -> bool:
    """Open automated turns and Mac-button turns follow attention; a
    client's own user turn keeps its submitter."""
    if a.get("source_kind", USER) == AUTOMATION:
        return True
    return a.get("source") == "voice-server" and not a.get("submitter")


def _target_valid(a: dict) -> bool:
    """The turn's current speaker is still a connected client focused
    on the turn's conversation."""
    target = a.get("target")
    if target in (None, "none", "voice-server"):
        return False
    kinds = FOLLOWER_KINDS if a.get("source_kind") == AUTOMATION else ("web",)
    return target in _followers(a.get("ref") or state.bus.ref, kinds)


def _retarget_open_turns(
    only_target: Optional[str] = None, automation_only: bool = False
) -> None:
    """Attention moved (server-current switch, a client's focus, a
    disconnect): re-resolve open automated / Mac-button turns whose
    speaker no longer watches their conversation. A new
    ``speech_assign`` goes out only when the target actually changes;
    user turns of a client never move. Server mute freezes targets."""
    if state.speak_muted:
        return
    for turn_id, a in list(state.assignments.items()):
        if not _retargetable(a):
            continue
        if automation_only and a.get("source_kind") != AUTOMATION:
            continue
        if only_target is not None and a.get("target") != only_target:
            continue
        if _target_valid(a):
            continue
        kind = a.get("source_kind", USER)
        target = _resolve_speaker(a["source"], kind, None, a.get("ref"))
        if target == a.get("target"):
            continue
        a["target"] = target
        state.bus.emit(
            "speech_assign",
            turn_id=turn_id,
            target=target,
            source=a["source"],
            source_kind=kind,
            **({"stt": a["stt"]} if a.get("stt") else {}),
            **_session_stamp(a.get("ref")),
        )
        logger.info("turn %s retargeted -> %s", turn_id, target)


def _reassign_after_disconnect(client_id: Optional[str]) -> None:
    """A speaker dropped mid-turn. A user turn keeps its submitter (it
    catches up from REST when it reconnects — moving it would speak it
    twice); an automated turn moves to the next follower of its
    conversation."""
    if not client_id:
        return
    _retarget_open_turns(only_target=client_id, automation_only=True)


def _stamped_source(meta: dict) -> str:
    """Authoritative prompt source from the WS identity — clients do
    not get to declare who they are."""
    kind, cid = meta.get("client"), meta.get("client_id")
    if kind == "voice":
        return "voice-server"
    if kind == "web" and cid:
        cid = str(cid)
        return cid if cid.startswith("webclient-") else f"webclient-{cid}"
    return str(cid or "ws")


def retarget_after_switch(ref: str) -> None:
    """The server-current conversation switched to ``ref``: coupled
    clients now look there, so open automated turns elsewhere move to
    a client still focused on them, or to ``none``
    (docs/reference/event-bus.md §10–11)."""
    _retarget_open_turns()


def _canonical_focus(ref: str) -> Optional[str]:
    """A focus request's canonical ref, or None when unknown."""
    if ref == "current":
        return state.bus.ref
    store = state.sessions
    if store is None:
        return ref
    try:
        return store.resolve(ref)
    except Exception:
        return None


def _coupled_followers(exclude: str) -> "list[str]":
    """Connected web/mobile clients (other than ``exclude``) following
    the global conversation — no pinned focus."""
    focus = state.client_focus
    out: "list[str]" = []
    for m in state.bus.clients():
        key = _client_key(m)
        if key and key != exclude and key not in out and not focus.get(key):
            out.append(key)
    return out


def _lead_global(key: str, current) -> None:
    """Leader rule on an explicit couple (docs/reference/event-bus.md §11): with
    no other coupled follower connected, the global conversation moves
    to what the coupling client shows (``current``) instead of the
    client jumping. The voice server never counts."""
    if current in (None, "") or _coupled_followers(key):
        return
    ref = _canonical_focus(str(current))
    if ref is None or ref == state.bus.ref:
        return
    try:
        state.secretary.resume(ref)
    except Exception:
        logger.exception("leader couple: resume %s failed", ref)
        return
    logger.info("bus focus: %s leads the global conversation -> %s", key, ref)


def _set_focus(
    q, meta: dict, conversation, retarget: bool = True, current=None
) -> None:
    """Pin (a ref) or couple (None) the client behind ``meta``. An
    unknown ref leaves the previous focus unchanged and emits
    ``focus_refused``. ``current`` (couple only) — what the client
    shows as it couples — applies the leader rule."""
    key = _client_key(meta)
    if not key:  # producers (the voice server) are always coupled
        return
    focus = state.client_focus
    ref = None
    if conversation not in (None, ""):
        ref = _canonical_focus(str(conversation))
        if ref is None:
            state.bus.emit(
                "focus_refused",
                client_id=key,
                conversation=conversation,
                reason="unknown_conversation",
            )
            return
    if ref is None:
        # Before this client counts as coupled, so it doesn't block
        # its own leadership.
        _lead_global(key, current)
    state.bus.set_meta(q, focus=ref)
    if key in focus and focus[key] == ref:
        return
    _bounded_set(focus, key, ref)
    logger.info("bus focus: %s -> %s", key, ref or "(coupled)")
    if retarget:
        _retarget_open_turns()


def _turn_interrupted(turn_id: str) -> bool:
    sec = state.secretary
    fn = getattr(sec, "turn_interrupted", None)
    if fn is not None:
        return bool(fn(turn_id))
    return bool(sec.last_turn_interrupted)


def _drain_turn(
    text: str,
    source: str,
    turn_id: str,
    source_kind: str = USER,
    conversation: Optional[str] = None,
    mentions: Optional[list] = None,
) -> None:
    """Drain respond_stream to completion — the turn lives on the
    bus, not on the submitter's connection."""
    interrupted, error = False, None
    kwargs = {"conversation": conversation} if conversation else {}
    try:
        for _ in state.secretary.respond_stream(
            text,
            source,
            turn_id=turn_id,
            source_kind=source_kind,
            mentions=mentions,
            **kwargs,
        ):
            pass
        interrupted = _turn_interrupted(turn_id)
    except Exception as e:
        logger.exception("bus turn %s failed", turn_id)
        error = str(e)
    _end_turn(turn_id, interrupted, error)


def _run_turn(
    text: str,
    source: str,
    turn_id: str,
    submitter: Optional[str],
    source_kind: str = USER,
    conversation: Optional[str] = None,
    extra: Optional[dict] = None,
) -> None:
    _announce_turn(
        turn_id, source, submitter, source_kind, conversation,
        stt=(extra or {}).get("stt"),
    )
    _drain_turn(
        text,
        source,
        turn_id,
        source_kind,
        conversation,
        mentions=(extra or {}).get("mentions"),
    )


def run_queued_turn(
    text: str,
    source: str,
    turn_id: str,
    source_kind: str,
    ref: str,
    extra: Optional[dict] = None,
) -> None:
    """A prompt the secretary dequeued for conversation ``ref`` — runs
    on the queue's drainer thread like any bus turn. A batch dequeue
    joins several queued prompts into ``text``: every folded turn_id
    is closed ``merged`` at once — its prompt runs inside this turn,
    so no tracker may wait on a turn that will never start."""
    extra = extra or {}
    _announce_turn(
        turn_id, source, extra.get("submitter"), source_kind, ref,
        stt=extra.get("stt"),
    )
    merged_stt = extra.get("merged_stt") or {}
    for folded in extra.get("merged_turn_ids") or []:
        state.assignments.pop(folded, None)
        state.bus.emit(
            "turn_end",
            turn_id=folded,
            interrupted=False,
            merged=True,
            merged_into=turn_id,
            ref=ref,
            **({"stt": merged_stt[folded]} if merged_stt.get(folded) else {}),
        )
    _drain_turn(
        text,
        source,
        turn_id,
        source_kind,
        ref,
        mentions=extra.get("mentions"),
    )


def _submit_prompt(
    text: str,
    source: str,
    turn_id: str,
    submitter: Optional[str],
    conversation: Optional[str] = None,
    stt: Optional[dict] = None,
    source_kind: str = USER,
    mentions: Optional[list] = None,
) -> dict:
    """Route a prompt through the conversation's queue: it runs
    now when the conversation is free, else after the turns ahead of
    it. A refused prompt (unknown conversation, store conflict) closes
    its turn with an error so the submitter stops waiting. ``stt`` is
    a forwarded take's engine identity (``stt_client_fields``) — it
    rides the queue's ``extra`` channel onto the turn's
    ``speech_assign``/``turn_end``. ``source_kind`` is ``"user"`` for
    prompts and ``"automation"`` for producer ``system_note``s."""
    sec = state.secretary
    extra = {"stt": stt} if stt else {}
    if submitter:
        extra["submitter"] = submitter
    mentions = mentions_mod.normalize_mentions(mentions)
    if mentions:
        extra["mentions"] = mentions
    submit = getattr(sec, "submit", None)
    if submit is None:  # minimal secretaries (tests): run at once
        threading.Thread(
            target=_run_turn,
            args=(text, source, turn_id, submitter, source_kind,
                  conversation, extra or None),
            daemon=True,
        ).start()
        return {"turn_id": turn_id, "queued": False}
    try:
        return submit(
            text,
            source,
            turn_id=turn_id,
            source_kind=source_kind,
            conversation=conversation,
            extra=extra or None,
        )
    except KeyError:
        _end_turn(turn_id, error=f"unknown conversation {conversation!r}")
        return {"turn_id": turn_id, "error": "unknown_conversation"}
    except Exception as e:
        logger.exception("prompt %s refused", turn_id)
        _end_turn(turn_id, error=str(e))
        return {"turn_id": turn_id, "error": str(e)}


def _submit_note(
    text: str,
    source: str,
    turn_id: str,
    conversation: Optional[str] = None,
) -> dict:
    """A producer-reported infrastructure event (the bus
    ``system_note`` — e.g. an SMS delivery failure): the same
    per-conversation queue as a prompt, but always an automated turn —
    ``source_kind`` ``"automation"``, no submitter, the source stamped
    from the peer's hello identity so it cannot be spoofed."""
    return _submit_prompt(
        text, source, turn_id, None, conversation,
        source_kind=AUTOMATION,
    )


def run_automated_turn(text: str, source: str) -> str:
    """A turn nobody typed: a dispatch note, a reminder, a webhook.
    Runs synchronously on the caller's thread; returns its turn_id."""
    turn_id = uuid.uuid4().hex[:8]
    _run_turn(text, source, turn_id, None, AUTOMATION)
    return turn_id


def publish_spontaneous(texts: list, ref: Optional[str] = None) -> None:
    """Messages the agent wrote between turns: already written, so
    they become an automated turn (source "agent") of their own
    instead of riding on the next user turn. ``ref``: the conversation
    whose agent wrote them (default: the active one).

    Items are ``(text, quiet)`` pairs already classified by the
    secretary, or raw strings classified here: a bare ``__QUIET__``
    is dropped, ``__QUIET__ <body>`` goes out as ``quiet: true``
    (never spoken — docs/reference/event-bus.md, "Message directives")."""
    messages = []
    for item in texts:
        if isinstance(item, str):
            d = directives.classify(item)
            if d.kind == directives.DROP:
                continue
            messages.append((d.text, d.quiet))
        else:
            messages.append((item[0], bool(item[1])))
    if not messages:
        return
    turn_id = uuid.uuid4().hex[:8]
    _announce_turn(turn_id, "agent", None, AUTOMATION, ref)
    for i, (text, quiet) in enumerate(messages):
        state.bus.emit(
            "agent_message",
            turn_id=turn_id,
            source="agent",
            source_kind=AUTOMATION,
            text=text,
            interrupted=False,
            n=i,
            **({"quiet": True} if quiet else {}),
            **state.secretary.reply_lang(text),
            **({"ref": ref} if ref else {}),
        )
    _end_turn(turn_id)


def _unqueue_prompt(turn_id: str, conversation: Optional[str]) -> Optional[str]:
    """Drop a waiting prompt from its conversation's queue (bus
    ``unqueue`` / ``DELETE /conversations/{ref}/queued/{turn_id}``).
    The prompt never ran: its turn is closed (``turn_end``
    ``interrupted`` + ``unqueued``) so every tracker — submitter, voice
    server, phone — stops waiting on it. Returns the ref, or None when
    it was not waiting (already started, or unknown)."""
    drop = getattr(state.secretary, "drop_queued", None)
    if drop is None:
        return None
    ref = drop(turn_id, conversation)
    if ref is not None:
        state.assignments.pop(turn_id, None)
        state.bus.emit(
            "turn_end",
            turn_id=turn_id,
            interrupted=True,
            ref=ref,
            unqueued=True,
        )
    return ref


def _handle_client_msg(q, meta: dict, msg: dict) -> None:
    t = msg.get("type")
    if t == "hello":
        meta["client"] = str(msg.get("client") or "web")
        meta["client_id"] = str(
            msg.get("client_id") or uuid.uuid4().hex[:8]
        )
        state.bus.set_meta(q, **meta)
        logger.info("bus hello: %s (%s)", meta["client_id"], meta["client"])
        # Restored focus (absent = coupled); announced in the hello so
        # it holds before the client's first prompt.
        focus = msg.get("focus")
        pinned = focus.get("conversation") if isinstance(focus, dict) else None
        _set_focus(q, meta, pinned, retarget=bool(pinned))
        _emit_presence()
        # Held on-call verdicts replay to the first human client's
        # hello — deliver-once; producers (voice) never take them.
        if meta["client"] in FOLLOWER_KINDS:
            take = getattr(
                state.secretary, "take_pending_verdicts", None
            )
            if callable(take):
                for v in take():
                    state.bus.emit("pending_verdict", **v)
    elif t == "focus":
        _set_focus(
            q, meta, msg.get("conversation"), current=msg.get("current")
        )
    elif t == "prompt":
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        turn_id = str(msg.get("turn_id") or uuid.uuid4().hex[:8])
        source = _stamped_source(meta)
        submitter = (
            meta.get("client_id")
            if meta.get("client") in ("web", "mobile")
            else None
        )
        if meta.get("client") == "web":
            submitter = source  # "webclient-<id>", the id it hello'd with
        if meta.get("client") == "voice" and msg.get("on_behalf_of"):
            # The voice server vouches for its HTTP requester (a
            # /transcribe upload naming its bus client_id).
            source = submitter = str(msg["on_behalf_of"])
        conversation = str(msg.get("conversation") or "") or None
        _submit_prompt(
            text,
            source,
            turn_id,
            submitter,
            conversation,
            mentions=msg.get("mentions"),
        )
    elif t == "system_note":
        # Producer-only intake: an infrastructure event (e.g. an SMS
        # delivery failure) that must not be stored as a user prompt —
        # it runs as an automated turn on the conversation's queue.
        # web/mobile clients and unhello'd peers can't send these;
        # empty ones are ignored like empty prompts.
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        if not meta.get("client") or meta["client"] in FOLLOWER_KINDS:
            logger.warning(
                "system_note refused from %s peer",
                meta.get("client") or "unidentified",
            )
            return
        _submit_note(
            text,
            _stamped_source(meta),
            str(msg.get("turn_id") or uuid.uuid4().hex[:8]),
            str(msg.get("conversation") or "") or None,
        )
    elif t == "unqueue":
        turn_id = str(msg.get("turn_id") or "")
        if not turn_id:
            return
        _unqueue_prompt(turn_id, str(msg.get("conversation") or "") or None)
    elif t == "interrupt":
        conversation = msg.get("conversation")
        if conversation:
            state.secretary.interrupt(conversation=str(conversation))
        else:
            state.secretary.interrupt()
    elif t == "emit":
        ev = msg.get("event") or {}
        if ev.get("type"):
            state.bus.emit(
                str(ev["type"]),
                **{k: v for k, v in ev.items() if k != "type"},
            )
    elif t == "speak_mute":
        state.speak_muted = bool(msg.get("muted"))
        state.bus.emit(
            "speak_mute", muted=state.speak_muted
        )


def _snapshot() -> dict:
    """hello_ack payload: everything a client needs to start, since the
    socket replays nothing."""
    sec = state.secretary
    info = sec.session_info()
    info.pop("memory", None)
    queued = getattr(sec, "queued_snapshot", None)
    return {
        **info,
        "server_time": now_ms(),
        "muted": state.speak_muted,
        "presence": _presence(),
        "last_active": state.last_active,
        "open_turns": [
            {
                "turn_id": turn_id,
                "source": a["source"],
                "source_kind": a.get("source_kind", USER),
                "target": a["target"],
                "started_id": a.get("started_id"),
                **(
                    {"ref": a.get("ref") or state.bus.ref}
                    if (a.get("ref") or state.bus.ref)
                    else {}
                ),
            }
            for turn_id, a in list(state.assignments.items())
        ],
        # Prompts waiting per conversation {ref: [{turn_id, text, …}]}.
        "queued": queued() if queued is not None else {},
    }
