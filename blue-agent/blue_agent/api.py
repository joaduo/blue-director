"""FastAPI surface for BlueBroker — optional `server` extra.

Routes (cwd travels in bodies/query, never in paths — absolute paths
don't survive URL path segments cleanly):

    POST   /sessions                          create
    GET    /sessions?cwd=<abs>                list journals in a project
    GET    /sessions/{blue_id}                status
    POST   /sessions/{blue_id}/messages       {text} -> send
    GET    /sessions/{blue_id}/events?since=N journal tail
           [&limit=N] [&kinds=a,b|all] [&before_seq=N] windowed read
    GET    /sessions/{blue_id}/history?view=turns|messages&n=5
           [&before_seq=N] [&kinds=..] [&max_chars=N] summarized history
    GET    /sessions/{blue_id}/stream         SSE live {seq,kind,data}
    POST   /sessions/{blue_id}/interrupt      cancel current turn
    POST   /sessions/{blue_id}/permissions/{rid}  {decision, option_id?, message?}
    GET    /sessions/{blue_id}/steps          history steps (fork anchors)
    POST   /sessions/{blue_id}/fork           {target_node_id} -> new session
                                             bound to the forked CLI session
                                             (node id for devin, message
                                             uuid — or null for the full
                                             transcript — for claude)
    DELETE /sessions/{blue_id}                detach (journal kept)
           ?purge=true                        real delete — CLI-side
                                              state + journal + index
    GET    /sessions/{blue_id}/raw            raw .jsonl journal (debug)
    GET    /config                            current agent-user config
    PUT    /config                            replace agent-user config
                                             {agent_users, agent_user_setup_scripts,
                                             devin_path, claude_path,
                                             opencode_path} —
                                             blue-director pushes its
                                             resolved runner config here
    GET    /backends                          per-backend spawn/auth readiness
                                             probes (agent_backend list)
    GET    /models?agent=<a>[&cwd=<abs>]      models a backend offers
                                             {models:[{value,name}], default,
                                             live_switch, source}
    POST   /sessions/{blue_id}/model          {model} -> change a session's
                                             model (devin hot, claude on
                                             reconnect)
    POST   /repo/status                       {project, checkout} repo-admin status
    POST   /repo/sync                         {project, direction, source_ref?,
                                             target_ref?, checkout,
                                             switch_to_target, dirty, mode,
                                             publish_origin}
    POST   /repo/branch                       {project, action, branch?,
                                             start_ref?, checkout, dirty}
    POST   /repo/commit                       {project, checkout, message?}
                                             git branch-commit on the checkout
    POST   /projects/provision                {project, steps?, checkout}
                                             on-demand setup_user/setup_project
    POST   /exec                              {project, command, checkout?,
                                             cwd?, timeout_s?} arbitrary
                                             shell command in this runtime
    POST   /processes/kill                    {processes:[{pid,start,user?}],
                                             signal?} verified kill of
                                             reported leftover processes

No auth — bind to localhost or a trusted network only.
"""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field

from .agent_users import LifecycleError
from .broker import (
    AgentBackendError,
    BlueBroker,
    BlueError,
    DirtyCheckoutError,
    InvalidModelError,
    PurgeUnavailableError,
    RepoError,
    SessionBusyError,
)
from .journal import JournalStore
from .netaccess import (
    SECRETARY_ROLE,
    SECRETARY_SECRETS,
    AuthGate,
    boot_auth_warning,
    export_secrets,
    no_auth_requested as _no_auth_requested,
    own_role,
    own_token as _own_token,
)

log = logging.getLogger("blue_agent.api")


class SessionCreate(BaseModel):
    cwd: str
    agent: str = Field(pattern="^(devin|claude|echo|opencode)$")
    prompt: str = ""
    plan_path: str | None = None
    name: str | None = None
    permission: dict | None = None
    model: str | None = None
    allowed_tools: list[str] | None = None
    inline_plan: bool = False
    # Per-dispatch git options — flat strings (see setup_plan.sh env
    # contract). Ignored outside agent-user mode.
    branch_mode: str | None = None       # new | from | current
    branch_base: str | None = None       # base ref for mode=from
    branch_name: str | None = None       # target branch override
    branch_fetch: bool | str | None = None
    pre_setup: str | None = None         # wipe | preserve (dirty checkout)
    worktree: str | None = None          # "auto" — parallel <project>-N checkout
    # The plan text itself — for callers whose filesystem the broker
    # can't read (docker runtimes). setup_plan materializes it into
    # the checkout's .plans/ when plan_path is unreachable.
    plan_content: str | None = None
    # Secretary conversation the session is bound to — recorded on the
    # session record and exported as BLUE_CONVERSATION_ID at spawn so
    # secretary-tools calls scope to it.
    conversation: str | None = None


