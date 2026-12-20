"""FastAPI agent server (:8766) — the secretary's home.

Thin wiring layer: ``lifespan`` builds the stack and mounts it on the
typed ``AppState`` (``api.state``). Route domains live in
``bluedirector/routes/``; the bus machinery (presence, speaker
selection, turn lifecycle) lives in ``bus_runtime``. The re-exports
at the bottom keep ``bluedirector.server`` the import surface tests
and intra-package callers already use.
"""

import logging
import os
from collections import OrderedDict
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .app_state import state
from .sidecar_client import BlueClient
from .config import ConfigWatcher, home_dir, load_config
from .conversation import Conversation
from .dispatch_registry import SessionRegistry
from .dispatcher import BlueRunner, runner_config_payload
from .events import EventBus
from .secretary import ModeConflictError, Secretary
from . import auth as authmod
from . import keeper
from .net_access import (
    DIRECTOR_ALLOW_ORIGIN_ENV_VAR,
    AuthGate,
    OriginGate,
)
from .projects import AgentProjectsRegistry, ProjectRegistry
from .sessions import SessionStore
from . import groq_stt
from .take_intake import TakeIntake
from .bus_runtime import (
    _submit_prompt,
    pinned_focus,
    publish_spontaneous,
    retarget_after_switch,
    run_automated_turn,
    run_queued_turn,
)
from .routes import agents, bookmarks, chat, conversations, events
from .routes import misc, plans, projects, search, secrets, tools
from .voice.config import recordings_dir as voice_recordings_dir
from .voice.stt import Transcriber

logger = logging.getLogger(__name__)

