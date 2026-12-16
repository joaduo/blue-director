"""Chained plan dispatch queues — several plans run in series on one
checkout. An entry that actually *queues* behind live work chains by
default: ``branch_mode``/``branch_base`` unset stamps
``branch_mode="chain"``, so its branch builds on the committed work
of the plan before it; explicit branch options opt out (a fresh
branch off the default stays available — the dispatch-side
divergence guard refuses it when the checkout holds unmerged work).
An entry landing on an idle lane is a *new* chain start and keeps
its own options (docs/project-features/agent-orchestration.md, "Plan
dispatch queues").

Lanes are keyed ``<project>:<checkout>`` where checkout is ``main`` or
a ``<project>-N`` worktree name. Entries persist in the session
store's index under ``plan_queues`` — same mechanism as the
per-conversation prompt queues — so a restart loses nothing.

The lane cycle:

    enqueue ──head──> dispatched ──turn_result──> secretary judges
        |                |
        |   advance: repo commit -> entry done -> next pending
        |   dispatches with its own branch options; a queued entry's
        |   default-stamped branch_mode=chain dispatches as
        |   branch_mode=from + branch_base=<previous entry's
        |   committed branch>
        |
        + error/interrupted/fail -> entry failed, lane stops

A lane's "head" is its first non-terminal entry — at most one
dispatched at a time, which is also what serializes the lane.

A lane is the checkout's *current* chain, not a history: when a
dispatch takes the checkout without being the queue's own advance —
a loose ``dispatch_plan``, or any session the lane doesn't know —
the previous chain is dead (the claim changed hands), so
:meth:`PlanQueue.note_started` resets the lane to a queue of one
headed by the new dispatch. The queue's own dispatches are exempt
(head start / ``advance`` — the chain continuing); adopted live
sessions re-matching their persisted entry are too.
"""

import logging
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import git_workspace
from . import repo_refs
from .dispatcher import RunnerError
from .plan_paths import resolve_plan_path

logger = logging.getLogger(__name__)

MAIN = "main"
# Queue branch mode linking onto the lane's previous committed
# branch — the default stamped at enqueue on entries that actually
# queue. Never reaches the sidecar — `_dispatch_head` maps it to
# branch_mode=from + the predecessor's branch.
CHAIN = "chain"
PENDING = "pending"
DISPATCHED = "dispatched"
DONE = "done"
FAILED = "failed"
_ACTIVE = (PENDING, DISPATCHED)
_TERMINAL = (DONE, FAILED)
# Fail results a resumed session revives immediately (note_resumed):
# the session was cut off, not judged — its work continues.
_RESUMABLE_FAILS = ("interrupted", "restart: outcome unknown")

# `result` strings a dispatched entry carries through its lifecycle
# (note_resumed / mark_finished) — `entry_phase` classifies on these,
# so both sides share one source.
RESULT_RESUMED = "resumed"
RESULT_AWAITING = "turn ended — awaiting judgment"
RESULT_RESUMED_AWAITING = "resumed — turn ended, awaiting judgment"
_AWAITING_MARK = "awaiting judgment"

# Derived display phases (`entry_phase`) — never persisted.
PHASE_RUNNING = "running"
PHASE_AWAITING_COMMIT = "awaiting_commit"


def entry_phase(entry: dict) -> str:
    """The entry's real lifecycle phase, derived from ``status`` +
    ``result``: ``pending`` / ``running`` / ``awaiting_commit`` (turn
    ended, secretary hasn't advanced yet) / ``done`` / ``failed``. A
    dispatched entry with any other result (a dead session the lane
    stopped on) reads ``failed``."""
    status = entry.get("status")
    if status == DISPATCHED:
        result = entry.get("result")
        if not result or result == RESULT_RESUMED:
            return PHASE_RUNNING
        if _AWAITING_MARK in result:
            return PHASE_AWAITING_COMMIT
        return FAILED
    if status in (PENDING, DONE, FAILED):
        return status
    return PENDING

# The bookkeeping namespace repo_status/repo_sync/dispatch fetches
# mirror the configured source's branch tips into — same constant as
# the broker (`refs/blue-agent/source/*`). The merged-vs-ahead probe
# machinery lives in `repo_refs`, shared with the dispatcher's
# divergence guard.
_SOURCE_TRACK = repo_refs.SOURCE_TRACK


def lane_key(project: str, checkout: Optional[str] = None) -> str:
    checkout = (checkout or "").strip() or MAIN
    return f"{project}:{checkout}"


class PlanQueueError(Exception):
    """Queue-semantic failures the tool surfaces verbatim."""


