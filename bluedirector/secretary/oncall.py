"""Secretary on-call secretary + dispatch-finish notes: when no
conversation can take a finished session's note, a lazily-minted
``oncall``-tagged conversation judges the queue (mixed into
``Secretary``).
"""

import logging
import uuid
from pathlib import Path
from typing import Optional
from ..dispatcher import AgentDispatch
from ..events import now_ms
from ..plan_queue import (
    PHASE_AWAITING_COMMIT,
    entry_phase,
)
from .core import ConvContext


logger = logging.getLogger(__name__)



# The on-call secretary: when a notified dispatch finishes and no
# conversation can take the turn, the newest non-archived conversation
# carrying this tag judges the finish — tag + archive flag are the
# whole contract. A lazily minted one carries this title.
ONCALL_TAG = "oncall"
ONCALL_TITLE = "On-call secretary"

# Fallback decision prompt, appended to the prompt the agent sees on
# on-call turns (never stored — the note text stays the clean record).
# ``conversations/oncall.md`` overrides; ``bluedirector/secretary/oncall.md`` is
# the canonical shipped copy.
ONCALL_PROMPT = """\
# On-call secretary turn

This is an automated on-call judgment: a dispatched agent session
finished while no client was connected, and this conversation decides
what the plan queue does next. There is no user to ask right now.

- Clear success -> `plan_queue {"action": "advance", "project":
  "<project>", "checkout": "<checkout>"}` commits the work and
  dispatches the next pending plan.
- Ambiguous or failed finish -> do NOT advance. State the verdict and
  reasoning plainly: they are recorded here and surfaced to the next
  connected client as a pending verdict.
- A plan that did not actually complete -> `plan_queue
  {"action": "fail", ...}` — an honest stop beats committing
  half-done work.
- Never advance on uncertainty. Always end the turn with a short
  verdict."""