class MessageIn(BaseModel):
    text: str


class ModelIn(BaseModel):
    model: str


class PermissionIn(BaseModel):
    decision: str
    option_id: str | None = None
    message: str | None = None


class ForkIn(BaseModel):
    # A step's fork_target_node_id: int node id for devin, message
    # uuid str for claude; null forks the full transcript (claude).
    target_node_id: int | str | None = None


class RunnerConfigIn(BaseModel):
    """Agent-user config block — same shape as `bsec config` export /
    `serve --config`. Missing keys mean empty (legacy mode). The
    loop_guard_* and acp_idle_timeout_s knobs are None-preserved:
    absent keeps the broker's current value."""

    agent_users: dict | None = None
    agent_user_setup_scripts: dict | None = None
    devin_path: str | None = None
    claude_path: str | None = None
    opencode_path: str | None = None
    loop_guard_enabled: bool | None = None
    loop_guard_max_noops: int | None = None
    loop_guard_window_s: float | None = None
    acp_idle_timeout_s: float | None = None
    # Post-turn leftover-process sweep knobs (proc_sweep) — same
    # None-preserved contract as loop_guard_*.
    process_sweep_enabled: bool | None = None
    process_sweep_settle_s: float | None = None
    process_sweep_user_delay_s: float | None = None
    # Extra cmdline regexes vetoes a sweep hit (known-good leftovers).
    process_sweep_ignore: list[str] | None = None


class RepoStatusIn(BaseModel):
    project: str                # configured project ref (name or user/name)
    checkout: str = "main"      # main | all | <project>-N


class RepoSyncIn(BaseModel):
    project: str
    direction: str              # source_to_agent | agent_to_source
    source_ref: str | None = None
    target_ref: str | None = None
    checkout: str = "main"
    switch_to_target: bool = False
    dirty: str = "fail"         # fail | preserve
    mode: str = "ff_only"
    publish_origin: bool = False


class RepoBranchIn(BaseModel):
    project: str
    action: str                 # list | checkout | create | unmerged |
                                # archive | cleanup
    branch: str | None = None
    start_ref: str | None = None
    checkout: str = "main"
    dirty: str = "fail"
    all_unmerged: bool = False  # archive: sweep every unmerged branch
    branches: list[str] | None = None  # cleanup: delete candidates
    keep_branch: bool = False   # cleanup: never switch off the current branch


class RepoCommitIn(BaseModel):
    project: str
    checkout: str = "main"      # main | <project>-N
    message: str | None = None


class RepoArchiveDirtyIn(BaseModel):
    project: str
    checkout: str = "main"      # main | <project>-N


class ProvisionIn(BaseModel):
    project: str
    steps: list[str] | None = None  # subset of setup_user, setup_project
    checkout: str = "main"


class ExecIn(BaseModel):
    """Worker exec — arbitrary shell command in a configured
    project's checkout (privileged, like the repo-admin surface)."""
    project: str
    command: str
    checkout: str = "main"           # main | <project>-N
    cwd: str | None = None           # absolute, or relative to the checkout
    timeout_s: float | None = None   # default 60, capped at 600


class ProcessRef(BaseModel):
    """One reported leftover process — pid+start re-verified
    server-side before any signal (PID-reuse guard)."""
    pid: int
    start: str = ""
    user: str | None = None


class ProcessKillIn(BaseModel):
    processes: list[ProcessRef] = Field(min_length=1, max_length=64)
    signal: int = 15                 # SIGTERM; the client may send -9 etc.


