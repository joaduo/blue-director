"""Plan + plan-queue routes — ``/plans*``, ``/plan-queues*``,
``/dispatch``."""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..app_state import state

router = APIRouter()


@router.get("/plans")
def list_plans():
    """Plan drafts grouped by conversation dir (web client drawer)."""
    return state.secretary.list_plan_groups()


@router.get("/plans/{name:path}")
def get_plan(name: str):
    """Raw markdown of a single plan draft (subdir-aware path)."""
    plans_dir = state.secretary.plans_dir
    path = (plans_dir / name).resolve()
    if (
        path.suffix != ".md"
        or not path.is_relative_to(plans_dir)
        or not path.is_file()
    ):
        raise HTTPException(404, f"unknown plan {name!r}")
    return {"name": name, "content": path.read_text()}


@router.delete("/plans/{name:path}")
def delete_plan(name: str):
    """Remove a plan draft (subdir-aware path) and purge the agent
    sessions implementing it — the plan→agent cascade. A linked
    session still working refuses (409 ``plan_busy``); the checkout's
    copy is untouched."""
    plans_dir = state.secretary.plans_dir
    path = (plans_dir / name).resolve()
    if (
        path.suffix != ".md"
        or not path.is_relative_to(plans_dir)
        or not path.is_file()
    ):
        raise HTTPException(404, f"unknown plan {name!r}")
    result = state.secretary.delete_plan_draft(path)
    if "error" in result:
        code = (
            409
            if result["error"] in ("plan_busy", "session_busy")
            else 400
        )
        raise HTTPException(code, result)
    return result


class PlanProjectRequest(BaseModel):
    #: The plan's ``path`` from GET /plans (base-dir relative).
    plan_path: str
    #: ``None``/"" clears the association.
    project: Optional[str] = None


@router.post("/plans/set-project")
def set_plan_project(req: PlanProjectRequest):
    """Associate a plan draft with a project — the dispatch default
    for its enqueue/dispatch buttons and the drawers' group/filter
    dimension. Unknown names are rejected (400 ``unknown_project``)."""
    result = state.secretary._tool_set_plan_project(
        req.plan_path, req.project
    )
    if "error" in result:
        if result.get("code") == "unknown_project":
            raise HTTPException(400, result)
        code = (
            404
            if "not found" in str(result["error"])
            or "unknown" in str(result["error"])
            else 400
        )
        raise HTTPException(code, result)
    return result


# -- plan dispatch queues ----------------------------------------------
# Serial plan dispatches per (project, checkout): an entry that
# actually queues chains off the previous plan's committed work by
# default.


def _queue_result(result: dict):
    """Map a plan_queue tool result onto HTTP semantics — mirrors
    /dispatch's mapping."""
    if "error" in result:
        err = result["error"]
        if err in ("project_dirty", "project_busy",
                   "divergent_branches"):
            raise HTTPException(409, result)
        if err in ("lifecycle_failed", "internal", "sidecar_error"):
            raise HTTPException(502, result)
        if err == "invalid_model":
            raise HTTPException(400, result)
        code = 404 if "unknown" in str(err) else 400
        raise HTTPException(code, err)
    return result


@router.get("/plan-queues")
def list_plan_queues():
    """Plan dispatch queues keyed ``<project>:<checkout>``."""
    return {"queues": state.secretary.plan_queue.lanes()}


class PlanQueueEnqueueRequest(BaseModel):
    plan_path: str
    project: str
    checkout: Optional[str] = None    # main | <project>-N
    agent: Optional[str] = None
    branch_mode: Optional[str] = None   # new | from | current | chain
                                        # (chain = default for entries
                                        # that actually queue)
    branch_base: Optional[str] = None   # base ref (not with chain)
    branch_name: Optional[str] = None
    branch_fetch: Optional[str] = None
    pre_setup: Optional[str] = None
    worktree: Optional[str] = None
    note: Optional[str] = None        # tip for whoever advances
    model: Optional[str] = None       # omitted = backend default
    divergence: Optional[str] = None  # "allow" — divergent_branches consent
    drain: Optional[str] = None       # auto | always | never — prune
                                      # done entries around the append