class OncallMixin:
    """The on-call secretary and dispatch-finish notes."""

    def notify_dispatch(self, d: AgentDispatch) -> None:
        """Record a system note when an agent session reaches a
        terminal state — always, so the journal stays the truth. The
        composed secretary announce only runs while the session's
        notify flag is on (``AgentDispatch.notify_secretary``); a
        muted session keeps the record and a ``notice`` but skips the
        turn. No conversation to take the note at all → the on-call
        secretary takes it as a headless turn in a lazily-minted
        ``oncall``-tagged conversation and judges the queue."""
        if self._mode_conflict is not None:
            logger.warning(
                "dispatch %s finished during a store mode conflict — "
                "note not recorded",
                d.blue_id,
            )
            return
        note = self._finish_note_head(d)
        try:
            self.claims.finish(
                self.plan_queue.lane_key_for(
                    d.project, d.checkout or ""
                ),
                d,
                probe=self._claim_probe(d),
            )
        except Exception:
            logger.exception(
                "checkout claim finish failed for %s", d.blue_id
            )
        lane = self.plan_queue.mark_finished(d)
        # `__WAIT_ON__` wake-ups: judged on the state right after this
        # finish. Waits in the conversation the note below runs in are
        # resolved silently (named in the note — no second turn); the
        # rest get their own wait-fired turn after it.
        fired = self._collect_fired_waits(d)
        ctx = self._finish_note_ctx(d)
        note_ref = (ctx.ref if ctx is not None else None) or ""
        # A successful finish also leaves the stored merge_offer
        # record — the inline bubble's surface — in the dispatch's
        # own conversation regardless of the notify flag.
        if d.exit_kind == "turn_result":
            self._merge_offer_emit(d, note_ref)
        # The automated turn needs the flag on AND a conversation to
        # run in.
        note_is_turn = d.notify_secretary and ctx is not None
        covered = [
            w for w in fired
            if note_is_turn and (w.get("ref") or "") == note_ref
        ]
        uncovered = [w for w in fired if w not in covered]
        note += self._finish_note_body(d, lane, covered)
        note += "]"
        self._deliver_finish_note(ctx, note, d, lane, note_is_turn)
        for wait in covered:
            self._resolve_wait(wait)
        for wait in uncovered:
            self._fire_wait(wait)

    def _finish_note_head(self, d: AgentDispatch) -> str:
        """The note's opening: session id + project + outcome + usage."""
        outcome = {
            "turn_result": "finished its turn",
            "error": "failed",
            "interrupted": "was interrupted",
        }.get(d.exit_kind or "", d.state or "ended")
        note = (
            f"[System note: the {d.agent} agent session {d.blue_id} "
            f"on project {d.project} ({d.plan_path}) {outcome}."
        )
        usage = d.usage or {}
        if usage.get("total_tokens"):
            note += f" Tokens used: {usage['total_tokens']}."
        return note

    def _finish_note_ctx(self, d: AgentDispatch) -> Optional[ConvContext]:
        """Where the finish note runs: the server-current
        conversation; none current → the first open context (a
        decoupled client's pinned one counts) — except a retired
        (archived) on-call conversation never attends queues again.
        None at all and the session still wants the note spoken → the
        on-call secretary takes the turn in a lazily-minted
        ``oncall``-tagged conversation."""
        ctx = self._ctx
        if ctx is None or self._oncall_retired(ctx):
            ctx = next(
                (
                    c
                    for c in self._contexts.values()
                    if not self._oncall_retired(c)
                ),
                None,
            )
            if ctx is None and d.notify_secretary:
                ctx = self._oncall_ctx()
        return ctx

    def _finish_note_body(
        self,
        d: AgentDispatch,
        lane: Optional[dict],
        covered: "list[dict]",
    ) -> str:
        """The note's tail: the queue's ask (advance / stopped /
        waiting), the waits this turn silently resolves, and the
        finish-publish outcome — the closing ``]`` stays the
        caller's."""
        note = ""
        if lane is not None:
            if lane["stopped"]:
                note += (
                    f" Its plan queue {lane['key']} is stopped"
                    + (
                        f" with {lane['pending']} plan(s) still "
                        "pending"
                        if lane["pending"]
                        else ""
                    )
                    + " — tell the user."
                )
            else:
                note += (
                    " The plan queue wants the plan's work committed "
                    "— call plan_queue (action=advance, "
                    "project=<project>, checkout=<checkout>) to "
                    "commit it"
                    + (
                        f" and dispatch the next of "
                        f"{lane['pending']} waiting plan(s)"
                        if lane["pending"]
                        else ""
                    )
                    + (
                        " — the enqueuer left a note for this advance: "
                        f"\"{lane['note']}\""
                        if lane.get("note")
                        else ""
                    )
                    + "; if the plan did NOT complete, report to "
                    "the user instead of advancing."
                )
        else:
            pending = self.plan_queue.pending_for(
                d.project, d.checkout
            )
            if pending:
                note += (
                    f" The checkout's plan queue has {pending} "
                    "plan(s) waiting."
                )
        if covered:
            note += " Also resolved wait(s): " + "; ".join(
                self._wait_label(w)
                + (f" (\"{w['description']}\")" if w.get("description") else "")
                for w in covered
            ) + "."
        if d.exit_kind == "turn_result":
            # Publish the worker's declared branch to the canonical
            # store + session-tag its head — degrades to a note on
            # any failure, never raises.
            try:
                pub_note = self._finish_publish(d).get("note")
            except Exception:
                logger.exception(
                    "finish publish failed for %s", d.blue_id
                )
                pub_note = "finish publish errored — work left unpublished"
            if pub_note:
                note += f" {pub_note}"
        return note

    def _deliver_finish_note(
        self,
        ctx: Optional[ConvContext],
        note: str,
        d: AgentDispatch,
        lane: Optional[dict],
        note_is_turn: bool,
    ) -> None:
        """Deliver the composed note: an automated turn in the
        resolved conversation (on-call / background / current /
        serverless), or a stored note + ``notice`` when no turn can
        run."""
        if not note_is_turn:
            # The session is muted, or no conversation is open at
            # all: keep the note in the history (the seed
            # conversation when nothing is open — a later turn can
            # still see it), emit the notice, run no turn.
            if ctx is not None:
                ctx.conversation.add("system", "task", note)
            else:
                self.conversation.add("system", "task", note)
            self._emit(ctx, "notice", source="task", text=note)
        elif self._is_oncall_ctx(ctx):
            self._submit_oncall(ctx, note, d, lane)
        elif ctx is not self._ctx:
            # A background context (a decoupled client's pinned
            # conversation) — queue the turn to it; the
            # ``on_automated_turn`` route only binds the current one.
            try:
                self.submit(
                    note,
                    "task",
                    source_kind="automation",
                    conversation=ctx.ref,
                )
            except Exception:
                logger.exception(
                    "background note submit failed: %s", ctx.ref
                )
                ctx.conversation.add("system", "task", note)
                self._emit(ctx, "notice", source="task", text=note)
        elif self.on_automated_turn is not None:
            # The server runs it as a turn and picks who speaks it.
            self.on_automated_turn(note, "task")
        else:  # no server (CLI, tests): same turn, no speaker selection
            self.respond(
                note,
                "task",
                turn_id=uuid.uuid4().hex[:8],
                source_kind="automation",
            )

    # -- on-call secretary (no conversation to take the note) ---------

    def _is_oncall_ctx(self, ctx: Optional[ConvContext]) -> bool:
        """The ctx is an on-call judgment conversation — the
        ``oncall`` tag on its session is the whole contract."""
        return (
            ctx is not None
            and ONCALL_TAG in (ctx.session.tags or [])
        )

    def _oncall_active(self, ctx: Optional[ConvContext]) -> bool:
        """A live on-call conversation — ``oncall``-tagged, not
        archived."""
        return self._is_oncall_ctx(ctx) and not (
            self.store.entry(ctx.ref) or {}
        ).get("archived")

    def _oncall_retired(self, ctx: Optional[ConvContext]) -> bool:
        """An ``oncall``-tagged conversation that was archived —
        retired from queue duty; the resolver mints a fresh one."""
        return self._is_oncall_ctx(ctx) and not self._oncall_active(
            ctx
        )

    def _oncall_prompt(self) -> str:
        """The decision prompt appended to every on-call turn —
        ``conversations/oncall.md`` (``base_dir``) overrides the
        shipped ``bluedirector/secretary/oncall.md``; the module constant is
        the last resort."""
        if self._oncall_prompt_text is None:
            text = ""
            for path in (
                self.base_dir / "oncall.md",
                Path(__file__).with_name("oncall.md"),
            ):
                try:
                    if path.is_file():
                        text = path.read_text(
                            encoding="utf-8"
                        ).strip()
                        if text:
                            break
                except OSError:
                    continue
            self._oncall_prompt_text = text or ONCALL_PROMPT
        return self._oncall_prompt_text

    def _oncall_ref(self) -> Optional[str]:
        """The newest non-archived ``oncall``-tagged conversation's
        ref — open contexts first, then a disk scan (newest day
        first). An archived on-call conversation never attends
        queues again."""
        for ctx in self._contexts.values():
            if self._oncall_active(ctx):
                return ctx.ref
        for day in self.store.list_days():
            _, entries = self.store.list_day(day)
            for e in reversed(entries):
                if (
                    not e.get("archived")
                    and ONCALL_TAG in (e.get("tags") or [])
                ):
                    return e["ref"]
        return None

    def _oncall_ctx(self) -> Optional[ConvContext]:
        """Resolve or lazily mint the on-call conversation. It takes
        turns like any open context; ``None`` when the store can't
        serve one — the caller degrades to the note + notice path."""
        try:
            with self._lock:
                ref = self._oncall_ref()
                if ref is not None:
                    return self._ctx_for(ref)
                session = self.store.create(title=ONCALL_TITLE)
                session.set_organization(tags=[ONCALL_TAG])
                ctx = self._open_ctx(session, list(session.lines))
                self.bus.emit(
                    "conversation_created",
                    ref=session.ref,
                    title=session.title,
                    agent=(
                        ctx.agent_chat.agent if ctx.agent_chat else None
                    ),
                    model=(
                        ctx.agent_chat.model if ctx.agent_chat else None
                    ),
                    activate=False,
                )
                return ctx
        except Exception:
            logger.exception("on-call conversation setup failed")
            return None

    def _submit_oncall(
        self,
        ctx: ConvContext,
        note: str,
        d: AgentDispatch,
        lane: Optional[dict],
    ) -> None:
        """Queue the finish note as an automated turn in the on-call
        conversation — same FIFO as any ``submit``; the queue entry
        carries what the post-turn verdict check needs."""
        extra = {
            "oncall": {
                "note": note,
                "dispatch_id": d.id,
                "blue_id": d.blue_id,
                "exit_kind": d.exit_kind,
            }
        }
        if lane is not None:
            extra["oncall"].update(
                {"key": lane["key"], "entry_id": lane["entry_id"]}
            )
        try:
            self.submit(
                note,
                "task",
                source_kind="automation",
                conversation=ctx.ref,
                extra=extra,
            )
        except Exception:
            logger.exception(
                "on-call turn submit failed: %s", ctx.ref
            )
            # Degrade to the muted path — the note stays a record.
            ctx.conversation.add("system", "task", note)
            self._emit(ctx, "notice", source="task", text=note)

    def _oncall_after_turn(self, ctx: ConvContext, item: dict) -> None:
        """Post-turn judgment check on a queued on-call note: the lane
        entry still awaiting commit (or failed), or a lane-less
        non-successful finish, persists a pending verdict — held in
        the index until the next client connect surfaces it."""
        oc = (item.get("extra") or {}).get("oncall") or {}
        if not oc:
            return
        verdict = None
        key = oc.get("key") or ""
        if key:
            _, _, entry = self.plan_queue.find(oc.get("entry_id") or "")
            phase = entry_phase(entry or {})
            if phase == PHASE_AWAITING_COMMIT:
                verdict = "unresolved"
            elif phase == "failed":
                verdict = "failed"
        elif oc.get("exit_kind") != "turn_result":
            verdict = "failed"
        if verdict is None:
            return
        rec = {
            "verdict_id": uuid.uuid4().hex[:8],
            "verdict": verdict,
            "note": oc.get("note") or "",
            "key": key,
            "dispatch_id": oc.get("dispatch_id") or "",
            "blue_id": oc.get("blue_id") or "",
            "ref": ctx.ref,
            "at": now_ms(),
        }
        try:
            self.store.save_verdict(rec)
        except Exception:
            logger.exception("pending verdict persist failed")
        self._emit(ctx, "pending_verdict", **rec)

    def take_pending_verdicts(self) -> "list[dict]":
        """Drain the held verdicts — the server replays them to the
        next human client's hello (deliver-once)."""
        try:
            return self.store.take_verdicts()
        except Exception:
            logger.exception("pending verdicts drain failed")
            return []
