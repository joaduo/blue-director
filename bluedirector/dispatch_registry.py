"""Dispatch records — ``AgentDispatch`` + ``SessionRegistry``.

One plan dispatch -> one blue-agent session, tracked until its turn
ends. ``AgentDispatch`` is the in-memory record (identity, live
state, per-turn outcome counters); ``SessionRegistry`` indexes the
live dispatches by short id and by sidecar ``blue_id``.

The lifecycle threads live in ``session_watcher`` (SSE forwarding)
and ``session_reaper`` (finalization authority); the state constants
here are their shared vocabulary — journal-derived states map onto
``_STATE_EXIT_KIND``/``_TERMINAL_KIND`` terminal kinds everywhere
(status probe or stream frame), ``ACTIVE_STATES`` is the provably-live
set.
"""

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

ACTIVE_STATES = {"running", "waiting_permission", "unknown"}
# live/journal-derived state -> exit_kind recorded on the dispatch
_STATE_EXIT_KIND = {
    "idle": "turn_result",
    "error": "error",
    "interrupted": "interrupted",
}
# terminal journal frame kind -> (exit_kind, dispatch state)
_TERMINAL_KIND = {
    "turn_result": ("turn_result", "idle"),
    "error": ("error", "error"),
    "interrupted": ("interrupted", "interrupted"),
}


@dataclass
class AgentDispatch:
    """One plan -> one blue-agent session, tracked until its turn ends."""

    id: str
    plan_path: str
    project: str
    agent: str
    blue_id: str
    cwd: str
    # Resolved checkout dir (== cwd) and whether it's a `<project>-N`
    # worktree — `project` stays the logical name either way.
    checkout: Optional[str] = None
    worktree: bool = False
    started_at: datetime = field(default_factory=datetime.now)
    state: str = "unknown"
    pending_permission: bool = False
    last_activity: Optional[str] = None
    usage: Optional[dict] = None
    # Effective model the backend reports (falls back to the
    # requested one; None when neither is known).
    model: Optional[str] = None
    done: bool = False
    exit_kind: Optional[str] = None  # turn_result|error|interrupted
    # The worker's parsed `__FINISH_PLAN__` marker — branch/status/
    # head declared by the final message on a turn_result finish.
    # The secretary's publish+tag step reads it; None means no marker
    # (older worker contract, error, interrupted) and nothing
    # publishes.
    finish: Optional[dict] = None
    # Requested branch spec + non-fatal setup warnings (e.g. dirty
    # tree under branch_mode=current) reported by the sidecar.
    branch: Optional[dict] = None
    warnings: list = field(default_factory=list)
    # Conversation the dispatch was started from — carried to the
    # sidecar session so its tool calls scope there.
    conversation: Optional[str] = None
    # Explicit per-session secretary-notification flag — while off,
    # notify_dispatch records the turn-end note but skips its
    # automated secretary turn. In-memory like the rest of the
    # dispatch: a restart or adopt_running reverts to notifying.
    notify_secretary: bool = True
    # Per-turn outcome tracking for the end-of-turn notice
    # (``BlueRunner.on_agent_notice``): the watcher folds journal
    # frames into these and ``_finalize`` reads them once the
    # terminal lands — ``turn_messages`` counts this turn's
    # ``message`` frames, ``loop_guard_hit`` the last ``loop_guard``
    # payload, ``error_reason`` a terminal ``error``'s message.
    turn_messages: int = 0
    loop_guard_hit: Optional[dict] = None
    error_reason: str = ""
    # Journal seqs of `leftover_processes` frames already notified —
    # the post-turn sweep writes them after the stream closed, so the
    # reaper's deferred events pull dedupes against this set.
    leftover_seqs: set = field(default_factory=set)
    watch_thread: Optional[threading.Thread] = field(
        default=None, repr=False, compare=False
    )
    stream_gen: object = field(default=None, repr=False, compare=False)

    def reset_turn(self) -> None:
        """New turn boundary — the end-of-turn notice evaluates only
        what this turn did, so follow-up turns on a revived dispatch
        start from zero."""
        self.turn_messages = 0
        self.loop_guard_hit = None
        self.error_reason = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": "blue",
            "plan_path": self.plan_path,
            "project": self.project,
            "agent": self.agent,
            "blue_id": self.blue_id,
            "cwd": self.cwd,
            "checkout": self.checkout,
            "worktree": self.worktree,
            "started_at": self.started_at.isoformat(),
            "state": self.state,
            "pending_permission": self.pending_permission,
            "last_activity": self.last_activity,
            "usage": self.usage,
            "model": self.model,
            "done": self.done,
            "exit_kind": self.exit_kind,
            "finish": self.finish,
            "branch": self.branch,
            "warnings": self.warnings,
            "conversation": self.conversation,
            "notify": self.notify_secretary,
        }


class SessionRegistry:
    """Dispatches keyed by short id and by blue_id."""

    def __init__(self) -> None:
        self._dispatches: dict[str, AgentDispatch] = {}
        self._by_blue: dict[str, AgentDispatch] = {}
        self._lock = threading.Lock()

    def add(self, d: AgentDispatch) -> None:
        with self._lock:
            self._dispatches[d.id] = d
            self._by_blue[d.blue_id] = d

    def get(self, ref: str) -> Optional[AgentDispatch]:
        with self._lock:
            return self._dispatches.get(ref) or self._by_blue.get(ref)

    def drop(self, ref: str) -> Optional[AgentDispatch]:
        """Forget a dispatch (id or blue_id) — a purged session must
        not stay addressable through the registry."""
        with self._lock:
            d = self._dispatches.pop(ref, None)
            if d is None:
                d = self._by_blue.pop(ref, None)
                if d is not None:
                    self._dispatches.pop(d.id, None)
            else:
                self._by_blue.pop(d.blue_id, None)
            return d

    def all(self) -> list[AgentDispatch]:
        with self._lock:
            return list(self._dispatches.values())

    def for_plan(self, plan_path: str) -> Optional[AgentDispatch]:
        with self._lock:
            for d in reversed(list(self._dispatches.values())):
                if d.plan_path == plan_path:
                    return d
        return None

    def in_flight(self) -> int:
        """Dispatches whose turn hasn't reached a terminal state —
        the cap counts these (idle sessions stay messageable)."""
        with self._lock:
            return sum(1 for d in self._dispatches.values() if not d.done)
