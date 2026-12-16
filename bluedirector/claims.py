"""Per-checkout agent claims — who worked on a checkout last.

The checkout actions (merge to main, sync back to the principal repo)
only make sense while the checkout still holds the state its last
agent left — a later dispatch's setup reconfigures it (another
branch, a wipe) and the previous agent's actions go stale.

Every dispatch writes a claim when its setup hands the checkout to
the new agent; the finish path re-stamps it with the state the agent
left behind (branch + HEAD). The projects drawer then compares claim
vs live state — the buttons gate on :meth:`CheckoutClaims.gate`.

Claims persist in the session store's index under
``checkout_claims`` — same convention as ``plan_queues`` — so they
survive server restarts and outlive the agent sessions they name
(deleting a session never removes the claim).
"""

import logging
import threading
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class CheckoutClaims:
    """Claims keyed ``<project>:<checkout>`` — the plan-queue lane key
    (``main`` or a ``<project>-N`` worktree name)."""

    def __init__(self, store=None, bus=None) -> None:
        self.store = store
        self.bus = bus
        self._lock = threading.RLock()
        self._claims: dict[str, dict] = {}
        load = getattr(store, "checkout_claims", None)
        if callable(load):
            for key, claim in (load() or {}).items():
                self._claims[key] = dict(claim)

    # -- persistence + notifications -----------------------------------

    def _persist(self, key: str) -> None:
        save = getattr(self.store, "save_checkout_claim", None)
        if not callable(save):
            return
        try:
            save(key, self._claims.get(key))
        except Exception:
            logger.exception("checkout claim persist failed: %s", key)

    def _changed(self, key: str, action: str) -> None:
        self._persist(key)
        if self.bus is None:
            return
        try:
            self.bus.emit(
                "checkout_claim_changed", key=key, action=action
            )
        except Exception:
            logger.exception("bus emit failed: checkout_claim_changed")

    # -- reads -----------------------------------------------------------

    def get(self, key: str) -> Optional[dict]:
        with self._lock:
            c = self._claims.get(key)
            return dict(c) if c is not None else None

    def for_session(self, *refs: str) -> Optional[dict]:
        """The claim a session wrote — any ``ref`` matching the
        claim's ``blue_id`` or ``dispatch_id``. None when the session
        never claimed a checkout (no dispatch record, or a claim
        superseded by a later owner — that claim answers for the
        newer session then)."""
        wanted = {r for r in refs if r}
        if not wanted:
            return None
        with self._lock:
            for c in self._claims.values():
                if (
                    c.get("blue_id") in wanted
                    or c.get("dispatch_id") in wanted
                ):
                    return dict(c)
        return None

    # -- writes ----------------------------------------------------------

    def claim(self, key: str, d, *, probe=None) -> dict:
        """A dispatch took ownership of the checkout — record it at
        setup time (the moment the checkout becomes the new agent's).
        ``probe(path) -> {branch, head, ...}`` reads the post-setup
        state. A claim for the same session only refreshes — boot
        adoption re-fires this for sessions whose claim already
        exists, and their original dispatch timestamp wins."""
        live = probe(d.checkout) if probe and d.checkout else {}
        project, _, cname = key.partition(":")
        started = d.started_at
        with self._lock:
            prev = self._claims.get(key)
            c = {
                "project": project,
                "checkout": cname,
                "path": d.checkout,
                "blue_id": d.blue_id,
                "dispatch_id": d.id,
                "agent": d.agent,
                "plan_path": d.plan_path,
                "dispatched_at": (
                    started.isoformat(timespec="seconds")
                    if isinstance(started, datetime)
                    else str(started or _now())
                ),
                "branch": live.get("branch"),
                "head": live.get("head"),
                "finished_at": None,
                "exit_kind": None,
            }
            if prev and prev.get("blue_id") == d.blue_id:
                c["dispatched_at"] = (
                    prev.get("dispatched_at") or c["dispatched_at"]
                )
                # Adoption re-stamps a live session — keep any already
                # recorded post-setup state when the probe is empty.
                c["branch"] = c["branch"] or prev.get("branch")
                c["head"] = c["head"] or prev.get("head")
            self._claims[key] = c
            self._changed(key, "claim")
        return dict(c)

    def finish(self, key: str, d, *, probe=None) -> Optional[dict]:
        """Re-stamp the claim with the state the agent left — only
        while the claim is still this session's (a later dispatch owns
        the checkout now and its own finish will re-stamp it)."""
        live = probe(d.checkout) if probe and d.checkout else {}
        with self._lock:
            c = self._claims.get(key)
            if c is None or c.get("blue_id") != d.blue_id:
                return None
            c["branch"] = live.get("branch") or c.get("branch")
            c["head"] = live.get("head") or c.get("head")
            c["finished_at"] = _now()
            c["exit_kind"] = d.exit_kind
            self._changed(key, "finish")
        return dict(c)

    def note_commit(
        self, key: str, *, branch=None, head=None
    ) -> Optional[dict]:
        """The system committed on the claimed checkout (plan-queue
        advance / ``POST /repo/commit``) — the recorded state moves to
        the new HEAD so the actions keep matching what is there."""
        with self._lock:
            c = self._claims.get(key)
            if c is None:
                return None
            if branch:
                c["branch"] = branch
            if head:
                c["head"] = head
            self._changed(key, "commit")
        return dict(c)

    # -- the drawer-actions gate ---------------------------------------

    @staticmethod
    def gate(claim, live, busy) -> "tuple[bool, Optional[str]]":
        """(enabled, reason) for a checkout's actions — enabled only
        while the checkout still holds the state its last agent left:
        a finished claim whose recorded branch + HEAD match live git,
        no session working there now."""
        if not live.get("provisioned"):
            return False, "checkout is not provisioned yet"
        if busy:
            return False, "an agent session is still working here"
        if claim is None:
            return False, "no agent has claimed this checkout"
        if not claim.get("finished_at"):
            return (
                False,
                f"agent {claim.get('blue_id')} has not finished yet",
            )
        if not claim.get("head"):
            return False, "the claim has no recorded HEAD to verify"
        if (claim.get("branch") or "") != (live.get("branch") or ""):
            return (
                False,
                f"checkout is on {live.get('branch') or 'detached HEAD'}"
                f" — the claim names {claim['branch']!r}",
            )
        if live.get("head") != claim["head"]:
            return (
                False,
                "HEAD moved since the claiming agent finished",
            )
        if live.get("dirty"):
            return (
                False,
                f"{live.get('files') or 0} uncommitted file(s) — "
                "archive or commit them first",
            )
        return True, None
