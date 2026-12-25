"""Agent session dispatch — ``BlueRunner`` over the blue-agent sidecar.

Plans are sent to Devin/Claude sessions through ``blue-agent serve``
(REST+SSE), tracked as ``AgentDispatch`` records, watched per session,
capped, and re-adopted on boot. Replaces the old ``ScriptRunner``/
``Task`` subprocess model.

``BlueRunner`` is the facade; the moving parts are focused modules:

- ``dispatch_registry`` — the ``AgentDispatch`` record +
  ``SessionRegistry`` index and the journal-state constants;
- ``session_watcher`` — a per-session thread consuming the SSE
  ``/stream``, forwarding persisted frames to the ``EventBus`` as
  ``agent_event``;
- ``session_reaper`` — a single thread polling ``GET /sessions/{id}``
  every ``poll_s``; the finalization authority — ``subscribe`` is
  live-only (no journal replay), so a turn that ends between the
  status check and the subscribe would otherwise hang the watcher;
- ``boot_adoption`` — ``adopt_running`` re-attaches live sessions
  after a restart.
"""

import json
import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Callable, Optional

from .sidecar_client import BlueApiError
from . import repo_refs
from . import repo_manager
from .dispatch_registry import (
    _STATE_EXIT_KIND,
    AgentDispatch,
    SessionRegistry,
)
from .session_watcher import SessionWatcher
from .session_reaper import SessionReaper
from . import boot_adoption

logger = logging.getLogger(__name__)


class RunnerError(Exception):
    pass


class CapError(RunnerError):
    pass


class DivergentBranchesError(RunnerError):
    """A fresh-off-default dispatch refused: the checkout holds
    local branches whose tips never reached the main line — the new
    branch would strand them. The remedy is explicit: merge the
    pending branch into main, keep building on its tip
    (``branch_base``), archive the branch, or pass
    ``divergence="allow"``. Carries the blocking branch names for
    the structured tool result."""

    def __init__(self, project: str, default: str, branches):
        self.project = project
        self.default = default
        self.branches = list(branches)
        super().__init__(
            f"divergent_branches: {project} has unmerged branch(es) "
            f"ahead of {default}: {', '.join(self.branches)} — merge "
            "to main first, continue on a tip (branch_base), archive "
            "the branch, or pass divergence=allow to start fresh"
        )


class PurgeUnavailableError(RunnerError):
    """The sidecar could not reach a session's CLI-side state —
    the ``devin acp`` process could not be started or
    ``session/delete`` failed. The session's journal + index survive
    for a later retry; bulk deleters may skip it instead of
    aborting."""


class AgentUnavailableError(RunnerError):
    """Requested backend is not in the runner's ``agents`` allowlist —
    tools surface the structured ``agent_unavailable`` code."""

    def __init__(self, agent: str, allowed):
        self.agent = agent
        self.allowed = list(allowed)
        super().__init__(
            f"agent {agent!r} is not enabled "
            f"(allowed: {', '.join(self.allowed)})"
        )


class InvalidModelError(RunnerError):
    """Requested model isn't offered by the backend — carries the
    valid values (same shape as the sidecar's invalid_model 400)."""

    def __init__(self, agent: str, model: str, valid: list):
        self.agent = agent
        self.model = model
        self.valid = list(valid)
        super().__init__(
            f"invalid model {model!r} for {agent} (expected one of "
            f"{', '.join(self.valid) or '-'})"
        )

    def to_result(self) -> dict:
        return {
            "error": "invalid_model",
            "agent": self.agent,
            "model": self.model,
            "valid": self.valid,
            "message": str(self),
        }


DOCKER_RUNTIME = "docker"
# Set inside the dockerized secretary container — sidecars are
# reached by container name over the shared `blue-agent` docker
# network, not their host-published loopback ports.
DOCKER_ENV_VAR = "BLUEDIRECTOR_DOCKER"
# The port every blue-agent sidecar serves inside its container
# (host publishing varies; the container port is fixed).
SIDECAR_PORT = 8767
# JSON {"user": url} exported by the bdirector launcher (`bsec docker
# urls`) — the keeper-published port of each docker agent_user's
# sidecar. Host-mode routing reads this before a config `sidecar_url`.
DOCKER_SIDECARS_ENV_VAR = "BLUEDIRECTOR_DOCKER_SIDECARS"
# Lifecycle-script defaults merged under a docker runtime's own
# ``setup_scripts`` (its overrides win). Inside the container the
# checkout is cloned from the local git server — the host script's
# group-share/self-user verify-only model doesn't apply.
_DOCKER_SETUP_SCRIPTS = {
    "setup_project": "scripts/setup_project_docker.sh",
}
# docker_git: secagent — workers never reach gitserver; the secagent
# prepares checkouts over the mounted volume. The worker-side step
# only asserts the checkout exists and refreshes agent rules (no
# clone capability on a container that can't reach the remote).
_DOCKER_SETUP_SCRIPTS_MANAGED = {
    "setup_project": "scripts/setup_project_managed.sh",
}
def in_container() -> bool:
    """The secretary runs inside the docker network — peer sidecars
    resolve by container name."""
    return os.environ.get(DOCKER_ENV_VAR) == "1"


def _env_name() -> str:
    return os.environ.get("BLUEDIRECTOR_ENV") or "dev"


def docker_sidecar_container_url(user: str) -> str:
    """``http://blue-agent-<env>-<user>:8767`` — a docker agent user's
    sidecar as seen from inside the docker network."""
    return f"http://blue-agent-{_env_name()}-{user}:{SIDECAR_PORT}"


def secagent_container_url() -> str:
    """The secagent sidecar as seen inside the docker network —
    ``http://blue-secagent-<env>:8767`` on the private
    ``blue-director-<env>`` network."""
    return f"http://blue-secagent-{_env_name()}:{SIDECAR_PORT}"


def _docker_sidecar_urls() -> dict:
    """``{user: sidecar URL}`` from ``BLUEDIRECTOR_DOCKER_SIDECARS`` —
    set once at launch; malformed input resolves to no overrides."""
    try:
        data = json.loads(os.environ.get(DOCKER_SIDECARS_ENV_VAR) or "")
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): v.strip() for k, v in data.items()
        if isinstance(v, str) and v.strip()
    }


def runner_config_payload(runner_cfg: dict) -> dict:
    """Agent-user config block pushed to the sidecar (PUT /config) —
    same shape as `bsec config` export / `serve --config`."""
    return {
        "agent_users": runner_cfg.get("agent_users") or {},
        "agent_user_setup_scripts": runner_cfg.get(
            "agent_user_setup_scripts"
        )
        or {},
        "devin_path": runner_cfg.get("devin_path"),
        "claude_path": runner_cfg.get("claude_path"),
        "opencode_path": runner_cfg.get("opencode_path"),
        "loop_guard_enabled": runner_cfg.get("loop_guard_enabled"),
        "loop_guard_max_noops": runner_cfg.get("loop_guard_max_noops"),
        "loop_guard_window_s": runner_cfg.get("loop_guard_window_s"),
        "acp_idle_timeout_s": runner_cfg.get("acp_idle_timeout_s"),
        # Post-turn leftover-process sweep knobs — same None-preserved
        # contract; the reaper's deferred leftover-events pull reads
        # its own timers back out of the pushed payload.
        "process_sweep_enabled": runner_cfg.get("process_sweep_enabled"),
        "process_sweep_settle_s": runner_cfg.get("process_sweep_settle_s"),
        "process_sweep_user_delay_s": runner_cfg.get(
            "process_sweep_user_delay_s"
        ),
        "process_sweep_ignore": runner_cfg.get("process_sweep_ignore"),
    }


