"""Conversation forks: seed a NEW conversation from a slice of an
existing one — mixed into ``Secretary``.

Two modes share one operation (``POST /conversations/{ref}/fork``):

- ``quote`` — copy the chosen range of visible messages (user/agent
  ``msg`` records around the anchor bubble) into a new conversation,
  each stored next to a synthetic ``journal`` event in real-turn
  order so the stage renders the same bubbles and they stay
  anchorable for nested forks, plus provenance. The new conversation
  binds no agent session: its first turn creates one and the resume
  primer hands it the quoted transcript + where it came from
  (``_agent_chat_primer`` reads the ``forked_from`` meta record).
- ``full`` — fork the source's bound agent session at the backend
  step the anchor maps to (sidecar ``steps``/``fork``: a node id for
  devin, a message uuid for claude), copy every non-meta record up to
  the anchor and bind the new conversation to the forked session.
  Unmappable anchors, unbound or unforkable sessions degrade to a
  quote of ``[0, anchor]`` — the response reports the fallback. A
  session fork carries transcript/context only, never file state.
"""

import logging
from datetime import datetime
from typing import Optional

from .core import ConvContext

logger = logging.getLogger(__name__)

#: Slider cap — messages before/after the anchor in a quote slice.
QUOTE_RANGE_MAX = 50

#: Page cap for the agent-facing cross-conversation history tool.
HISTORY_TOOL_MAX = 100


class ForkError(Exception):
    """Structured fork failure — ``detail`` is the REST error body;
    ``conversation_busy`` maps to 409, the rest to 400."""

    def __init__(self, code: str, message: str, **detail) -> None:
        self.detail = {"code": code, "message": message, **detail}
        super().__init__(message)


def _msg_records(records: "list[dict]") -> "list[dict]":
    """The quotable stream — ``msg`` records of role user/agent with
    their index inside ``records``."""
    return [
        {
            "index": i,
            "role": r.get("role"),
            "text": str(r.get("text") or ""),
            "ts": r.get("ts"),
            "source": r.get("source"),
        }
        for i, r in enumerate(records)
        if r.get("kind") == "msg" and r.get("role") in ("user", "agent")
    ]


def _journal_event_ids(records: "list[dict]") -> "dict[int, int]":
    """msg-record index -> id of the stored ``journal`` event that
    carried its frame — the ``anchor_event_id`` a bubble reports.

    Pairing is sequential over file order, which meets in the middle
    for the two roles: a turn stores its ``msg user`` record BEFORE
    the journal ``user_message`` frame lands, but its ``msg agent``
    records AFTER the ``message`` frames (``_finalize``). Unpaired
    frames — automation prompts (``msg system`` records are never
    queued) and journal reads lost to a cursor reset — are dropped so
    they can't steal a later pair.

    One exception gets a second pass: conversations seeded by a quote
    before the interleaved-seed fix stored every ``msg`` record first
    and all journal frames afterwards, so every agent bubble drifted
    unpaired (pending_agent filled only after the last msg record).
    Leftover ``message`` frames always sit AFTER a stray ``msg agent``
    in file order, so the leftovers pair ordinally."""
    pairs: "dict[int, int]" = {}
    pending_user: "list[int]" = []
    pending_agent: "list[int]" = []
    stray_agent: "list[int]" = []
    for i, r in enumerate(records):
        if r.get("kind") == "event" and r.get("type") == "journal":
            kind = (r.get("frame") or {}).get("kind")
            if kind == "user_message" and pending_user:
                pairs[pending_user.pop(0)] = r.get("id")
            elif kind == "message":
                pending_agent.append(r.get("id"))
        elif r.get("kind") == "msg":
            if r.get("role") == "user":
                pending_user.append(i)
            elif r.get("role") == "agent":
                if pending_agent:
                    pairs[i] = pending_agent.pop(0)
                else:
                    stray_agent.append(i)
    for i, event_id in zip(stray_agent, pending_agent):
        pairs[i] = event_id
    return pairs


