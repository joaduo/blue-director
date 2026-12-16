"""Secretary ``__WAIT_ON__`` wake-condition registry (mixed into
``Secretary``).
"""

import logging
import uuid
from typing import Optional
from .. import directives
from ..dispatcher import AgentDispatch
from ..events import now_ms
from ..plan_queue import lane_key


logger = logging.getLogger(__name__)


class WaitsMixin:
    """``__WAIT_ON__`` wake conditions."""

    @staticmethod
    def _wait_label(spec: dict) -> str:
        cond = spec["condition"]
        if cond == directives.PLAN_QUEUE_EMPTY:
            return f"{cond} {lane_key(spec['project'], spec.get('checkout'))}"
        if spec.get("blue_id"):
            return f"{cond} {spec['blue_id']}"
        return cond

    def register_wait(self, ref: Optional[str], spec: dict) -> Optional[str]:
        """Register a parsed ``__WAIT_ON__`` condition for conversation
        ``ref``. Returns an error string when it can never fire (an
        unknown queue/session); a condition already true fires right
        away. A None ``ref`` binds the acting conversation first."""
        if ref is None:
            cur = self._cur()
            ref = cur.ref if cur is not None else None
        cond = spec["condition"]
        if cond == directives.PLAN_QUEUE_EMPTY:
            key = lane_key(spec["project"], spec.get("checkout"))
            if self.plan_queue.lane_state(key) is None:
                return f"no plan queue {key!r}"
        elif spec.get("blue_id"):
            if self.runner.registry.get(spec["blue_id"]) is None:
                return f"no dispatched session {spec['blue_id']!r}"
        wait = {
            "id": uuid.uuid4().hex[:8],
            "ref": ref,
            **spec,
            "registered_at": now_ms(),
        }
        self.bus.emit(
            "wait_registered",
            **{k: v for k, v in wait.items() if k != "registered_at"},
        )
        if self._wait_satisfied(wait, None):
            self._fire_wait(wait)
            return None
        with self._waits_lock:
            self._waits.setdefault(ref or "", []).append(wait)
        logger.info("wait registered (%s): %s", ref, self._wait_label(wait))
        return None

    def _wait_satisfied(
        self, wait: dict, d: Optional[AgentDispatch]
    ) -> bool:
        """Whether ``wait`` holds now — ``d`` is the dispatch that just
        finished (None at registration time)."""
        cond = wait["condition"]
        if cond == directives.PLAN_QUEUE_EMPTY:
            state = self.plan_queue.lane_state(
                lane_key(wait["project"], wait.get("checkout"))
            )
            if state is None:
                return True  # lane gone (cleared): nothing left to wait on
            if state["running"]:
                return False
            return state["pending"] == 0 or state["stopped"]
        if cond == directives.DISPATCH_FINISHED:
            want = wait.get("blue_id")
            if d is not None:
                return not want or want in (d.blue_id, d.id)
            if want:
                known = self.runner.registry.get(want)
                return known is not None and known.done
        return False

    def _collect_fired_waits(self, d: AgentDispatch) -> "list[dict]":
        """Pop every pending wait the finish of ``d`` satisfies."""
        fired = []
        with self._waits_lock:
            for ref, waits in list(self._waits.items()):
                keep = []
                for w in waits:
                    try:
                        hit = self._wait_satisfied(w, d)
                    except Exception:
                        logger.exception("wait check failed: %s", w)
                        hit = False
                    (fired if hit else keep).append(w)
                if keep:
                    self._waits[ref] = keep
                else:
                    self._waits.pop(ref, None)
        return fired

    def _resolve_wait(self, wait: dict) -> None:
        """Record a fired wait — log + ``wait_fired`` bus event — with
        no secretary turn. Used directly when another note already
        covers the event (the always-on dispatch note)."""
        logger.info("wait fired (%s): %s", wait.get("ref"), self._wait_label(wait))
        self.bus.emit(
            "wait_fired",
            id=wait["id"],
            condition=wait["condition"],
            **({"ref": wait["ref"]} if wait.get("ref") else {}),
        )

    def _fire_wait(self, wait: dict) -> None:
        """Resolve ``wait`` and queue its ``[System note: wait fired]``
        turn — for fires no other note covers (a condition already true
        at registration, or a wait in a conversation the dispatch note
        doesn't land in)."""
        description = wait.get("description") or self._wait_label(wait)
        detail = ""
        if wait["condition"] == directives.PLAN_QUEUE_EMPTY:
            state = self.plan_queue.lane_state(
                lane_key(wait["project"], wait.get("checkout"))
            )
            if state and state["stopped"]:
                detail = (
                    f" (the queue stopped on a failure with "
                    f"{state['pending']} plan(s) still pending)"
                )
        self._resolve_wait(wait)
        self._inject_note(
            wait.get("ref"),
            f"[System note: wait fired — {description}{detail}]",
        )