def _wrap(exc: BlueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _raise_repo(exc: BlueError) -> None:
    """Repo-admin error mapping — RepoError keeps its structured
    details + status, the dirty guard answers the same 409 the
    session gate produces, everything else is a plain 400."""
    if isinstance(exc, RepoError):
        raise HTTPException(
            status_code=exc.status, detail=exc.details
        ) from exc
    if isinstance(exc, DirtyCheckoutError):
        raise HTTPException(status_code=409, detail=exc.details) from exc
    raise _wrap(exc) from exc


def create_app(broker: BlueBroker | None = None) -> FastAPI:
    broker = broker or BlueBroker()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        warning = boot_auth_warning()
        if warning:
            log.warning(warning)
        # CLI backend credentials come from PortKeeper named secrets:
        # own role (per-env override), else the canonical
        # blue-director/shared/blue-agent copy every env is granted —
        # also for the blue-agent-secretary instance. Inherited env
        # values win (migration window).
        export_secrets(
            "DEVIN_API_KEY",
            "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN",
            shared_role="blue-agent",
        )
        if own_role() == SECRETARY_ROLE:
            # Own role only (no blue-agent mirror) — the push PAT.
            export_secrets(*SECRETARY_SECRETS)
        yield
        await broker.shutdown()

    app = FastAPI(title="blue-agent", version="0.1.0", lifespan=lifespan)
    # Bearer gate: callers present this service's access token, which
    # they fetch from Port Keeper under a grant. No resolvable token
    # → 401 (fail closed); only explicit --no-auth /
    # BLUE_AGENT_NO_AUTH=1 opens it.
    open_mode = _no_auth_requested()
    if open_mode:
        log.warning(
            "BLUE_AGENT_NO_AUTH set — authentication DISABLED "
            "(dev/test only)"
        )
    app.add_middleware(
        AuthGate,
        tokens=lambda: ((_own_token() or "",)),
        open=open_mode,
    )
    app.state.broker = broker

    @app.exception_handler(LifecycleError)
    async def lifecycle_error(_req: Request, exc: LifecycleError):
        # Structured 500 — callers (secretary) need step/script/rc/
        # tails to report what failed, not "Internal Server Error".
        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "lifecycle_failed",
                    **exc.details,
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error(_req: Request, exc: Exception):
        # Catch-all: every other unexpected failure still answers with
        # a structured detail dict. Starlette picks the most specific
        # handler, so HTTPException/RequestValidationError are
        # unaffected. The handler swallows the traceback — log it.
        log.exception("unhandled error: %s", exc)
        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "internal",
                    "type": type(exc).__name__,
                    "message": str(exc),
                }
            },
        )

    @app.get("/config")
    async def get_config() -> dict:
        return broker.config_snapshot()

    @app.put("/config")
    async def put_config(body: RunnerConfigIn) -> dict:
        return await broker.update_config(
            agent_users=body.agent_users,
            agent_user_scripts=body.agent_user_setup_scripts,
            devin_path=body.devin_path,
            claude_path=body.claude_path,
            opencode_path=body.opencode_path,
            loop_guard_enabled=body.loop_guard_enabled,
            loop_guard_max_noops=body.loop_guard_max_noops,
            loop_guard_window_s=body.loop_guard_window_s,
            acp_idle_timeout_s=body.acp_idle_timeout_s,
            process_sweep_enabled=body.process_sweep_enabled,
            process_sweep_settle_s=body.process_sweep_settle_s,
            process_sweep_user_delay_s=body.process_sweep_user_delay_s,
            process_sweep_ignore=body.process_sweep_ignore,
        )

    @app.get("/backends")
    async def backends() -> dict:
        return await broker.backend_statuses()

    @app.get("/models")
    async def models(
        agent: str = Query(...), cwd: str | None = None
    ) -> dict:
        try:
            return await broker.models(agent, cwd=cwd)
        except BlueError as e:
            raise _wrap(e) from e

    @app.post("/sessions", status_code=201)
    async def create_session(body: SessionCreate) -> dict:
        try:
            blue_id = await broker.create_session(
                cwd=body.cwd,
                agent=body.agent,
                prompt=body.prompt,
                plan_path=body.plan_path,
                name=body.name,
                permission=body.permission,
                model=body.model,
                allowed_tools=body.allowed_tools,
                inline_plan=body.inline_plan,
                branch_mode=body.branch_mode,
                branch_base=body.branch_base,
                branch_name=body.branch_name,
                branch_fetch=body.branch_fetch,
                pre_setup=body.pre_setup,
                worktree=body.worktree,
                plan_content=body.plan_content,
                conversation=body.conversation,
            )
        except DirtyCheckoutError as e:
            # Structured 409 — callers (secretary) need the fields to
            # offer wipe/preserve without parsing prose.
            raise HTTPException(status_code=409, detail=e.details) from e
        except (AgentBackendError, InvalidModelError) as e:
            # Structured 400 — spawn/auth readiness failures carry
            # code (agent_not_ready | agent_auth_missing) + context;
            # invalid_model lists the backend's valid values.
            raise HTTPException(status_code=400, detail=e.details) from e
        except BlueError as e:
            raise _wrap(e) from e
        st = await broker.status(blue_id)
        return {
            "blue_id": blue_id,
            "cwd": st.get("cwd"),
            "worktree": bool(st.get("cwd"))
            and st["cwd"]
            != str(Path(body.cwd).expanduser().resolve()),
        }

    @app.get("/sessions")
    async def list_sessions(
        cwd: str = Query(...), include_worktrees: bool = Query(False)
    ) -> dict:
        try:
            sessions = await broker.list_sessions(
                cwd, include_worktrees=include_worktrees
            )
        except BlueError as e:
            raise _wrap(e) from e
        return {"sessions": sessions}

    @app.get("/sessions/{blue_id}")
    async def session_status(blue_id: str) -> dict:
        try:
            return await broker.status(blue_id)
        except BlueError as e:
            raise _wrap(e) from e

    @app.post("/sessions/{blue_id}/messages", status_code=202)
    async def send_message(blue_id: str, body: MessageIn) -> dict:
        try:
            await broker.send(blue_id, body.text)
        except BlueError as e:
            raise _wrap(e) from e
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        return {"accepted": True}

    @app.post("/sessions/{blue_id}/model")
    async def set_model(blue_id: str, body: ModelIn) -> dict:
        try:
            return await broker.set_model(blue_id, body.model)
        except InvalidModelError as e:
            raise HTTPException(status_code=400, detail=e.details) from e
        except SessionBusyError as e:
            raise HTTPException(
                status_code=409,
                detail={"code": e.code, "message": str(e)},
            ) from e
        except BlueError as e:
            raise _wrap(e) from e

    @app.get("/sessions/{blue_id}/events")
    async def session_events(
        blue_id: str,
        since: int = Query(0, ge=0),
        limit: int | None = Query(None, ge=1),
        kinds: str | None = None,
        before_seq: int | None = Query(None, ge=1),
    ) -> dict:
        try:
            events = await broker.events(
                blue_id,
                since,
                limit=limit,
                kinds=kinds,
                before_seq=before_seq,
            )
        except BlueError as e:
            raise _wrap(e) from e
        return {"events": events}

    @app.get("/sessions/{blue_id}/history")
    async def session_history(
        blue_id: str,
        view: str = Query("turns"),
        n: int = Query(5, ge=1),
        before_seq: int | None = Query(None, ge=1),
        kinds: str | None = None,
        max_chars: int | None = Query(None, ge=1),
    ) -> dict:
        try:
            return await broker.history(
                blue_id,
                view=view,
                n=n,
                before_seq=before_seq,
                kinds=kinds,
                max_chars=max_chars or 1600,
            )
        except BlueError as e:
            raise _wrap(e) from e

    @app.get("/sessions/{blue_id}/stream")
    async def session_stream(blue_id: str) -> StreamingResponse:
        try:
            queue = await broker.subscribe(blue_id)
        except BlueError as e:
            raise _wrap(e) from e

        async def gen():
            try:
                while True:
                    try:
                        frame = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                entry = broker._entries.get(blue_id)
                if entry is not None:
                    entry.session.unsubscribe(queue)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/sessions/{blue_id}/interrupt")
    async def interrupt(blue_id: str) -> dict:
        try:
            return await broker.interrupt(blue_id)
        except BlueError as e:
            raise _wrap(e) from e

    @app.post("/sessions/{blue_id}/permissions/{request_id}")
    async def permission(
        blue_id: str, request_id: str, body: PermissionIn
    ) -> dict:
        try:
            return await broker.respond_permission(
                blue_id,
                request_id,
                body.decision,
                option_id=body.option_id,
                message=body.message,
            )
        except BlueError as e:
            raise _wrap(e) from e

    @app.get("/sessions/{blue_id}/steps")
    async def session_steps(blue_id: str) -> dict:
        try:
            return {"steps": await broker.steps(blue_id)}
        except BlueError as e:
            raise _wrap(e) from e

    @app.post("/sessions/{blue_id}/fork")
    async def fork_session(blue_id: str, body: ForkIn) -> dict:
        try:
            return await broker.fork(blue_id, body.target_node_id)
        except SessionBusyError as e:
            raise HTTPException(
                status_code=409,
                detail={"code": e.code, "message": str(e)},
            ) from e
        except BlueError as e:
            raise _wrap(e) from e

    @app.delete("/sessions/{blue_id}")
    async def detach(blue_id: str, purge: bool = Query(False)) -> dict:
        try:
            if purge:
                return await broker.delete_session(blue_id)
            return await broker.close(blue_id)
        except (SessionBusyError, PurgeUnavailableError) as e:
            # Purge rejected — journal + index untouched, the caller
            # may retry. The structured code lets bulk deleters skip
            # `purge_unavailable` sessions while `session_busy` (a
            # turn in flight) still aborts the whole delete.
            raise HTTPException(
                status_code=409,
                detail={"code": e.code, "message": str(e)},
            ) from e
        except BlueError as e:
            raise _wrap(e) from e

    @app.get("/sessions/{blue_id}/raw")
    async def raw_journal(blue_id: str) -> PlainTextResponse:
        try:
            info = broker._index.get(blue_id)
            if not info:
                raise BlueError(f"unknown session {blue_id!r}")
            store = JournalStore.open(Path(info["path"]))
            if store is None:
                raise BlueError("journal unreadable")
            return PlainTextResponse(
                store.path.read_text(encoding="utf-8"),
                media_type="application/x-ndjson",
            )
        except BlueError as e:
            raise _wrap(e) from e

    # -- repo administration -----------------------------------------------
    # Configured-project repo ops — the secretary's auditable surface
    # for syncing the canonical source with agent checkouts. All
    # inputs resolve through `agent_users`, never raw paths.

    @app.post("/repo/status")
    async def repo_status(body: RepoStatusIn) -> dict:
        try:
            return await broker.repo_status(body.project, body.checkout)
        except BlueError as e:
            _raise_repo(e)

    @app.post("/repo/sync")
    async def repo_sync(body: RepoSyncIn) -> dict:
        try:
            return await broker.repo_sync(
                body.project,
                body.direction,
                source_ref=body.source_ref,
                target_ref=body.target_ref,
                checkout=body.checkout,
                switch_to_target=body.switch_to_target,
                dirty=body.dirty,
                mode=body.mode,
                publish_origin=body.publish_origin,
            )
        except BlueError as e:
            _raise_repo(e)

    @app.post("/repo/branch")
    async def repo_branch(body: RepoBranchIn) -> dict:
        try:
            return await broker.repo_branch(
                body.project,
                body.action,
                branch=body.branch,
                start_ref=body.start_ref,
                checkout=body.checkout,
                dirty=body.dirty,
                all_unmerged=body.all_unmerged,
                branches=body.branches,
                keep_branch=body.keep_branch,
            )
        except BlueError as e:
            _raise_repo(e)

    @app.post("/repo/commit")
    async def repo_commit(body: RepoCommitIn) -> dict:
        try:
            return await broker.repo_commit(
                body.project,
                checkout=body.checkout,
                message=body.message,
            )
        except BlueError as e:
            _raise_repo(e)

    @app.post("/repo/archive-dirty")
    async def repo_archive_dirty(body: RepoArchiveDirtyIn) -> dict:
        try:
            return await broker.repo_archive_dirty(
                body.project, body.checkout
            )
        except BlueError as e:
            _raise_repo(e)

    @app.post("/projects/provision")
    async def project_provision(body: ProvisionIn) -> dict:
        try:
            return await broker.provision_project(
                body.project,
                steps=body.steps,
                checkout=body.checkout,
            )
        except BlueError as e:
            _raise_repo(e)

    @app.post("/exec")
    async def worker_exec(body: ExecIn) -> dict:
        try:
            return await broker.exec(
                body.project,
                body.command,
                checkout=body.checkout,
                cwd=body.cwd,
                timeout_s=body.timeout_s,
            )
        except BlueError as e:
            _raise_repo(e)

    @app.post("/processes/kill")
    async def processes_kill(body: ProcessKillIn) -> dict:
        """Kill exactly the reported pids — each re-verified by
        start-time before signalling (proc_sweep.kill_reported).
        Privileged like the repo-admin surface: cross-uid kills go
        through sudo."""
        if not (1 <= body.signal <= 64):
            raise HTTPException(status_code=400, detail="bad signal")
        from . import proc_sweep
        results = await asyncio.to_thread(
            proc_sweep.kill_reported,
            [p.model_dump() for p in body.processes],
            sig=body.signal,
        )
        return {"results": results}

    return app
