"""Project + checkout routes — ``/projects*`` (the projects
drawer's data surface) plus the mention picker's file browsing."""

import json
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from .. import project_files
from ..app_state import state

router = APIRouter()


@router.get("/projects")
def list_projects():
    """Dispatchable project directory names (web client)."""
    return {"projects": state.runner.projects.list()}


# -- projects drawer -----------------------------------------------------
# Live checkout state + queue + claim per project — the drawer's
# whole data surface, probed per call.


def _checkout_result(result: dict):
    """Map a checkout-action result onto HTTP semantics."""
    if "error" not in result:
        return result
    err = result["error"]
    if err in ("actions_disabled", "dirty_checkout",
               "branch_checked_out", "non_fast_forward", "not_dirty",
               "target_moved", "checkout_superseded"):
        raise HTTPException(409, result)
    if err in ("capability_old_sidecar", "lifecycle_failed",
               "internal", "sidecar_error"):
        raise HTTPException(502, result)
    code = 404 if "unknown" in str(err) else 400
    raise HTTPException(code, result)


@router.get("/projects/overview")
def projects_overview():
    """Per-project checkouts with live git state, running sessions,
    queue lane and claim — never cached."""
    return state.secretary.projects_overview()


@router.get("/projects/overview/stream")
def projects_overview_stream():
    """Progressive overview over SSE: ``event: skeleton`` (instant
    tier — registry, checkout shells, queue lanes, claims; ``probed:
    false``), then ``event: project`` per project as its concurrent
    probe lands, then ``event: done``. Same per-project shape as
    ``GET /projects/overview``."""
    stream = state.secretary.projects_overview_stream()

    def gen():
        try:
            for event, data in stream:
                yield (
                    f"event: {event}\n"
                    f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                )
        finally:
            # Client gone (or done) — cancel still-queued probes.
            stream.close()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/projects/{project}/checkouts/{name}/sync")
def checkout_sync(project: str, name: str):
    """Push the checkout's branch into the principal repo —
    gated on the checkout still holding its last agent's state."""
    return _checkout_result(
        state.secretary.checkout_sync(project, name)
    )


@router.post("/projects/{project}/checkouts/{name}/merge")
def checkout_merge(project: str, name: str):
    """Merge the checkout's branch onto the principal repo's
    default branch and fast-forward the source worktree."""
    return _checkout_result(
        state.secretary.checkout_merge(project, name)
    )


@router.post("/projects/{project}/checkouts/{name}/finalize")
def checkout_finalize(project: str, name: str):
    """Merge the checkout's branch onto the principal repo's default
    branch, then publish it under its namespaced ref — the combined
    'the agent is done' action."""
    return _checkout_result(
        state.secretary.checkout_finalize(project, name)
    )


@router.post("/projects/{project}/checkouts/{name}/cleanup")
def checkout_cleanup(project: str, name: str):
    """Return the checkout to the synced default branch and drop the
    lane's already-merged local branches — the manual return-to-main;
    drained queues keep the worker's branch now."""
    return _checkout_result(
        state.secretary.checkout_cleanup(project, name)
    )


@router.post("/projects/{project}/checkouts/{name}/archive-dirty")
def checkout_archive_dirty(project: str, name: str):
    """Shelve the checkout's uncommitted work onto an
    ``archive-dirty/<branch>/<n>`` branch — the remedy for the
    dirty gate, no claim required."""
    return _checkout_result(
        state.secretary.checkout_archive_dirty(project, name)
    )


# -- mention picker: file browsing ------------------------------------
# The composer/drawer cannot read a checkout directly — these serve
# listings (git-aware, capped) and bounded content snippets. Plans are
# not here: they live in the secretary store under ``/plans*``.


def _file_result(result: dict):
    """Map a project_files result onto HTTP semantics."""
    if "error" not in result:
        return result
    err = result["error"]
    if err in ("unknown_project", "not_found"):
        raise HTTPException(404, result["message"])
    if err in ("capability_old_sidecar", "sidecar_error", "unreadable"):
        raise HTTPException(502, result["message"])
    raise HTTPException(400, result["message"])


@router.get("/projects/{project}/files")
def list_project_files(project: str):
    """Checkout-relative file paths of the project's main checkout —
    tracked + untracked-non-ignored in a git work tree, a pruned walk
    otherwise; ``truncated`` past the cap. ``agent_users`` projects
    answer through their own sidecar's worker exec."""
    return _file_result(project_files.list_files(state.runner, project))


@router.get("/projects/{project}/file")
def read_project_file(
    project: str,
    path: str,
    start: Optional[int] = None,
    end: Optional[int] = None,
):
    """Bounded content of one checkout file — all of it (capped) or a
    1-based inclusive ``start``/``end`` line range, as ``lines`` +
    ``total_lines``. The mention drawer's range picker drives this."""
    return _file_result(
        project_files.read_file(
            state.runner, project, path, start=start, end=end
        )
    )