def _anchor_index(
    records: "list[dict]",
    msgs: "list[dict]",
    pairs: "dict[int, int]",
    anchor_event_id: "int | None",
) -> int:
    """Ordinal into ``msgs`` the anchor event names — a paired stored
    ``journal`` event, else a stored ``user_message``/``agent_message``
    echo anchoring the msg record right before it."""
    for k, m in enumerate(msgs):
        if pairs.get(m["index"]) == anchor_event_id:
            return k
    ev = next(
        (
            r
            for r in records
            if r.get("kind") == "event" and r.get("id") == anchor_event_id
        ),
        None,
    )
    role = {"user_message": "user", "agent_message": "agent"}.get(
        (ev or {}).get("type")
    )
    if ev is None or role is None:
        raise ForkError(
            "unknown_anchor",
            f"event {anchor_event_id} is not a message of this "
            "conversation — refetch the message list and retry",
        )
    pos = records.index(ev)
    for j in range(pos - 1, -1, -1):
        if records[j].get("kind") == "msg" and records[j].get("role") == role:
            return next(k for k, m in enumerate(msgs) if m["index"] == j)
    raise ForkError(
        "unknown_anchor",
        f"event {anchor_event_id} has no {role} message to anchor on",
    )


def _pair_frames_to_steps(
    frames: "list[dict]",
    steps: "list[dict]",
    step_kinds: "tuple | None" = None,
) -> "dict[int, dict]":
    """Frame ordinal (within ``frames``) -> step — forward-only
    pairing: each frame takes the first candidate step whose summary
    is a prefix of its text (either direction covers truncation),
    else the next candidate ordinally. ``step_kinds`` restricts
    candidates — claude splits ``user``/``assistant`` steps, devin
    anchors whole turns at ``prompt`` steps."""
    cands = [
        s
        for s in steps
        if s.get("fork_target_node_id") is not None
        and (step_kinds is None or s.get("kind") in step_kinds)
    ]
    out: "dict[int, dict]" = {}
    si = 0
    for fi, f in enumerate(frames):
        text = str((f.get("data") or {}).get("text") or "")
        hit = None
        for j in range(si, len(cands)):
            summary = str(cands[j].get("summary") or "")
            if summary and (
                text.startswith(summary) or summary.startswith(text)
            ):
                hit = j
                break
        if hit is None:
            hit = si if si < len(cands) else None
        if hit is None:
            break
        out[fi] = cands[hit]
        si = hit + 1
    return out


def _iso_epoch(ts: "str | None") -> float:
    """msg-record ts -> epoch seconds for a synthetic journal frame;
    naive stamps (``datetime.now``) stay local like the original."""
    try:
        return datetime.fromisoformat(ts).timestamp() if ts else 0.0
    except ValueError:
        return 0.0