class BlueRunner:
    """Creates/watches blue-agent sessions for plan dispatches.

    One logical runner over N sidecars: ``self.client`` serves every
    host-mode project; each ``runtime:docker`` agent user's projects
    route to the sidecar inside its container (``sidecar_url``)."""

    def __init__(
        self,
        client,
        projects,
        *,
        agents=("devin",),
        default_agent: str = "devin",
        permission: Optional[dict] = None,
        model: Optional[str] = None,
        max_sessions: int = 4,
        poll_s: float = 5.0,
        bus=None,
        on_finish: Optional[Callable[[AgentDispatch], None]] = None,
        on_start: Optional[Callable[[AgentDispatch], None]] = None,
        config_payload: Optional[dict] = None,
        worktree_auto: bool = False,
        client_factory=None,
        peer_token_fn=None,
        docker_git: str = "worker",
        repo_manager=None,
    ) -> None:
        self.client = client
        self.projects = projects
        # url -> sidecar client, built lazily as docker projects get
        # routed; client_factory(url, token) constructs them (tests
        # inject fakes, production makes BlueClient).
        self._client_factory = client_factory or (
            lambda url, token=None: None
        )
        self._peer_token_fn = peer_token_fn
        self._clients: dict = {}
        # docker_git: secagent — worker repos are administered IN THE
        # DIRECTOR over the mounted worker volumes via the blue-repo
        # script (bluedirector.repo_manager); the worker only commits
        # locally, the secagent sees the volumes read-only.
        # ``repo_manager`` injects a manager for tests; production
        # builds one lazily from the pushed config payload.
        self._docker_git = docker_git or "worker"
        self._repo_mgr = repo_manager
        self._repo_mgr_injected = repo_manager is not None
        self._config_payload = config_payload
        self._config_unsupported_warned = False
        # Session-create contract capabilities advertised by each
        # sidecar — refreshed by _push_config on every dispatch, keyed
        # by client instance. An absent/empty set means "old sidecar":
        # worktree dispatches must refuse loudly (pydantic drops
        # unknown fields — a silent main-checkout dispatch would be
        # the failure mode).
        self._capabilities: dict = {}
        self.worktree_auto = bool(worktree_auto)
        self.agents = list(agents)
        self.default_agent = default_agent
        self.permission = permission or {"mode": "bypass"}
        self.model = model
        self.max_sessions = int(max_sessions)
        self.poll_s = float(poll_s)
        self.bus = bus
        self.on_finish = on_finish
        # Fired when a dispatch's setup hands a checkout to a new
        # agent (session create, and adopted live sessions on boot) —
        # the checkout-claim registry writes its record there.
        self.on_start = on_start
        # Fired when a follow-up message re-activates a terminal
        # session (``send``) — the plan queue revives an entry whose
        # interrupt-fail turned out not to be the end.
        self.on_resume: Optional[Callable[[AgentDispatch], None]] = None
        # Fired once per abnormal turn ending (silent finish,
        # interrupt, error) with the spoken reason — the server wires
        # it to publish_spontaneous so the notice is announced as an
        # "agent" turn independent of the session's notify flag.
        self.on_agent_notice: Optional[
            Callable[[AgentDispatch, str], None]
        ] = None
        # Fired after a successful purge with the dropped dispatch
        # (None when the blue_id had no registry record) — the
        # secretary's agent→plan cascade deletes the draft there.
        self.on_purge: Optional[
            Callable[[Optional[AgentDispatch]], None]
        ] = None
        self.registry = SessionRegistry()
        self._lock = threading.Lock()
        # Lifecycle components — the SSE stream consumers and the
        # finalization authority (``session_watcher``/``session_reaper``).
        self._watcher = SessionWatcher(self)
        self._reaper = SessionReaper(self)
        self._stopped = False

    def _ensure_watcher(self, d: AgentDispatch) -> None:
        """One live watcher thread per dispatch — idempotent."""
        self._watcher.ensure(d)

    def _ensure_reaper(self) -> None:
        """One reaper thread per runner — idempotent."""
        self._reaper.ensure()

    def apply_config(self, runner_cfg: dict, projects=None) -> dict:
        """Hot-apply the ``agent.runner`` block — minus ``url``/``kind``
        wiring, which is bound at construction.

        Scalars land on the attributes read at dispatch/reaper time;
        a changed agent-user payload is swapped and pushed to the
        sidecar immediately (best-effort — the per-dispatch
        ``_push_config`` retries anyway).
        """
        changed = []
        with self._lock:
            if projects is not None and projects is not self.projects:
                self.projects = projects
                changed.append("runner.projects")
            agents = runner_cfg.get("agents") or ["devin"]
            if agents != self.agents:
                self.agents = list(agents)
                changed.append("runner.agents")
            default_agent = runner_cfg.get("default_agent", "devin")
            if default_agent != self.default_agent:
                self.default_agent = default_agent
                changed.append("runner.default_agent")
            permission = runner_cfg.get("permission") or {
                "mode": "bypass"
            }
            if permission != self.permission:
                self.permission = permission
                changed.append("runner.permission")
            model = runner_cfg.get("model")
            if model != self.model:
                self.model = model
                changed.append("runner.model")
            max_sessions = int(runner_cfg.get("max_sessions", 4))
            if max_sessions != self.max_sessions:
                self.max_sessions = max_sessions
                changed.append("runner.max_sessions")
            poll_s = float(runner_cfg.get("poll_s", 5.0))
            if poll_s != self.poll_s:
                self.poll_s = poll_s
                changed.append("runner.poll_s")
            worktree_auto = bool(runner_cfg.get("worktree_auto", False))
            if worktree_auto != self.worktree_auto:
                self.worktree_auto = worktree_auto
                changed.append("runner.worktree_auto")
            docker_git = runner_cfg.get("docker_git") or "worker"
            if docker_git != self._docker_git:
                self._docker_git = docker_git
                changed.append("runner.docker_git")
            payload = runner_config_payload(runner_cfg)
            push = payload != self._config_payload
            if push:
                self._config_payload = payload
                # The managed-user map the repo manager was built
                # from changed — rebuild lazily on next op. An
                # injected manager is the test's; leave it.
                if not self._repo_mgr_injected:
                    self._repo_mgr = None
                changed.append("runner.config_payload")
        if push:
            try:
                self._push_config()
            except RunnerError as e:
                logger.warning(
                    "runner config push failed — retried on next "
                    "dispatch: %s",
                    e,
                )
        return {"changed": changed}

    # -- projects ------------------------------------------------------

    def set_default_agent(self, agent: str) -> None:
        """Runtime default for future dispatches — in-memory only;
        the next config reload reverts to
        ``agent.runner.default_agent``. ``dispatch_plan(agent=...)``
        stays the per-dispatch override."""
        agent = (agent or "").strip().lower()
        if agent not in self.agents:
            raise AgentUnavailableError(agent, self.agents)
        with self._lock:
            self.default_agent = agent

    def project_path(self, project: Optional[str]) -> tuple[str, Path]:
        if not project:
            raise RunnerError(
                "project is required — valid names: "
                + ", ".join(self.projects.names())
            )
        path = self.projects.resolve(project)
        if path is None:
            raise RunnerError(
                f"unknown project {project!r} — valid names: "
                + ", ".join(self.projects.names())
            )
        return project, path

    def _project_for_cwd(self, cwd: str) -> str:
        try:
            resolved = str(Path(cwd).resolve())
        except OSError:
            resolved = cwd
        for p in self.projects.list():
            if p["path"] == resolved:
                return p["name"]
        # `<project>-N` sibling worktree: dir naming + same parent as a
        # declared project (broker-side containment did the git verify).
        base, sep, n = Path(resolved).name.rpartition("-")
        if sep and base and n.isdigit():
            for p in self.projects.list():
                pp = Path(p["path"])
                if pp.name == base and pp.parent == Path(resolved).parent:
                    return p["name"]
        return Path(cwd).name if cwd else ""

    def _is_worktree_checkout(self, cwd: str) -> bool:
        """cwd is a `<declared-project>-N` sibling dir."""
        try:
            resolved = str(Path(cwd).resolve())
        except OSError:
            resolved = cwd
        base, sep, n = Path(resolved).name.rpartition("-")
        if not (sep and base and n.isdigit()):
            return False
        for p in self.projects.list():
            pp = Path(p["path"])
            if pp.name == base and pp.parent == Path(resolved).parent:
                return True
        return False

    def resolve_checkout(
        self, project: Optional[str], checkout: Optional[str]
    ) -> tuple[str, Path, bool]:
        """project + checkout name -> (project ref, dir, pinned).

        ``main``/None resolves to the declared project dir; a
        ``<project>-N`` name (or a bare digit) pins the sibling
        worktree dir — the sidecar verifies it's a real linked
        worktree at session create."""
        pname, pdir = self.project_path(project)
        cname = (checkout or "").strip()
        if not cname or cname == "main":
            return pname, pdir, False
        if cname.isdigit():
            cname = f"{pdir.name}-{cname}"
        base, sep, n = cname.rpartition("-")
        if not sep or not n.isdigit() or base != pdir.name:
            raise RunnerError(
                f"unknown checkout {checkout!r} — expected 'main' "
                f"or '{pdir.name}-N'"
            )
        return pname, pdir.parent / cname, True

    # -- per-project sidecar routing -------------------------------------

    def project_entry(self, project: Optional[str]) -> Optional[dict]:
        """The projects-registry entry for ``project`` — carries
        ``runtime``/``sidecar_url`` for docker runtimes."""
        if not project:
            return None
        entry = getattr(self.projects, "entry", None)
        if callable(entry):
            return entry(project)
        for p in self.projects.list():
            if p["name"] == project:
                return p
        return None

    def _docker_url(self, user: str, spec: dict) -> str:
        """The URL the secretary reaches a docker user's sidecar at —
        inside the docker network it's the container name (host
        ``sidecar_url`` and the launcher map are loopback-only);
        on the host the ``BLUEDIRECTOR_DOCKER_SIDECARS`` map first, then
        the config ``sidecar_url``."""
        if in_container():
            return docker_sidecar_container_url(user)
        return (
            _docker_sidecar_urls().get(user)
            or (spec.get("sidecar_url") or "").strip()
        )

    def _docker_urls(self) -> "dict[str, list[str]]":
        """``sidecar_url -> [user names]`` for runtime:docker users in
        the pushed payload."""
        out: dict[str, list[str]] = {}
        payload = self._config_payload or {}
        for name, spec in (payload.get("agent_users") or {}).items():
            spec = spec or {}
            if (spec.get("runtime") or "").strip() != DOCKER_RUNTIME:
                continue
            url = self._docker_url(name, spec)
            if url:
                out.setdefault(url, []).append(name)
        return out

    def _sidecar_token(self, user: str) -> "str | None":
        """Bearer for a docker user's sidecar — the
        ``blue-director → blue-agent-<user>`` keeper grant. Seed/
        env/keeper resolution lives in ``keeper.peer_token``; an
        unresolved token is fine (unauthenticated sidecars stay
        reachable)."""
        if not user:
            return None
        fn = self._peer_token_fn
        if fn is None:
            from . import keeper

            fn = keeper.peer_token
        try:
            return fn(_env_name(), f"blue-agent-{user}")
        except Exception as e:
            logger.debug("peer token for blue-agent-%s: %s", user, e)
            return None

    def _client_for_url(self, url: str, user: str = ""):
        c = self._clients.get(url)
        if c is None:
            c = self._client_factory(url, self._sidecar_token(user))
            self._clients[url] = c
        return c

    def client_for(self, project: Optional[str] = None):
        """The sidecar client serving ``project`` — the container
        sidecar for docker runtimes, ``self.client`` otherwise."""
        entry = self.project_entry(project)
        if entry and (entry.get("runtime") or "") == DOCKER_RUNTIME:
            user = entry.get("agent_user") or ""
            url = self._docker_url(user, entry)
            if url:
                return self._client_for_url(url, user)
            logger.warning(
                "docker project %r has no sidecar_url — falling back "
                "to the env sidecar",
                entry.get("name"),
            )
        return self.client

    def sidecar_clients(self) -> "list[tuple[str, object]]":
        """``(label, client)`` for every wired sidecar — the env
        sidecar first, then each configured docker URL."""
        out = [("", self.client)]
        for url, users in self._docker_urls().items():
            out.append(
                (url, self._client_for_url(url, users[0] if users else ""))
            )
        return out

    def _caps(self, project: Optional[str] = None) -> set:
        return self._capabilities.get(id(self.client_for(project)), set())

    def supports_worktree(self, project: Optional[str] = None) -> bool:
        """Sidecar advertises the worktree session-create contract."""
        return "worktree" in self._caps(project)

    def supports_repo_admin(self, project: Optional[str] = None) -> bool:
        """Sidecar advertises the repo-admin surface
        (``POST /repo/*`` + ``POST /projects/provision``)."""
        return "repo_admin" in self._caps(project)

    def supports_repo_commit(self, project: Optional[str] = None) -> bool:
        """Sidecar advertises ``POST /repo/commit`` (plan-queue
        chains need it to commit each plan's work)."""
        return "repo_commit" in self._caps(project)

    def require_repo_admin(self, project: Optional[str] = None) -> None:
        """Fail loudly on sidecars predating the repo-admin contract.
        Capabilities arrive with the config push — when nothing has
        been pushed yet (no dispatch so far), push once to learn
        them; an old sidecar's answer carries no "capabilities" key."""
        if not self._caps(project):
            try:
                self._push_config(self.client_for(project))
            except RunnerError:
                pass
        if not self.supports_repo_admin(project):
            raise RunnerError(
                "the blue-agent sidecar does not advertise the "
                "'repo_admin' capability — upgrade/restart it"
            )

    def supports_worker_exec(self, project: Optional[str] = None) -> bool:
        """Sidecar advertises ``POST /exec`` (arbitrary command inside
        the worker)."""
        return "worker_exec" in self._caps(project)

    def require_worker_exec(self, project: Optional[str] = None) -> None:
        """Fail loudly on sidecars predating ``POST /exec`` — same
        learn-by-push rule as :meth:`require_repo_admin`. Always the
        project's OWN sidecar (``client_for``), never the secagent
        repo manager: the point is executing inside the worker."""
        if not self._caps(project):
            try:
                self._push_config(self.client_for(project))
            except RunnerError:
                pass
        if not self.supports_worker_exec(project):
            raise RunnerError(
                "the blue-agent sidecar does not advertise the "
                "'worker_exec' capability — upgrade/restart it"
            )

    # -- managed repo ops (docker_git: secagent) --------------------------
    # Worker repos are administered IN THE DIRECTOR over the mounted
    # worker volumes: ``repo_manager.RepoManager`` serializes per worker and
    # shells out to ``scripts/repo/blue-repo`` (the script baked into
    # the director image). The secagent holds the volumes read-only for
    # journal inspection only.

    def managed_git(self, project: Optional[str] = None) -> bool:
        """docker runtime + ``docker_git: secagent`` — repo ops run in
        the director, never the worker or secagent."""
        entry = self.project_entry(project)
        return (
            self._docker_git == "secagent"
            and entry is not None
            and (entry.get("runtime") or "") == DOCKER_RUNTIME
        )

    def _repo_manager(self):
        if self._repo_mgr is None:
            users = {
                n: s
                for n, s in (
                    (self._config_payload or {}).get("agent_users")
                    or {}
                ).items()
                if (s or {}).get("runtime") == DOCKER_RUNTIME
            }
            self._repo_mgr = repo_manager.RepoManager.from_agent_users(users)
        return self._repo_mgr

    def _managed_user(self, project: str) -> str:
        return (self.project_entry(project) or {}).get(
            "agent_user"
        ) or ""

    def _repo_prepare(self, project: str, **kw) -> dict:
        """clone/fetch/worktree-select the dispatch checkout in the
        director — replaces the worker-side ``worktree="auto"`` and
        setup_project clone in secagent mode."""
        try:
            return self._repo_manager().prepare(
                user=self._managed_user(project),
                project=project,
                **kw,
            )
        except BlueApiError as e:
            if (
                isinstance(e.detail, dict)
                and e.detail.get("code") == "repo_manager_disabled"
            ):
                raise RunnerError(
                    "the director has no blue-repo script — rebuild "
                    "its image (`bsec docker up`)"
                ) from e
            raise

    def repo_publish(
        self,
        project: str,
        *,
        source_ref: Optional[str] = None,
        target_ref: Optional[str] = None,
        checkout: str = "main",
    ) -> dict:
        """Push a checkout ref to the canonical remote — the director
        repo manager in secagent mode, the project's own sidecar
        (``repo_sync agent_to_source``) otherwise."""
        if self.managed_git(project):
            try:
                return self._repo_manager().publish(
                    user=self._managed_user(project),
                    project=project,
                    ref=source_ref,
                    target_ref=target_ref,
                    checkout=checkout,
                )
            except BlueApiError as e:
                if (
                    isinstance(e.detail, dict)
                    and e.detail.get("code") == "repo_manager_disabled"
                ):
                    raise RunnerError(
                        "the director has no blue-repo script — "
                        "rebuild its image (`bsec docker up`)"
                    ) from e
                raise
        self.require_repo_admin(project)
        return self.client_for(project).repo_sync(
            project,
            "agent_to_source",
            source_ref=source_ref,
            target_ref=target_ref,
            checkout=checkout,
        )

    def repo_pull(
        self,
        project: str,
        *,
        source_ref: Optional[str] = None,
        checkout: str = "main",
    ) -> dict:
        """Fetch + fast-forward a checkout's branch — director-managed
        ``source_to_agent`` (``prepare --pull``)."""
        if self.managed_git(project):
            return self._repo_prepare(
                project,
                checkout=checkout,
                source_ref=source_ref,
                pull=True,
            )
        self.require_repo_admin(project)
        return self.client_for(project).repo_sync(
            project,
            "source_to_agent",
            source_ref=source_ref,
            checkout=checkout,
        )

    def repo_commit(
        self,
        project: str,
        *,
        checkout: str = "main",
        message: Optional[str] = None,
    ) -> dict:
        """Commit a checkout's pending work — the plan queue's chain
        step. Managed projects run it in the director (the worker has
        no ``/repo/commit`` need); host projects keep the sidecar
        verb."""
        if self.managed_git(project):
            try:
                return self._repo_manager().commit(
                    user=self._managed_user(project),
                    project=project,
                    checkout=checkout,
                    message=message,
                )
            except BlueApiError as e:
                if (
                    isinstance(e.detail, dict)
                    and e.detail.get("code") == "repo_manager_disabled"
                ):
                    raise RunnerError(
                        "the director has no blue-repo script — "
                        "rebuild its image (`bsec docker up`)"
                    ) from e
                raise
        self.require_repo_admin(project)
        if not self.supports_repo_commit(project):
            raise RunnerError(
                "the blue-agent sidecar does not advertise the "
                "'repo_commit' capability — upgrade/restart it"
            )
        return self.client_for(project).repo_commit(
            project, checkout=checkout, message=message
        )

    def repo_cleanup(
        self,
        project: str,
        *,
        checkout: str = "main",
        branches: "list[str] | None" = None,
        keep_branch: bool = False,
    ) -> dict:
        """Post-merge housekeeping on one checkout — land on the
        default branch synced to the canonical store and drop the
        merged LOCAL branches (``branches`` are the delete
        candidates; the store keeps ``<agent>/<branch>`` + session
        tags as the record). ``keep_branch`` skips the switch — the
        drained-queue path keeps the worker's branch. Managed
        projects run it in the director; host projects use the
        sidecar's ``repo_branch cleanup``."""
        if self.managed_git(project):
            try:
                return self._repo_manager().cleanup(
                    user=self._managed_user(project),
                    project=project,
                    checkout=checkout,
                    branches=branches,
                    keep_branch=keep_branch,
                )
            except BlueApiError as e:
                if (
                    isinstance(e.detail, dict)
                    and e.detail.get("code") == "repo_manager_disabled"
                ):
                    raise RunnerError(
                        "the director has no blue-repo script — "
                        "rebuild its image (`bsec docker up`)"
                    ) from e
                raise
        self.require_repo_admin(project)
        return self.client_for(project).repo_branch(
            project,
            "cleanup",
            checkout=checkout,
            branches=list(branches or []),
            keep_branch=keep_branch or None,
        )

    def repo_merge(
        self,
        project: str,
        *,
        branch: str,
        target_ref: Optional[str] = None,
    ) -> dict:
        """Merge a published store ref onto the repo's default branch
        — the ``blue-gitserver-merge`` wire verb via ``blue-repo``
        (managed projects only; everything else calls the
        bsec/git_workspace ssh helper). Reads store refs only — no
        worktree, so a still-running worker does not block it."""
        try:
            repo = (self.project_entry(project) or {}).get("repo") or ""
            return self._repo_manager().merge(
                user=self._managed_user(project),
                repo=repo,
                branch=branch,
                target=target_ref,
            )
        except BlueApiError as e:
            if (
                isinstance(e.detail, dict)
                and e.detail.get("code") == "repo_manager_disabled"
            ):
                raise RunnerError(
                    "the director has no blue-repo script — "
                    "rebuild its image (`bsec docker up`)"
                ) from e
            raise

    def repo_default_ref(self, project: str) -> Optional[str]:
        """The canonical remote's default branch for a managed
        project (``origin/<name>`` stripped to the branch name)."""
        prep = self._repo_prepare(project, fetch=False)
        ref = (prep.get("source") or {}).get("default_ref") or ""
        if ref.startswith("origin/"):
            ref = ref[len("origin/"):]
        return ref or None

    # -- dispatch --------------------------------------------------------

    def _check_divergent_branches(
        self,
        project_name: str,
        cwd: Path,
        *,
        docker: bool,
        checkout: Optional[str] = None,
        branch_mode: Optional[str] = None,
        branch_base: Optional[str] = None,
        divergence: Optional[str] = None,
    ) -> None:
        """Divergence guard for fresh dispatches: a branch request
        that means "fresh off the default" (mode unset or ``new``,
        no ``branch_base``) refuses when the checkout's repo holds
        local branches ahead of the main line — a silent diverge
        would strand them. ``branch_mode`` ``from``/``current``, any
        explicit ``branch_base``, queue chain links (they arrive as
        from+base) and ``divergence="allow"`` are exempt.

        Scope is the worker's repo: host checkouts are probed in the
        resolved dispatch dir with the same default-ref family the
        plan queue's merge detection computes; docker checkouts
        probe through the worker sidecar's ``repo_branch unmerged``
        (worktrees share ``refs/heads``, so one probe covers the
        checkout set). An unverifiable repo allows + warns — never
        hard-block on a probe that can't run."""
        if (divergence or "").strip().lower() == "allow":
            return
        mode = (branch_mode or "").strip().lower()
        if (branch_base or "").strip() or mode not in ("", "new"):
            return
        if docker:
            default = "main"
            try:
                res = self.client_for(project_name).repo_branch(
                    project_name,
                    "unmerged",
                    checkout=checkout or "main",
                )
            except Exception as e:
                logger.warning(
                    "divergence probe failed for %s — allowing "
                    "dispatch: %s",
                    project_name,
                    e,
                )
                return
            unmerged = res.get("unmerged")
            if unmerged is None:
                logger.warning(
                    "divergence probe for %s returned no unmerged "
                    "list — allowing dispatch",
                    project_name,
                )
                return
            default = res.get("default") or default
        else:
            entry = self.project_entry(project_name) or {}
            src, is_local = repo_refs.repo_source(entry.get("repo") or "")
            default, refs = repo_refs.main_refs(
                Path(cwd), src, is_local
            )
            unmerged = repo_refs.unmerged_branches(
                Path(cwd), refs, default
            )
            if unmerged is None:
                logger.warning(
                    "divergence probe failed for %s (%s) — allowing "
                    "dispatch",
                    project_name,
                    cwd,
                )
                return
            default = default or "main"
        if unmerged:
            raise DivergentBranchesError(project_name, default, unmerged)

    def _dispatch_target(
        self,
        plan_path,
        project: Optional[str],
        agent: Optional[str],
        checkout: Optional[str],
        worktree: Optional[str],
    ) -> tuple[Path, str, Path, bool, str]:
        """Resolve the dispatch's plan file, project checkout and
        backend — the argument-validation phase of ``start``."""
        path = Path(plan_path)
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        project_name, cwd, pinned = self.resolve_checkout(
            project, checkout
        )
        agent = agent or self.default_agent
        if agent not in self.agents:
            raise AgentUnavailableError(agent, self.agents)
        if pinned and worktree is not None:
            raise RunnerError(
                "a pinned checkout and worktree='auto' are mutually "
                "exclusive"
            )
        return path, project_name, cwd, pinned, agent

    def _require_free_checkout(
        self,
        project_name: str,
        cwd: Path,
        pinned: bool,
        worktree: Optional[str],
        managed: bool,
    ) -> Optional[str]:
        """Busy-project guard — never submit a plan to a checkout whose
        agent is still working (turn in flight or waiting on input):
        a branch switch mid-turn would wreck its workspace. Busy is
        PER-CHECKOUT: a session live in a `<project>-N` worktree does
        not block the main checkout (entries without a `checkout`
        tag — old sidecars — count as the main one). Stale "unknown"
        journals don't count — only provably-live turns.

        Returns the effective ``worktree`` (``worktree_auto`` may
        upgrade it to ``"auto"``); also enforces the sidecar's
        ``worktree`` capability when a worktree dispatch is asked
        for outside secagent mode."""
        want = os.path.realpath(str(cwd))

        def _same_checkout(s: dict) -> bool:
            co = s.get("checkout")
            # Untagged checkouts count as main; tagged ones compare
            # by realpath (container paths may differ textually).
            return co in (None, "") or os.path.realpath(str(co)) == want

        busy = [
            s
            for s in self.sessions(project_name)
            if s.get("state") in ("running", "waiting_permission")
            and _same_checkout(s)
        ]
        if busy and worktree is None:
            if self.worktree_auto and not pinned:
                worktree = "auto"
            else:
                s = busy[0]
                raise RunnerError(
                    f"project_busy: {project_name} has an active agent "
                    f"session ({s.get('blue_id')}, {s.get('state')}) — "
                    "wait for it to finish or interrupt it"
                )
        if (worktree is not None or pinned) and not managed:
            # In secagent mode the repo manager does the worktree
            # bookkeeping — the worker sidecar's 'worktree'
            # capability is not required.
            if not self.supports_worktree(project_name):
                raise RunnerError(
                    "worktree dispatch requested but the blue-agent "
                    "sidecar does not advertise the 'worktree' "
                    "capability — upgrade/restart it"
                )
        return worktree

    def _check_session_cap(self) -> None:
        with self._lock:
            in_flight = self.registry.in_flight()
            if in_flight >= self.max_sessions:
                raise CapError(
                    f"already running {in_flight} agent sessions "
                    f"(max {self.max_sessions}) — wait for one to "
                    "finish or interrupt it"
                )

    def _prepare_managed_checkout(
        self,
        project_name: str,
        cwd: Path,
        pinned: bool,
        worktree: Optional[str],
    ) -> tuple[Path, Optional[str], bool]:
        """secagent-mode dispatch prep: the director clones/fetches/
        allocates the checkout over the worker's mounted volume
        (fetch on every dispatch); the worker sidecar only runs the
        session in the prepared dir. Returns ``(cwd, managed_checkout,
        prepared_worktree)``."""
        prep = self._repo_prepare(
            project_name,
            worktree=worktree,
            checkout=cwd.name if pinned else None,
        )
        return (
            Path(prep["cwd"]),
            prep.get("checkout"),
            bool(prep.get("worktree")),
        )

    def _register_dispatch(
        self,
        res: dict,
        client,
        *,
        path: Path,
        project_name: str,
        agent: str,
        cwd: Path,
        prepared_worktree: bool,
        model: Optional[str],
        branch: dict,
        conversation: Optional[str],
    ) -> AgentDispatch:
        """Session created — record the dispatch, pick up its setup
        warnings/effective model, register + emit + attach the
        watcher and reaper."""
        blue_id = res["blue_id"]
        resolved_cwd = res.get("cwd") or str(cwd)
        d = AgentDispatch(
            id=uuid.uuid4().hex[:8],
            plan_path=str(path),
            project=project_name,
            agent=agent,
            blue_id=blue_id,
            cwd=resolved_cwd,
            checkout=resolved_cwd,
            worktree=bool(res.get("worktree")) or prepared_worktree,
            conversation=conversation,
            branch=branch,
        )
        # Non-fatal setup findings (e.g. dirty tree under `current`)
        # live on the journal header — one status call picks them up.
        try:
            st = client.status(blue_id)
            d.warnings = st.get("warnings") or []
            d.model = st.get("model")
        except Exception:
            pass
        if d.model is None:
            d.model = (model or "").strip() or self.model
        self.registry.add(d)
        if self.on_start is not None:
            try:
                self.on_start(d)
            except Exception:
                logger.exception("on_start failed for %s", d.blue_id)
        self._emit(
            "agent_started",
            dispatch_id=d.id,
            blue_id=blue_id,
            agent=agent,
            project=project_name,
            plan_path=str(path),
        )
        self._ensure_watcher(d)
        self._ensure_reaper()
        logger.info(
            "dispatch %s -> %s on %s (%s)", d.id, blue_id, project_name, agent
        )
        return d

    def start(
        self,
        plan_path,
        project: Optional[str] = None,
        agent: Optional[str] = None,
        *,
        branch_mode: Optional[str] = None,
        branch_base: Optional[str] = None,
        branch_name: Optional[str] = None,
        branch_fetch=None,
        pre_setup: Optional[str] = None,
        worktree: Optional[str] = None,
        checkout: Optional[str] = None,
        model: Optional[str] = None,
        divergence: Optional[str] = None,
        conversation: Optional[str] = None,
    ) -> AgentDispatch:
        path, project_name, cwd, pinned, agent = self._dispatch_target(
            plan_path, project, agent, checkout, worktree
        )
        client = self.client_for(project_name)
        docker = (
            (self.project_entry(project_name) or {}).get("runtime")
            or ""
        ) == DOCKER_RUNTIME
        managed = self.managed_git(project_name)
        plan_content = None
        if docker:
            # The container can't read the secretary's plan files —
            # the text travels in the create body and setup_plan
            # materializes it inside the checkout.
            try:
                plan_content = path.read_text(encoding="utf-8")
            except OSError as e:
                raise RunnerError(
                    f"cannot read plan {path}: {e}"
                ) from e
        self._push_config(client)
        worktree = self._require_free_checkout(
            project_name, cwd, pinned, worktree, managed
        )
        self._check_session_cap()
        managed_checkout = None
        prepared_worktree = False
        if managed:
            cwd, managed_checkout, prepared_worktree = (
                self._prepare_managed_checkout(
                    project_name, cwd, pinned, worktree
                )
            )
            worktree = None
        # Fresh off the default? Never strand unmerged local work —
        # the guard fails open on repos it can't probe.
        self._check_divergent_branches(
            project_name,
            cwd,
            docker=docker,
            checkout=managed_checkout or checkout,
            branch_mode=branch_mode,
            branch_base=branch_base,
            divergence=divergence,
        )
        res = client.create_session(
            cwd=str(cwd),
            agent=agent,
            plan_path=str(path),
            name=path.stem,
            permission=self.permission,
            # Per-dispatch pick wins over the runner-wide config
            # default; neither -> the backend's own default.
            model=(model or "").strip() or self.model,
            branch_mode=branch_mode,
            branch_base=branch_base,
            branch_name=branch_name,
            branch_fetch=branch_fetch,
            pre_setup=pre_setup,
            worktree=worktree,
            plan_content=plan_content,
            conversation=conversation,
        )
        return self._register_dispatch(
            res,
            client,
            path=path,
            project_name=project_name,
            agent=agent,
            cwd=cwd,
            prepared_worktree=prepared_worktree,
            model=model,
            branch={
                "mode": branch_mode,
                "base": branch_base,
                "name": branch_name,
                "fetch": branch_fetch,
            },
            conversation=conversation,
        )

    def send(self, ref: str, text: str) -> AgentDispatch:
        """Follow-up prompt to a running or finished session."""
        d = self._resolve(ref)
        self.client_for(d.project).send(d.blue_id, text)
        with self._lock:
            was_done = d.done
            d.done = False
            d.exit_kind = None
            d.finish = None
            d.state = "running"
            d.reset_turn()
        if was_done:
            self._resumed(d)
        self._ensure_watcher(d)
        self._ensure_reaper()
        return d

    def _resumed(self, d: AgentDispatch) -> None:
        """``agent_resumed`` + ``on_resume`` for a dispatch that just
        woke from a terminal state — a ``send`` follow-up and the
        reaper's out-of-band revival both land here. Without the
        event the session list keeps its rest color until the turn
        ends — the terminals emit agent_finished/agent_interrupted,
        so the reactivation needs its own event."""
        self._emit(
            "agent_resumed",
            dispatch_id=d.id,
            blue_id=d.blue_id,
            agent=d.agent,
            project=d.project,
            plan_path=d.plan_path,
            state="running",
        )
        if self.on_resume is not None:
            try:
                self.on_resume(d)
            except Exception:
                logger.exception(
                    "on_resume failed for %s", d.blue_id
                )

    def interrupt(self, ref: str) -> dict:
        d = self._resolve(ref)
        return self.client_for(d.project).interrupt(d.blue_id)

    def purge_session(self, blue_id: str) -> dict:
        """Real delete of a session on the sidecar — CLI-side state,
        journal and index entry. Drops the registry's dispatch and
        any open stream. A 409 ``purge_unavailable`` (devin acp cannot
        be started / remote delete failed) raises
        :class:`PurgeUnavailableError`; ``session_busy`` and anything
        else propagates."""
        d0 = self.registry.get(blue_id)
        client = self.client_for(d0.project if d0 else None)
        try:
            out = client.delete_session(blue_id, purge=True)
        except BlueApiError as e:
            detail = e.detail if isinstance(e.detail, dict) else {}
            if (
                e.status_code == 409
                and detail.get("code") == "purge_unavailable"
            ):
                raise PurgeUnavailableError(
                    detail.get("message") or str(e)
                ) from e
            raise
        d = self.registry.drop(blue_id)
        if d is not None:
            with self._lock:
                d.done = True
                d.exit_kind = d.exit_kind or "interrupted"
        client.close_stream(blue_id)
        if self.on_purge is not None:
            try:
                self.on_purge(d)
            except Exception:
                logger.exception("on_purge failed for %s", blue_id)
        return out

    def delete_session(self, ref: str) -> dict:
        """Purge an agent session by dispatch id or blue_id."""
        d = self._resolve(ref)
        return self.purge_session(d.blue_id)

    def set_notify(self, ref: str, on: bool) -> None:
        """Explicit per-session secretary-notification flag. While
        off, ``Secretary.notify_dispatch`` still records the turn-end
        note but skips its automated turn. ``agent_notify_changed``
        lets open clients update the toggle live."""
        d = self._resolve(ref)
        d.notify_secretary = bool(on)
        self._emit(
            "agent_notify_changed",
            dispatch_id=d.id,
            blue_id=d.blue_id,
            agent=d.agent,
            project=d.project,
            notify=d.notify_secretary,
        )

    def events(
        self,
        ref: str,
        since: int = 0,
        *,
        limit: int | None = None,
        kinds: str | None = None,
        before_seq: int | None = None,
    ) -> list[dict]:
        d = self._resolve(ref)
        return self.client_for(d.project).events(
            d.blue_id,
            since,
            limit=limit,
            kinds=kinds,
            before_seq=before_seq,
        )

    def history(
        self,
        ref: str,
        *,
        view: str = "turns",
        n: int = 5,
        before_seq: int | None = None,
        kinds: str | None = None,
        max_chars: int = 1600,
    ) -> dict:
        """Summarized session history (turns|messages views) — the
        sidecar's journal-derived digest for the secretary."""
        d = self._resolve(ref)
        return self.client_for(d.project).history(
            d.blue_id,
            view=view,
            n=n,
            before_seq=before_seq,
            kinds=kinds,
            max_chars=max_chars,
        )

    def status(self, ref: str) -> dict:
        d = self._resolve(ref)
        try:
            st = self.client_for(d.project).status(d.blue_id)
        except Exception as e:
            raise RunnerError(f"status failed for {d.blue_id}: {e}") from e
        d.state = st.get("state") or d.state
        d.pending_permission = bool(st.get("pending_permission"))
        d.last_activity = st.get("last_activity") or d.last_activity
        d.usage = st.get("usage") or d.usage
        d.model = st.get("model") or d.model
        return d.to_dict()

    def set_model(self, ref: str, model: str) -> dict:
        """Change a live or finished session's model — devin applies
        it hot, claude on its next reconnect (resume). Sidecar errors
        (invalid_model, session_busy) propagate as BlueApiError."""
        d = self._resolve(ref)
        out = self.client_for(d.project).set_model(d.blue_id, model)
        d.model = out.get("model") or model
        self._emit(
            "agent_model_changed",
            dispatch_id=d.id,
            blue_id=d.blue_id,
            agent=d.agent,
            project=d.project,
            model=d.model,
        )
        return out

    def check_model(self, agent: Optional[str], model: Optional[str]) -> None:
        """Raise InvalidModelError when ``model`` isn't one the
        backend lists. No list (sidecar unreachable/old) -> no
        verdict; the sidecar re-validates on session create."""
        model = (model or "").strip()
        if not model:
            return
        agent = (agent or self.default_agent or "").strip().lower()
        rep = self.models(agent).get(agent) or {}
        valid = [m.get("value") for m in rep.get("models") or []]
        prefix = rep.get("accepts_prefix")
        if not valid or model in valid:
            return
        if prefix and model.startswith(prefix):
            return
        raise InvalidModelError(agent, model, valid)

    def models(self, agent: Optional[str] = None) -> dict:
        """Per enabled backend: the models it offers — ``{backend:
        {models, default, live_switch, source} | {models: [], error}}``.
        Lists are account/CLI-scoped, so the first sidecar that
        answers serves each backend."""
        wanted = [agent.strip().lower()] if agent else list(self.agents)
        out: dict = {}
        for name in wanted:
            if name not in self.agents:
                raise AgentUnavailableError(name, self.agents)
            err = None
            for _, client in self.sidecar_clients():
                try:
                    out[name] = client.models(name)
                    break
                except Exception as e:
                    err = e
            else:
                detail = getattr(err, "detail", None) or str(err or "")
                out[name] = {
                    "models": [],
                    "default": None,
                    "live_switch": name == "devin",
                    "error": (
                        detail.get("message", str(detail))
                        if isinstance(detail, dict)
                        else str(detail) or "no sidecar answered"
                    ),
                }
        return out

    def sessions(self, project: Optional[str] = None) -> list[dict]:
        """All blue-agent sessions across projects (journal truth),
        enriched with live status for anything not provably terminal —
        journal-derived state mislabels live runs as ``interrupted``."""
        wanted = None
        if project:
            name, _ = self.project_path(project)
            wanted = {name}
        out: list[dict] = []
        for p in self.projects.list():
            if wanted and p["name"] not in wanted:
                continue
            client = self.client_for(p["name"])
            try:
                headers = client.list_sessions(
                    p["path"], include_worktrees=True
                )
            except Exception as e:
                logger.warning(
                    "list_sessions failed for %s: %s", p["name"], e
                )
                continue
            for h in headers:
                blue_id = h.get("blue_id") or h.get("id")
                if not blue_id:
                    continue
                d = self.registry.get(blue_id)
                state = h.get("state") or "unknown"
                usage = h.get("usage")
                model = h.get("effective_model") or h.get("model")
                last_activity = h.get("last_activity")
                pending = False
                if state not in ("idle", "error"):
                    try:
                        st = client.status(blue_id)
                        state = st.get("state") or state
                        usage = st.get("usage") or usage
                        model = st.get("model") or model
                        last_activity = (
                            st.get("last_activity") or last_activity
                        )
                        pending = bool(st.get("pending_permission"))
                    except Exception:
                        pass
                out.append(
                    {
                        "dispatch_id": d.id if d else None,
                        "blue_id": blue_id,
                        "agent": h.get("agent"),
                        "project": p["name"],
                        "name": h.get("name") or h.get("title"),
                        "title": h.get("title"),
                        "plan_path": h.get("plan_path"),
                        "state": state,
                        "pending_permission": pending,
                        "usage": usage,
                        "model": model,
                        "last_activity": last_activity,
                        "done": state in _STATE_EXIT_KIND,
                        "created_at": h.get("created_at"),
                        # None on old sidecars — treated as the main
                        # checkout by the busy guard.
                        "checkout": h.get("checkout"),
                        # Secretary conversation the session is bound
                        # to — index field, else the dispatch record.
                        "conversation": h.get("conversation")
                        or (d.conversation if d else None),
                        # Sessions with no dispatch record default to
                        # notifying — the flag lives on the dispatch.
                        "notify": (
                            d.notify_secretary if d is not None else True
                        ),
                    }
                )
        return out

    def search_sessions(
        self, query: str, *, limit: int = 20, hits_per: int = 5
    ) -> list[dict]:
        """Grep session journals for ``query`` — the web client's
        opt-in deep search: journal headers straight off the sidecar
        (no live-status pass) then one events fetch per session."""
        from .search import text_hit

        needle = query.strip().lower()
        if not needle:
            return []
        kinds = "user_message,message,thought"
        out: list[dict] = []
        for p in self.projects.list():
            client = self.client_for(p["name"])
            try:
                headers = client.list_sessions(
                    p["path"], include_worktrees=True
                )
            except Exception as e:
                logger.warning(
                    "search: list_sessions failed for %s: %s",
                    p["name"],
                    e,
                )
                continue
            for h in headers:
                blue_id = h.get("blue_id") or h.get("id")
                if not blue_id:
                    continue
                try:
                    events = client.events(
                        blue_id, 0, kinds=kinds
                    )
                except Exception:
                    continue  # purged/unreachable — skip the session
                hits = []
                for ev in events:
                    data = ev.get("data") or {}
                    snip = text_hit(str(data.get("text") or ""), needle)
                    if snip is not None:
                        hits.append(
                            {
                                "seq": ev.get("seq"),
                                "kind": ev.get("kind"),
                                "snippet": snip,
                            }
                        )
                if hits:
                    out.append(
                        {
                            "blue_id": blue_id,
                            "agent": h.get("agent"),
                            "model": h.get("effective_model")
                            or h.get("model"),
                            "project": p["name"],
                            "name": h.get("name") or h.get("title"),
                            "title": h.get("title"),
                            "plan_path": h.get("plan_path"),
                            "state": h.get("state"),
                            "hits": hits[:hits_per],
                        }
                    )
                    if len(out) >= limit:
                        return out
        return out

    def _payloads(self) -> "list[tuple[object, dict]]":
        """``(client, payload)`` pairs — the env sidecar gets every
        non-docker user; each docker sidecar gets only its own users,
        stripped of the secretary-side routing keys and completed
        with the docker lifecycle-script defaults (its container
        never runs the host user-setup dance)."""
        payload = self._config_payload
        if payload is None:
            return []
        users = payload.get("agent_users") or {}
        host = {
            n: s
            for n, s in users.items()
            if (s or {}).get("runtime") != DOCKER_RUNTIME
        }
        out = [(self.client, {**payload, "agent_users": host})]
        for url, names in self._docker_urls().items():
            block = {}
            for n in names:
                spec = {
                    k: v
                    for k, v in (users[n] or {}).items()
                    if k not in ("runtime", "sidecar_url")
                }
                scripts = dict(
                    _DOCKER_SETUP_SCRIPTS_MANAGED
                    if self._docker_git == "secagent"
                    else _DOCKER_SETUP_SCRIPTS
                )
                scripts.update(spec.get("setup_scripts") or {})
                spec["setup_scripts"] = scripts
                block[n] = spec
            out.append(
                (self._client_for_url(url, names[0]), {**payload, "agent_users": block})
            )
        return out

    def _payload_for(self, client) -> dict:
        for c, p in self._payloads():
            if c is client:
                return p
        return {**(self._config_payload or {}), "agent_users": {}}

    def _push_config(self, client=None) -> None:
        """Push the runner config block to the sidecars before
        dispatch — keeps agent-user routing/isolation in sync and
        self-heals after a blue-agent restart (its config lives in
        RAM only). ``client`` narrows the push to one sidecar."""
        if self._config_payload is None:
            return
        pairs = self._payloads()
        if client is not None:
            pairs = [(c, p) for c, p in pairs if c is client]
            if not pairs:
                pairs = [(client, self._payload_for(client))]
        for c, payload in pairs:
            try:
                pushed = c.push_runner_config(payload)
            except Exception as e:
                # A single-target push (dispatch path) propagates —
                # the dispatch can't proceed without its sidecar. A
                # fan-out push logs per-sidecar and continues.
                if client is not None or len(pairs) == 1:
                    raise RunnerError(
                        f"runner config push failed: {e}"
                    ) from e
                logger.warning("runner config push failed: %s", e)
                continue
            if pushed:
                # The capability answer travels with the push — an
                # old sidecar's response has no "capabilities" key.
                self._capabilities[id(c)] = set(
                    pushed.get("capabilities") or []
                )
            if pushed is None and not self._config_unsupported_warned:
                self._config_unsupported_warned = True
                logger.warning(
                    "blue-agent sidecar has no PUT /config — restart "
                    "it with agent-user support; dispatches run in "
                    "legacy mode (host-single)"
                )

    # -- resolution ------------------------------------------------------

    def _resolve(self, ref: str) -> AgentDispatch:
        """Dispatch id or blue_id -> AgentDispatch; unknown blue_ids
        are adopted on the fly from live status (journals are truth)."""
        d = self.registry.get(ref)
        if d is not None:
            return d
        st = None
        owner = None
        last_err = None
        for _, client in self.sidecar_clients():
            try:
                st = client.status(ref)
                owner = client
                break
            except Exception as e:
                last_err = e
        if st is None:
            raise RunnerError(f"unknown session {ref!r}") from last_err
        d = self._dispatch_from_status(st)
        # ``status()`` does not carry ``plan_path`` — read it back
        # from the journal header so the adopted record is complete
        # (the agent→plan purge cascade reads it).
        if st.get("cwd"):
            try:
                for h in owner.list_sessions(
                    st["cwd"], include_worktrees=True
                ):
                    if (h.get("blue_id") or h.get("id")) == d.blue_id:
                        d.plan_path = h.get("plan_path") or ""
                        break
            except Exception:
                logger.warning(
                    "plan_path lookup failed for %s", d.blue_id
                )
        self.registry.add(d)
        return d

    def _dispatch_from_status(self, st: dict) -> AgentDispatch:
        blue_id = st.get("blue_id") or st.get("id") or ""
        state = st.get("state") or "unknown"
        cwd = st.get("cwd") or ""
        exit_kind = _STATE_EXIT_KIND.get(state)
        return AgentDispatch(
            id=blue_id,
            plan_path="",
            project=self._project_for_cwd(cwd),
            agent=st.get("agent") or "",
            blue_id=blue_id,
            cwd=cwd,
            checkout=cwd or None,
            worktree=self._is_worktree_checkout(cwd) if cwd else False,
            state=state,
            pending_permission=bool(st.get("pending_permission")),
            last_activity=st.get("last_activity"),
            usage=st.get("usage"),
            model=st.get("model"),
            done=state in _STATE_EXIT_KIND,
            exit_kind=exit_kind,
        )

    # -- boot adoption ----------------------------------------------------

    def adopt_running(self) -> None:
        """Re-attach watchers to sessions with a turn in flight — the
        sidecar survives bluedirector restarts, so real work may still be
        running. Terminal sessions stay visible via ``sessions()``.
        Lives in ``boot_adoption``."""
        boot_adoption.adopt_running(self)

    # -- bus ----------------------------------------------------------------

    def _emit(self, type_: str, **payload) -> None:
        if self.bus is None:
            return
        try:
            self.bus.emit(type_, **payload)
        except Exception:
            logger.exception("bus emit failed: %s", type_)

    # -- shutdown --------------------------------------------------------------

    def close(self) -> None:
        self._stopped = True
        for d in self.registry.all():
            gen = d.stream_gen
            if gen is not None:
                try:
                    gen.close()
                except Exception:
                    pass
            self.client.close_stream(d.blue_id)
        self._reaper.cancel_pulls()
        t = self._reaper.thread
        if t is not None:
            t.join(timeout=2)