class PlanQueue:
    """Dispatch queues keyed by (project, checkout).

    ``runner`` is the BlueRunner (dispatch + repo ops), ``store`` the
    SessionStore for persistence (None -> memory only), ``bus`` the
    event bus for ``plan_queue_changed`` notifications."""

    def __init__(
        self,
        runner,
        store=None,
        bus=None,
        claims=None,
        publisher=None,
        plans_dir=None,
    ) -> None:
        self.runner = runner
        self.store = store
        self.bus = bus
        # The secretary's plan-draft root — lets a stored plan_path
        # gone stale through a conversation rename resolve by the
        # plans dir's trailing -<id> segment before a dispatch sees
        # it (None: the sidecar's setup_plan stays the validator).
        self.plans_dir = Path(plans_dir) if plans_dir else None
        # CheckoutClaims — the chain's commit moves the recorded
        # checkout state forward so the drawer actions keep matching.
        self.claims = claims
        # ``publisher(entry, committed) -> dict`` — re-pushes the
        # branch a chain commit just moved so the canonical store's
        # namespaced ref (and session tag) doesn't lag the real head.
        # The secretary wires it; None skips the re-publish.
        self.publisher = publisher
        self._lanes: dict[str, list[dict]] = {}
        self._lock = threading.RLock()
        # `_dispatch_head` marks the thread while its runner.start is
        # in flight — the on_start hook (`note_started`) must not take
        # the queue's own dispatch for a foreign reset.
        self._local = threading.local()
        load = getattr(store, "plan_queues", None)
        if callable(load):
            for key, entries in load().items():
                self._lanes[key] = [dict(e) for e in entries]

    # -- persistence + notifications ----------------------------------

    def _persist(self, key: str) -> None:
        save = getattr(self.store, "save_plan_queue", None)
        if not callable(save):
            return
        try:
            save(key, self._lanes.get(key) or [])
        except Exception:
            logger.exception("plan queue persist failed: %s", key)

    def _changed(self, key: str, action: str) -> None:
        self._persist(key)
        if self.bus is None:
            return
        try:
            self.bus.emit(
                "plan_queue_changed", key=key, action=action
            )
        except Exception:
            logger.exception("bus emit failed: plan_queue_changed")

    # -- views ----------------------------------------------------------

    def lanes(
        self, project: Optional[str] = None, *, probe: bool = True
    ) -> list[dict]:
        # Snapshot under the lock, enrich outside it — the `merged`
        # probe shells out to git and must not hold mutations back.
        # ``probe=False`` skips that enrichment (no `merged` key) for
        # callers needing an instant, in-memory-only view.
        with self._lock:
            snapshot = [
                (k, [dict(e) for e in entries])
                for k, entries in sorted(self._lanes.items())
                if entries
                and project in (None, "", k.split(":", 1)[0])
            ]
        return [
            self._lane_view(k, entries, probe=probe)
            for k, entries in snapshot
        ]

    def _probe_dir(self, project: str) -> "Optional[Path]":
        """The dir the merge-detection probes run against — the
        declared checkout dir normally. Inside a container
        (``BLUE_GIT_WORKSPACE``) a scratch clone of the project's
        canonical source instead: the secretary can't see the agent
        checkouts there, and the gitserver is the truth ``merged``
        is asked about anyway."""
        if git_workspace.workspace() is not None:
            src, is_local = self._repo_source(project)
            if is_local or not src:
                return None
            return git_workspace.scratch_checkout(project, src)
        try:
            _, pdir, _ = self.runner.resolve_checkout(project, None)
        except Exception:
            return None
        return pdir

    def _lane_view(
        self, key: str, entries: list, *, probe: bool = True
    ) -> dict:
        project, _, checkout = key.partition(":")
        # Resolve the lane's main refs once — every entry with a head
        # compares against the same set, and worktrees share the
        # repo's refs, so the project dir probes them all.
        pdir = None
        refs: list = []
        if probe and any(e.get("head") for e in entries):
            pdir = self._probe_dir(project)
            if pdir is not None:
                refs = self._main_refs(pdir, project)[1]
        out = []
        for e in entries:
            v = dict(e)
            v["phase"] = entry_phase(v)
            if not probe:
                out.append(v)
                continue
            v["merged"] = bool(
                pdir is not None
                and v.get("head")
                and self._ancestor(pdir, v["head"], refs)
            )
            out.append(v)
        return {
            "key": key,
            "project": project,
            "checkout": checkout,
            "pending": sum(1 for e in entries if e["status"] == PENDING),
            "entries": out,
        }

    def find(self, entry_id: str) -> "tuple[str | None, int, dict | None]":
        """(key, index, entry) of an entry id — (None, -1, None) when
        absent."""
        with self._lock:
            for key, entries in self._lanes.items():
                for i, e in enumerate(entries):
                    if e.get("id") == entry_id:
                        return key, i, e
        return None, -1, None

    def lane_key_for(self, project: str, checkout_path: str) -> str:
        """Queue key a resolved checkout dir maps to (``main`` or the
        ``<project>-N`` name)."""
        try:
            _, pdir, _ = self.runner.resolve_checkout(project, None)
        except RunnerError:
            return lane_key(project, MAIN)
        if checkout_path and os.path.realpath(checkout_path) != os.path.realpath(
            str(pdir)
        ):
            return lane_key(project, Path(checkout_path).name)
        return lane_key(project, MAIN)

    def lane_for_dispatch(self, d) -> "tuple[str | None, dict | None]":
        """The (key, entry) backing a dispatch — by dispatch id first,
        then blue_id (entries dispatched pre-restart keep theirs).
        ``failed`` entries match too: an interrupt (or a restart's
        "outcome unknown") is not terminal for the session — a
        message resumes it, and its next finish must find the entry
        to revive it (:meth:`mark_finished`, :meth:`note_resumed`)."""
        with self._lock:
            for key, entries in self._lanes.items():
                for e in entries:
                    if e.get("status") not in (DISPATCHED, FAILED):
                        continue
                    if d.id and e.get("dispatch_id") == d.id:
                        return key, e
                    if e.get("blue_id") == d.blue_id:
                        return key, e
        return None, None

    def find_session_entry(self, *refs: str) -> Optional[dict]:
        """The lane entry a session's dispatch recorded — any ``ref``
        matching the entry's ``blue_id`` or ``dispatch_id``, any
        status, any lane. Unlike the checkout claim (one per lane,
        overwritten by the next owner) the entry survives the lane
        changing hands, so it is the lasting record of a finished
        dispatch's branch + head — the merge-offer fallback once a
        later dispatch supersedes the claim. None when the session
        never touched a lane or its lane was reset/cleared since."""
        wanted = {r for r in refs if r}
        if not wanted:
            return None
        with self._lock:
            for entries in self._lanes.values():
                for e in entries:
                    if (
                        e.get("blue_id") in wanted
                        or e.get("dispatch_id") in wanted
                    ):
                        return dict(e)
        return None

    def pending_for(self, project: str, checkout_path: str) -> int:
        """Pending count on the lane a dispatch's checkout maps to —
        for queue-aware notes on non-queued dispatches."""
        key = self.lane_key_for(project, checkout_path)
        with self._lock:
            return sum(
                1
                for e in self._lanes.get(key, [])
                if e["status"] == PENDING
            )

    def lane_state(self, key: str) -> Optional[dict]:
        """In-memory summary of lane ``key`` for ``__WAIT_ON__``
        ``plan_queue_empty``: ``{pending, running, stopped}`` — None
        for an unknown (or empty) lane. ``stopped``: the lane's first
        unfinished entry failed, so pending entries will not run."""
        with self._lock:
            lane = self._lanes.get(key)
            if not lane:
                return None
            pending = sum(1 for e in lane if e["status"] == PENDING)
            running = any(
                e["status"] == DISPATCHED and self._live(e) for e in lane
            )
            head = next((e for e in lane if e["status"] != DONE), None)
            stopped = head is not None and head["status"] == FAILED
            return {
                "pending": pending,
                "running": running,
                "stopped": stopped and pending > 0,
            }

    # -- merge detection ------------------------------------------------
    # Whether an entry's recorded head already reached the repo's main
    # line — computed fresh from read-only `git` probes, never cached.
    # Refs can be stale vs the remote; that direction is safe (a false
    # negative just keeps chaining, the pre-merge behavior).

    def _repo_source(self, project: str) -> "tuple[str, bool]":
        """(location, is_local) of the project's configured ``repo:``."""
        entry = next(
            (
                p
                for p in self.runner.projects.list()
                if p.get("name") == project
            ),
            {},
        )
        return repo_refs.repo_source(entry.get("repo") or "")

    def _main_refs(
        self, pdir: Path, project: str
    ) -> "tuple[str, list]":
        """(default branch name, verified refnames) the head being an
        ancestor of means 'already landed upstream' — the same ref
        family the divergence guard compares against."""
        src, is_local = self._repo_source(project)
        return repo_refs.main_refs(pdir, src, is_local)

    @staticmethod
    def _ancestor(pdir: Path, head: str, refs: list) -> bool:
        return repo_refs.is_ancestor(pdir, head, refs)

    def is_merged(self, project: str, head: str) -> bool:
        """One entry's ``merged`` probe for detail views — same
        computation ``lanes`` applies per entry."""
        if not head:
            return False
        pdir = self._probe_dir(project)
        if pdir is None:
            return False
        return self._ancestor(pdir, head, self._main_refs(pdir, project)[1])

    def _rebase_base(self, project: str, head: str) -> str:
        """Default-branch name when the chain tip already reached
        main — the next plan re-bases instead of chaining. ``""``
        when unverifiable or unmerged: a false negative only keeps
        the chain, the safe direction."""
        try:
            pdir = self._probe_dir(project)
            if pdir is None:
                return ""
            name, refs = self._main_refs(pdir, project)
        except Exception:
            return ""
        if not self._ancestor(pdir, head, refs):
            return ""
        return name or MAIN

    # -- mutations ----------------------------------------------------

    def enqueue(
        self,
        plan_path: str,
        project: str,
        *,
        checkout: Optional[str] = None,
        agent: Optional[str] = None,
        branch_mode: Optional[str] = None,
        branch_base: Optional[str] = None,
        branch_name: Optional[str] = None,
        branch_fetch=None,
        pre_setup: Optional[str] = None,
        worktree: Optional[str] = None,
        source: Optional[str] = None,
        note: Optional[str] = None,
        model: Optional[str] = None,
        divergence: Optional[str] = None,
        conversation: Optional[str] = None,
        drain: Optional[str] = None,
    ) -> dict:
        """Append a plan to the lane; auto-dispatches when the new
        entry becomes the lane's idle head. ``note`` is a free-text
        tip for whoever judges the advance — surfaced in the
        turn-finished system note, never in the plan's prompt.
        ``divergence="allow"`` is the consent flag the dispatch-side
        guard reads — recorded on the entry, never sent to the
        sidecar.

        ``drain`` prunes the lane's ``done`` entries around the
        append — finished work is the record of a chain, not a lane
        history: ``"auto"`` (default) drains when the lane is fully
        finished (no ``pending``/``dispatched`` and no resumable
        ``failed`` — see ``_RESUMABLE_FAILS``), ``"always"`` drains
        even mid-chain (up to the active head), ``"never"`` keeps the
        whole record. Only ``done`` entries ever drain — ``failed``
        is blocked work needing judgment, ``pending``/``dispatched``
        are live."""
        drain = (drain or "auto").strip().lower() or "auto"
        if drain not in ("auto", "always", "never"):
            raise PlanQueueError(
                f"invalid drain {drain!r} — auto|always|never"
            )
        branch_mode = (branch_mode or "").strip().lower() or None
        branch_base = (branch_base or "").strip() or None
        if branch_mode == CHAIN and branch_base:
            raise PlanQueueError(
                "branch_mode 'chain' links onto the previous plan's "
                "branch — it can't be combined with branch_base "
                f"({branch_base!r}); pass one or the other"
            )
        # resolve_checkout validates the project + checkout name.
        _, pdir, _ = self.runner.resolve_checkout(project, checkout)
        model = (model or "").strip() or None
        if model:
            # Fail at enqueue, not when the entry reaches the head.
            check = getattr(self.runner, "check_model", None)
            if check is not None:
                check(agent, model)
        cname = (checkout or "").strip() or MAIN
        if cname.isdigit():
            cname = f"{pdir.name}-{cname}"
        entry: dict = {
            "id": uuid.uuid4().hex[:8],
            "plan_path": plan_path,
            "project": project,
            "checkout": cname,
            "status": PENDING,
            "enqueued_at": datetime.now().isoformat(timespec="seconds"),
        }
        if source:
            entry["source"] = source
        for field_name, value in (
            ("agent", agent),
            ("model", model),
            ("branch_mode", branch_mode),
            ("branch_base", branch_base),
            ("branch_name", branch_name),
            ("branch_fetch", branch_fetch),
            ("pre_setup", pre_setup),
            ("worktree", worktree),
            ("note", (note or "").strip() or None),
            ("divergence", (divergence or "").strip().lower() or None),
            ("conversation", (conversation or "").strip() or None),
        ):
            if value is not None:
                entry[field_name] = value
        key = lane_key(project, cname)
        with self._lock:
            lane = self._lanes.setdefault(key, [])
            # The lane is idle when every entry already on it is
            # terminal — then the new entry is the active head and
            # dispatches now (a `chain` entry links onto a `done`
            # predecessor's branch; a `failed` one keeps the lane
            # stopped). Queued behind live work, an entry with no
            # branch options chains by default — stamped at enqueue
            # so the persisted record is self-describing and `list`
            # shows the effective mode. An idle-lane append is a new
            # chain start and stays fresh.
            head_is_new = all(
                e["status"] not in _ACTIVE for e in lane
            )
            # Drain finished work before the append — `auto` on a
            # fully finished lane (idle AND no resumable fail — a
            # fail whose session could still revive keeps its done
            # predecessors for context); `always` drains mid-chain
            # too, up to the live head.
            drained = 0
            resumable = any(
                e["status"] == FAILED
                and e.get("result") in _RESUMABLE_FAILS
                for e in lane
            )
            if drain == "always" or (
                drain == "auto" and head_is_new and not resumable
            ):
                drained = self._drain_done(key)
            if (
                not head_is_new
                and entry.get("branch_mode") is None
                and entry.get("branch_base") is None
            ):
                entry["branch_mode"] = CHAIN
            lane.append(entry)
            self._changed(key, "enqueue")
        out = {
            "queued": True,
            "key": key,
            "entry": dict(entry),
            "position": sum(
                1
                for e in self._lanes.get(key, [])
                if e["status"] == PENDING
            ),
        }
        if drained:
            out["drained"] = drained
        if head_is_new:
            try:
                out["dispatch"] = self._dispatch_head(key)
                out["dispatched"] = bool(
                    out["dispatch"].get("dispatched")
                )
            except Exception as e:
                # The entry stays queued; the tool layer maps the
                # dispatch failure into its structured result.
                out["dispatch_error"] = e
            # The snapshot above predates the dispatch — refresh it.
            out["entry"] = dict(entry)
        return out

    def drop_for_plans(self, plan_paths: "set[str]") -> int:
        """Drop every PENDING entry bound to one of ``plan_paths`` —
        a conversation delete archives/removes its drafts, so a queued
        entry pointing at the old path would dispatch a stale file.
        Dispatched/terminal entries stay as the lane's record."""
        dropped = 0
        with self._lock:
            for key in list(self._lanes):
                lane = self._lanes[key]
                kept = [
                    e
                    for e in lane
                    if not (
                        e["status"] == PENDING
                        and e.get("plan_path") in plan_paths
                    )
                ]
                if len(kept) != len(lane):
                    dropped += len(lane) - len(kept)
                    self._lanes[key] = kept
                    self._changed(key, "remove")
        return dropped

    def remove(self, entry_id: str) -> dict:
        """Drop an entry; a still-running dispatched one refuses."""
        with self._lock:
            key, _, entry = self.find(entry_id)
            if entry is None:
                raise PlanQueueError(f"unknown entry {entry_id!r}")
            if entry["status"] == DISPATCHED and self._live(entry):
                raise PlanQueueError(
                    f"entry {entry_id} is dispatched and running — "
                    "interrupt the session instead"
                )
            self._lanes[key].remove(entry)
            self._changed(key, "remove")
        return {"removed": entry_id, "key": key}

    def reorder(self, entry_id: str, position) -> dict:
        """Move a PENDING entry to a 1-based position among the lane's
        pending entries (clamped)."""
        with self._lock:
            key, _, entry = self.find(entry_id)
            if entry is None:
                raise PlanQueueError(f"unknown entry {entry_id!r}")
            if entry["status"] != PENDING:
                raise PlanQueueError(
                    f"entry {entry_id} is {entry['status']} — only "
                    "pending entries reorder"
                )
            try:
                pos = int(position)
            except (TypeError, ValueError):
                raise PlanQueueError(
                    f"invalid position {position!r}"
                ) from None
            lane = self._lanes[key]
            pending = [e for e in lane if e["status"] == PENDING]
            pending.remove(entry)
            pos = max(1, min(pos, len(pending) + 1)) - 1
            pending.insert(pos, entry)
            it = iter(pending)
            lane[:] = [
                next(it) if e["status"] == PENDING else e for e in lane
            ]
            # Best-effort self-heal — a renamed plans dir resolves by
            # its -<id> suffix; an unresolvable path stays as stored
            # (dispatch reports it then).
            try:
                healed = resolve_plan_path(
                    entry["plan_path"], self.plans_dir
                )
            except RunnerError:
                healed = None
            if healed is not None and str(healed) != entry["plan_path"]:
                entry["plan_path"] = str(healed)
            self._changed(key, "reorder")
        return {"entry": dict(entry), "position": pos + 1, "key": key}

    def clear(self, key: str) -> dict:
        """Drop every PENDING entry of a lane; dispatched/terminal
        entries stay as its record."""
        with self._lock:
            lane = self._lanes.get(key)
            if lane is None:
                raise PlanQueueError(f"unknown queue {key!r}")
            dropped = sum(
                1 for e in lane if e["status"] == PENDING
            )
            lane[:] = [e for e in lane if e["status"] != PENDING]
            self._changed(key, "clear")
        return {"dropped": dropped, "key": key}

    def _drain_done(self, key: str) -> int:
        """Prune the lane's DONE entries in place — returns the
        removed count. Caller holds the lock."""
        lane = self._lanes.get(key) or []
        drained = sum(1 for e in lane if e["status"] == DONE)
        lane[:] = [e for e in lane if e["status"] != DONE]
        return drained

    def drain(self, key: str) -> dict:
        """Drop every DONE entry of a lane — the finished-chain
        record. ``failed`` entries stay (blocked work needing
        judgment), ``pending``/``dispatched`` are never touched."""
        with self._lock:
            lane = self._lanes.get(key)
            if lane is None:
                raise PlanQueueError(f"unknown queue {key!r}")
            drained = self._drain_done(key)
            self._changed(key, "drain")
        return {"drained": drained, "key": key}

    def fail(self, key: str, reason: str = "") -> dict:
        """The secretary's 'plan did not complete' verdict: the lane's
        dispatched head fails and the chain stops."""
        with self._lock:
            lane = self._lanes.get(key)
            if not lane:
                raise PlanQueueError(f"unknown queue {key!r}")
            entry = next(
                (e for e in lane if e["status"] == DISPATCHED), None
            )
            if entry is None:
                raise PlanQueueError(
                    f"queue {key!r} has no dispatched entry to fail"
                )
            entry["status"] = FAILED
            entry["result"] = reason or "marked failed"
            self._changed(key, "fail")
        return {
            "failed": entry["id"],
            "key": key,
            "reason": entry["result"],
        }

    def advance(self, key: str) -> dict:
        """Move the lane one step: a dispatched head means its plan's
        turn ended — commit the checkout's work (`git branch-commit`
        through the sidecar), record the branch, then dispatch the
        next pending entry. A pending head dispatches with its own
        options — an entry stamped ``branch_mode="chain"`` (the
        default for entries that actually queued) links onto the
        previous committed branch."""
        with self._lock:
            lane = self._lanes.get(key)
            if lane is None:
                raise PlanQueueError(f"unknown queue {key!r}")
            idx = next(
                (
                    i
                    for i, e in enumerate(lane)
                    if e["status"] in _ACTIVE
                ),
                len(lane),
            )
            if idx >= len(lane):
                return {
                    "advanced": False,
                    "key": key,
                    "reason": "queue drained",
                }
            entry = lane[idx]
            if idx > 0 and lane[idx - 1]["status"] == FAILED:
                raise PlanQueueError(
                    f"entry {lane[idx - 1]['id']} failed — remove "
                    "it before advancing"
                )
            if entry["status"] == DISPATCHED and self._live(entry):
                raise PlanQueueError(
                    f"entry {entry['id']} is still running"
                )
        out: dict = {"key": key, "advanced": True}
        if entry["status"] == DISPATCHED:
            committed = self._repo_commit(entry)
            with self._lock:
                entry["status"] = DONE
                entry["result"] = "committed"
                entry["branch"] = committed.get("branch")
                entry["head"] = committed.get("head")
                self._changed(key, "commit")
            out["commit"] = committed
            published = self._commit_publish(entry, committed)
            if published is not None:
                out["publish"] = published
        out["dispatch"] = self._dispatch_head(key)
        if not out["dispatch"].get("dispatched"):
            drained = not any(
                e["status"] == PENDING
                for e in self._lanes.get(key, [])
            )
            out["drained"] = drained
            if drained:
                out["cleanup"] = self._drain_cleanup(key)
        return out

    # -- dispatch + commit internals ----------------------------------

    def _live(self, entry: dict) -> bool:
        """The entry's dispatch is known and still in flight."""
        d = self.runner.registry.get(
            entry.get("dispatch_id") or entry.get("blue_id") or ""
        )
        return d is not None and not d.done

    def _dispatch_head(self, key: str) -> dict:
        """Dispatch the lane's head when it is pending —

        - ``branch_mode="chain"`` links onto the previous entry's
          committed branch (a `done` predecessor with ``branch``):
          dispatched as branch_mode=from, branch_base=prev,
          branch_fetch off — the base is a local ref. A chain tip
          already merged into main re-bases instead (a fresh branch
          off the resolved default), as does a chain with no
          committed predecessor.
        - an explicit ``branch_base`` / any other mode dispatches with
          the entry's own options (its own ``branch_fetch``).
        - neither → a fresh branch off the default (mode new).

        ``branch_base`` stays the *requested* value; what the dispatch
        actually used lands in ``effective_branch_base`` (and
        ``chained_from`` for a chain link)."""
        with self._lock:
            lane = self._lanes.get(key) or []
            idx = next(
                (
                    i
                    for i, e in enumerate(lane)
                    if e["status"] in _ACTIVE
                ),
                len(lane),
            )
            if idx >= len(lane):
                return {"dispatched": False, "reason": "queue drained"}
            entry = lane[idx]
            if entry["status"] != PENDING:
                return {"dispatched": False, "reason": "head busy"}
            prev = lane[idx - 1] if idx > 0 else None
            if prev is not None and prev["status"] == FAILED:
                return {
                    "dispatched": False,
                    "reason": f"stopped: entry {prev['id']} failed",
                }
            chain = entry.get("branch_mode") == CHAIN
            chain_base = (
                prev.get("branch")
                if chain and prev and prev.get("status") == DONE
                else None
            )
            prev_head = prev.get("head") if prev else None
        # The git probe runs off-lock — a chain whose tip already
        # landed upstream restarts from the repo's default branch
        # (the same ref a fresh dispatch resolves) instead of
        # piling onto a merged chain.
        rebased = ""
        if chain_base and prev_head:
            rebased = self._rebase_base(entry["project"], prev_head)
            if rebased:
                chain_base = None
        if chain_base:
            branch_mode, branch_base, branch_fetch = (
                "from",
                chain_base,
                "false",
            )
        elif chain:
            # Nothing to link onto (merged tip, or no committed
            # predecessor) — a fresh branch off the default. With a
            # merged tip the resolved default rides along as an
            # annotation (mode new resolves the base itself).
            branch_mode = None
            branch_base = rebased or None
            branch_fetch = entry.get("branch_fetch")
        else:
            branch_mode = entry.get("branch_mode")
            branch_base = entry.get("branch_base")
            branch_fetch = entry.get("branch_fetch")
        # runner.start fires on_start (claim + `note_started`) before
        # the entry goes `dispatched` — the flag keeps the queue's own
        # dispatch from being read as a foreign reset.
        self._local.own_dispatch = True
        try:
            # A conversation rename may have moved the plan file —
            # resolve by the plans dir's -<id> suffix and heal the
            # stored path before the dispatch sees it.
            plan_path = resolve_plan_path(
                entry["plan_path"], self.plans_dir
            )
            if str(plan_path) != entry["plan_path"]:
                with self._lock:
                    entry["plan_path"] = str(plan_path)
                    self._changed(key, "resolve")
            d = self.runner.start(
                str(plan_path),
                project=entry["project"],
                agent=entry.get("agent"),
                model=entry.get("model"),
                checkout=entry.get("checkout"),
                branch_mode=branch_mode,
                branch_base=branch_base,
                branch_name=entry.get("branch_name"),
                branch_fetch=branch_fetch,
                pre_setup=entry.get("pre_setup"),
                worktree=entry.get("worktree"),
                divergence=entry.get("divergence"),
                conversation=entry.get("conversation"),
            )
        except RunnerError as e:
            msg = str(e)
            out = {"dispatched": False, "error": msg}
            if msg.startswith("project_busy:"):
                out["busy"] = True
            branches = getattr(e, "branches", None)
            if branches:
                # divergent_branches — the entry stays pending until
                # the user picks merge/chain/archive/diverge.
                out["branches"] = branches
            return out
        finally:
            self._local.own_dispatch = False
        with self._lock:
            entry["status"] = DISPATCHED
            entry["dispatch_id"] = d.id
            entry["blue_id"] = d.blue_id
            entry["resolved_checkout"] = d.checkout
            # The requested branch_base stays as enqueued — what the
            # dispatch actually used is recorded alongside it.
            entry.pop("chained_from", None)
            entry.pop("effective_branch_base", None)
            if chain_base:
                entry["chained_from"] = chain_base
            if branch_base:
                entry["effective_branch_base"] = branch_base
            self._changed(key, "dispatch")
        out = {
            "dispatched": True,
            "entry": dict(entry),
            "dispatch_id": d.id,
            "blue_id": d.blue_id,
            "checkout": d.checkout,
            "chained_from": chain_base or None,
        }
        if rebased:
            out["rebased"] = rebased
        return out

    def _repo_commit(self, entry: dict) -> dict:
        """Commit the entry's resolved checkout — the director repo
        manager for managed (``docker_git: secagent``) projects, else
        the sidecar's POST /repo/commit. A commit failure raises — the
        chain must never dispatch on uncommitted work."""
        key = self.lane_key_for(
            entry["project"], entry.get("resolved_checkout") or ""
        )
        checkout_name = key.split(":", 1)[1]
        stem = Path(entry["plan_path"]).stem
        out = self.runner.repo_commit(
            entry["project"],
            checkout=checkout_name,
            message=f"plan: {stem}",
        )
        if self.claims is not None:
            try:
                self.claims.note_commit(
                    key,
                    branch=out.get("branch"),
                    head=out.get("head"),
                )
            except Exception:
                logger.exception(
                    "checkout claim update failed: %s", key
                )
        return out

    def done_branches(self, key: str) -> list:
        """A lane's DONE entries' recorded branches — the delete
        candidates drain/manual cleanup hands to the checkout."""
        with self._lock:
            return [
                e["branch"]
                for e in self._lanes.get(key, [])
                if e.get("status") == DONE and e.get("branch")
            ]

    def _commit_publish(
        self, entry: dict, committed: dict
    ) -> Optional[dict]:
        """Re-publish the branch the chain commit just committed —
        the turn's finish publish pushed the worker's declared branch
        BEFORE ``git branch-commit`` ran, so the store's namespaced
        ref (and session tag) would lag the real head. Best-effort:
        a publisher failure is reported, never raised — the lane's
        real work already committed."""
        if self.publisher is None:
            return None
        try:
            return self.publisher(entry, committed)
        except Exception as e:
            logger.exception(
                "post-commit publish failed: %s", entry.get("id")
            )
            return {"error": type(e).__name__, "message": str(e)}

    def _drain_cleanup(self, key: str) -> dict:
        """A lane fully drained ⇒ its checkout drops the chain's
        already-merged LOCAL branches — the store keeps
        ``<agent>/<branch>`` + the ``session/*`` tags as the record.
        The checkout STAYS on the worker's branch: returning to the
        default happens only through the merge action (or the
        drawer's explicit return-to-main). Best-effort: a refusal is
        reported in the result, never raised — the lane already
        finished its real work."""
        project, _, cname = key.partition(":")
        try:
            return self.runner.repo_cleanup(
                project,
                checkout=cname or MAIN,
                branches=self.done_branches(key),
                keep_branch=True,
            )
        except Exception as e:
            return {"error": type(e).__name__, "message": str(e)}

    # -- dispatch bookkeeping (notify_started / notify_dispatch) ------

    def note_started(self, d) -> Optional[dict]:
        """A dispatch took a checkout — same hook point as the
        checkout claim (``runner.on_start``, session create and boot
        adoption). When it is NOT the lane's own dispatch the
        checkout's previous chain is dead: pending entries drop,
        terminal ones stop showing, and the lane restarts as a queue
        of one headed by the new dispatch — so its finish flows the
        usual judge → advance → chain path and later enqueues chain
        behind it.

        Exempt: the queue's own dispatch (``_dispatch_head``'s
        thread-local flag covers the window between session create
        and the entry going ``dispatched``), and a dispatch already
        recorded as a lane's dispatched (or failed-but-resumable)
        entry (boot adoption re-fires the hook — the persisted
        ``blue_id`` still matches).
        """
        if getattr(self._local, "own_dispatch", False):
            return None
        with self._lock:
            _, entry = self.lane_for_dispatch(d)
            if entry is not None:
                return None
            key = self.lane_key_for(d.project, d.checkout or "")
            _, _, cname = key.partition(":")
            entry = {
                "id": uuid.uuid4().hex[:8],
                "plan_path": d.plan_path,
                "project": d.project,
                "checkout": cname,
                "status": DISPATCHED,
                "enqueued_at": datetime.now().isoformat(
                    timespec="seconds"
                ),
                "source": "dispatch",
                "agent": d.agent,
                "dispatch_id": d.id,
                "blue_id": d.blue_id,
                "resolved_checkout": d.checkout,
            }
            for field_name, value in (
                ("model", d.model),
                ("branch_mode", (d.branch or {}).get("mode")),
                ("branch_base", (d.branch or {}).get("base")),
                ("branch_name", (d.branch or {}).get("name")),
            ):
                if value is not None:
                    entry[field_name] = value
            self._lanes[key] = [entry]
            self._changed(key, "reset")
        return {"key": key, "entry": dict(entry)}

    def note_resumed(self, d) -> Optional[dict]:
        """A message re-activated a terminal session (``runner.on_resume``).
        When its queue entry failed because the session was
        interrupted (or its outcome was lost to a restart), that fail
        was premature — the entry goes back to ``dispatched`` so the
        drawer shows the resumed turn as running. Other fails (an
        ``error`` exit, the secretary's ``fail`` verdict) wait for
        the turn's finish: :meth:`mark_finished` revives them on a
        genuine ``turn_result``."""
        with self._lock:
            key, entry = self.lane_for_dispatch(d)
            if entry is None or entry["status"] != FAILED:
                return None
            if entry.get("result") not in _RESUMABLE_FAILS:
                return None
            entry["status"] = DISPATCHED
            entry["result"] = RESULT_RESUMED
            self._changed(key, "resume")
            return {"key": key, "entry_id": entry["id"]}

    def mark_finished(self, d) -> Optional[dict]:
        """Record a dispatch's terminal state on its queue entry —
        `turn_result` keeps the entry dispatched until the secretary
        judges and advances; error/interrupted fail it and stop the
        lane. A ``failed`` entry whose session was resumed and ended
        its turn normally revives to ``dispatched`` — the earlier
        fail was premature, the usual judge → advance → chain flow
        applies. Returns a note context dict, or None when the
        dispatch is not queued."""
        with self._lock:
            key, entry = self.lane_for_dispatch(d)
            if entry is None:
                return None
            # Who produced the branch — the queue `list` shows it on
            # the finish record (enqueue already sets both; adopted /
            # resumed entries may lack them).
            if d.agent:
                entry.setdefault("agent", d.agent)
            if d.model:
                entry.setdefault("model", d.model)
            if d.exit_kind == "turn_result":
                if entry["status"] == FAILED:
                    entry["status"] = DISPATCHED
                    entry["result"] = RESULT_RESUMED_AWAITING
                elif entry.get("result") == RESULT_RESUMED:
                    entry["result"] = RESULT_RESUMED_AWAITING
                else:
                    entry["result"] = RESULT_AWAITING
            else:
                entry["status"] = FAILED
                entry["result"] = d.exit_kind or "failed"
            self._changed(key, "finish")
            lane = self._lanes[key]
            return {
                "key": key,
                "entry_id": entry["id"],
                "stopped": entry["status"] == FAILED,
                "note": entry.get("note"),
                "pending": sum(
                    1 for e in lane if e["status"] == PENDING
                ),
            }

    # -- boot reconcile -------------------------------------------------

    def restore(self) -> dict:
        """Reconcile persisted `dispatched` entries after a restart:
        sessions the runner re-adopted stay (their finish path fires
        normally); the rest ended while the secretary was down, so
        the entry fails honestly instead of waiting forever."""
        stalled = 0
        with self._lock:
            for key, lane in self._lanes.items():
                for e in lane:
                    if e.get("status") != DISPATCHED:
                        continue
                    d = self.runner.registry.get(
                        e.get("blue_id") or e.get("dispatch_id") or ""
                    )
                    if d is not None:
                        continue
                    e["status"] = FAILED
                    e["result"] = "restart: outcome unknown"
                    stalled += 1
                    self._persist(key)
        if stalled:
            logger.info(
                "plan queues: %d dispatched entr%s marked failed "
                "after restart",
                stalled,
                "y" if stalled == 1 else "ies",
            )
        return {"stalled": stalled}