class ForkMixin:
    """Fork/quote a conversation into a new seeded one."""

    # -- provenance -----------------------------------------------------

    def _forked_from_meta(self, ctx: Optional[ConvContext]) -> Optional[dict]:
        """The conversation's latest ``meta.forked_from`` record —
        the provenance the resume primer quotes to the fresh agent."""
        if ctx is None:
            return None
        for r in reversed(list(ctx.session.lines)):
            if r.get("kind") == "meta" and r.get("forked_from"):
                return dict(r["forked_from"])
        return None

    def _conv_plan_names(
        self, canonical: str, entry: Optional[dict]
    ) -> "list[str]":
        """Plan file names in the conversation's plans dir — fork
        provenance, so the seeded conversation names its roots."""
        try:
            d = self._conv_plans_dir(canonical, entry)
        except Exception:
            return []
        if d is None:
            return []
        return sorted(p.name for p in d.glob("*.md"))

    # -- read surface ---------------------------------------------------

    def fork_messages(self, ref: str) -> dict:
        """Quotable messages of a conversation — the client's range
        picker: every user/agent ``msg`` record with the stored
        ``journal`` event id its bubble anchors to (None when the
        pairing drifted — that row can't anchor a fork)."""
        self._require_store()
        canonical = self.store.resolve(ref)
        if canonical is None:
            raise KeyError(f"unknown conversation {ref!r}")
        records = self.store.records(canonical)
        pairs = _journal_event_ids(records)
        return {
            "ref": canonical,
            "messages": [
                {
                    "i": i,
                    "role": m["role"],
                    "event_id": pairs.get(m["index"]),
                    "ts": m["ts"],
                    "preview": m["text"][:120],
                }
                for i, m in enumerate(_msg_records(records))
            ],
        }

    # -- the fork --------------------------------------------------------

    def fork_conversation(
        self,
        ref: str,
        *,
        mode: str = "quote",
        anchor_event_id: "int | None" = None,
        before: int = 0,
        after: int = 0,
        title: Optional[str] = None,
        activate: bool = True,
    ) -> dict:
        """Create a NEW conversation seeded from a slice of ``ref``.

        ``mode=quote`` copies the ``before``/``after``-window around
        the anchor (``msg`` records + synthetic journal frames + a
        ``forked_from`` meta + provenance notice); the fresh agent
        session gets it through the resume primer. ``mode=full``
        forks the bound agent session at the anchor's step and copies
        all records up to the anchor, binding the new conversation to
        the fork — degrading to a ``[0, anchor]`` quote when the
        session can't fork (response ``fallback: "quote"`` +
        ``fallback_reason``); the title still carries the requested
        ``(fork)`` suffix."""
        self._require_store()
        canonical = self.store.resolve(ref)
        if canonical is None:
            raise KeyError(f"unknown conversation {ref!r}")
        mode = (mode or "quote").strip().lower()
        if mode not in ("quote", "full"):
            raise ForkError(
                "invalid_mode",
                f"unknown fork mode {mode!r}",
                valid=["quote", "full"],
            )
        records = self.store.records(canonical)
        msgs = _msg_records(records)
        if not msgs:
            raise ForkError(
                "empty_history",
                f"{canonical} has no quotable messages yet",
            )
        anchor = _anchor_index(
            records, msgs, _journal_event_ids(records), anchor_event_id
        )
        if mode == "full":
            try:
                return self._full_fork(
                    canonical,
                    records,
                    msgs,
                    anchor,
                    title=title,
                    activate=activate,
                )
            except ForkError as e:
                if e.detail["code"] == "conversation_busy":
                    raise
                logger.info(
                    "full fork of %s unavailable (%s) — quoted copy",
                    canonical,
                    e,
                )
                return self._quote_fork(
                    canonical,
                    records,
                    msgs,
                    0,
                    anchor + 1,
                    anchor,
                    title=title,
                    activate=activate,
                    fallback=e.detail["message"],
                    requested="full",
                )
        lo = max(0, anchor - max(0, min(int(before or 0), QUOTE_RANGE_MAX)))
        hi = min(
            len(msgs),
            anchor + max(0, min(int(after or 0), QUOTE_RANGE_MAX)) + 1,
        )
        return self._quote_fork(
            canonical,
            records,
            msgs,
            lo,
            hi,
            anchor,
            title=title,
            activate=activate,
        )

    def _quote_fork(
        self,
        canonical: str,
        records: "list[dict]",
        msgs: "list[dict]",
        lo: int,
        hi: int,
        anchor: int,
        *,
        title: Optional[str],
        activate: bool,
        fallback: Optional[str] = None,
        requested: str = "quote",
    ) -> dict:
        """New conversation seeded with an extract of visible
        messages — the quoted ``msg`` records (history the resume
        primer hands to the fresh agent session) plus synthetic
        ``journal`` frames so the stage renders the same bubbles.

        The seed interleaves each ``msg`` record with its journal
        frame in real-turn order — a ``user_message`` frame lands
        after its ``msg user``, a ``message`` frame before its
        ``msg agent`` — so ``_journal_event_ids`` pairs every
        bubble. ``requested`` is the mode the caller asked for: a
        degraded ``full`` fork keeps the ``(fork)`` title suffix
        (``fallback`` already reports the downgrade)."""
        slice_msgs = msgs[lo:hi]
        entry = self.store.entry(canonical) or {}
        src_title = entry.get("title") or canonical
        plans = self._conv_plan_names(canonical, entry)
        meta = {
            "kind": "meta",
            "forked_from": {
                "mode": "quote",
                "ref": canonical,
                "title": src_title,
                "plans": plans,
                "anchor": anchor,
                "range": [lo, hi],
                "messages": len(slice_msgs),
            },
        }
        seed: "list[dict]" = []
        for n, m in enumerate(slice_msgs):
            rec = {
                "kind": "msg",
                "role": m["role"],
                "source": m.get("source") or "fork",
                "text": m["text"],
                "ts": m["ts"] or datetime.now().isoformat(),
            }
            frame = {
                "kind": "event",
                "type": "journal",
                "frame": {
                    "seq": n + 1,
                    "kind": "user_message"
                    if m["role"] == "user"
                    else "message",
                    "data": {"text": m["text"]},
                    "ts": _iso_epoch(m["ts"]),
                },
            }
            if m["role"] == "user" and m.get("source"):
                frame["source"] = m["source"]
            seed += [rec, frame] if m["role"] == "user" else [frame, rec]
        n = len(slice_msgs)
        note = (
            f"Quoted {n} message{'s' if n != 1 else ''} from "
            f"“{src_title}” ({canonical})"
        )
        if plans:
            note += f" — plans: {', '.join(plans)}"
        out = self._seed_fork(
            entry,
            title
            or self._fork_title(
                src_title, "fork" if requested == "full" else "quote"
            ),
            seed,
            meta,
            note,
            activate=activate,
        )
        out["mode"] = "quote"
        out["messages"] = n
        if fallback is not None:
            out["fallback"] = "quote"
            out["fallback_reason"] = fallback
        return out

    def _full_fork(
        self,
        canonical: str,
        records: "list[dict]",
        msgs: "list[dict]",
        anchor: int,
        *,
        title: Optional[str],
        activate: bool,
    ) -> dict:
        """Fork the bound agent session at the step the anchor maps
        to, then copy every non-meta record up to the anchor and bind
        the new conversation to the forked session."""
        with self._lock:
            ctx = self._ctx_for(canonical)
        if not ctx.idle:
            raise ForkError(
                "conversation_busy",
                f"{canonical} has a turn running or prompts queued — "
                "wait for it before forking",
            )
        chat = ctx.agent_chat
        if chat is None or not chat.blue_id:
            raise ForkError(
                "no_agent_binding",
                f"{canonical} has no agent session bound yet — "
                "nothing to fork; a quoted copy still works",
            )
        target = self._fork_anchor_target(ctx, records, msgs, anchor)
        try:
            resp = self._agent_client.fork(chat.blue_id, target)
        except Exception as e:
            raise ForkError(
                "fork_failed", f"agent session fork failed: {e}"
            ) from e
        new_blue_id = resp.get("blue_id")
        if not new_blue_id:
            raise ForkError(
                "fork_failed",
                f"agent session fork returned no blue_id: {resp}",
            )
        entry = self.store.entry(canonical) or {}
        src_title = entry.get("title") or canonical
        plans = self._conv_plan_names(canonical, entry)
        anchor_index = msgs[anchor]["index"]
        keep = [
            dict(r)
            for r in records[: anchor_index + 1]
            if r.get("kind") != "meta"
        ]
        meta = {
            "kind": "meta",
            "forked_from": {
                "mode": "full",
                "ref": canonical,
                "title": src_title,
                "plans": plans,
                "anchor": anchor,
                "messages": anchor + 1,
                "from_blue_id": chat.blue_id,
                "target": target,
            },
        }
        note = (
            f"Forked from “{src_title}” ({canonical}) at message "
            f"{anchor + 1} — the original is untouched"
        )
        if plans:
            note += f" — plans: {', '.join(plans)}"
        out = self._seed_fork(
            entry,
            title or self._fork_title(src_title, "fork"),
            keep,
            meta,
            note,
            agent=chat.agent,
            model=chat.model,
            blue_id=new_blue_id,
            activate=activate,
        )
        out["mode"] = "full"
        out["blue_id"] = new_blue_id
        out["messages"] = anchor + 1
        return out

    def _fork_anchor_target(
        self,
        ctx: ConvContext,
        records: "list[dict]",
        msgs: "list[dict]",
        anchor: int,
    ) -> "int | str":
        """The ``fork_target_node_id`` for the step the anchor message
        maps to.

        The anchor's ordinal among user-side turns (``msg`` records of
        role user + automation's ``system`` — both send a prompt) or
        agent messages lines up with the same-kind journal frame of
        the bound session, and frames pair to forkable steps. Claude
        forks at the anchored message's own step (``user`` or
        ``assistant``); devin forks at the containing turn's prompt
        step — the target itself is whichever
        ``fork_target_node_id`` the step carries (node id vs uuid).

        On a fork/quote-seeded conversation only records after the
        ``meta.forked_from`` marker count — the seed was never a turn
        of the bound session (a fresh one on a quote, a fresh journal
        on a full fork), and a fork-bound session's steps still list
        the copied prefix up to the recorded ``target`` node, which
        marks where post-seed steps start."""
        chat = ctx.agent_chat
        rec_idx = msgs[anchor]["index"]
        role = msgs[anchor]["role"]
        # Records seeded by a fork/quote end at the ``meta.forked_from``
        # record. A quote's seed was never a turn of the bound session
        # (a fresh session is created on the first post-seed turn) and
        # a full fork binds a session whose journal starts empty at the
        # seed — only post-seed msgs line up with session frames, so
        # the seeded prefix stays out of the counts. An anchor inside
        # the prefix counts zero and degrades to a quote.
        seed_end = 0
        forked_from = None
        for i, r in enumerate(records):
            if r.get("kind") == "meta" and r.get("forked_from"):
                seed_end = i + 1
                forked_from = r["forked_from"]
        span = records[seed_end : rec_idx + 1]
        user_turns = sum(
            1
            for r in span
            if r.get("kind") == "msg" and r.get("role") in ("user", "system")
        )
        agent_msgs = sum(
            1 for r in span if r.get("kind") == "msg" and r.get("role") == "agent"
        )
        try:
            frames = self._agent_client.events(
                chat.blue_id, since=0, kinds="user_message,message"
            )
            steps = chat.steps()
        except Exception as e:
            raise ForkError(
                "fork_unsupported",
                f"session {chat.blue_id} steps/journal unreadable: {e}",
            ) from e
        forkable = [
            s for s in steps if s.get("fork_target_node_id") is not None
        ]
        if not forkable:
            raise ForkError(
                "fork_unsupported",
                f"the {chat.agent} session exposes no forkable steps",
            )
        user_frames = [
            f for f in frames if f.get("kind") == "user_message"
        ]
        agent_frames = [f for f in frames if f.get("kind") == "message"]
        if len(user_frames) < user_turns or len(agent_frames) < agent_msgs:
            raise ForkError(
                "no_anchor",
                "the bound session's journal no longer covers this "
                "message — the session was rebound since",
            )
        if (forked_from or {}).get("mode") == "full":
            # The bound session is itself a fork: its steps still
            # list the copied prefix up to the recorded target — the
            # step carrying that node id is the seed boundary, only
            # steps past it pair to post-seed frames.
            target = forked_from.get("target")
            cut = next(
                (
                    j
                    for j, s in enumerate(forkable)
                    if s.get("fork_target_node_id") == target
                ),
                None,
            )
            if cut is None:
                raise ForkError(
                    "no_anchor",
                    "the bound fork's steps no longer reach the "
                    "recorded seed point — the session was rebound "
                    "since",
                )
            forkable = forkable[cut + 1 :]
        if chat.agent == "claude":
            frames_, step_kinds, pos = (
                (user_frames, ("user",), user_turns)
                if role == "user"
                else (agent_frames, ("assistant",), agent_msgs)
            )
        else:
            # devin/echo: prompt-kind steps anchor at the turn's
            # prompt — an agent-bubble anchor forks at its turn.
            frames_, step_kinds, pos = user_frames, None, user_turns
        pairs = _pair_frames_to_steps(frames_, forkable, step_kinds)
        step = pairs.get(pos - 1)
        if step is None:
            earlier = [k for k in pairs if k <= pos - 1]
            step = pairs[max(earlier)] if earlier else None
        if step is None:
            if 0 < pos <= len(forkable):
                step = forkable[pos - 1]
        if step is None:
            raise ForkError(
                "no_anchor",
                "no forkable step maps to this message",
            )
        return step["fork_target_node_id"]

    # -- the new conversation --------------------------------------------

    @staticmethod
    def _fork_title(src_title: str, suffix: str) -> str:
        title = f"{src_title} ({suffix})"
        return title if len(title) <= 80 else title[:77] + "…"

    def _seed_fork(
        self,
        src_entry: dict,
        title: str,
        seed_records: "list[dict]",
        meta_record: dict,
        note: str,
        *,
        agent: Optional[str] = None,
        model: Optional[str] = None,
        blue_id: Optional[str] = None,
        activate: bool = True,
    ) -> dict:
        """Create the seeded conversation: ``seed_records`` verbatim
        (fresh event ids + this conversation's ref — bookmarks and
        deep links key on both; a quote passes its synthetic journal
        frames inline, interleaved with the msg records so the
        pairing invariant holds), then ``meta_record`` and the
        ``blue_id`` binding for a full fork, then the provenance
        notice as a stored event. Same create/switch/announce flow
        as ``new_session``."""
        projects = list(src_entry.get("projects") or [])
        with self._lock:
            old = self._ctx
            session = self.store.create(title, projects=projects or None)
            for rec in seed_records:
                rec = dict(rec)
                if rec.get("kind") == "event":
                    rec["id"] = self.bus.ids.next()
                    rec["ref"] = session.ref
                session.append(rec)
            session.append(meta_record)
            if blue_id:
                session.append(
                    {
                        "kind": "meta",
                        "blue_id": blue_id,
                        "agent": agent,
                        "model": model,
                    }
                )
            records = list(session.lines)
            if activate:
                ctx = self._open_ctx(session, records, self._recycle(old))
                self._switch_to(ctx, old)
                self._ensure_plans_subdir()
            else:
                ctx = self._open_ctx(session, records)
                with self._using(ctx):
                    self._ensure_plans_subdir()
            self._emit(ctx, "notice", source="fork", text=note)
            chat = ctx.agent_chat
            extra = {"projects": projects} if projects else {}
            self.bus.emit(
                "conversation_created",
                ref=session.ref,
                title=session.title,
                agent=chat.agent if chat else None,
                model=chat.model if chat else None,
                activate=bool(activate),
                **extra,
            )
            logger.info(
                "conversation forked: %s <- %s%s",
                session.ref,
                meta_record["forked_from"]["ref"],
                "" if activate else " (not activated)",
            )
            out = {"ref": session.ref, "title": session.title}
            if projects:
                out["projects"] = projects
            if not activate:
                self._release(ctx)
            return out
