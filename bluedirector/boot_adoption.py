"""Boot recovery — ``adopt_running``.

The sidecar survives bluedirector restarts, so real work may still
be running when the runner boots: every journal header with a
provably-live status gets an ``AgentDispatch`` record, an ``on_start``
claim and a watcher; terminal sessions stay visible via
``sessions()``.
"""

import logging
import uuid

from .dispatch_registry import (
    ACTIVE_STATES,
    AgentDispatch,
)

logger = logging.getLogger(__name__)


def adopt_running(runner) -> None:
    """Re-attach watchers to sessions with a turn in flight — the
    sidecar survives bluedirector restarts, so real work may still be
    running. Terminal sessions stay visible via ``sessions()``."""
    for p in runner.projects.list():
        client = runner.client_for(p["name"])
        try:
            headers = client.list_sessions(
                p["path"], include_worktrees=True
            )
        except Exception as e:
            logger.warning(
                "adopt: list_sessions failed for %s: %s", p["name"], e
            )
            continue
        for h in headers:
            blue_id = h.get("blue_id") or h.get("id")
            if not blue_id or runner.registry.get(blue_id):
                continue
            if (h.get("state") or "") in ("idle", "error"):
                continue
            try:
                st = client.status(blue_id)
            except Exception:
                continue
            live_state = st.get("state") or "unknown"
            if live_state not in ACTIVE_STATES:
                continue
            sess_cwd = st.get("cwd") or p["path"]
            d = AgentDispatch(
                id=uuid.uuid4().hex[:8],
                plan_path=h.get("plan_path") or "",
                project=p["name"],
                agent=h.get("agent") or st.get("agent") or "",
                blue_id=blue_id,
                cwd=sess_cwd,
                checkout=sess_cwd,
                worktree=runner._is_worktree_checkout(sess_cwd),
                state=live_state,
                pending_permission=bool(
                    st.get("pending_permission")
                ),
                last_activity=st.get("last_activity"),
                usage=st.get("usage"),
                model=st.get("model")
                or h.get("effective_model")
                or h.get("model"),
            )
            runner.registry.add(d)
            if runner.on_start is not None:
                try:
                    runner.on_start(d)
                except Exception:
                    logger.exception(
                        "on_start failed for adopted %s", blue_id
                    )
            runner._watcher.ensure(d)
            logger.info(
                "adopted running session %s (%s)", blue_id, p["name"]
            )
    runner._reaper.ensure()