RUNNER_URL_ENV_VAR = "BLUEBUTTON_RUNNER_URL"
ENV_ENV_VAR = "BLUEDIRECTOR_ENV"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Named secrets live in PortKeeper now — fetched under our
    # identity (self-read) and exported into the environment;
    # anything already set (local.env migration window) wins.
    # GITHUB_TOKEN: the repo-creation PAT bsec/projects.py falls back
    # to when agent.projects.github.token_file is unset. GROQ_API_KEY:
    # the uploaded-take transcription fallback (stt.fallback: groq) —
    # canonical copy on the shared blue-director mirror.
    keeper.export_secrets("GITHUB_TOKEN", "GROQ_API_KEY")
    cfg = load_config()
    agent_cfg = cfg.get("agent") or {}
    runner_cfg = agent_cfg.get("runner") or {}
    sessions_cfg = agent_cfg.get("sessions") or {}

    bus = EventBus()
    conversation = Conversation()
    registry = SessionRegistry()
    runner_cfg = agent_cfg.get("runner") or {}
    runner_url = os.environ.get(RUNNER_URL_ENV_VAR) or runner_cfg.get(
        "url", "http://127.0.0.1:8767"
    )
    env_name = os.environ.get(ENV_ENV_VAR, "dev")
    # The sidecar's access token, via our PortKeeper identity — private
    # sidecars live in this env, shared ones in 'dev'.
    sidecar_token = keeper.peer_token(env_name, "blue-agent") or (
        keeper.peer_token("dev", "blue-agent")
        if env_name != "dev"
        else None
    )
    client = BlueClient(runner_url, token=sidecar_token)
    # Local tools (secretary-tools, scripts) authenticate as the
    # service itself — the Bearer credential dropped in the home.
    authmod.write_service_token(
        home_dir() / ".service-token",
        _AUTH["tokens"][0] if _AUTH["tokens"] else None,
    )
    # Agent-user config block pushed to the sidecar (PUT /config) —
    # same shape as `bsec config` export / `serve --config`.
    runner_payload = runner_config_payload(runner_cfg)

    def build_projects(rcfg: dict):
        agent_users = rcfg.get("agent_users") or {}
        if agent_users:
            if rcfg.get("projects_paths"):
                logger.warning(
                    "projects_paths is deprecated — agent_users "
                    "projects take precedence"
                )
            return AgentProjectsRegistry(agent_users)
        return ProjectRegistry(rcfg.get("projects_paths") or [])

    agent_users_cfg = runner_cfg.get("agent_users") or {}
    projects = build_projects(runner_cfg)
    projects_src = {
        "agent_users": agent_users_cfg,
        "projects_paths": runner_cfg.get("projects_paths") or [],
    }
    runner = BlueRunner(
        client,
        projects,
        agents=runner_cfg.get("agents") or ["devin"],
        default_agent=runner_cfg.get("default_agent", "devin"),
        permission=runner_cfg.get("permission") or {"mode": "bypass"},
        model=runner_cfg.get("model"),
        max_sessions=int(runner_cfg.get("max_sessions", 4)),
        poll_s=float(runner_cfg.get("poll_s", 5.0)),
        bus=bus,
        config_payload=runner_payload,
        worktree_auto=bool(runner_cfg.get("worktree_auto", False)),
        # docker_git: secagent — worker repos are administered in the
        # director over the mounted volumes (bluedirector.repo_manager →
        # scripts/repo/blue-repo).
        docker_git=runner_cfg.get("docker_git") or "worker",
        # Per-user docker sidecars authenticate as the seeded
        # ``blue-agent-<user>`` role — the secretary presents the
        # granted peer token (seeded credentials.json in-container,
        # keeper grant on the host).
        client_factory=lambda url, token=None: BlueClient(
            url, token=token
        ),
    )
    try:
        runner._push_config()
    except Exception as e:
        logger.warning("initial runner config push failed: %s", e)
    store = SessionStore(
        # Event-store era (docs/reference/event-bus.md): a fresh directory; the
        # old "conversations" store is left untouched.
        home_dir() / sessions_cfg.get("dir", "conversations-v2"),
        write_delay_s=float(sessions_cfg.get("write_delay_s", 0)),
        index_delay_s=float(sessions_cfg.get("index_delay_s", 2.0)),
    )
    secretary = Secretary(
        cfg,
        bus,
        conversation,
        runner,
        home_dir(),
        store,
    )

    def on_finish(d):
        secretary.notify_dispatch(d)

    runner.on_finish = on_finish
    # Abnormal turn endings (silent finish, interrupt, failure) get a
    # spoken notice announced as an "agent" turn in the dispatch's own
    # conversation — independent of the session's notify flag, so even
    # muted dispatches tell the user how they ended.
    runner.on_agent_notice = (
        lambda d, text: publish_spontaneous([text], ref=d.conversation)
    )
    secretary.on_automated_turn = run_automated_turn
    secretary.on_spontaneous = publish_spontaneous
    secretary.on_queued_turn = run_queued_turn
    secretary.on_switch = retarget_after_switch
    secretary.client_focus = pinned_focus
    runner.adopt_running()

    # Uploaded-audio intake (POST /transcribe): the director owns
    # silence preflight + async transcription + prompt submission for
    # web/mobile takes — the voice server is an optional satellite
    # now. The shared STT service does the speech detection, decode
    # and Whisper work (it lives on the host even for a dockerized
    # director); Groq is the director's cloud engine for takes per
    # stt.model/stt.fallback — service down or unconfigured still
    # transcribes.
    stt_cfg = cfg.get("stt") or {}
    transcriber = Transcriber(stt_cfg)
    transcriber.service_token = keeper.peer_token("shared", "stt-server")
    cloud, cloud_primary = groq_stt.cloud_engine(stt_cfg)
    takes = TakeIntake(
        transcriber,
        cloud=cloud,
        cloud_primary=cloud_primary,
        submit_prompt=_submit_prompt,
        emit=bus.emit,
        recordings_dir=voice_recordings_dir(cfg),
    )
    takes.save_recordings = bool(cfg.get("save_recordings", False))

    def apply_runtime_config(cfg: dict) -> dict:
        """Hot-apply merged config — ``agent.secretary.agent``/``model``
        (new-conversation defaults) via the secretary,
        ``agent.runner.*`` (minus url/kind) via the runner.
        Same path the ConfigWatcher and POST /config/reload take."""
        changed = list(secretary.apply_config(cfg).get("changed") or [])
        rcfg = (cfg.get("agent") or {}).get("runner") or {}
        src = {
            "agent_users": rcfg.get("agent_users") or {},
            "projects_paths": rcfg.get("projects_paths") or [],
        }
        new_projects = None
        if src != api.state.projects_src:
            api.state.projects_src = src
            new_projects = build_projects(rcfg)
            api.state.projects = new_projects
        changed += runner.apply_config(rcfg, new_projects).get(
            "changed"
        ) or []
        api.state.speech_cfg = (cfg.get("agent") or {}).get(
            "speech"
        ) or {}
        api.state.takes.save_recordings = bool(
            cfg.get("save_recordings", False)
        )
        return {"changed": changed}

    app.state.bus = bus
    app.state.conversation = conversation
    app.state.registry = registry
    app.state.runner = runner
    app.state.client = client
    app.state.projects = projects
    app.state.projects_src = projects_src
    app.state.secretary = secretary
    app.state.sessions = store
    app.state.apply_runtime_config = apply_runtime_config
    # speech_assign bookkeeping: server-wide TTS mute + per-turn
    # speaker targets {turn_id: {"target", "source", "submitter"}}.
    app.state.speak_muted = False
    app.state.assignments = {}
    # The client that most recently started a user turn (presence
    # info; a tie-break of automated-turn speaker selection).
    app.state.last_active = None
    # Per-client focus + activity (docs/reference/event-bus.md §11).
    app.state.client_focus = OrderedDict()
    app.state.client_activity = OrderedDict()
    app.state.conversation_activity = OrderedDict()
    app.state.speech_cfg = agent_cfg.get("speech") or {}
    app.state.takes = takes
    app.state.version = None

    watcher = ConfigWatcher(
        on_change=apply_runtime_config,
        bus=bus,
        poll_s=float(agent_cfg.get("config_poll_s", 1.0)),
    )
    watcher.start(cfg)
    # Prompts queued before a restart run now (state is wired).
    try:
        secretary.restore_queues()
    except Exception:
        logger.exception("restoring queued prompts failed")
    # Plan queues reconcile against the re-adopted sessions.
    try:
        secretary.restore_plan_queues()
    except Exception:
        logger.exception("restoring plan queues failed")
    yield
    watcher.close()
    secretary.close()
    runner.close()
    client.close()


