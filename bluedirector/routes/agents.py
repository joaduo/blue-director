"""Agent-session + task routes — ``/agents/*``, ``/tasks*``."""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..app_state import state
from ..dispatcher import AgentUnavailableError, RunnerError
from .projects import _checkout_result

router = APIRouter()


@router.get("/agents/sessions")
def agent_sessions(project: Optional[str] = None):
    """All blue-agent sessions across projects, journal truth."""
    try:
        sessions = state.runner.sessions(project)
    except RunnerError as e:
        raise HTTPException(400, str(e))
    # Each session names the secretary conversation that dispatched
    # its plan — the agent chat header links back to it.
    return {
        "sessions": state.secretary.annotate_plan_origins(sessions)
    }


@router.get("/agents/backends")
def agent_backends():
    """Enabled coding-agent backends + the runtime default — the
    dispatch backend picker (readiness probes stay in the
    ``agent_backend`` tool; this answer never calls the sidecar)."""
    runner = state.runner
    return {"enabled": list(runner.agents), "default": runner.default_agent}


@router.get("/agents/models")
def agent_models(agent: Optional[str] = None):
    """Models each enabled backend offers — the dispatch and
    agent-chat model pickers. ``{models: {backend: {models: [{value,
    name}], default, live_switch, error?}}}``."""
    try:
        return {"models": state.runner.models(agent)}
    except AgentUnavailableError as e:
        raise HTTPException(
            400,
            {"error": "agent_unavailable", "agent": e.agent,
             "enabled": e.allowed},
        )


class AgentModelRequest(BaseModel):
    model: str


@router.post("/agents/sessions/{ref}/model")
def agent_set_model(ref: str, req: AgentModelRequest):
    """Change a session's model — devin hot, claude on its next
    reconnect (``applied: live | reconnect``)."""
    result = state.secretary._tool_agent_model(ref, req.model)
    if "error" in result:
        err = result["error"]
        if err == "session_busy":
            raise HTTPException(409, result)
        if err == "invalid_model":
            raise HTTPException(400, result)
        if "unknown session" in str(err):
            raise HTTPException(404, result)
        if err in ("internal", "sidecar_error"):
            raise HTTPException(502, result)
        raise HTTPException(400, result)
    return result


@router.get("/agents/sessions/{ref}")
def agent_session(ref: str):
    try:
        s = state.runner.status(ref)
    except RunnerError as e:
        raise HTTPException(404, str(e))
    # ``checkout`` stays the path; ``checkout_name`` is the name the
    # actions endpoints take (the session merge resolves it again
    # itself — this is display aid only).
    try:
        s["checkout_name"] = state.secretary._checkout_name_for(
            s.get("project"), s.get("checkout") or ""
        )
    except Exception:
        s["checkout_name"] = None
    return s


class AgentMessageRequest(BaseModel):
    text: str


@router.post("/agents/sessions/{ref}/messages")
def agent_message(ref: str, req: AgentMessageRequest):
    try:
        d = state.runner.send(ref, req.text)
    except RunnerError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(502, f"agent unreachable: {e}")
    return {"ok": True, "blue_id": d.blue_id, "state": d.state}


@router.post("/agents/sessions/{ref}/interrupt")
def agent_interrupt(ref: str):
    try:
        return state.runner.interrupt(ref)
    except RunnerError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(502, f"agent unreachable: {e}")


class NotifyRequest(BaseModel):
    notify: bool


@router.post("/agents/sessions/{ref}/notify")
def agent_notify(ref: str, req: NotifyRequest):
    """Per-session secretary-notification flag — while off, turn-end
    notes are still recorded but no automated secretary turn runs."""
    try:
        state.runner.set_notify(ref, req.notify)
    except RunnerError as e:
        raise HTTPException(404, str(e))
    return {"notify": req.notify}


@router.get("/agents/sessions/{ref}/events")
def agent_events(
    ref: str,
    since: int = 0,
    limit: Optional[int] = None,
    kinds: Optional[str] = None,
    before_seq: Optional[int] = None,
):
    try:
        return {
            "events": state.runner.events(
                ref,
                since,
                limit=limit,
                kinds=kinds,
                before_seq=before_seq,
            )
        }
    except RunnerError as e:
        raise HTTPException(404, str(e))


@router.get("/agents/sessions/{ref}/history")
def agent_history(
    ref: str,
    view: str = "turns",
    n: int = 5,
    before_seq: Optional[int] = None,
    kinds: Optional[str] = None,
    max_chars: int = 1600,
):
    try:
        return state.runner.history(
            ref,
            view=view,
            n=n,
            before_seq=before_seq,
            kinds=kinds,
            max_chars=max_chars,
        )
    except RunnerError as e:
        raise HTTPException(404, str(e))


@router.post("/agents/sessions/{ref}/merge")
def agent_session_merge(ref: str):
    """Merge the session's checkout branch onto the principal repo's
    default branch — the agent-finish 'merge to main' the clients
    offer: project + checkout NAME are resolved server-side
    (checkout claim / checkout path), the gate and result shape are
    the checkout merge's own. Successful finishes only."""
    result = state.secretary.session_merge(ref)
    if "error" not in result:
        return result
    err = result["error"]
    if err == "unknown_session":
        raise HTTPException(404, result)
    if err in ("session_busy", "not_successful"):
        raise HTTPException(409, result)
    return _checkout_result(result)


@router.get("/agents/sessions/{ref}/merge-status")
def agent_session_merge_status(ref: str, offer_id: Optional[int] = None):
    """Live status of a stored ``merge_offer`` — ``{status, detail?}``
    with status pending/merged/gone/error/expired — derived on read
    (never stored): the session + checkout claim + merge gate supply
    the state, ``offer_id`` (the offer event's id) its age."""
    return state.secretary.session_merge_status(
        ref, offer_id=offer_id
    )


class ProcessRef(BaseModel):
    """One reported leftover — pid+start is re-verified sidecar-side
    before any signal (PID-reuse guard)."""
    pid: int
    start: str = ""
    user: Optional[str] = None


class ProcessKillRequest(BaseModel):
    """Notifications-drawer kill — routes to the project's sidecar,
    which owns the process namespace."""
    project: Optional[str] = None
    processes: list[ProcessRef]
    signal: int = 15


@router.post("/agents/processes/kill")
def agent_kill_processes(req: ProcessKillRequest):
    try:
        client = state.runner.client_for(req.project)
        return client.kill_processes(
            [p.model_dump() for p in req.processes],
            signal=req.signal,
        )
    except RunnerError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"agent unreachable: {e}")


# -- legacy task alias -----------------------------------------------------


@router.get("/tasks")
def list_tasks():
    """Legacy alias — dispatched sessions (blue-agent)."""
    return {"tasks": [d.to_dict() for d in state.registry.all()]}


@router.get("/tasks/{task_id}")
def get_task(task_id: str):
    try:
        return state.runner.status(task_id)
    except RunnerError as e:
        raise HTTPException(404, str(e))
