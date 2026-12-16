"""Per-session SSE watcher — ``SessionWatcher``.

One thread per live dispatch consumes the sidecar's SSE ``/stream``:
persisted frames forward to the ``EventBus`` as ``agent_event`` and
fold into the dispatch's live state + per-turn outcome counters (the
reaper's end-of-turn notice reads them). A terminal frame hands the
dispatch to ``SessionReaper.finalize`` — ``subscribe`` is live-only,
so the reaper is always the finalization authority. The watcher is a
``BlueRunner`` component (``runner._watcher``): it reaches the
runner's routing/emits through the backref.
"""

import logging
import threading
from datetime import datetime

from .dispatch_registry import (
    _TERMINAL_KIND,
    AgentDispatch,
)
from .session_reaper import _clean_error_reason

logger = logging.getLogger(__name__)

_SLIM_CHARS = 400


def _slim(data: dict) -> dict:
    """Bound event payloads going over the bus — strings truncated,
    lists capped; the full frame stays in the blue-agent journal."""

    def cut(v):
        if isinstance(v, str) and len(v) > _SLIM_CHARS:
            return v[:_SLIM_CHARS] + "…"
        if isinstance(v, dict):
            return {k: cut(x) for k, x in v.items()}
        if isinstance(v, list):
            return [cut(x) for x in v[:20]]
        return v

    return {k: cut(v) for k, v in (data or {}).items()}


class SessionWatcher:
    """The runner's per-session ``/stream`` consumers.

    ``ensure`` is idempotent — a dispatch keeps one watcher thread
    (``d.watch_thread``); a dead thread respawns on the next ensure.
    """

    def __init__(self, runner) -> None:
        self.runner = runner

    def ensure(self, d: AgentDispatch) -> None:
        t = d.watch_thread
        if t is not None and t.is_alive():
            return
        t = threading.Thread(
            target=self.watch,
            args=(d,),
            daemon=True,
            name=f"watch-{d.blue_id}",
        )
        d.watch_thread = t
        t.start()

    def watch(self, d: AgentDispatch) -> None:
        gen = self.runner.client_for(d.project).stream(d.blue_id)
        d.stream_gen = gen
        try:
            for frame in gen:
                if d.done:
                    return
                kind = frame.get("kind")
                data = frame.get("data") or {}
                if frame.get("seq"):
                    self.runner._emit(
                        "agent_event",
                        dispatch_id=d.id,
                        blue_id=d.blue_id,
                        agent=d.agent,
                        project=d.project,
                        kind=kind,
                        data=_slim(data),
                    )
                ts = frame.get("ts")
                if ts:
                    d.last_activity = datetime.fromtimestamp(
                        ts
                    ).isoformat(timespec="seconds")
                if kind == "user_message":
                    d.state = "running"
                    d.reset_turn()
                elif kind in ("message", "thought", "tool_call", "tool_result"):
                    if kind == "message":
                        d.turn_messages += 1
                    if d.state in ("unknown", "waiting_permission"):
                        d.state = "running"
                elif kind == "permission_request":
                    d.state = "waiting_permission"
                    d.pending_permission = True
                    self.runner._emit(
                        "agent_permission",
                        dispatch_id=d.id,
                        blue_id=d.blue_id,
                        agent=d.agent,
                        project=d.project,
                        request_id=data.get("request_id"),
                        tool_name=data.get("tool_name"),
                    )
                elif kind == "permission_resolved":
                    d.pending_permission = False
                    if d.state == "waiting_permission":
                        d.state = "running"
                elif kind == "loop_guard":
                    # Sidecar tripped its no-op streak guard — the
                    # session interrupt follows as a normal terminal
                    # frame; this is the client-facing reason.
                    d.loop_guard_hit = data
                    self.runner._emit(
                        "agent_loop_guard",
                        dispatch_id=d.id,
                        blue_id=d.blue_id,
                        agent=d.agent,
                        project=d.project,
                        **data,
                    )
                elif kind == "leftover_processes":
                    # The post-turn sweep found stray dev servers.
                    # Usually journaled seconds AFTER finalize closed
                    # this stream — the reaper's deferred pull is the
                    # real delivery path; a live frame still notifies
                    # (journal-seq dedupe shared with the pull).
                    seq = frame.get("seq") or 0
                    if seq and seq not in d.leftover_seqs:
                        d.leftover_seqs.add(seq)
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
                elif kind in _TERMINAL_KIND:
                    if kind == "error":
                        d.error_reason = _clean_error_reason(
                            data.get("message")
                        )
                    exit_kind, term_state = _TERMINAL_KIND[kind]
                    self.runner._reaper.finalize(d, exit_kind, term_state)
                    return
        except Exception as e:
            if d.done:
                return
            logger.info("agent stream for %s ended: %s", d.blue_id, e)
        finally:
            try:
                gen.close()
            except Exception:
                pass