api = FastAPI(title="bluedirector secretary", lifespan=lifespan)
# The typed state bag — routes + bus_runtime read the same object
# through ``app_state.state``; tests poke ``api.state.X``.
api.state = state
api.add_middleware(OriginGate, env_var=DIRECTOR_ALLOW_ORIGIN_ENV_VAR)
# Resolved once at import: the service's own PortKeeper access token
# (services) + the keeper /clients/verify path (browser/Android).
_AUTH = authmod.gate_kwargs(load_config)
api.add_middleware(AuthGate, **_AUTH)

for _router in (
    chat.router,
    events.router,
    conversations.router,
    tools.router,
    plans.router,
    projects.router,
    agents.router,
    search.router,
    bookmarks.router,
    secrets.router,
    misc.router,
):
    api.include_router(_router)


@api.exception_handler(ModeConflictError)
async def mode_conflict_error(_request, exc: ModeConflictError):
    """The store belongs to another backend era — 409 with the
    conflict descriptor so clients can tell the user to fix it."""
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc), "mode_conflict": exc.conflict},
    )


# ------------------------------------------------------------------
# Re-exports — ``bluedirector.server`` stays the import surface
# tests (and a few intra-package callers) already use; the
# implementations live in ``bus_runtime`` / ``routes``.
# ------------------------------------------------------------------
from fastapi import HTTPException  # noqa: E402, F401

from .bus_runtime import (  # noqa: E402, F401
    _announce_turn,
    _end_turn,
    _handle_client_msg,
    _presence,
    _reassign_after_disconnect,
    _resolve_speaker,
    _stamped_source,
    _submit_note,
)
from .routes.chat import transcribe  # noqa: E402, F401
from .routes.conversations import (  # noqa: E402, F401
    _recent_listing,
    _with_current,
)
from .routes.tools import list_tools  # noqa: E402, F401