@router.post("/plan-queues")
def plan_queue_enqueue(req: PlanQueueEnqueueRequest):
    """Enqueue a plan draft on its (project, checkout) lane —
    auto-dispatches when it becomes the lane's idle head."""
    return _queue_result(
        state.secretary._tool_plan_queue(
            "enqueue",
            plan_path=req.plan_path,
            project=req.project,
            checkout=req.checkout,
            agent=req.agent,
            branch_mode=req.branch_mode,
            branch_base=req.branch_base,
            branch_name=req.branch_name,
            branch_fetch=req.branch_fetch,
            pre_setup=req.pre_setup,
            worktree=req.worktree,
            note=req.note,
            model=req.model,
            divergence=req.divergence,
            drain=req.drain,
        )
    )


class PlanQueueReorderRequest(BaseModel):
    entry: str
    position: int


@router.post("/plan-queues/{key}/reorder")
def plan_queue_reorder(key: str, req: PlanQueueReorderRequest):
    """Move a pending entry to a 1-based position among the lane's
    pending entries. ``key`` is ``<project>:<checkout>``."""
    return _queue_result(
        state.secretary._tool_plan_queue(
            "reorder", entry=req.entry, position=str(req.position)
        )
    )


@router.post("/plan-queues/{key}/advance")
def plan_queue_advance(key: str):
    """Commit the finished head's work and dispatch the next queued
    plan chained off it. ``key`` is ``<project>:<checkout>``."""
    project, _, checkout = key.partition(":")
    return _queue_result(
        state.secretary._tool_plan_queue(
            "advance", project=project, checkout=checkout or None
        )
    )


@router.post("/plan-queues/{key}/drain")
def plan_queue_drain(key: str):
    """Prune the lane's ``done`` entries — the finished-chain record.
    ``failed`` entries stay; ``pending``/``dispatched`` untouched.
    ``key`` is ``<project>:<checkout>``."""
    project, _, checkout = key.partition(":")
    return _queue_result(
        state.secretary._tool_plan_queue(
            "drain", project=project, checkout=checkout or None
        )
    )


@router.get("/plan-queues/{key}/{entry}")
def plan_queue_entry(key: str, entry: str):
    """One queue entry + its plan file's content — the projects
    drawer's plan detail column."""
    result = state.secretary.plan_queue_entry(entry)
    if "error" in result:
        raise HTTPException(404, result)
    return result


@router.delete("/plan-queues/{key}/{entry}")
def plan_queue_remove(key: str, entry: str):
    """Drop a queue entry — a still-running dispatched one refuses."""
    return _queue_result(
        state.secretary._tool_plan_queue("remove", entry=entry)
    )


class DispatchRequest(BaseModel):
    plan_path: str
    project: Optional[str] = None
    agent: Optional[str] = None
    branch_mode: Optional[str] = None   # new | from | current
    branch_base: Optional[str] = None   # base ref for mode=from
    branch_name: Optional[str] = None   # target branch override
    branch_fetch: Optional[str] = None  # "false" to skip git fetch
    pre_setup: Optional[str] = None     # wipe | preserve
    worktree: Optional[str] = None      # "auto" — parallel <project>-N checkout
    model: Optional[str] = None         # omitted = backend default
    divergence: Optional[str] = None    # "allow" — divergent_branches consent


@router.post("/dispatch")
def dispatch(req: DispatchRequest):
    result = state.secretary._tool_dispatch_plan(
        req.plan_path,
        project=req.project,
        agent=req.agent,
        branch_mode=req.branch_mode,
        branch_base=req.branch_base,
        branch_name=req.branch_name,
        branch_fetch=req.branch_fetch,
        pre_setup=req.pre_setup,
        worktree=req.worktree,
        model=req.model,
        divergence=req.divergence,
    )
    if "error" in result:
        err = result["error"]
        if err in ("project_dirty", "project_busy",
                   "divergent_branches"):
            raise HTTPException(409, result)
        if err in ("lifecycle_failed", "internal", "sidecar_error"):
            raise HTTPException(502, result)
        if err == "invalid_model":
            raise HTTPException(400, result)
        code = 404 if "not found" in str(err) else 400
        raise HTTPException(code, err)
    return result
