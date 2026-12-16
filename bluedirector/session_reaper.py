"""The reaper — ``SessionReaper``, the finalization authority.

``subscribe`` is live-only (no journal replay), so a turn that ends
between the status check and the subscribe would hang the watcher —
a single reaper thread polls ``GET /sessions/{id}`` every
``poll_s`` and owns every terminal transition: state folding, the
``agent_finished``/``agent_interrupted`` bus event, the finish-marker
scan, the spoken end-of-turn notice and the ``on_finish`` hook. Done
dispatches stay re-polled on a slower cadence (``_REAP_DONE_EVERY``):
a turn started outside ``runner.send`` (a direct sidecar call, an
agent CLI in the checkout) revives the session and its end must
still reach the secretary.

The watcher (``session_watcher``) also feeds the terminal — a
terminal stream frame lands here through ``finalize``; the reaper
stays the single writer of ``d.done``/``d.exit_kind``.

The module also owns the spoken-notice helpers (``_turn_notice`` +
the reason mapping) — phrasing is a finalization concern.
"""

import logging
import re
import threading
import time
from typing import Optional

from . import finish_mark
from .dispatch_registry import (
    _STATE_EXIT_KIND,
    ACTIVE_STATES,
    AgentDispatch,
)
from .sidecar_client import BlueApiError

logger = logging.getLogger(__name__)

# Done dispatches stay re-polled on this slower cadence: a turn
# started outside ``runner.send`` (a direct sidecar call, an agent
# CLI in the checkout) revives the session and its end must still
# reach the secretary; every tick would mean one status call per
# ``poll_s`` per finished session forever.
_REAP_DONE_EVERY = 4
# Cap on the raw backend reason carried into the spoken failure
# notice — journal error messages can run long (traceback tails).
_NOTICE_REASON_CHARS = 200
# Raw backend error strings -> friendlier spoken phrasing: the first
# matching pattern (case-insensitive) wins; unmatched reasons pass
# through trimmed. Deliberately small — the raw reason is usually
# already the right thing to say.
_ERROR_REASON_MAP = (
    (
        re.compile(r"quota|credit|rate.?limit|insufficient|\b429\b"),
        "API quota or rate limit reached",
    ),
    (
        re.compile(
            r"authenticat|unauthorized|forbidden|api.?key|\b(401|403)\b"
        ),
        "authentication failed",
    ),
)


def _session_gone(err: Exception) -> bool:
    """The sidecar no longer knows the session — a real client raises
    ``BlueApiError`` 404; the in-memory test fakes raise KeyError."""
    if isinstance(err, BlueApiError):
        return err.status_code == 404
    return isinstance(err, KeyError)


def _clean_error_reason(raw) -> str:
    """One-line, length-capped backend error reason for the spoken
    notice."""
    text = " ".join(str(raw or "").split())
    if len(text) > _NOTICE_REASON_CHARS:
        text = text[:_NOTICE_REASON_CHARS].rstrip() + "..."
    return text


def _friendly_error(reason: str) -> str:
    """Map a raw backend reason through ``_ERROR_REASON_MAP`` —
    unmatched reasons pass through as-is."""
    for pattern, phrase in _ERROR_REASON_MAP:
        if pattern.search(reason):
            return phrase
    return reason


def _num(v) -> str:
    """Compact numeric rendering for the notice (``60.0`` -> ``60``),
    passing unparseable payload values through verbatim."""
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return str(v)


def _turn_notice(d: AgentDispatch) -> Optional[str]:
    """The spoken end-of-turn notice for a finished dispatch — None
    for a normal finish (the turn sent messages; nothing to
    explain). Every abnormal ending names its reason so the agent
    never just goes quiet."""
    if d.exit_kind == "turn_result":
        if d.turn_messages:
            return None
        outcome = "finished its turn without sending a message"
    elif d.exit_kind == "interrupted":
        hit = d.loop_guard_hit or {}
        count, window = hit.get("count"), hit.get("window_s")
        if count and window:
            outcome = (
                "was interrupted after repeating the same no-op "
                f"command {count} times in {_num(window)} seconds"
            )
        elif hit:
            outcome = "was interrupted after repeating no-op commands"
        else:
            outcome = "was interrupted"
    elif d.exit_kind == "error":
        reason = _friendly_error(d.error_reason)
        outcome = f"failed: {reason}" if reason else "failed"
    else:
        return None
    return f"The {d.agent} agent on {d.project} {outcome}."


class SessionReaper:
    """The runner's status poller + terminal transition writer.

    ``ensure`` is idempotent — one reaper thread per runner
    (``self.thread``); ``loop`` is its body. ``finalize`` is the
    single entry for every terminal (reaper status probe and watcher
    terminal frame alike).
    """

    def __init__(self, runner) -> None:
        self.runner = runner
        self.thread: Optional[threading.Thread] = None
        # Deferred leftover_processes pulls (see finalize) — timers
        # are daemon threads, short-lived, tracked for shutdown.
        self._timers: set = set()

    def ensure(self) -> None:
        with self.runner._lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self.thread = threading.Thread(
                target=self.loop,
                daemon=True,
                name="blue-runner-reaper",
            )
            self.thread.start()

    def loop(self) -> None:
        runner = self.runner
        tick = 0
        while not runner._stopped:
            time.sleep(runner.poll_s)
            if runner._stopped:
                break
            tick += 1
            for d in runner.registry.all():
                if d.done and tick % _REAP_DONE_EVERY:
                    continue
                try:
                    st = runner.client_for(d.project).status(d.blue_id)
                except Exception as e:
                    if d.done and _session_gone(e):
                        # Purged from the sidecar — nothing left to
                        # re-poll for.
                        runner.registry.drop(d.id)
                    continue
                state = st.get("state") or d.state
                if d.done:
                    # A turn running since the last terminal → revive
                    # exactly like a send follow-up; its end flows
                    # through _finalize -> notify_dispatch again.
                    if state in ACTIVE_STATES:
                        revived = False
                        with runner._lock:
                            if d.done:
                                d.done = False
                                d.exit_kind = None
                                d.finish = None
                                d.state = "running"
                                d.reset_turn()
                                revived = True
                        if revived:
                            d.pending_permission = bool(
                                st.get("pending_permission")
                            )
                            runner._resumed(d)
                            runner._watcher.ensure(d)
                    continue
                d.state = state
                d.pending_permission = bool(
                    st.get("pending_permission")
                )
                d.usage = st.get("usage") or d.usage
                d.last_activity = st.get("last_activity") or d.last_activity
                exit_kind = _STATE_EXIT_KIND.get(state)
                if exit_kind is not None:
                    self.finalize(d, exit_kind, state)

    def finalize(self, d: AgentDispatch, exit_kind: str, state: str) -> None:
        runner = self.runner
        with runner._lock:
            if d.done:
                return
            d.done = True
            d.exit_kind = exit_kind
            d.state = state or d.state
        if exit_kind == "turn_result":
            d.finish = self.finish_marker(d)
        gen = d.stream_gen
        if gen is not None:
            try:
                gen.close()
            except Exception:
                pass
        runner.client.close_stream(d.blue_id)
        runner._emit(
            "agent_interrupted" if exit_kind == "interrupted" else "agent_finished",
            dispatch_id=d.id,
            blue_id=d.blue_id,
            agent=d.agent,
            project=d.project,
            plan_path=d.plan_path,
            checkout=d.checkout,
            state=d.state,
            exit_kind=exit_kind,
            usage=d.usage,
        )
        try:
            notice = _turn_notice(d)
        except Exception:
            logger.exception("turn notice failed for %s", d.blue_id)
            notice = None
        if notice is not None and runner.on_agent_notice is not None:
            try:
                runner.on_agent_notice(d, notice)
            except Exception:
                logger.exception(
                    "on_agent_notice failed for %s", d.blue_id
                )
        if runner.on_finish is not None:
            try:
                runner.on_finish(d)
            except Exception:
                logger.exception("on_finish failed for %s", d.blue_id)
        self._schedule_leftover_pulls(d)

    # -- deferred leftover-process notification -------------------------------
    # The sidecar's post-turn sweep writes `leftover_processes`
    # journal frames seconds AFTER the terminal frame landed — past
    # the stream close above — so they can't ride the watcher. Pull
    # them over REST on delays matched to the pushed sweep timings
    # (settle for the per-agent tree scan, user_delay for the
    # last-agent-out uid scan), deduped per dispatch by journal seq.

    _LEFTOVER_PULL_SLACK_S = 4.0
    # (config key, broker default) — mirrored from broker.py
    # PROCESS_SWEEP_*; the pushed payload wins.
    _LEFTOVER_PULLS = (
        ("process_sweep_settle_s", 3.0),
        ("process_sweep_user_delay_s", 12.0),
    )

    def _schedule_leftover_pulls(self, d: AgentDispatch) -> None:
        payload = self.runner._config_payload or {}
        if payload.get("process_sweep_enabled") is False:
            return
        delays = {
            float(payload.get(key) or default) + self._LEFTOVER_PULL_SLACK_S
            for key, default in self._LEFTOVER_PULLS
        }
        # Drop already-fired timers before adding the next pair.
        self._timers = {t for t in self._timers if t.is_alive()}
        for delay in delays:
            t = threading.Timer(delay, self._pull_leftovers, args=(d,))
            t.daemon = True
            self._timers.add(t)
            t.start()

    def cancel_pulls(self) -> None:
        for t in self._timers:
            t.cancel()
        self._timers.clear()

    def _pull_leftovers(self, d: AgentDispatch) -> None:
        if self.runner._stopped:
            return
        try:
            frames = self.runner.client_for(d.project).events(
                d.blue_id, 0, kinds="leftover_processes"
            )
        except Exception as e:
            if not _session_gone(e):
                logger.debug(
                    "leftover pull failed for %s: %s", d.blue_id, e
                )
            return
        for f in frames:
            seq = f.get("seq") or 0
            if seq in d.leftover_seqs:
                continue
            d.leftover_seqs.add(seq)
            data = f.get("data") or {}
            self.runner._emit(
                "agent_leftover_processes",
                dispatch_id=d.id,
                blue_id=d.blue_id,
                agent=d.agent,
                project=d.project,
                scope=data.get("scope"),
                agent_user=data.get("agent_user"),
                processes=data.get("processes") or [],
            )

    def finish_marker(self, d: AgentDispatch) -> Optional[dict]:
        """The worker's ``__FINISH_PLAN__`` marker — journal message
        frames scanned newest-first. Failures degrade to None (the
        publish+tag step then reports "no finish marker" instead of
        guessing)."""
        try:
            frames = self.runner.client_for(d.project).events(
                d.blue_id, 0, kinds="message"
            )
        except Exception as e:
            logger.warning(
                "finish-marker events failed for %s: %s", d.blue_id, e
            )
            return None
        return finish_mark.collect(frames)
