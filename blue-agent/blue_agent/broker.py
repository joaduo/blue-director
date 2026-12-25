"""BlueBroker — one normalized API over `devin-acp` and `claude-acp`.

Sessions are addressed by `blue_id` (``<agent>-<slug>-<rand6>``). Each
lives in a per-project journal at
``<cwd>/.blue_agent/<agent>/sessions/<blue_id>.jsonl`` and is locatable
across projects through the broker-global ``SessionIndex``
(``~/.blue_agent/index.json``, override ``BLUE_AGENT_STATE_DIR``).

Process model: Devin sessions multiplex over ONE shared
``AcpConnection`` (one `devin acp` subprocess); Claude sessions each own
a ``ClaudeSDKClient`` subprocess. Both attach lazily — constructing an
entry spawns nothing; the first `send`/`subscribe` does.

Restart semantics: journals are the source of truth. Attaching an
entry whose journal ends mid-turn appends a synthetic ``interrupted``
``{"reason": "backend_restart"}`` event once, then the backend
re-attaches via `session/load` (devin) or `resume=` (claude) on the
next `send`.
"""
import asyncio
import collections
import grp
import logging
import os
import pwd
import shutil
import signal
import stat
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from claude_acp import (
    CLAUDE_MODES,
    ClaudeSession,
    delete_session_transcripts,
)
from devin_acp import (
    DEFAULT_ACP_WRAPPER,
    DEVIN_MODES,
    AcpConnection,
    DevinSession,
    devin_api_key,
    flatten_model_options,
)
from opencode_acp import (
    OPENCODE_MODES,
    OpencodeConnection,
    OpencodeSession,
    opencode_auth_state,
)

from .agent_users import (
    CLAUDE_ACP_WRAPPER,
    CLAUDE_AUTH_PROBE,
    CLAUDE_RUNAS_SHIM,
    KIND_SECRETARY_HOME,
    AgentProject,
    AgentUser,
    AgentUsersConfig,
    LifecycleError,
    LifecycleRunner,
    LifecycleScripts,
    SAFE_DIR_STEP,
    agent_home,
    default_claude_path,
    default_devin_path,
    default_opencode_path,
    merge_scripts,
    projects_root,
    register_safe_directories,
    resolve_script_path,
)
from .loop_guard import LoopGuard
from . import proc_sweep
from .session_env import masked_env, session_env
from .journal import (
    AGENTS,
    HISTORY_MAX_N,
    JournalStore,
    SessionIndex,
    blue_agent_dir,
    create_journal,
    derive_state,
    group_turns,
    journal_path,
    last_usage,
    list_journals,
    make_blue_id,
    slugify,
)

log = logging.getLogger("blue_agent.broker")


class BlueError(Exception):
    pass


class DirtyCheckoutError(BlueError):
    """Project checkout has uncommitted changes outside the contract
    dirs — session creation blocked until the caller picks a remedy
    (``pre_setup="wipe"|"preserve"``). ``details`` is the structured
    payload the API returns as the 409 body."""

    def __init__(self, details: dict):
        self.details = details
        super().__init__(
            f"project {details.get('project')!r} checkout is dirty: "
            f"{details.get('files')} uncommitted file(s), "
            f"{details.get('bytes')} bytes uncommitted"
        )


class SessionBusyError(BlueError):
    """Purge rejected — the session still has a turn in flight (live,
    or a detached journal still waiting on a permission). The API
    maps it to a 409 ``session_busy`` detail; the caller retries
    after interrupting."""

    code = "session_busy"


class PurgeUnavailableError(BlueError):
    """Purge cannot reach the CLI-side state — the ``devin acp``
    process needed for ``session/delete`` could not be started, or
    the RPC itself failed. Journal and index stay put so the purge
    can be retried once the process is up; the API answers a 409
    ``purge_unavailable`` detail so bulk deleters can skip the
    session instead of aborting."""

    code = "purge_unavailable"


class RepoError(BlueError):
    """Structured repo-admin failure — the API returns ``details`` as
    the response ``detail`` body so callers (secretary) can branch on
    ``code`` instead of parsing prose. ``status`` lets conflict-y
    codes (busy, checked-out-elsewhere) answer 409 while plain
    validation stays 400."""

    def __init__(
        self, code: str, message: str, status: int = 400, **fields: Any
    ):
        self.details = {"code": code, "message": message, **fields}
        self.status = status
        super().__init__(message)


class AgentBackendError(BlueError):
    """Structured spawn/auth readiness failure for a session backend —
    the API returns ``details`` as the 400 ``detail`` body so callers
    see ``code`` (``agent_not_ready`` | ``agent_auth_missing``) plus
    agent/agent_user/check context instead of parsing prose."""

    def __init__(self, code: str, message: str, **fields: Any):
        self.details = {"code": code, "message": message, **fields}
        super().__init__(message)


class InvalidModelError(BlueError):
    """Requested model is not one the backend offers — ``details``
    lists the valid values (API: structured 400 ``invalid_model``)."""

    code = "invalid_model"

    def __init__(self, agent: str, model: str, valid: list[str]):
        self.details = {
            "code": self.code,
            "agent": agent,
            "model": model,
            "valid": list(valid),
            "message": (
                f"invalid model {model!r} for {agent} "
                f"(expected one of {', '.join(valid) or '-'})"
            ),
        }
        super().__init__(self.details["message"])


class _RunAsClaudeClient:
    """ClaudeSDKClient wrapper used for isolated (sudo runas) spawns.

    Delegates the full client surface and enriches connect/query
    failures with the CLI's captured stderr tail — sudo denials,
    missing binaries and auth failures otherwise surface as an opaque
    ProcessError/CLIConnectionError."""

    def __init__(self, inner: Any, tail: "collections.deque[str]"):
        self._inner = inner
        self._tail = tail

    async def connect(self) -> None:
        try:
            await self._inner.connect()
        except Exception as e:
            raise self._enriched(e) from e

    async def query(self, *args: Any, **kwargs: Any) -> None:
        try:
            await self._inner.query(*args, **kwargs)
        except Exception as e:
            raise self._enriched(e) from e

    def _enriched(self, e: Exception) -> Exception:
        tail = " | ".join(t for t in self._tail if t).strip()[-400:]
        if not tail:
            return e
        return RuntimeError(f"{e} — claude stderr tail: {tail}")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# Contract dirs at the project root — always ignored for cleanliness:
# plan copies (setup_plan.sh -> .plans/), the close-time plan stash
# (git branch-close -> .plans-history/) and session journals
# (.blue_agent/) live there by design and would make every checkout
# permanently "dirty".
_CONTRACT_DIRS = (".plans", ".plans-history", ".blue_agent")

# Pre-`.plans` lifecycle drop dir. agent-skel inject migrates it into
# .plans/; until then its UNTRACKED files are tolerated (never dirty,
# never wiped) so an unmigrated checkout isn't blocked. Tracked
# content under plans/ belongs to the project and counts as usual.
_LEGACY_PLANS_DIR = "plans"

# dirty_bytes above this -> "large" warning in the report (never
# blocking by itself — the gate always asks on dirty).
_DIRTY_WARN_BYTES = 1024 * 1024

# git's well-known empty-tree object — diff base for repos with no
# commits yet (unborn HEAD), where `git diff HEAD` would fail.
_GIT_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

_BRANCH_MODES = ("new", "from", "current")

# Claude CLI model aliases (resolve to the latest model of each
# family) — the static list offered for claude; full model ids
# (``claude-...``) are accepted on top. The CLI reports the resolved
# id on connect (init message -> journal ``effective_model``).
_CLAUDE_MODELS = (
    {"value": "opus", "name": "Opus (latest)"},
    {"value": "sonnet", "name": "Sonnet (latest)"},
    {"value": "haiku", "name": "Haiku (latest)"},
)
_CLAUDE_MODEL_ID_PREFIX = "claude-"
_PRE_SETUP_REMEDIES = ("wipe", "preserve")
_WORKTREE_MODES = ("auto",)

# Repo-admin tool surface (POST /repo/*, POST /projects/provision).
_REPO_DIRECTIONS = ("source_to_agent", "agent_to_source")
_REPO_DIRTY_MODES = ("fail", "preserve")
_REPO_SYNC_MODES = ("ff_only", "ff-only")
_REPO_BRANCH_ACTIONS = (
    "list", "checkout", "create", "unmerged", "archive", "cleanup"
)
_PROVISION_STEPS = ("setup_user", "setup_project")
# Bookkeeping namespace mirroring the configured source repo's branch
# tips inside an agent checkout — repo_status/repo_sync fetch into it
# so ahead/behind comparisons see CURRENT source state while the
# checkout's own `origin` semantics stay untouched.
_SOURCE_TRACK = "refs/blue-agent/source"
# Archived-branch namespaces — refs parked out of the way never count
# as divergence blockers (repo_branch archive writes `archive/<name>`;
# `DELETEME--*` is the manual prefix already used in the checkouts).
_ARCHIVE_PREFIX = "archive/"
_DELETEME_PREFIX = "DELETEME--"

# Receive-side matrix asserted on every configured LOCAL source repo:
# agent work only ever lands via fast-forward pushes — history
# rewrites and branch deletes stay a manual operation for the source
# owner (they bypass `receive` entirely through local access). Same
# values `bsec project add` / project_create write on mint.
_SOURCE_DENY_CONFIG = {
    "receive.denyNonFastForwards": "true",
    "receive.denyDeletes": "true",
    "receive.denyCurrentBranch": "refuse",
}

# Session-create contract capabilities advertised via GET/PUT /config
# — bluedirector refuses to send fields an old sidecar would silently
# drop (pydantic ignores unknown keys).
_CAPABILITIES = {"worktree", "repo_admin", "repo_commit", "worker_exec"}

# Worker exec (POST /exec) — arbitrary shell command inside the
# worker. Default/cap timeouts in seconds; output is captured per
# stream as head+tail windows of _EXEC_HEAD_BYTES/_EXEC_TAIL_BYTES.
_EXEC_DEFAULT_TIMEOUT_S = 60.0
_EXEC_MAX_TIMEOUT_S = 600.0
_EXEC_HEAD_BYTES = 6000
_EXEC_TAIL_BYTES = 6000
# Grace for the pipe readers after the process group was killed — a
# grandchild that escaped the group may hold the pipes open.
_EXEC_DRAIN_GRACE_S = 2.0
# Credential-shaped allowlist prefixes stripped from the exec env —
# command output lands in the secretary's conversation journal.
_EXEC_ENV_DROP_PREFIXES = ("ANTHROPIC_", "CLAUDE_")

# Group shared with agent users on provisioned checkouts (mirrors
# setup_project.sh's AGENT_GROUP default).
_AGENT_GROUP = "blueagents"


class _BoundedCapture:
    """Head+tail window over a subprocess stream — keeps the first
    ``_EXEC_HEAD_BYTES`` and last ``_EXEC_TAIL_BYTES``, counts the
    rest, so a chatty command can't grow sidecar memory unbounded."""

    def __init__(self) -> None:
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    @property
    def truncated(self) -> bool:
        return self.total > len(self.head) + len(self.tail)

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = _EXEC_HEAD_BYTES - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            self.tail += chunk
            if len(self.tail) > _EXEC_TAIL_BYTES:
                del self.tail[: len(self.tail) - _EXEC_TAIL_BYTES]

    async def drain(self, stream) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            self.feed(chunk)

    def text(self) -> str:
        head = self.head.decode(errors="replace")
        if not self.truncated:
            return head + self.tail.decode(errors="replace")
        skipped = self.total - len(self.head) - len(self.tail)
        return (
            f"{head}\n… [{skipped} bytes truncated] …\n"
            f"{self.tail.decode(errors='replace')}"
        )


def _kill_group(pid: int) -> None:
    """SIGKILL a ``start_new_session`` child's whole process group."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _docker_root_self() -> bool:
    """The container runs as root over a uid-0-mapped share (Colima
    virtiofs maps the workspace to uid/gid 0) — root IS the agent
    user there, so self-user checks pass by euid."""
    return (
        os.environ.get("BLUE_AGENT_DOCKER") == "1"
        and os.geteuid() == 0
    )


def _branch_commit_script() -> "Path | None":
    """Locate `git-branch-commit` (blue-utils) — PATH first, then the
    sibling blue-utils checkout of this repo's dev layout, then the
    ~/.local/bin install default."""
    found = shutil.which("git-branch-commit")
    candidates = [Path(found)] if found else []
    candidates += [
        Path(__file__).resolve().parents[2]
        / "blue-utils" / "scripts" / "git-branch-commit",
        Path.home() / ".local" / "bin" / "git-branch-commit",
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


# factory(blue_id, store, *, cwd, permission_timeout, event_adapter)
#   -> session object with the *-acp surface (subscribe/send/interrupt/
#      close/respond_to_permission/status/_pending)
SessionFactory = Callable[..., Any]

_MODE_ALIASES = {
    "devin": {
        "bypassPermissions": "bypass",
        "acceptEdits": "accept-edits",
        "default": "accept-edits",
        "normal": "accept-edits",
    },
    "claude": {
        "bypass": "bypassPermissions",
        "accept-edits": "acceptEdits",
        "auto-accept": "acceptEdits",
        "normal": "default",
    },
    # OpenCode's mode select has no bypass alias — `build` is the
    # full-execution mode (tools run per configured permissions);
    # every "unattended" spelling maps onto it so a shared
    # `permission.mode: bypass` config keeps working.
    "opencode": {
        "bypass": "build",
        "bypassPermissions": "build",
        "accept-edits": "build",
        "acceptEdits": "build",
        "auto-accept": "build",
        "default": "build",
        "normal": "build",
        "smart": "build",
        "ask": "build",
    },
}

_UNATTENDED_DEFAULTS = {
    "devin": "bypass",
    "claude": "bypassPermissions",
    "echo": "bypass",
    "opencode": "build",
}
# Echo accepts the same shape devin does — set_mode is a no-op there.
_VALID_MODES = {
    "devin": DEVIN_MODES,
    "claude": CLAUDE_MODES,
    "echo": DEVIN_MODES,
    "opencode": OPENCODE_MODES,
}


def _pick(candidates: list[dict], *keys: str) -> Any:
    for d in candidates:
        if not isinstance(d, dict):
            continue
        for k in keys:
            v = d.get(k)
            if v is not None:
                return v
    return None


def _is_sha(ref: str) -> bool:
    return (
        len(ref) == 40
        and all(c in "0123456789abcdef" for c in ref.lower())
    )


def _canonical_usage(data: dict) -> dict:
    """Normalize a turn_result's usage across agents. `usage` may be the
    agent-native payload (ACP camelCase for devin, already-normalized
    snake_case for claude) and `raw` may carry SDK-native extras."""
    usage = data.get("usage")
    raw = data.get("raw") if isinstance(data.get("raw"), dict) else {}
    candidates = [
        d
        for d in (
            usage,
            raw.get("sdk_usage"),
            raw.get("usage"),
            raw,
        )
        if isinstance(d, dict)
    ]
    return {
        "input_tokens": _pick(candidates, "input_tokens", "inputTokens"),
        "output_tokens": _pick(candidates, "output_tokens", "outputTokens"),
        "cache_read_tokens": _pick(
            candidates, "cache_read_tokens", "cacheReadTokens",
            "cache_read_input_tokens",
        ),
        "cache_write_tokens": _pick(
            candidates, "cache_write_tokens", "cacheWriteTokens",
            "cache_creation_input_tokens",
        ),
        "total_tokens": _pick(candidates, "total_tokens", "totalTokens"),
        "cost_usd": _pick(
            candidates, "cost_usd", "total_cost_usd", "costUsd"
        ),
    }


def normalize_turn_result(kind: str, data: dict) -> "tuple[str, dict] | None":
    """event_adapter installed on every backend session: enrich
    `turn_result` with a canonical `usage_norm` and guarantee a `raw`
    payload dump. Everything else passes through untouched."""
    if kind != "turn_result":
        return kind, data
    data = dict(data)
    data["usage_norm"] = _canonical_usage(data)
    if "raw" not in data:
        data["raw"] = {"usage": data.get("usage")} if data.get("usage") else {}
    return kind, data


@dataclass
class _Entry:
    blue_id: str
    agent: str
    cwd: str
    store: JournalStore
    session: Any


@dataclass
class _LifecycleContext:
    """Resolved agent-user routing for one session's cwd."""

    agent_user: AgentUser
    project: AgentProject
    project_dir: Path
    cwd: str = ""
    # Session backend ("devin"|"claude") — set by _resolve_lifecycle;
    # setup_user provisioning is deduped per (backend, user).
    agent: str = "devin"
    plan_path: str | None = None
    # The plan text itself — callers whose filesystem the broker
    # can't read (docker runtimes) send it in the create body; the
    # setup_plan script materializes it into <checkout>/.plans/.
    plan_content: str | None = None
    # Requested worktree mode ("auto") and the resolved checkout —
    # defaults to the main project dir; a `worktree="auto"` dispatch
    # may land on a `<project>-N` sibling instead.
    worktree: str | None = None
    checkout_dir: Path | None = None
    # Per-dispatch git options (flat REST fields -> env contract).
    branch_mode: str = "new"
    branch_base: str | None = None
    branch_name: str | None = None
    branch_fetch: bool | None = None
    pre_setup: str | None = None
    # Non-fatal setup findings (e.g. dirty tree under `current` mode)
    # — recorded on the journal header, surfaced via status().
    setup_warnings: list = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.checkout_dir is None:
            self.checkout_dir = self.project_dir

    @property
    def agent_home(self) -> str:
        return agent_home(self.agent_user.name) or ""


# Journal event kind for lifecycle script results (setup/teardown) —
# bsec consumes these via the events API.
LIFECYCLE_EVENT = "lifecycle"

# Journal event kind the loop guard writes when it trips — a durable
# forensic record fanned out to live subscribers; the director maps it
# to the `agent_loop_guard` bus event.
LOOP_GUARD_EVENT = "loop_guard"

# Journal event kind for the post-turn process sweep — the durable
# record (and live fanout) of dev-server-shaped processes a finished
# turn left behind. The director re-emits it as
# `agent_leftover_processes` on the bus.
LEFTOVER_PROCESSES_EVENT = "leftover_processes"

# Post-turn sweep timings — the agent-tree scan waits `settle` for
# the backend's own cleanup; the per-user scan runs `user_delay`
# after the user's last live session went idle (stragglers die first).
PROCESS_SWEEP_SETTLE_S = 3.0
PROCESS_SWEEP_USER_DELAY_S = 12.0

_TERMINAL_KINDS = ("turn_result", "interrupted", "error")

# JournalStores for detached-session reads are memoized; the TTL is
# enforced by an opportunistic sweep at the top of _store_for (no
# timer). Live entries always win and refresh the cache entry, so a
# detach hands off an already-warm store.
STORE_CACHE_TTL_S = 600.0

# Idle-conn reaper sweep cadence — how often pooled `devin acp` /
# `echo-acp` procs are checked against `acp_idle_timeout_s`.
ACP_IDLE_REAP_INTERVAL_S = 60.0


class BlueBroker:
    def __init__(
        self,
        *,
        permission_timeout: float = 120.0,
        index: SessionIndex | None = None,
        session_factories: dict[str, SessionFactory] | None = None,
        claude_client_factory: Callable[..., Any] | None = None,
        agent_users: dict[str, Any] | None = None,
        agent_user_scripts: dict[str, Any] | None = None,
        devin_path: str | None = None,
        claude_path: str | None = None,
        opencode_path: str | None = None,
        loop_guard_enabled: bool = True,
        loop_guard_max_noops: int = 5,
        loop_guard_window_s: float = 60.0,
        acp_idle_timeout_s: float = 1800.0,
        process_sweep_enabled: bool = True,
        process_sweep_settle_s: float = PROCESS_SWEEP_SETTLE_S,
        process_sweep_user_delay_s: float = PROCESS_SWEEP_USER_DELAY_S,
        process_sweep_ignore: list | None = None,
        model_lister: Callable[..., Any] | None = None,
    ):
        self.permission_timeout = permission_timeout
        # async (agent, agent_user, cwd) -> models report — test seam
        # replacing the live backend probe in models().
        self._model_lister = model_lister
        # Runaway no-op shell-call guard — installed on every session's
        # event adapter (see _with_loop_guard). Pushed RunnerConfig may
        # retune via update_config.
        self._loop_guard_enabled = bool(loop_guard_enabled)
        self._loop_guard_max_noops = int(loop_guard_max_noops)
        self._loop_guard_window_s = float(loop_guard_window_s)
        # Pooled ACP procs idle past this many seconds get shut down
        # (0 disables the reaper); next use respawns lazily.
        self._acp_idle_timeout_s = float(acp_idle_timeout_s)
        self._acp_reaper_task: asyncio.Task | None = None
        # Post-turn leftover-process sweeps (proc_sweep): per-agent
        # tree scan after every terminal frame, per-uid scan when the
        # last live session of an agent_user goes idle. Both journal a
        # `leftover_processes` event into the session's transcript.
        self._process_sweep_enabled = bool(process_sweep_enabled)
        self._process_sweep_settle_s = float(process_sweep_settle_s)
        self._process_sweep_user_delay_s = float(
            process_sweep_user_delay_s
        )
        self._process_sweep_ignore = list(process_sweep_ignore or [])
        # Sweep tasks get their own set so shutdown can cancel them —
        # a sleep up to user_delay would otherwise stall the bg-task
        # gather. agent_user -> pending per-user sweep task (dedupe:
        # one per idle transition).
        self._sweep_tasks: set[asyncio.Task] = set()
        self._user_sweep_tasks: dict[str, asyncio.Task] = {}
        self._index = index or SessionIndex()
        self._entries: dict[str, _Entry] = {}
        # blue_id -> (JournalStore, monotonic ts) — read cache for
        # sessions with no live entry (see _store_for).
        self._store_cache: dict[str, tuple[JournalStore, float]] = {}
        # Checkout dirs the broker saw session journals in this run —
        # create/fork/list record them so the orphan-journal fallback
        # (_resolve_info) has somewhere to scan in legacy mode, which
        # declares no project dirs.
        self._journal_dirs: set[str] = set()
        self._lock = asyncio.Lock()
        # Devin ACP connections pooled per (agent user, conversation):
        # one `devin acp` proc multiplexes sessions, so a per-session
        # env var (BLUE_CONVERSATION_ID) can only differ across procs —
        # sessions bound to a conversation get their own conn, the
        # ("","") key stays the legacy shared pool.
        self._devin_conns: dict[tuple[str, str], AcpConnection] = {}
        # OpenCode ACP connections pooled the same way — `opencode acp`
        # also multiplexes sessions over one proc (auth is per-OS-user
        # out of band, so the pool key needs no credentials).
        self._opencode_conns: dict[tuple[str, str], AcpConnection] = {}
        # echo-acp procs keyed by run_as ("" = the shared caller-uid
        # conn) — under agent_users each agent user gets its own.
        self._echo_conns: dict[str, AcpConnection] = {}
        self._claude_client_factory = claude_client_factory
        self._factories: dict[str, SessionFactory] = dict(session_factories or {})
        # Lazy per-process provisioning dedupe (cleared on config
        # change) — setup_user runs once per (backend, agent user).
        self._setup_users_done: set[tuple[str, str]] = set()
        self._setup_projects_done: set[tuple[str, str]] = set()
        # (agent_user, checkout dir) pairs already registered as git
        # safe.directory in the agent's ~/.gitconfig.
        self._safe_dirs_done: set[tuple[str, str]] = set()
        # Local source repos already receive-hardened this run —
        # _SOURCE_DENY_CONFIG is asserted lazily on first repo-admin
        # resolution (the migration for pre-existing sources).
        self._hardened_sources: set[str] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        # Agent-user isolation config — a single tuple swapped atomically
        # by update_config() so readers never see a torn
        # (config, lifecycle-runner) pair. None → legacy single-user mode
        # (the broker-internal name for host-single — sessions spawn as
        # the broker's own uid; see docs/operations/deployment-modes.md).
        self._agent_stack: tuple[AgentUsersConfig, LifecycleRunner] | None = None
        self._agent_cfg_key: tuple | None = None
        self._set_agent_config(
            agent_users,
            agent_user_scripts,
            devin_path=devin_path,
            claude_path=claude_path,
            opencode_path=opencode_path,
        )

    @property
    def _agent_users(self) -> AgentUsersConfig | None:
        return self._agent_stack[0] if self._agent_stack else None

    @property
    def _lifecycle(self) -> LifecycleRunner | None:
        return self._agent_stack[1] if self._agent_stack else None

    def _set_agent_config(
        self,
        agent_users: dict[str, Any] | None,
        scripts: dict[str, Any] | None,
        *,
        devin_path: str | None = None,
        claude_path: str | None = None,
        opencode_path: str | None = None,
    ) -> bool:
        """Swap the agent-user config block. Returns True when it
        actually changed — identical payloads are a no-op so repeated
        pushes don't reset provisioning dedupe."""
        resolved_devin = devin_path or os.environ.get("BLUE_DEVIN_PATH")
        resolved_claude = claude_path or os.environ.get(
            "BLUE_CLAUDE_PATH"
        )
        resolved_opencode = opencode_path or os.environ.get(
            "BLUE_OPENCODE_PATH"
        )
        key = (
            agent_users or {},
            scripts or {},
            resolved_devin,
            resolved_claude,
            resolved_opencode,
        )
        if key == self._agent_cfg_key:
            return False
        self._agent_cfg_key = key
        cfg = AgentUsersConfig.from_mapping(
            agent_users,
            scripts,
            devin_path=resolved_devin,
            claude_path=resolved_claude,
            opencode_path=resolved_opencode,
        )
        self._agent_stack = (
            (cfg, LifecycleRunner(cfg.scripts)) if cfg else None
        )
        self._setup_users_done.clear()
        self._setup_projects_done.clear()
        self._safe_dirs_done.clear()
        return True

    # -- runtime config (PUT/GET /config) -----------------------------------------
    def _config_summary(self) -> dict[str, Any]:
        cfg = self._agent_users
        warnings: list[str] = []
        scripts_out: dict[str, str | None] = {}
        if cfg:
            for step in (
                "setup_user", "setup_project", "setup_plan", "teardown_plan"
            ):
                value = cfg.scripts.get(step)
                if not value:
                    scripts_out[step] = None
                    continue
                path = resolve_script_path(value)
                scripts_out[step] = str(path)
                if not path.is_file():
                    warnings.append(f"{step} script not found: {path}")
        return {
            "agent_users": {
                name: {
                    "path": u.path,
                    "projects": sorted(u.projects),
                }
                for name, u in (cfg.users.items() if cfg else [])
            },
            "agent_user_setup_scripts": scripts_out,
            "devin_path": cfg.devin_path if cfg else None,
            "claude_path": cfg.claude_path if cfg else None,
            "opencode_path": cfg.opencode_path if cfg else None,
            # Session-create contract capabilities — version-skew probe
            # for clients (old sidecars return no "capabilities" key).
            "capabilities": sorted(_CAPABILITIES),
            "loop_guard_enabled": self._loop_guard_enabled,
            "loop_guard_max_noops": self._loop_guard_max_noops,
            "loop_guard_window_s": self._loop_guard_window_s,
            "acp_idle_timeout_s": self._acp_idle_timeout_s,
            "process_sweep_enabled": self._process_sweep_enabled,
            "process_sweep_settle_s": self._process_sweep_settle_s,
            "process_sweep_user_delay_s": self._process_sweep_user_delay_s,
            "process_sweep_ignore": list(self._process_sweep_ignore),
            "warnings": warnings,
        }

    async def update_config(
        self,
        *,
        agent_users: dict[str, Any] | None = None,
        agent_user_scripts: dict[str, Any] | None = None,
        devin_path: str | None = None,
        claude_path: str | None = None,
        opencode_path: str | None = None,
        loop_guard_enabled: bool | None = None,
        loop_guard_max_noops: int | None = None,
        loop_guard_window_s: float | None = None,
        acp_idle_timeout_s: float | None = None,
        process_sweep_enabled: bool | None = None,
        process_sweep_settle_s: float | None = None,
        process_sweep_user_delay_s: float | None = None,
        process_sweep_ignore: list | None = None,
    ) -> dict[str, Any]:
        """Replace the whole agent-user config block (blue-director
        pushes its resolved runner config; empty/None → legacy mode).
        In-flight sessions keep the lifecycle context they were created
        with; new sessions route on the new config immediately. The
        loop_guard_* knobs retune the no-op guard — None keeps the
        current value so an older pusher can't reset it."""
        changed = self._set_agent_config(
            agent_users,
            agent_user_scripts,
            devin_path=devin_path,
            claude_path=claude_path,
            opencode_path=opencode_path,
        )
        guard_before = (
            self._loop_guard_enabled,
            self._loop_guard_max_noops,
            self._loop_guard_window_s,
            self._acp_idle_timeout_s,
            self._process_sweep_enabled,
            self._process_sweep_settle_s,
            self._process_sweep_user_delay_s,
            self._process_sweep_ignore,
        )
        if loop_guard_enabled is not None:
            self._loop_guard_enabled = bool(loop_guard_enabled)
        if loop_guard_max_noops is not None:
            self._loop_guard_max_noops = int(loop_guard_max_noops)
        if loop_guard_window_s is not None:
            self._loop_guard_window_s = float(loop_guard_window_s)
        if acp_idle_timeout_s is not None:
            self._acp_idle_timeout_s = float(acp_idle_timeout_s)
        if process_sweep_enabled is not None:
            self._process_sweep_enabled = bool(process_sweep_enabled)
        if process_sweep_settle_s is not None:
            self._process_sweep_settle_s = float(process_sweep_settle_s)
        if process_sweep_user_delay_s is not None:
            self._process_sweep_user_delay_s = float(
                process_sweep_user_delay_s
            )
        if process_sweep_ignore is not None:
            self._process_sweep_ignore = list(process_sweep_ignore)
        changed = changed or guard_before != (
            self._loop_guard_enabled,
            self._loop_guard_max_noops,
            self._loop_guard_window_s,
            self._acp_idle_timeout_s,
            self._process_sweep_enabled,
            self._process_sweep_settle_s,
            self._process_sweep_user_delay_s,
            self._process_sweep_ignore,
        )
        self._ensure_idle_reaper()
        if changed:
            log.info(
                "agent-user config updated: %d user(s)",
                len(self._agent_users.users) if self._agent_users else 0,
            )
        return {**self._config_summary(), "changed": changed}

    def config_snapshot(self) -> dict[str, Any]:
        return self._config_summary()

    # -- factories ---------------------------------------------------------------
    def _devin_path_for(self, agent_user: str | None) -> str:
        if self._agent_users and self._agent_users.devin_path:
            return self._agent_users.devin_path
        return default_devin_path(agent_user)

    def _echo_bin(self) -> str:
        """Path to the `echo-acp` test agent — the console script the
        echo-acp package installs; fall back to the interpreter's bin
        dir when PATH doesn't reach it."""
        found = shutil.which("echo-acp")
        if found:
            return found
        import sys

        return str(Path(sys.executable).parent / "echo-acp")

    def _cli_path_for(self, agent: str, agent_user: str | None) -> str:
        """Real CLI binary path a wrapped spawn execs — per-backend
        config override, then the platform/shared default."""
        if agent == "echo":
            return self._echo_bin()
        if agent == "claude":
            if self._agent_users and self._agent_users.claude_path:
                return self._agent_users.claude_path
            return default_claude_path(agent_user)
        if agent == "opencode":
            if self._agent_users and self._agent_users.opencode_path:
                return self._agent_users.opencode_path
            return default_opencode_path(agent_user)
        return self._devin_path_for(agent_user)

    def _devin_connection(
        self,
        agent_user: str | None = None,
        conversation: str | None = None,
    ) -> AcpConnection:
        key = (agent_user or "", conversation or "")
        conn = self._devin_conns.get(key)
        if conn is None:
            try:
                api_key = devin_api_key()
            except Exception as e:
                raise BlueError(f"devin credentials unavailable: {e}") from e
            run_as = agent_user if self._agent_users else None
            # The conn's proc env is fixed at spawn — a conversation-
            # bound session needs its own conn for the id to ride
            # BLUE_CONVERSATION_ID.
            extra = (
                {"BLUE_CONVERSATION_ID": conversation}
                if conversation
                else None
            )
            conn = AcpConnection(
                self._devin_path_for(agent_user if run_as else None),
                api_key,
                run_as=run_as,
                # Sessions never inherit the sidecar env — the
                # allowlist filter applies in every mode (direct,
                # same-user wrapper, sudo+env_reset).
                child_env=lambda: session_env(extra),
            )
            self._devin_conns[key] = conn
            self._ensure_idle_reaper()
        return conn

    def _opencode_connection(
        self,
        agent_user: str | None = None,
        conversation: str | None = None,
    ) -> OpencodeConnection:
        """Pooled `opencode acp` proc — same (agent_user, conversation)
        keying as devin's (one proc multiplexes sessions; a
        conversation-bound session needs its own proc so
        BLUE_CONVERSATION_ID lands in its env). Auth is out of band —
        `opencode auth login` in the agent's home — so no credential
        travels the wire; agent_home only feeds the preflight's
        auth-state warning."""
        key = (agent_user or "", conversation or "")
        conn = self._opencode_conns.get(key)
        if conn is None:
            run_as = agent_user if self._agent_users else None
            extra = (
                {"BLUE_CONVERSATION_ID": conversation}
                if conversation
                else None
            )
            conn = OpencodeConnection(
                self._cli_path_for(
                    "opencode", agent_user if run_as else None
                ),
                agent_home=agent_home(agent_user) if run_as else None,
                run_as=run_as,
                child_env=lambda: session_env(extra),
            )
            self._opencode_conns[key] = conn
            self._ensure_idle_reaper()
        return conn

    def _echo_connection(self, agent_user: str | None = None) -> AcpConnection:
        """`echo-acp` test procs — one per run_as user. Host-single (no
        agent_users): the shared conn spawns as the broker uid and the
        child inherits the sidecar env so ECHO_ACP_SCRIPT reaches it.
        Host-multi: the session's declared user through the same
        sudo + libexec wrapper + spawn-check chain devin uses, with the
        session env allowlist applied — the deterministic backend then
        exercises the real isolation path (ECHO_ACP_SCRIPT is off the
        allowlist there; the sudoers fragment pins the devin binary
        only, so a non-root caller needs an echo-acp pin added — root,
        e.g. the docker-single --multi lane, needs none)."""
        run_as = agent_user if self._agent_users else None
        key = run_as or ""
        conn = self._echo_conns.get(key)
        if conn is None:
            conn = AcpConnection(
                self._echo_bin(),
                api_key="echo",
                run_as=run_as,
                child_env=lambda: session_env() if run_as else None,
            )
            self._echo_conns[key] = conn
            self._ensure_idle_reaper()
        return conn

    # -- idle ACP conn reaper --------------------------------------------------
    def _ensure_idle_reaper(self) -> None:
        """Start the idle-conn sweep once an event loop exists — lazy
        so a broker built for offline journal use never grows a
        perpetual task; `acp_idle_timeout_s <= 0` disables it (and
        stops a running sweep)."""
        task = self._acp_reaper_task
        if self._acp_idle_timeout_s <= 0:
            if task is not None and not task.done():
                task.cancel()
            return
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._acp_reaper_task = loop.create_task(
            self._reap_idle_acp_conns()
        )
        self._bg_tasks.add(self._acp_reaper_task)
        self._acp_reaper_task.add_done_callback(self._bg_tasks.discard)

    def _conn_busy(self, conn: AcpConnection) -> bool:
        """A live session bound to `conn` with a turn in flight keeps
        the proc — the same busy predicate delete_session refuses on
        (running, or a pending permission request)."""
        for entry in self._entries.values():
            sess = entry.session
            if getattr(sess, "conn", None) is not conn:
                continue
            if (
                getattr(sess, "status", None) == "running"
                or getattr(sess, "_pending", None)
            ):
                return True
        return False

    def _conn_has_live_session(
        self, conn: AcpConnection, *, exclude: str | None = None
    ) -> bool:
        """Any live `_entries` session still bound to `conn` (idle or
        busy) — a bound sibling keeps the conn for reuse."""
        return any(
            entry.blue_id != exclude
            and getattr(entry.session, "conn", None) is conn
            for entry in self._entries.values()
        )

    async def _reap_idle_acp_conns(self) -> None:
        while True:
            await asyncio.sleep(ACP_IDLE_REAP_INTERVAL_S)
            try:
                await self._sweep_idle_acp_conns()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("idle acp conn sweep failed")

    async def _sweep_idle_acp_conns(self) -> None:
        """Shut down pooled conns whose proc is alive but idle past
        `acp_idle_timeout_s` with no busy session bound. Dead-proc
        handles stay (nothing to kill); live sessions re-attach via
        session/load on the lazily respawned conn."""
        timeout = self._acp_idle_timeout_s
        if timeout <= 0:
            return
        now = time.monotonic()
        for pool in (
            self._devin_conns,
            self._opencode_conns,
            self._echo_conns,
        ):
            for key, conn in list(pool.items()):
                proc = getattr(conn, "proc", None)
                if proc is None or proc.returncode is not None:
                    continue
                if now - conn.last_activity <= timeout:
                    continue
                if self._conn_busy(conn):
                    continue
                if pool.get(key) is not conn:
                    continue
                pool.pop(key, None)
                try:
                    await conn.shutdown()
                except Exception:
                    log.exception(
                        "idle acp conn shutdown failed: %s", key
                    )
                else:
                    log.info("reaped idle acp conn %s", key or "<shared>")

    def _default_factory(
        self,
        agent: str,
        agent_user: str | None = None,
        conversation: str | None = None,
    ) -> SessionFactory:
        if agent == "devin":
            from devin_acp import SessionConfig as DevinSessionConfig

            def factory(blue_id, store, *, cwd, permission_timeout, event_adapter):
                return DevinSession(
                    blue_id,
                    store,
                    self._devin_connection(agent_user, conversation),
                    DevinSessionConfig(
                        default_cwd=cwd,
                        permission_timeout=permission_timeout,
                        event_adapter=event_adapter,
                    ),
                )

            return factory
        if agent == "echo":
            # Deterministic test agent — same ACP shape as devin, so
            # DevinSession drives it unchanged. One `echo-acp` proc
            # per run_as user multiplexes that user's sessions; no
            # credentials.
            from devin_acp import SessionConfig as DevinSessionConfig

            def echo_factory(
                blue_id, store, *, cwd, permission_timeout, event_adapter
            ):
                return DevinSession(
                    blue_id,
                    store,
                    self._echo_connection(agent_user),
                    DevinSessionConfig(
                        default_cwd=cwd,
                        permission_timeout=permission_timeout,
                        event_adapter=event_adapter,
                    ),
                )

            return echo_factory
        if agent == "opencode":
            # Native ACP — the devin-acp machinery drives it through
            # OpencodeSession (build/plan modes, no revert/fork ext).
            from devin_acp import SessionConfig as DevinSessionConfig

            def opencode_factory(
                blue_id, store, *, cwd, permission_timeout, event_adapter
            ):
                return OpencodeSession(
                    blue_id,
                    store,
                    self._opencode_connection(agent_user, conversation),
                    DevinSessionConfig(
                        default_cwd=cwd,
                        permission_timeout=permission_timeout,
                        event_adapter=event_adapter,
                    ),
                )

            return opencode_factory

        def factory(blue_id, store, *, cwd, permission_timeout, event_adapter):
            from claude_acp import SessionConfig as ClaudeSessionConfig

            return ClaudeSession(
                blue_id,
                store,
                config=ClaudeSessionConfig(
                    default_cwd=cwd,
                    permission_timeout=permission_timeout,
                    event_adapter=event_adapter,
                ),
                client_factory=self._claude_spawn_factory(
                    agent_user, conversation
                ),
            )

        return factory

    def _claude_spawn_factory(
        self, agent_user: str | None, conversation: str | None = None
    ) -> "Callable[..., Any] | None":
        """client_factory for ClaudeSession.

        Every spawn gets a masked env — the SDK merges ``options.env``
        over ``os.environ`` (it never removes keys), so
        ``masked_env()`` is what keeps sidecar credentials
        (PKEEPER_*, off-allowlist *_KEY/_TOKEN/_SECRET) out of the
        child; the libexec wrapper's scrub then applies the real
        allowlist before exec.

        Under agent_users the claude subprocess must additionally NEVER
        run as the broker user — the SDK spawns ``cli_path`` directly,
        so it points at the root-owned runas shim which re-execs the
        real binary via ``sudo -n -u <agent_user>`` (also covering the
        SDK's ``cli_path -v`` version probe). ``BLUE_AGENT_RUN_AS`` /
        ``BLUE_AGENT_CLAUDE_PATH`` travel in the process env, never on
        argv (sudoers pins the inner wrapper+path only)."""
        if self._claude_client_factory is not None:
            return self._claude_client_factory
        run_as = agent_user if self._agent_users else None
        cli_path = (
            self._cli_path_for("claude", run_as) if run_as else None
        )

        def spawn_factory(options):
            from claude_agent_sdk import ClaudeSDKClient

            env = masked_env(dict(options.env or {}))
            # Per-session binding — the SDK merges options.env over
            # os.environ, so the conv id is set here, not inherited.
            if conversation:
                env["BLUE_CONVERSATION_ID"] = conversation
            if run_as:
                options.cli_path = CLAUDE_RUNAS_SHIM
                env["BLUE_AGENT_RUN_AS"] = run_as
                env["BLUE_AGENT_CLAUDE_PATH"] = cli_path
                if os.environ.get("BLUE_AGENT_DOCKER"):
                    env["BLUE_AGENT_DOCKER"] = "1"
            if os.geteuid() == 0:
                # A root broker can spawn claude as uid 0 — dockerized
                # self-user runtimes exec directly (root IS the agent
                # there) and same-user spawns inherit the euid. The
                # CLI refuses bypassPermissions as root unless
                # IS_SANDBOX declares the container/dedicated-user
                # boundary as the sandbox.
                env["IS_SANDBOX"] = "1"
            options.env = env
            if not run_as:
                return ClaudeSDKClient(options)
            # Pipe the CLI's stderr into a tail buffer — sudo denials
            # and auth failures land there; _RunAsClaudeClient appends
            # the tail to connect/query errors.
            tail: "collections.deque[str]" = collections.deque(maxlen=40)
            prior = options.stderr

            def _stderr(line: str) -> None:
                tail.append(line.rstrip())
                if prior is not None:
                    prior(line)

            options.stderr = _stderr
            return _RunAsClaudeClient(ClaudeSDKClient(options), tail)

        return spawn_factory

    def _make_session(
        self,
        agent: str,
        blue_id: str,
        store: JournalStore,
        cwd: str,
        lc: _LifecycleContext | None = None,
    ) -> Any:
        factory = self._factories.get(agent) or self._default_factory(
            agent,
            lc.agent_user.name if lc else None,
            # The conv binding travels in the journal header — a
            # re-attached session lands back on its conversation's
            # spawn env without the caller re-declaring it.
            store.header.get("conversation"),
        )
        adapter = normalize_turn_result
        guard_holder: dict[str, Any] = {}
        adapter = self._with_loop_guard(
            blue_id, store, adapter, guard_holder
        )
        if lc and lc.plan_path:
            adapter = self._with_teardown(blue_id, store, lc, adapter)
        adapter = self._with_process_sweep(blue_id, adapter)
        session = factory(
            blue_id,
            store,
            cwd=cwd,
            permission_timeout=self.permission_timeout,
            event_adapter=adapter,
        )
        # The adapter runs inside the session's emit path — the holder
        # back-reference lets it fan the `loop_guard` frame out to live
        # subscribers, which the store write alone can't reach.
        guard_holder["session"] = session
        return session

    def _with_loop_guard(self, blue_id, store, base, holder):
        """Compose the event adapter so a runaway streak of consecutive
        no-op shell tool calls records a `loop_guard` journal frame and
        schedules a session interrupt — once per turn."""
        guard = LoopGuard(
            max_noops=self._loop_guard_max_noops,
            window_s=self._loop_guard_window_s,
        )

        def adapter(kind: str, data: dict):
            if not self._loop_guard_enabled:
                # Read live so a PUT /config disables in-flight
                # sessions too; reset so re-enabling starts clean.
                guard.reset()
                return base(kind, data)
            hit = guard.observe(kind, data)
            if hit is not None:
                log.warning("loop guard tripped for %s: %s", blue_id, hit)
                seq = store.add_event(blue_id, LOOP_GUARD_EVENT, hit)
                sess = holder.get("session")
                if sess is not None:
                    frame = {
                        "seq": seq,
                        "kind": LOOP_GUARD_EVENT,
                        "data": hit,
                    }
                    for q in getattr(sess, "subscribers", ()):
                        q.put_nowait(frame)
                self._schedule_interrupt(blue_id)
            return base(kind, data)

        return adapter

    def _schedule_interrupt(self, blue_id: str) -> None:
        """Fire-and-forget interrupt — same pattern as
        _schedule_teardown; on an already-terminal session
        broker.interrupt is a harmless no-op."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning(
                "loop guard interrupt skipped for %s: no running loop",
                blue_id,
            )
            return
        task = loop.create_task(self._interrupt_guarded(blue_id))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _interrupt_guarded(self, blue_id: str) -> None:
        try:
            await self.interrupt(blue_id)
        except Exception:
            log.exception("loop guard interrupt failed for %s", blue_id)

    # -- post-turn process sweep ----------------------------------------------------
    def _with_process_sweep(self, blue_id, base):
        """Compose the event adapter so every terminal frame schedules
        the post-turn sweep: after `process_sweep_settle_s` the
        session's backend proc tree is scanned for dev-server-shaped
        leftovers (the turn's `npm run dev` left listening), and — in
        agent-user mode, where the session's uid is a dedicated agent
        account — a per-user scan is queued for when the user goes
        fully idle. Hits journal `leftover_processes` + fan out."""
        def adapter(kind: str, data: dict):
            if kind in _TERMINAL_KINDS:
                self._schedule_post_turn_sweep(blue_id)
            return base(kind, data)

        return adapter

    def _schedule_post_turn_sweep(self, blue_id: str) -> None:
        if not self._process_sweep_enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("process sweep skipped for %s: no running loop",
                        blue_id)
            return
        task = loop.create_task(self._post_turn_sweep(blue_id))
        self._sweep_tasks.add(task)
        task.add_done_callback(self._sweep_tasks.discard)

    @staticmethod
    def _session_root_pid(sess) -> int | None:
        """Backend pid the session's spawned procs hang under — the
        pooled ACP conn for devin/echo, the SDK transport proc for
        claude. None when the backend is detached (lazy attach)."""
        conn = getattr(sess, "conn", None)
        proc = getattr(conn, "proc", None) if conn is not None else None
        if proc is not None and getattr(proc, "returncode", None) is None:
            return proc.pid
        client = getattr(sess, "_client", None)
        transport = getattr(client, "_transport", None) if client else None
        proc = getattr(transport, "_process", None) if transport else None
        return getattr(proc, "pid", None)

    def _conn_pids(self) -> set[int]:
        """Pooled conn procs — the per-user sweep never reports the
        mux plumbing itself (or its own forked children — they die
        with the conn or are exactly the leftovers we DO want)."""
        pids = set()
        for conn in (
            *self._devin_conns.values(),
            *self._opencode_conns.values(),
            *self._echo_conns.values(),
        ):
            proc = getattr(conn, "proc", None)
            if proc is not None and getattr(proc, "returncode", None) is None:
                pids.add(proc.pid)
        return pids

    def _live_root_pids(self) -> set[int]:
        """Backend root procs of live sessions — excluded from the
        per-user scan: a claude transport proc can itself hold a port
        (MCP servers hang off it too, but those die into the dev
        tree)... actually MCP procs are children, this only covers
        the roots (conn pids live in _conn_pids)."""
        pids = set()
        for entry in self._entries.values():
            pid = self._session_root_pid(entry.session)
            if pid is not None:
                pids.add(pid)
        return pids

    def _user_idle(self, user: str, exclude: str) -> bool:
        """True when no OTHER live entry for `user` is busy — a turn
        in flight or a pending permission request blocks the per-user
        sweep (live entries only; journal-only sessions don't)."""
        for bid, entry in self._entries.items():
            if bid == exclude:
                continue
            if entry.store.header.get("agent_user") != user:
                continue
            sess = entry.session
            if getattr(sess, "status", None) == "running":
                return False
            if getattr(sess, "_pending", None):
                return False
        return True

    async def _post_turn_sweep(self, blue_id: str) -> None:
        try:
            await asyncio.sleep(self._process_sweep_settle_s)
            # Read live — a PUT /config during the settle disables
            # pending sweeps too.
            if not self._process_sweep_enabled:
                return
            entry = self._entries.get(blue_id)
            if entry is None:
                return
            sess = entry.session
            if getattr(sess, "status", None) == "running":
                # A new turn started while we settled — its own
                # terminal frame schedules the next sweep.
                return
            root = self._session_root_pid(sess)
            leftovers = []
            if root is not None:
                leftovers = await asyncio.to_thread(
                    proc_sweep.sweep_tree,
                    root,
                    ignore_patterns=self._process_sweep_ignore,
                )
            agent_user = entry.store.header.get("agent_user")
            if leftovers:
                self._journal_leftovers(
                    entry, scope="agent",
                    agent_user=agent_user, processes=leftovers,
                )
            # Per-user sweep only makes sense when the uid is a
            # dedicated agent account — in host-single the broker uid
            # is the human's own and a uid-wide dev-server scan would
            # flag the user's intentional dev servers.
            if agent_user and self._user_idle(agent_user, exclude=blue_id):
                self._schedule_user_sweep(agent_user, blue_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("post-turn process sweep failed for %s", blue_id)

    def _schedule_user_sweep(self, user: str, blue_id: str) -> None:
        # One pending sweep per user — once per idle transition; the
        # pending task re-checks _user_idle after its delay, so a
        # turn landing meanwhile aborts it.
        if user in self._user_sweep_tasks:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._user_sweep(user, blue_id))
        self._user_sweep_tasks[user] = task
        self._sweep_tasks.add(task)
        task.add_done_callback(self._sweep_tasks.discard)

    async def _user_sweep(self, user: str, blue_id: str) -> None:
        try:
            await asyncio.sleep(self._process_sweep_user_delay_s)
            if not self._process_sweep_enabled:
                return
            if not self._user_idle(user, exclude=blue_id):
                return
            entry = self._entries.get(blue_id)
            if entry is None:
                return
            # Exclude pooled conns + live backend roots — the scan
            # covers leftovers that escaped the tree (setsid/
            # double-fork), not plumbing still serving live sessions.
            exclude = self._conn_pids() | self._live_root_pids()
            leftovers = await asyncio.to_thread(
                proc_sweep.sweep_user,
                user,
                exclude_pids=exclude,
                ignore_patterns=self._process_sweep_ignore,
            )
            if leftovers:
                self._journal_leftovers(
                    entry, scope="user",
                    agent_user=user, processes=leftovers,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("per-user process sweep failed for %s", user)
        finally:
            self._user_sweep_tasks.pop(user, None)

    def _journal_leftovers(
        self, entry: _Entry, *, scope: str,
        agent_user: str | None, processes: list[dict],
    ) -> None:
        """The durable `leftover_processes` journal record + live
        fanout — same store-then-subscribers path as loop_guard."""
        data = {
            "scope": scope,
            "agent_user": agent_user,
            "processes": [
                {k: p[k] for k in
                 ("pid", "ppid", "user", "start", "kind", "ports", "cmd")}
                for p in processes
            ],
        }
        try:
            seq = entry.store.add_event(
                entry.blue_id, LEFTOVER_PROCESSES_EVENT, data
            )
        except OSError:
            return  # journal deleted underneath us
        frame = {
            "seq": seq,
            "ts": time.time(),
            "kind": LEFTOVER_PROCESSES_EVENT,
            "data": data,
        }
        for q in getattr(entry.session, "subscribers", ()):
            q.put_nowait(frame)
        log.info(
            "%s process sweep for %s found %d leftover(s)",
            scope, entry.blue_id, len(processes),
        )

    # -- lifecycle scripts ---------------------------------------------------------
    def _with_teardown(self, blue_id, store, lc, base):
        """Compose the event adapter so terminal turn events schedule
        `teardown_plan` (fire-and-forget; result lands in the journal
        as a `lifecycle` event)."""

        def adapter(kind: str, data: dict):
            if kind in _TERMINAL_KINDS:
                self._schedule_teardown(blue_id, store, lc)
            return base(kind, data)

        return adapter

    def _schedule_teardown(self, blue_id, store, lc) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("teardown_plan skipped for %s: no running loop", blue_id)
            return
        task = loop.create_task(self._run_teardown(blue_id, store, lc))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _run_teardown(self, blue_id, store, lc) -> None:
        assert self._lifecycle is not None
        env = self._script_env(lc, step="teardown_plan")
        env.update(self._plan_env(lc))
        env["BLUE_ID"] = blue_id
        try:
            result = await self._lifecycle.run(
                "teardown_plan", env, scripts=self._effective_scripts(lc)
            )
        except LifecycleError as e:
            result = {
                "step": "teardown_plan",
                "error": str(e),
                **e.details,
            }
            log.warning("teardown_plan failed for %s: %s", blue_id, e)
        store.add_event(
            blue_id, LIFECYCLE_EVENT, {"phase": "teardown", **result}
        )

    # -- agent-user resolution -------------------------------------------------------
    def _project_dir(self, user: AgentUser, project: AgentProject) -> Path:
        home = agent_home(user.name)
        if not home:
            raise BlueError(f"cannot resolve home for agent user {user.name!r}")
        return projects_root(user, home) / project.name

    async def _resolve_lifecycle(self, agent: str, cwd: str) -> _LifecycleContext | None:
        """cwd -> (agent_user, project) longest-prefix match. Returns
        None in legacy mode (no agent_users configured); raises
        BlueError when configured but cwd matches no project — the
        hard containment guardrail. Backend-agnostic: devin and claude
        share the lifecycle (provisioning, checkout gate, worktrees)."""
        if not self._agent_users:
            return None
        cwd_path = Path(cwd)
        best: _LifecycleContext | None = None
        for user in self._agent_users.users.values():
            home = agent_home(user.name)
            if not home:
                continue
            root = projects_root(user, home)
            for project in user.projects.values():
                pdir = Path(os.path.realpath(root / project.name))
                if cwd_path == pdir or pdir in cwd_path.parents:
                    if best is None or len(pdir.parts) > len(best.project_dir.parts):
                        best = _LifecycleContext(
                            user, project, pdir, cwd=cwd
                        )
        if best is None:
            best = await self._resolve_worktree_lifecycle(cwd_path)
        if best is None:
            raise BlueError(
                f"cwd {cwd} is not inside any configured agent project"
            )
        best.agent = agent
        return best

    async def _resolve_worktree_lifecycle(
        self, cwd_path: Path
    ) -> _LifecycleContext | None:
        """A `<root>/<project>-<int>` dir VERIFIED via `git worktree
        list` of the declared project — never naming alone (declared
        names may legitimately end in -N, e.g. `myproject-beta`)."""
        cfg = self._agent_users
        cwd_real = Path(os.path.realpath(cwd_path))
        for user in cfg.users.values():
            home = agent_home(user.name)
            if not home:
                continue
            root = Path(os.path.realpath(projects_root(user, home)))
            try:
                rel = cwd_real.relative_to(root)
            except ValueError:
                continue
            if not rel.parts:
                continue
            base, sep, n = rel.parts[0].rpartition("-")
            if not sep or not n.isdigit() or not base:
                continue
            project = user.projects.get(base)
            if project is None:
                continue
            cand = root / rel.parts[0]
            pdir = Path(os.path.realpath(root / project.name))
            if Path(os.path.realpath(cand)) in await self._worktree_list(pdir):
                return _LifecycleContext(
                    user, project, pdir, cwd=str(cwd_path),
                    checkout_dir=cand,
                )
        return None

    # -- worktree allocation (worktree="auto") -------------------------------

    async def _worktree_list(self, main: Path) -> list[Path]:
        """Verified worktree dirs of the repo checked out at ``main``."""
        rc, out, _ = await self._git(
            main, "worktree", "list", "--porcelain"
        )
        if rc != 0:
            return []
        return [
            Path(os.path.realpath(line.split(" ", 1)[1]))
            for line in out.decode(errors="replace").splitlines()
            if line.startswith("worktree ")
        ]

    def _declared_project_dirs(self) -> set[str]:
        """realpaths of every configured project dir (all users)."""
        out: set[str] = set()
        cfg = self._agent_users
        if not cfg:
            return out
        for user in cfg.users.values():
            home = agent_home(user.name)
            if not home:
                continue
            root = projects_root(user, home)
            for project in user.projects.values():
                out.add(os.path.realpath(root / project.name))
        return out

    async def _checkout_busy(self, d: Path) -> bool:
        """Provably-live sessions only on this checkout: a live entry
        running/pending, or a journal-derived running /
        waiting_permission state. `unknown`/`interrupted` journals do
        NOT count (a create that crashed before its first event must
        not wedge the checkout)."""
        target = os.path.realpath(d)
        for e in self._entries.values():
            try:
                if os.path.realpath(e.cwd) != target:
                    continue
            except OSError:
                continue
            sess = e.session
            if (
                getattr(sess, "status", None) == "running"
                or getattr(sess, "_pending", None)
            ):
                return True
        for h in list_journals(d):
            if h.get("state") in ("running", "waiting_permission"):
                return True
        return False

    async def _resolve_worktree_base(self, lc: _LifecycleContext) -> str:
        """Base ref for `git worktree add --detach` — mirrors
        setup_plan.sh's base resolution so the worktree is born near
        its target branch."""
        d = lc.project_dir
        src, is_local = self._repo_source(lc.project)
        if lc.branch_fetch is not False and not (
            is_local and lc.branch_mode == "new"
        ):
            # `new` on a local-path source fetches from the source
            # itself inside _resolve_local_source_base — origin is the
            # source's upstream there, not the sync reference.
            await self._git(d, "fetch", "--quiet", "origin")  # best-effort
        if lc.branch_mode == "current":
            rc, out, err = await self._git(d, "rev-parse", "HEAD")
            if rc != 0:
                raise BlueError(
                    f"cannot resolve HEAD on {d}: {err.strip()[-200:]}"
                )
            return out.decode(errors="replace").strip()
        if lc.branch_mode == "from":
            base = lc.branch_base or ""
            if base in ("", "current", "HEAD"):
                return "HEAD"
            # Exact local/remote-tracking names first, then the
            # namespaced store form <agent_user>/<base> — publishes
            # write there, so "continue this finished branch"
            # resolves (mirrors setup_plan.sh's from resolution).
            tried = [
                f"refs/heads/{base}",
                f"refs/remotes/origin/{base}",
            ]
            if lc.agent_user.name:
                tried.append(
                    f"refs/remotes/origin/{lc.agent_user.name}/{base}"
                )
            for ref in tried:
                if await self._ref_exists(d, ref):
                    for pfx in ("refs/heads/", "refs/remotes/"):
                        if ref.startswith(pfx):
                            return ref[len(pfx):]
            raise BlueError(
                f"unknown base ref {base!r} "
                f"(tried: {', '.join(tried)})"
            )
        if is_local:
            return await self._resolve_local_source_base(lc, src)
        # new (remote/URL source) — repo default branch AS SEEN ON
        # THE REMOTE (origin/HEAD -> origin/main -> origin/master). A
        # local default branch strictly ahead of the remote is pushed
        # first so the worktree
        # (and the plan branch setup_plan creates) starts from the
        # newest shared state; a rejected push or a divergence aborts
        # the dispatch — mirrors setup_plan.sh's `new` resolution.
        name = ""
        rc, out, _ = await self._git(
            d, "symbolic-ref", "--quiet", "--short",
            "refs/remotes/origin/HEAD",
        )
        if rc == 0:
            name = out.decode(errors="replace").strip().split("/", 1)[-1]
        if not name:
            for b in ("main", "master"):
                for ref in (f"refs/remotes/origin/{b}", f"refs/heads/{b}"):
                    rc, _, _ = await self._git(
                        d, "rev-parse", "--verify", "--quiet", ref,
                    )
                    if rc == 0:
                        name = b
                        break
                if name:
                    break
        if not name:
            return "HEAD"

        async def _ref_exists(ref: str) -> bool:
            rc, _, _ = await self._git(
                d, "rev-parse", "--verify", "--quiet", ref,
            )
            return rc == 0

        have_local = await _ref_exists(f"refs/heads/{name}")
        have_remote = await _ref_exists(f"refs/remotes/origin/{name}")

        push_local = have_local and not have_remote
        if have_local and have_remote:
            rc, out, _ = await self._git(
                d, "rev-list", "--left-right", "--count",
                f"{name}...origin/{name}",
            )
            ahead = behind = 0
            if rc == 0:
                parts = out.decode(errors="replace").split()
                if len(parts) >= 2:
                    ahead, behind = int(parts[0]), int(parts[1])
            if ahead and behind:
                raise BlueError(
                    f"'{name}' and origin/{name} have diverged "
                    f"({ahead} ahead, {behind} behind) — merge or "
                    f"rebase '{name}' with origin before dispatching"
                )
            elif ahead:
                push_local = True

        if push_local:
            rc, _, _ = await self._git(d, "remote", "get-url", "origin")
            if rc == 0:
                # GIT_TERMINAL_PROMPT=0 — a credential prompt would hang
                # the dispatch loop; fail into the warning path instead.
                rc, _, err = await self._git(
                    d, "push", "--quiet", "origin",
                    f"refs/heads/{name}:refs/heads/{name}",
                    _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                )
                if rc == 0:
                    have_remote = True
                    log.info("pushed local %s -> origin/%s", name, name)
                else:
                    raise BlueError(
                        f"local '{name}' is ahead of the remote but "
                        f"push failed ({err.strip()[-200:]}) — sync "
                        f"'{name}' with origin before dispatching"
                    )

        if have_remote:
            return f"origin/{name}"
        return name if have_local else "HEAD"

    async def _resolve_local_source_base(
        self, lc: _LifecycleContext, src: str
    ) -> str:
        """`new` base when `repo:` is a local path — the source's own
        default-branch tip, mirrored into ``refs/blue-agent/source/*``
        (the bookkeeping namespace repo_status/repo_sync already
        read). origin is never the reference here: setup_project
        rewrote it to the source's upstream, which repo_sync merges
        may leave behind. Failures ABORT the dispatch — silently
        falling back to origin would branch off stale state."""
        d = lc.project_dir
        if not Path(src).exists():
            raise BlueError(
                f"local repo source {src} does not exist — fix the "
                "project's repo: setting before dispatching"
            )
        rc, _, err = await self._git(
            Path(src), "rev-parse", "--git-dir"
        )
        if rc != 0:
            raise BlueError(
                f"local repo source {src} is not a git repo: "
                f"{err.strip()[-200:]}"
            )
        if lc.branch_fetch is not False and not (
            await self._fetch_source_refs(d, src)
        ):
            raise BlueError(
                f"cannot fetch local source repo {src} into {d} — "
                "refusing to base the dispatch on stale refs"
            )
        src_ref = await self._source_default_ref(src, True)
        if not src_ref:
            raise BlueError(
                f"local source repo {src} has no commits yet "
                "(unborn HEAD) — nothing to base the dispatch on"
            )
        if _is_sha(src_ref):
            # Source on a detached HEAD — fetch the tip itself.
            if lc.branch_fetch is not False:
                rc, _, err = await self._git(
                    d,
                    "fetch",
                    "--quiet",
                    src,
                    "HEAD",
                    _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                )
                if rc != 0:
                    raise BlueError(
                        f"cannot fetch {src} HEAD into {d}: "
                        f"{err.strip()[-200:]}"
                    )
                return "FETCH_HEAD"
            return "HEAD"
        track = f"{_SOURCE_TRACK}/{src_ref}"
        if await self._ref_exists(d, track):
            return track
        # fetch disabled (or a ref the mirror does not carry) — the
        # clone's same-named branch is the last-resort base, then
        # HEAD, mirroring the remote path's fallbacks.
        if await self._ref_exists(d, f"refs/heads/{src_ref}"):
            log.info(
                "no source mirror for %s — basing on local %s",
                src_ref,
                src_ref,
            )
            return src_ref
        if lc.branch_fetch is not False:
            raise BlueError(
                f"local source {src} ref {src_ref!r} did not mirror "
                f"into {track} of {d}"
            )
        return "HEAD"

    async def _create_worktree(self, lc: _LifecycleContext, cand: Path) -> None:
        """`git worktree add --detach <cand> <base>` off the main
        checkout + the group-perm fixups setup_project.sh applies
        (skipped for the break-glass self-user)."""
        base = await self._resolve_worktree_base(lc)
        rc, _, err = await self._git(
            lc.project_dir, "worktree", "add", "--detach", str(cand), base
        )
        if rc != 0:
            raise BlueError(
                f"git worktree add {cand} @ {base} failed: "
                f"{err.strip()[-300:]}"
            )
        # `worktree add` and the fetch inside _resolve_worktree_base
        # wrote the parent's gitdir/shared store as the caller —
        # re-assert before the agent lands (self-gating on self-user).
        await self._repo_perms(
            lc.project_dir,
            lc.agent_user.name,
            worktree=lc.project.kind != KIND_SECRETARY_HOME,
        )
        try:
            me = pwd.getpwuid(os.getuid()).pw_name
        except (KeyError, OSError):
            me = ""
        if lc.agent_user.name != me and not _docker_root_self():
            await self._worktree_perms(cand)
        log.info(
            "worktree created: %s @ %s (project %s)",
            cand, base, lc.project.name,
        )

    async def _worktree_perms(self, cand: Path) -> None:
        """Mirror setup_project.sh: regroup the worktree's admin gitdir
        and chgrp/chmod/setgid orchestrator-owned files so the agent
        user can write both. Mode literals track scripts/lib_perms.sh
        (PERM_FIX_ALL / PERM_FIX_DIRS)."""
        group = os.environ.get("AGENT_GROUP", _AGENT_GROUP)
        try:
            grp.getgrnam(group)
        except KeyError:
            log.warning(
                "group %r missing — skipping worktree perm fixups", group
            )
            return
        rc, out, err = await self._git(
            cand, "rev-parse", "--absolute-git-dir"
        )
        if rc != 0:
            raise BlueError(
                f"worktree gitdir probe failed on {cand}: "
                f"{err.strip()[-200:]}"
            )
        gitdir = out.decode(errors="replace").strip()
        try:
            me = pwd.getpwuid(os.getuid()).pw_name
        except (KeyError, OSError):
            me = "-"
        cmds = [
            ["chgrp", "-R", group, gitdir],
            ["chmod", "-R", "g+rwX", gitdir],
            ["find", gitdir, "-type", "d", "-exec", "chmod", "g+s", "{}", "+"],
            ["find", str(cand), "!", "-type", "l", "-user", me,
             "-exec", "chgrp", group, "{}", "+"],
            ["find", str(cand), "!", "-type", "l", "-user", me,
             "-exec", "chmod", "g+rwX", "{}", "+"],
            ["find", str(cand), "-type", "d", "-user", me,
             "-exec", "chmod", "g+s", "{}", "+"],
        ]
        for cmd in cmds:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise BlueError(
                    f"worktree perm fixup failed on {cand}: "
                    f"{' '.join(cmd)}: {err.decode()[-200:]}"
                )

    async def _ensure_safe_directories(
        self, agent_user: str, *dirs: "Path | None"
    ) -> dict[str, Any] | None:
        """Register checkout dirs as git safe.directory for the agent
        user (deduped per process; never raises). Returns None when
        everything was already done, else the registration result."""
        todo = [
            str(d) for d in dict.fromkeys(dirs)
            if d is not None
            and (agent_user, str(d)) not in self._safe_dirs_done
        ]
        if not todo:
            return None
        res = await register_safe_directories(agent_user, todo)
        status, entries = res["status"], set(res.get("paths") or [])
        if status == "failed":
            log.warning(
                "%s for %s failed: %s", SAFE_DIR_STEP, agent_user,
                res.get("reason"),
            )
        for d in todo:
            if status == "registered":
                done = "*" in entries or os.path.realpath(d) in entries
            elif status == "skipped":
                # Policy skips (off / self-user) stick; a dir that
                # doesn't exist yet is retried on the next dispatch.
                done = os.path.isdir(d)
            else:
                done = False
            if done:
                self._safe_dirs_done.add((agent_user, d))
        return res

    async def _select_checkout(self, lc: _LifecycleContext) -> None:
        """`worktree="auto"` allocation — runs under ``self._lock``.
        Picks the first non-busy checkout: the main project dir when
        free, else the lowest `-N` sibling (created when absent, reused
        when it's a verified worktree of this repo, skipped over when
        the name collides with something else)."""
        if not await self._checkout_busy(lc.project_dir):
            lc.checkout_dir = lc.project_dir
            return
        root = lc.project_dir.parent
        n = 1
        while True:
            cand = root / f"{lc.project.name}-{n}"
            if not cand.exists():
                await self._create_worktree(lc, cand)
                lc.checkout_dir = cand
                break
            if Path(os.path.realpath(cand)) in await self._worktree_list(
                lc.project_dir
            ):
                if not await self._checkout_busy(cand):
                    lc.checkout_dir = cand
                    break
            n += 1
        # `current` on a non-main checkout means "main's commit + a
        # plan branch" — git forbids checking out main's branch
        # elsewhere, and a stale worktree branch is never the intent.
        # Remap to `from` + main's HEAD sha (setup_plan reuses the
        # existing path, incl. the branch_in_other_worktree guard).
        if (
            lc.checkout_dir != lc.project_dir
            and lc.branch_mode == "current"
        ):
            rc, out, err = await self._git(
                lc.project_dir, "rev-parse", "HEAD"
            )
            if rc != 0:
                raise BlueError(
                    f"cannot resolve HEAD on {lc.project_dir}: "
                    f"{err.strip()[-200:]}"
                )
            lc.branch_mode = "from"
            lc.branch_base = out.decode(errors="replace").strip()

    def _shared_source(self, lc: _LifecycleContext) -> tuple[str, str]:
        """Sibling project sharing the same repo source (worktree case)
        -> (project_name, project_dir); ("", "") when none."""
        for name in sorted(lc.agent_user.projects):
            if name == lc.project.name:
                continue
            sibling = lc.agent_user.projects[name]
            if sibling.repo and sibling.repo == lc.project.repo:
                try:
                    return name, str(self._project_dir(lc.agent_user, sibling))
                except BlueError:
                    continue
        return "", ""

    def _script_env(
        self, lc: _LifecycleContext, *, step: str
    ) -> dict[str, str]:
        """Env contract shared by all lifecycle scripts (see plan §6.2)."""
        env = {
            "AGENT_USER": lc.agent_user.name,
            "AGENT_HOME": lc.agent_home,
            "PROJECT_NAME": lc.project.name,
            "PROJECT_PATH": str(lc.project_dir),
            "PROJECT_KIND": lc.project.kind or "",
            "REPO_SOURCE": lc.project.repo,
        }
        if step == "setup_user":
            # Generic backend contract: the script checks the binary +
            # auth for AGENT_BACKEND via AGENT_CLI_PATH; DEVIN_PATH /
            # CLAUDE_PATH / OPENCODE_PATH expose all resolved paths for
            # scripts that provision per-backend tooling.
            env["AGENT_BACKEND"] = lc.agent
            env["AGENT_CLI_PATH"] = self._cli_path_for(
                lc.agent, lc.agent_user.name
            )
            env["DEVIN_PATH"] = self._devin_path_for(lc.agent_user.name)
            env["CLAUDE_PATH"] = self._cli_path_for(
                "claude", lc.agent_user.name
            )
            env["OPENCODE_PATH"] = self._cli_path_for(
                "opencode", lc.agent_user.name
            )
            env["EXTRA_TOOLS"] = ""
        elif step == "setup_project":
            shared_name, shared_path = self._shared_source(lc)
            env["SHARED_SOURCE_PROJECT"] = shared_name
            env["SHARED_SOURCE_PATH"] = shared_path
            env["BRANCH"] = (
                slugify(Path(lc.plan_path).stem)
                if lc.plan_path
                else (lc.project.branch or "")
            )
        elif step in ("setup_plan", "teardown_plan"):
            # Plan steps run inside the CHOSEN checkout — a worktree
            # dispatch targets <project>-N, not the main dir.
            env["PROJECT_PATH"] = str(lc.checkout_dir)
            env.update(self._plan_env(lc))
        return env

    @staticmethod
    def _plan_env(lc: _LifecycleContext) -> dict[str, str]:
        if not lc.plan_path:
            return {}
        p = Path(lc.plan_path).expanduser()
        if not p.is_absolute():
            p = Path(lc.cwd) / p
        env = {
            "PLAN_PATH": str(p.resolve() if p.exists() else p),
            "PLAN_NAME": p.name,
            "BRANCH": slugify(p.stem),
            # Branch-mode contract consumed by setup_plan.sh — BRANCH
            # stays the plan-derived slug for backward compat.
            "BRANCH_MODE": lc.branch_mode or "new",
            "BRANCH_BASE": lc.branch_base or "",
            "BRANCH_NAME": lc.branch_name or "",
            "BRANCH_FETCH": "0" if lc.branch_fetch is False else "1",
        }
        if lc.plan_content is not None:
            # The plan text travels in-band — setup_plan writes it
            # when PLAN_PATH isn't readable (docker runtimes).
            env["PLAN_CONTENT"] = lc.plan_content
        return env

    def _effective_scripts(self, lc: _LifecycleContext) -> LifecycleScripts:
        """Merged lifecycle view for this session — per-key override
        resolution ``project > user > config``."""
        base = self._agent_users.scripts if self._agent_users else None
        return merge_scripts(
            base, lc.agent_user.setup_scripts, lc.project.setup_scripts
        )

    async def _run_setup(
        self, lc: _LifecycleContext
    ) -> list[dict[str, Any]]:
        """Lazy provisioning: setup_user once per agent user, then
        setup_project once per project, then setup_plan per plan.
        All idempotent; failures raise (fail closed)."""
        assert self._lifecycle is not None
        scripts = self._effective_scripts(lc)
        results: list[dict[str, Any]] = []
        user_name = lc.agent_user.name
        user_key = (lc.agent, user_name)
        if user_key not in self._setup_users_done:
            results.append(
                await self._lifecycle.run("setup_user", self._script_env(lc, step="setup_user"), scripts=scripts)
            )
            self._setup_users_done.add(user_key)
        key = (user_name, lc.project.name)
        if key not in self._setup_projects_done:
            results.append(
                await self._lifecycle.run("setup_project", self._script_env(lc, step="setup_project"), scripts=scripts)
            )
            self._setup_projects_done.add(key)
        # worktree="auto": pick/create the checkout AFTER the main one
        # is provisioned (`git worktree add` needs its .git).
        if lc.worktree:
            async with self._lock:
                await self._select_checkout(lc)
        # The agent runs git in orchestrator-owned checkouts — register
        # them as safe.directory (as the agent) before it ever starts.
        res = await self._ensure_safe_directories(
            user_name, lc.project_dir, lc.checkout_dir
        )
        if res is not None:
            if res["status"] == "registered":
                results.append(res)
            elif res["status"] == "failed":
                lc.setup_warnings.append(
                    "git safe.directory not registered for "
                    f"{user_name}: {res['reason']} — git will report "
                    "'dubious ownership' in this checkout"
                )
        await self._checkout_gate(lc)
        if lc.plan_path:
            results.append(
                await self._lifecycle.run("setup_plan", self._script_env(lc, step="setup_plan"), scripts=scripts)
            )
        return results

    # -- clean-checkout gate -----------------------------------------------------
    # A session must never start on a dirty project checkout without the
    # caller's explicit say-so. The probe runs on EVERY create_session
    # (not deduped like the scripts) and covers prompt-only sessions
    # too; the remedy is applied broker-side so custom lifecycle
    # scripts can't bypass the policy.

    @staticmethod
    async def _git(cwd: Path, *args: str, _env=None):
        """Run `git -C <cwd> <args>`; returns (rc, stdout_bytes, stderr)."""
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(cwd), *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_env,
        )
        out, err = await proc.communicate()
        return proc.returncode, out, err.decode(errors="replace")

    @staticmethod
    def _contract_path(path: str, xy: str = "") -> bool:
        """True when a repo-relative path lives under a contract dir
        (root-level `.plans/`, `.plans-history/` or `.blue_agent/`), or
        is an untracked (``xy == "??"``) file in the legacy `plans/`."""
        top = path.split("/", 1)[0]
        if top in _CONTRACT_DIRS:
            return True
        return xy == "??" and top == _LEGACY_PLANS_DIR

    async def _checkout_probe(self, project_dir: Path) -> dict | None:
        """Git state of the project checkout.

        Returns None when there is nothing to check (no `.git`, not a
        repo, git failure) — the lifecycle scripts then report the real
        error. Otherwise ``{"dirty", "files", "bytes", "large",
        "branch"}``; ``bytes`` is the uncommitted *diff* size: `git
        diff <base>` output bytes + untracked file sizes + sizes of
        newly-staged binaries (editing a large file counts only the
        diff, never the file's full size).
        """
        if not (project_dir / ".git").exists():
            return None
        rc, _, _ = await self._git(project_dir, "rev-parse", "--verify", "--quiet", "HEAD")
        base = "HEAD" if rc == 0 else _GIT_EMPTY_TREE
        # Optional locks off — a status probe must stay read-only:
        # git's opportunistic index refresh would rewrite .git/index
        # under the caller's umask, and a group-umask-less index is
        # itself the drift the shared-perm model reports/repairs.
        rc, out, _ = await self._git(
            project_dir, "status", "--porcelain", "-uall",
            _env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
        if rc != 0:
            return None
        entries: list[tuple[str, str]] = []
        for line in out.decode(errors="replace").splitlines():
            if len(line) < 4:
                continue
            path = line[3:]
            if " -> " in path:  # rename: keep the destination
                path = path.split(" -> ", 1)[1]
            path = path.strip().strip('"')
            if not path or self._contract_path(path, line[:2]):
                continue
            entries.append((line[:2], path))
        branch = await self._current_branch(project_dir)
        if not entries:
            return {
                "dirty": False, "files": 0, "bytes": 0,
                "large": False, "branch": branch,
            }
        dirty_bytes = 0
        tracked_dirty = False
        added_paths: set[str] = set()
        for xy, path in entries:
            if xy == "??":
                try:
                    dirty_bytes += (project_dir / path).stat().st_size
                except OSError:
                    pass
            else:
                tracked_dirty = True
                if "A" in xy:
                    added_paths.add(path)
        if tracked_dirty:
            diff_bytes, bin_paths = await self._diff_stats(project_dir, base)
            dirty_bytes += diff_bytes
            # Newly-staged binaries: their diff is a stub, but the
            # uncommitted content is the whole file — count it like an
            # untracked file. Modified binaries keep the diff-size rule
            # (editing a large file does not fire the warning).
            for path in added_paths & set(bin_paths):
                try:
                    dirty_bytes += (project_dir / path).stat().st_size
                except OSError:
                    pass
        return {
            "dirty": True,
            "files": len(entries),
            "bytes": dirty_bytes,
            "large": dirty_bytes > _DIRTY_WARN_BYTES,
            "branch": branch,
        }

    async def _diff_stats(self, project_dir: Path, base: str):
        """(text-diff bytes, binary paths) for worktree-vs-base."""
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(project_dir), "diff", base,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        total = 0
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
        await proc.wait()
        _, out, _ = await self._git(
            project_dir, "diff", base, "--numstat"
        )
        bin_paths = []
        for line in out.decode(errors="replace").splitlines():
            fields = line.split("\t")
            if len(fields) >= 3 and fields[0] == "-" and fields[1] == "-":
                path = fields[2]
                if " => " in path:
                    path = path.split(" => ", 1)[1]
                path = path.strip().strip('"').strip("{}")
                if path:
                    bin_paths.append(path)
        return total, bin_paths

    def _pre_setup_branch_name(self, lc: _LifecycleContext) -> str:
        """`<slug-de-la-nueva-branch>--pre-setup` — mirrors the script's
        target resolution: explicit name > plan slug > current branch >
        project name."""
        name = lc.branch_name or ""
        if not name and lc.plan_path:
            name = slugify(Path(lc.plan_path).stem)
        if not name:
            name = lc.project.name
        return slugify(name)[:60].strip("-") + "--pre-setup"

    async def _snapshot_dirty(
        self, d: Path, target: str, message: str
    ) -> None:
        """Commit the checkout's dirty state onto ``target`` and
        return to the original ref — the shelve-style snapshot shared
        by the ``preserve`` remedy and ``repo_archive_dirty``. An
        existing ``target`` stacks the new snapshot on top."""
        rc, out, _ = await self._git(
            d, "rev-parse", "--abbrev-ref", "HEAD"
        )
        orig_ref = out.decode(errors="replace").strip() if rc == 0 else ""
        detached = not orig_ref or orig_ref == "HEAD"
        rc, out, _ = await self._git(d, "rev-parse", "HEAD")
        orig_sha = out.decode(errors="replace").strip() if rc == 0 else ""

        async def checked(*args: str) -> None:
            rc, _, err = await self._git(d, *args)
            if rc != 0:
                raise BlueError(
                    f"dirty snapshot {target!r} on {d} failed: "
                    f"git {' '.join(args)} rc={rc}: {err.strip()[-300:]}"
                )

        rc, _, _ = await self._git(
            d, "rev-parse", "--verify", "--quiet",
            f"refs/heads/{target}",
        )
        if rc == 0:
            await checked("checkout", target)  # stack snapshots
        else:
            await checked("checkout", "-b", target)
        # Legacy plans/ stays out of the snapshot only when git
        # tracks nothing there (a project-owned plans/ is real work).
        rc, out, _ = await self._git(
            d, "ls-files", "--", _LEGACY_PLANS_DIR
        )
        skip = list(_CONTRACT_DIRS)
        if rc == 0 and not out.strip():
            skip.append(_LEGACY_PLANS_DIR)
        await checked(
            "add", "-A", "--", ".",
            *(f":(exclude){p}" for p in skip),
        )
        await checked("commit", "--allow-empty", "-m", message)
        if detached:
            await checked("checkout", "--detach", orig_sha)
        else:
            await checked("checkout", orig_ref)

    async def _apply_checkout_remedy(
        self, lc: _LifecycleContext, probe: dict
    ) -> None:
        """Execute the user-chosen dirty-checkout remedy, broker-side:
        ``wipe`` = reset --hard + clean (contract dirs excluded, no
        ``-x`` so ignored files survive); ``preserve`` = WIP commit on
        ``<target>--pre-setup`` then back to the original ref."""
        d = lc.checkout_dir

        async def checked(*args: str) -> None:
            rc, _, err = await self._git(d, *args)
            if rc != 0:
                raise BlueError(
                    f"pre_setup {lc.pre_setup} failed on {d}: "
                    f"git {' '.join(args)} rc={rc}: {err.strip()[-300:]}"
                )

        if lc.pre_setup == "wipe":
            rc, out, _ = await self._git(
                d, "rev-parse", "--abbrev-ref", "HEAD"
            )
            orig_ref = out.decode(errors="replace").strip() if rc == 0 else ""
            if not orig_ref or orig_ref == "HEAD":
                # Unborn HEAD: clear the index instead of reset --hard.
                await checked("read-tree", "--empty")
            else:
                await checked("reset", "--hard", "HEAD")
            await checked(
                "clean", "-fd",
                *(
                    a for d in (*_CONTRACT_DIRS, _LEGACY_PLANS_DIR)
                    for a in ("-e", f"/{d}/")
                ),
            )
        else:  # preserve
            await self._snapshot_dirty(
                d,
                self._pre_setup_branch_name(lc),
                "pre-setup snapshot",
            )
        log.info(
            "pre_setup=%s applied on %s (was %d file(s), %d bytes)",
            lc.pre_setup, d, probe["files"], probe["bytes"],
        )
        # The remedy rewrote worktree + .git files as the caller —
        # re-assert group perms even when no later lifecycle step
        # will (prompt-only sessions run no setup_plan).
        await self._repo_perms(
            d,
            lc.agent_user.name,
            worktree=lc.project.kind != KIND_SECRETARY_HOME,
        )

    async def _checkout_gate(self, lc: _LifecycleContext) -> None:
        """Block/warn/remedy a dirty project checkout before setup
        scripts run. `current` mode (and prompt-only sessions, which
        perform no branch switch) only warn; branch-touching modes
        require clean or an explicit ``pre_setup`` remedy.

        ``kind: secretary-home`` projects are live workspaces — dirty
        by design — so the gate never probes them."""
        if lc.project.kind == KIND_SECRETARY_HOME:
            return
        probe = await self._checkout_probe(lc.checkout_dir)
        if not probe or not probe["dirty"]:
            return
        # An explicit remedy always wins — even under `current` mode,
        # where a dirty tree otherwise only warns.
        if lc.pre_setup:
            await self._apply_checkout_remedy(lc, probe)
            after = await self._checkout_probe(lc.checkout_dir)
            if after and after["dirty"]:
                raise BlueError(
                    f"pre_setup {lc.pre_setup} left {lc.checkout_dir} "
                    "dirty — refusing to continue"
                )
            return
        mode = lc.branch_mode if lc.plan_path else "current"
        if mode == "current":
            size = f"{probe['bytes'] / 1048576:.1f} MiB"
            lc.setup_warnings.append(
                f"project checkout has {probe['files']} uncommitted "
                f"file(s) (~{size}"
                + (", large" if probe["large"] else "")
                + ") — no branch switch performed"
            )
            return
        raise DirtyCheckoutError(
            {
                "code": "dirty_checkout",
                "project": lc.project.name,
                "branch": probe["branch"] or "HEAD",
                "files": probe["files"],
                "bytes": probe["bytes"],
                "large": probe["large"],
                "pre_setup_branch": self._pre_setup_branch_name(lc),
                "options": list(_PRE_SETUP_REMEDIES),
            }
        )

    # -- backend readiness (spawn/auth probes) -------------------------------------
    # Session-create pre-flight + the `agent_backend list` readiness
    # report. Probes run the same runas chain the real spawn uses
    # (wrapper + pinned args under sudo -n), so a broken sudoers
    # fragment surfaces BEFORE the checkout is touched.

    async def _exec_probe(
        self, argv: list[str], timeout: float = 15.0
    ) -> tuple[int, str, str]:
        """Run a runas probe; returns (rc, stdout, stderr). Separated
        so tests can stub it without a live sudoers setup."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # Same allowlist the session spawn gets — the probe
                # reports what a session would see, and nothing extra
                # ever reaches env_keep.
                env=session_env(),
            )
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout
            )
        except (OSError, asyncio.TimeoutError) as e:
            return -1, "", str(e)
        return (
            proc.returncode if proc.returncode is not None else -1,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )

    @staticmethod
    def _runas_argv(user: str, argv: list[str]) -> list[str]:
        """sudo prefix for running ``argv`` as an agent user — skipped
        for the break-glass self-user (sudo to self needs a password;
        self-spawns already go through the wrapper directly) and for
        a dockerized container running as root (the VM share maps the
        workspace to uid 0 — root IS the agent there)."""
        try:
            me = pwd.getpwuid(os.getuid()).pw_name
        except (KeyError, OSError):
            me = ""
        if not user or user == me or _docker_root_self():
            return list(argv)
        return ["sudo", "-n", "-u", user, *argv]

    async def _check_backend_ready(self, lc: _LifecycleContext) -> None:
        """Spawn+auth probes for the session's backend — runs BEFORE
        any checkout mutation so missing wrappers/sudoers/auth fail
        the dispatch early with a structured AgentBackendError.

        Claude-only for now: devin's spawn check stays where it always
        was (lazy, in AcpConnection.ensure_started)."""
        agent = lc.agent
        if agent != "claude":
            return
        user = lc.agent_user.name
        for path, what in (
            (CLAUDE_RUNAS_SHIM, "sdk runas shim"),
            (CLAUDE_ACP_WRAPPER, "spawn wrapper"),
        ):
            if not (os.path.isfile(path) and os.access(path, os.X_OK)):
                raise AgentBackendError(
                    "agent_not_ready",
                    f"claude {what} not installed: {path} — run "
                    f"`bsec user add {user}` or `bsec user doctor "
                    f"{user} --fix`",
                    agent=agent,
                    agent_user=user,
                    check=what,
                )
        cli = self._cli_path_for("claude", user)
        rc, out, err = await self._exec_probe(
            self._runas_argv(user, [CLAUDE_ACP_WRAPPER, cli, "-v"])
        )
        if rc != 0:
            raise AgentBackendError(
                "agent_not_ready",
                f"cannot run claude as {user!r} (rc={rc}): "
                f"{(err or out).strip()[-300:]} — check the sudoers "
                "fragment and claude binary",
                agent=agent,
                agent_user=user,
                check="spawn",
                cli_path=cli,
            )
        rc, out, err = await self._exec_probe(
            self._runas_argv(user, [CLAUDE_AUTH_PROBE])
        )
        if rc != 0:
            raise AgentBackendError(
                "agent_auth_missing",
                f"no claude auth for {user!r}: "
                f"{(err or out).strip()[-300:]} — see "
                "docs/reference/devin-acp-second-user.md (claude login per "
                "agent user, or ANTHROPIC_API_KEY in the broker env)",
                agent=agent,
                agent_user=user,
                check="auth",
            )

    def _legacy_auth(self, agent: str) -> tuple[str, str | None]:
        """(status, detail) auth check for legacy (no agent_users)
        mode — probes the broker user's own env/home."""
        if agent == "echo":
            return "ok", None
        if agent == "devin":
            try:
                devin_api_key()
                return "ok", None
            except Exception as e:
                return "missing", str(e)
        if agent == "opencode":
            return opencode_auth_state(None)
        if os.environ.get("ANTHROPIC_API_KEY"):
            return "ok", "env:ANTHROPIC_API_KEY"
        creds = Path.home() / ".claude" / ".credentials.json"
        if creds.is_file():
            return "ok", str(creds)
        return (
            "missing",
            "no ANTHROPIC_API_KEY and no ~/.claude/.credentials.json",
        )

    async def _backend_user_status(
        self, agent: str, user: str
    ) -> dict[str, Any]:
        """Spawn + auth probes for one (backend, agent user) pair —
        the live truth `agent_backend list` reports."""
        cli = self._cli_path_for(agent, user)
        if agent == "claude":
            wrapper, ver = CLAUDE_ACP_WRAPPER, "-v"
        else:
            wrapper, ver = DEFAULT_ACP_WRAPPER, "--version"
        st: dict[str, Any] = {"cli_path": cli}
        missing = [
            p
            for p in ([CLAUDE_RUNAS_SHIM] if agent == "claude" else [])
            + [wrapper]
            if not (os.path.isfile(p) and os.access(p, os.X_OK))
        ]
        if missing:
            st["spawn"] = "broken"
            st["spawn_detail"] = f"not installed: {', '.join(missing)}"
        else:
            rc, out, err = await self._exec_probe(
                self._runas_argv(user, [wrapper, cli, ver])
            )
            if rc == 0:
                st["spawn"] = "ok"
                st["version"] = (out.splitlines() or [""])[0].strip()
            else:
                st["spawn"] = "broken"
                st["spawn_detail"] = (
                    f"rc={rc}: {(err or out).strip()[-300:]}"
                )
        if agent == "devin":
            st["auth"], st["auth_detail"] = self._legacy_auth("devin")
        elif agent == "opencode":
            # No dedicated sudoers probe for opencode — the auth store
            # is a plain file in the agent's home; stat it directly
            # (unreadable home -> "unknown", still graceful).
            home = agent_home(user)
            if home is None:
                st["auth"] = "unknown"
                st["auth_detail"] = f"home unresolvable for {user}"
            else:
                st["auth"], st["auth_detail"] = opencode_auth_state(home)
        elif os.path.isfile(CLAUDE_AUTH_PROBE):
            rc, out, err = await self._exec_probe(
                self._runas_argv(user, [CLAUDE_AUTH_PROBE])
            )
            st["auth"] = "ok" if rc == 0 else "missing"
            st["auth_detail"] = (out or err).strip()[-300:]
        else:
            st["auth"] = "unknown"
            st["auth_detail"] = (
                f"probe not installed: {CLAUDE_AUTH_PROBE}"
            )
        return st

    async def backend_statuses(self) -> dict[str, Any]:
        """Readiness report for GET /backends + the secretary's
        `agent_backend list` tool — supported backends plus
        per-agent-user spawn/auth probes (local env checks in
        legacy mode)."""
        cfg = self._agent_users
        out: dict[str, Any] = {
            "supported": list(AGENTS),
            "agent_users_mode": cfg is not None,
            "backends": {},
        }
        for agent in AGENTS:
            st: dict[str, Any] = {}
            if agent == "echo":
                st["spawn"] = "local"
                st["cli_path"] = self._echo_bin()
                st["auth"], st["auth_detail"] = "ok", None
            elif cfg is None:
                st["spawn"] = "local"
                st["cli_path"] = self._cli_path_for(agent, None)
                st["auth"], st["auth_detail"] = self._legacy_auth(agent)
            else:
                st["users"] = {
                    name: await self._backend_user_status(agent, name)
                    for name in sorted(cfg.users)
                }
            out["backends"][agent] = st
        return out

    # -- permissions ---------------------------------------------------------------
    @staticmethod
    def _normalize_permission(agent: str, permission: dict | None) -> dict:
        perm = dict(permission or {})
        mode = perm.get("mode") or _UNATTENDED_DEFAULTS[agent]
        mode = _MODE_ALIASES.get(agent, {}).get(mode, mode)
        valid = _VALID_MODES[agent]
        if mode not in valid:
            raise BlueError(
                f"invalid permission mode {mode!r} for {agent} "
                f"(expected one of {', '.join(valid)})"
            )
        perm["mode"] = mode
        return perm

    # -- ids ------------------------------------------------------------------------
    def _unique_blue_id(self, cwd: str, agent: str, name: str | None) -> str:
        for _ in range(20):
            blue_id = make_blue_id(agent, name)
            if not journal_path(cwd, agent, blue_id).exists():
                return blue_id
        raise BlueError("could not allocate a unique session id")

    # -- entry lifecycle -------------------------------------------------------------
    def _make_entry(
        self,
        blue_id: str,
        agent: str,
        cwd: str,
        store: JournalStore,
        lc: _LifecycleContext | None = None,
    ) -> _Entry:
        session = self._make_session(agent, blue_id, store, cwd, lc)
        entry = _Entry(blue_id, agent, cwd, store, session)
        self._entries[blue_id] = entry
        # Keep the index entry's cli_session_id in step with the
        # journal header — the entry is what a purge consults when
        # the checkout dir is already gone.
        store.on_cli_session_id = self._index.set_cli_session_id
        # Seed/replace the read cache with the authoritative store —
        # it sees every add_event while attached, so reads after a
        # detach stay warm and current (a stale pre-attach store
        # would otherwise survive in the cache).
        self._store_cache[blue_id] = (store, time.monotonic())
        return entry

    async def _entry_lifecycle(
        self, agent: str, cwd: str, header: dict
    ) -> _LifecycleContext | None:
        """Lifecycle context for a re-attached session — resolved from
        cwd like create_session (the journal's agent_user is metadata,
        resolution stays config-driven)."""
        lc = await self._resolve_lifecycle(agent, cwd)
        if lc is not None:
            lc.plan_path = header.get("plan_path")
            # Restore the requested dispatch spec so teardown_plan and
            # journal readers see what was actually asked for.
            spec = header.get("setup") or {}
            lc.worktree = spec.get("worktree")
            lc.branch_mode = spec.get("branch_mode") or "new"
            lc.branch_base = spec.get("branch_base")
            lc.branch_name = spec.get("branch_name")
            lc.branch_fetch = spec.get("branch_fetch")
            lc.pre_setup = spec.get("pre_setup")
        return lc

    async def _entry(self, blue_id: str) -> _Entry:
        """Live registry entry, constructing one from the journal if the
        session isn't attached in this process. Taking ownership runs the
        restart-recovery marker once."""
        async with self._lock:
            entry = self._entries.get(blue_id)
            if entry is not None:
                return entry
            info = await self._resolve_info(blue_id)
            path = Path(info["path"])
            store = JournalStore.open(path)
            if store is None:
                raise BlueError(f"journal unreadable: {path}")
            cwd = info.get("cwd") or store.header.get("cwd") or ""
            agent = info.get("agent") or store.header.get("agent") or ""
            if agent not in AGENTS:
                raise BlueError(
                    f"session {blue_id!r} has unknown agent {agent!r}"
                )
            lc = await self._entry_lifecycle(agent, cwd, store.header)
            entry = self._make_entry(blue_id, agent, cwd, store, lc)
            self._recover_if_needed(entry)
            return entry

    def _recover_if_needed(self, entry: _Entry) -> None:
        """If the journal ends mid-turn, the previous owner died — append
        a synthetic `interrupted` so state derivation is honest."""
        events = entry.store.events()
        if not events:
            return
        last_kind = events[-1].get("kind")
        terminal = {"turn_result", "interrupted", "error"}
        if last_kind in terminal:
            return
        entry.store.add_event(
            entry.blue_id,
            "interrupted",
            {"reason": "backend_restart"},
        )
        log.info("journal %s ended mid-turn; marked interrupted", entry.blue_id)

    # -- public API -------------------------------------------------------------------
    @staticmethod
    def _parse_branch_fetch(value) -> bool | None:
        """Accept bool or the string forms the REST/tool params use."""
        if value is None or isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
        raise BlueError(f"invalid branch_fetch {value!r}")

    async def create_session(
        self,
        *,
        cwd: str,
        agent: str,
        prompt: str = "",
        plan_path: str | None = None,
        name: str | None = None,
        permission: dict | None = None,
        model: str | None = None,
        allowed_tools: list[str] | None = None,
        inline_plan: bool = False,
        branch_mode: str | None = None,
        branch_base: str | None = None,
        branch_name: str | None = None,
        branch_fetch=None,
        pre_setup: str | None = None,
        worktree: str | None = None,
        plan_content: str | None = None,
        conversation: str | None = None,
    ) -> str:
        cwd = str(Path(cwd).expanduser().resolve())
        agent = agent.lower()
        if agent not in AGENTS:
            raise BlueError(f"unknown agent {agent!r} (expected one of {AGENTS})")
        if not prompt and not plan_path:
            raise BlueError("prompt or plan_path is required")
        # Dispatch options — validated up-front; they only take effect
        # in agent-user mode (lifecycle env), ignored in legacy mode.
        branch_mode = branch_mode or "new"
        if branch_mode not in _BRANCH_MODES:
            raise BlueError(
                f"invalid branch_mode {branch_mode!r} "
                f"(expected one of {', '.join(_BRANCH_MODES)})"
            )
        if branch_mode == "from" and not branch_base:
            raise BlueError("branch_mode 'from' requires branch_base")
        if pre_setup is not None and pre_setup not in _PRE_SETUP_REMEDIES:
            raise BlueError(
                f"invalid pre_setup {pre_setup!r} "
                f"(expected one of {', '.join(_PRE_SETUP_REMEDIES)})"
            )
        if worktree is not None and worktree not in _WORKTREE_MODES:
            raise BlueError(
                f"invalid worktree {worktree!r} "
                f"(expected one of {', '.join(_WORKTREE_MODES)})"
            )
        branch_fetch = self._parse_branch_fetch(branch_fetch)
        perm = self._normalize_permission(agent, permission)
        # Conversation binding — recorded on the journal/index and
        # exported as BLUE_CONVERSATION_ID at spawn so secretary-tools
        # calls scope to it.
        conversation = (conversation or "").strip() or None
        # Agent-user routing + containment guardrail (None in legacy
        # mode). Raises BlueError when configured but cwd matches no
        # project. Backend-agnostic — devin and claude share the
        # lifecycle.
        lc = await self._resolve_lifecycle(agent, cwd)
        if worktree is not None and lc is None:
            raise BlueError(
                f"worktree={worktree!r} requires agent-user mode "
                "(legacy mode has no worktree support)"
            )
        if lc is not None:
            lc.worktree = worktree
            lc.plan_path = plan_path
            lc.plan_content = plan_content
            lc.branch_mode = branch_mode
            lc.branch_base = branch_base
            lc.branch_name = branch_name
            lc.branch_fetch = branch_fetch
            lc.pre_setup = pre_setup
            # Spawn/auth probes for the backend run BEFORE any
            # checkout mutation — a missing shim/sudoers rule or
            # missing auth must fail the dispatch without touching
            # the tree.
            await self._check_backend_ready(lc)
        if model:
            # After the readiness probes (clean not-ready errors),
            # before any checkout mutation.
            await self._validate_model(
                agent,
                model,
                agent_user=lc.agent_user.name if lc else None,
                cwd=str(lc.project_dir) if lc else cwd,
            )
        # Lifecycle setup runs BEFORE the journal — setup_project may
        # need to create the project dir the journal lives under.
        setup_results: list[dict[str, Any]] = []
        if lc is not None and self._lifecycle is not None:
            setup_results = await self._run_setup(lc)
        # A session resolved onto a sibling worktree lives on that
        # checkout's root (journals are per-checkout). Nested cwds
        # inside a plain project keep their requested path.
        if lc is not None and lc.checkout_dir != lc.project_dir:
            cwd = str(lc.checkout_dir)
        blue_id = self._unique_blue_id(cwd, agent, name)
        setup_spec = None
        if lc is not None:
            setup_spec = {
                "worktree": lc.worktree,
                "checkout": str(lc.checkout_dir),
                "branch_mode": lc.branch_mode,
                "branch_base": lc.branch_base,
                "branch_name": lc.branch_name,
                "branch_fetch": lc.branch_fetch,
                "pre_setup": lc.pre_setup,
            }
        store = create_journal(
            cwd,
            agent,
            blue_id,
            name=name,
            plan_path=plan_path,
            permission=perm,
            model=model,
            allowed_tools=allowed_tools,
            agent_user=lc.agent_user.name if lc else None,
            setup_spec=setup_spec,
            warnings=lc.setup_warnings if lc else None,
            conversation=conversation,
        )
        for res in setup_results:
            store.add_event(
                blue_id, LIFECYCLE_EVENT, {"phase": "setup", **res}
            )
        self._index.register(
            blue_id,
            cwd=cwd,
            agent=agent,
            path=str(store.path),
            name=name,
            agent_user=lc.agent_user.name if lc else None,
            conversation=conversation,
        )
        self._journal_dirs.add(cwd)
        entry = self._make_entry(blue_id, agent, cwd, store, lc)
        # Agent users can't read orchestrator-side plan paths — point the prompt
        # at the copy setup_plan dropped into <PROJECT>/.plans/.
        prompt_plan_path = plan_path
        if lc is not None and plan_path:
            prompt_plan_path = str(
                lc.checkout_dir / ".plans" / Path(plan_path).name
            )
        text = self._compose_prompt(
            prompt, prompt_plan_path, inline_plan, cwd, plan_content
        )
        await entry.session.send(text)
        return blue_id

    @staticmethod
    def _compose_prompt(
        prompt: str,
        plan_path: str | None,
        inline_plan: bool,
        cwd: str,
        plan_content: str | None = None,
    ) -> str:
        parts: list[str] = []
        if plan_path:
            p = Path(plan_path).expanduser()
            if not p.is_absolute():
                p = Path(cwd) / p
            if inline_plan:
                if plan_content is not None:
                    content = plan_content
                else:
                    try:
                        content = p.read_text(encoding="utf-8")
                    except OSError as e:
                        raise BlueError(
                            f"cannot read plan file {p}: {e}"
                        ) from e
                parts.append(f"Plan file ({p}):\n\n{content}")
            else:
                parts.append(
                    f"Follow the plan at {p} — read it first, execute it, "
                    "and report when done."
                )
        if prompt:
            parts.append(prompt)
        return "\n\n".join(parts)

    # -- session id resolution -----------------------------------------------
    # Journals on disk are the source of truth; the SessionIndex is only
    # a locator. When an index entry is missing (index wiped/recreated
    # while journals survived) resolution falls back to a journal scan
    # and re-registers the entry, so an orphaned session stays
    # addressable and deletable by id.
    def _reindex(self, header: dict) -> None:
        """Register a journal header's index entry when the index lost
        it — a listed session must stay addressable by the same id."""
        blue_id = header.get("blue_id") or header.get("id")
        if not blue_id or self._index.get(blue_id) is not None:
            return
        self._index.register(
            blue_id,
            cwd=header.get("cwd") or "",
            agent=header.get("agent") or "",
            path=header.get("path") or "",
            name=header.get("name"),
            title=header.get("title"),
            cli_session_id=header.get("cli_session_id"),
            agent_user=header.get("agent_user"),
            conversation=header.get("conversation"),
        )
        log.info("index healed for orphaned journal %s", blue_id)

    async def _journal_scan_dirs(self) -> list[Path]:
        """Dirs the orphan-journal fallback scans: every declared
        agent project plus its verified worktrees (list_sessions'
        union), then any cwd the broker already saw journals in this
        run — legacy mode declares no projects, so the sessions it
        created keep their dirs here."""
        seen: set[str] = set()
        out: list[Path] = []

        def add(d) -> None:
            key = os.path.realpath(d)
            if key not in seen:
                seen.add(key)
                out.append(Path(d))

        for d in sorted(self._declared_project_dirs()):
            add(d)
            for wt in await self._worktree_list(Path(d)):
                add(wt)
        for d in sorted(self._journal_dirs):
            add(d)
        return out

    async def _recover_index_entry(self, blue_id: str) -> dict | None:
        """Find a journal whose index entry is missing and re-register
        it. The glob stays exact (``*/sessions/<blue_id>.jsonl``) so
        only the hit file is opened — unlike list_journals, which reads
        every header. blue_id is globally unique, so a hit is
        unambiguous."""
        for d in await self._journal_scan_dirs():
            root = blue_agent_dir(d)
            if not root.is_dir():
                continue
            for path in root.glob(f"*/sessions/{blue_id}.jsonl"):
                store = JournalStore.open(path)
                if store is None:
                    continue
                header = store.header
                if (header.get("blue_id") or header.get("id")) != blue_id:
                    continue
                header["path"] = str(path)
                self._reindex(header)
                self._journal_dirs.add(str(d))
                return self._index.get(blue_id)
        return None

    async def _resolve_info(self, blue_id: str) -> dict:
        """SessionIndex entry for ``blue_id`` — an index miss falls
        back to the journal scan, which self-heals the index on a hit.
        ``unknown session`` when no journal exists either."""
        info = self._index.get(blue_id)
        if info:
            return info
        info = await self._recover_index_entry(blue_id)
        if not info:
            raise BlueError(f"unknown session {blue_id!r}")
        return info

    async def _resolve_path(self, blue_id: str) -> Path:
        info = await self._resolve_info(blue_id)
        return Path(info["path"])

    async def status(self, blue_id: str) -> dict[str, Any]:
        """Session state — live status when attached here, journal-
        derived otherwise. Never spawns a process."""
        path = await self._resolve_path(blue_id)
        store = JournalStore.open(path)
        if store is None:
            raise BlueError(f"journal unreadable: {path}")
        header = store.header
        events = store.events()
        state = derive_state(events)
        live = self._entries.get(blue_id)
        pending = False
        if live is not None:
            sess = live.session
            pending = bool(getattr(sess, "_pending", None))
            if sess.status == "running":
                state = "waiting_permission" if pending else "running"
            elif sess.status == "error":
                state = "error"
        elif state == "waiting_permission":
            pending = True
        last_ts = events[-1].get("ts") if events else None
        return {
            "blue_id": blue_id,
            "agent": header.get("agent"),
            "agent_user": header.get("agent_user"),
            "conversation": header.get("conversation"),
            "cwd": header.get("cwd"),
            "name": header.get("name"),
            "title": header.get("title"),
            "native_id": header.get("cli_session_id"),
            "state": state,
            "pending_permission": pending,
            "last_activity": last_ts or header.get("created_at"),
            "usage": last_usage(events),
            # Effective model (backend-reported, incl. the resolved
            # default) — falls back to the requested one; None when
            # neither is known.
            "model": header.get("effective_model") or header.get("model"),
            "requested_model": header.get("model"),
            "journal": str(path),
            "warnings": header.get("warnings") or [],
        }

    def _sweep_store_cache(self) -> None:
        """Drop store-cache entries older than STORE_CACHE_TTL_S.
        Runs on each _store_for call — opportunistic GC, no timer."""
        now = time.monotonic()
        stale = [
            k
            for k, (_, ts) in self._store_cache.items()
            if now - ts > STORE_CACHE_TTL_S
        ]
        for k in stale:
            del self._store_cache[k]

    async def _store_for(self, blue_id: str) -> JournalStore:
        """JournalStore for reads — the live entry's store when
        attached (warm tail cache), a TTL-cached open otherwise.
        Never spawns a session."""
        self._sweep_store_cache()
        entry = self._entries.get(blue_id)
        if entry is not None:
            # Refresh the cache with the authoritative store so a
            # later detach reads warm instead of re-scanning.
            self._store_cache[blue_id] = (
                entry.store,
                time.monotonic(),
            )
            return entry.store
        hit = self._store_cache.get(blue_id)
        if hit is not None:
            store, _ = hit
            self._store_cache[blue_id] = (store, time.monotonic())
            return store
        path = await self._resolve_path(blue_id)
        store = JournalStore.open(path)
        if store is None:
            raise BlueError(f"journal unreadable: {path}")
        self._store_cache[blue_id] = (store, time.monotonic())
        return store

    async def events(
        self,
        blue_id: str,
        since_seq: int = 0,
        *,
        limit: int | None = None,
        kinds=None,
        before_seq: int | None = None,
    ) -> list[dict]:
        store = await self._store_for(blue_id)
        return store.window(
            since_seq=since_seq,
            before_seq=before_seq,
            limit=limit,
            kinds=kinds,
        )

    async def history(
        self,
        blue_id: str,
        *,
        view: str,
        n: int = 5,
        before_seq: int | None = None,
        kinds=None,
        max_chars: int = 1600,
    ) -> dict:
        """Summarized session history — ``view="turns"`` groups the
        journal into per-prompt turn summaries; ``view="messages"``
        returns the filtered message stream (user-facing by default,
        ``kinds`` drills down). Both page backward via ``before_seq``.
        """
        store = await self._store_for(blue_id)
        try:
            n = int(n or 5)
        except (TypeError, ValueError):
            n = 5
        n = max(1, min(n, HISTORY_MAX_N))
        if view == "turns":
            turns = group_turns(store.events())
            # An open tail turn is "running" only when the session is
            # live-attached and actually running — otherwise it stays
            # "open" (stale mid-turn journal).
            if turns and turns[-1].get("outcome") == "open":
                entry = self._entries.get(blue_id)
                sess = getattr(entry, "session", None) if entry else None
                if sess is not None and getattr(sess, "status", None) == "running":
                    turns[-1]["outcome"] = "running"
            if before_seq is not None:
                turns = [
                    t for t in turns if (t.get("seq_end") or 0) < before_seq
                ]
            total = len(turns)
            page = turns[-n:]
            return {
                "view": "turns",
                "items": page,
                "total": total,
                "has_more": total > n,
                "oldest_seq": page[0].get("seq_start") if page else None,
                "newest_seq": page[-1].get("seq_end") if page else None,
            }
        if view == "messages":
            return store.messages_view(
                n=n,
                before_seq=before_seq,
                kinds=kinds,
                max_chars=max_chars,
            )
        raise BlueError(f"unknown history view {view!r} (turns|messages)")

    async def send(self, blue_id: str, text: str) -> None:
        entry = await self._entry(blue_id)
        await entry.session.send(text)

    async def subscribe(self, blue_id: str) -> asyncio.Queue:
        """Live `{seq, kind, data}` frames. Attaches the session (may
        spawn the backend subprocess); history stays in `events()`."""
        entry = await self._entry(blue_id)
        return entry.session.subscribe()

    async def interrupt(self, blue_id: str) -> dict:
        entry = await self._entry(blue_id)
        sess = entry.session
        running = sess.status == "running" or bool(getattr(sess, "_pending", None))
        if running:
            await sess.interrupt()
        return {"ok": True, "interrupted": running}

    # -- conversation fork (devin revert ext / claude transcript fork) ----------
    async def steps(self, blue_id: str) -> list[dict]:
        """History steps the session can be forked/reverted at —
        each carries `fork_target_node_id` for `fork()` (a node id
        for devin, a message uuid for claude). Attaches the session
        (may spawn the backend proc)."""
        entry = await self._entry(blue_id)
        fn = getattr(entry.session, "list_steps", None)
        if not callable(fn):
            raise BlueError(
                f"session {blue_id} backend does not support step listing"
            )
        return await fn()

    async def fork(self, blue_id: str, target_node_id: Any) -> dict:
        """Fork the session's CLI conversation at a step —
        `_cognition.ai/revert/forkFromStep` for devin,
        `claude_agent_sdk.fork_session` for claude.

        Returns a NEW session (``blue_id``) whose journal is bound to
        the forked CLI session; the source session keeps its own
        binding untouched. ``target_node_id`` is a step's
        ``fork_target_node_id`` from ``steps()`` — an int node id for
        devin, a message uuid for claude (None forks the full
        transcript). Rejects a session with a turn in flight (same
        busy rule as delete) and backends without fork support."""
        entry = await self._entry(blue_id)
        sess = entry.session
        fn = getattr(sess, "fork_from_step", None)
        if not callable(fn):
            raise BlueError(
                f"session {blue_id} backend does not support forking"
            )
        if entry.agent == "claude":
            # Message uuid or None (full transcript) — the backend /
            # SDK validate the uuid itself.
            target = target_node_id
        else:
            try:
                target = int(target_node_id)
            except (TypeError, ValueError):
                raise BlueError(
                    f"invalid fork target {target_node_id!r} — "
                    "a step's fork_target_node_id is required"
                ) from None
        # The lock serializes the fork against new sends attaching via
        # _entry — an already-running turn is refused on its status.
        async with self._lock:
            if (
                getattr(sess, "status", None) == "running"
                or getattr(sess, "_pending", None)
            ):
                raise SessionBusyError(
                    f"session {blue_id} has a turn in flight — "
                    "interrupt it before forking"
                )
            try:
                forked_cli_id = await fn(target)
            except (TypeError, ValueError, FileNotFoundError) as e:
                raise BlueError(str(e)) from e
            info = self._index.get(blue_id) or {}
            header = entry.store.header
            cwd = info.get("cwd") or header.get("cwd") or entry.cwd
            agent = entry.agent
            name = header.get("name")
            agent_user = info.get("agent_user") or header.get("agent_user")
            conv = info.get("conversation") or header.get("conversation")
            new_id = self._unique_blue_id(cwd, agent, name)
            store = create_journal(
                cwd,
                agent,
                new_id,
                name=name,
                plan_path=header.get("plan_path"),
                permission=header.get("permission"),
                model=header.get("model"),
                allowed_tools=header.get("allowed_tools"),
                agent_user=agent_user,
                setup_spec=header.get("setup"),
                conversation=conv,
                forked_from={
                    "blue_id": blue_id,
                    "target_node_id": target,
                    "forked_session_id": forked_cli_id,
                },
            )
            self._index.register(
                new_id,
                cwd=cwd,
                agent=agent,
                path=str(store.path),
                name=name,
                agent_user=agent_user,
                conversation=conv,
            )
            self._journal_dirs.add(cwd)
            lc = await self._entry_lifecycle(agent, cwd, store.header)
            self._make_entry(new_id, agent, cwd, store, lc)
            # Bind after _make_entry wired the index hook so the index
            # learns the forked CLI id with the header — the forked
            # session's first send then re-attaches via session/load.
            store.set_cli_session_id(new_id, forked_cli_id)
            log.info(
                "session %s forked at node %s -> %s (cli %s)",
                blue_id, target, new_id, forked_cli_id,
            )
            return {
                "blue_id": new_id,
                "forked_session_id": forked_cli_id,
                "forked_from": blue_id,
            }

    # -- models ---------------------------------------------------------------------
    def _model_probe_target(
        self, agent_user: str | None, cwd: str | None
    ) -> "tuple[str | None, str]":
        """(agent_user, cwd) a model-list probe runs as/in — the
        given pair, else the first configured agent user's home, else
        the broker user's home (legacy)."""
        cfg = self._agent_users
        if cfg is None:
            return None, cwd or str(Path.home())
        if not agent_user and cfg.users:
            agent_user = sorted(cfg.users)[0]
        if not cwd:
            cwd = (agent_home(agent_user) if agent_user else None) or "/"
        return agent_user, cwd

    async def models(
        self,
        agent: str,
        *,
        agent_user: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Models a backend offers: ``{models: [{value, name}],
        default, live_switch, source}``. Devin's list is account-
        scoped (ACP "model" config select, probed once per
        connection); claude's is the static alias list."""
        agent = (agent or "").lower()
        if agent not in AGENTS:
            raise BlueError(
                f"unknown agent {agent!r} (expected one of {AGENTS})"
            )
        if self._model_lister is not None:
            return await self._model_lister(agent, agent_user, cwd)
        if agent == "echo":
            return {
                "models": [],
                "default": None,
                "live_switch": True,
                "source": "static",
            }
        if agent == "claude":
            return {
                "models": [dict(m) for m in _CLAUDE_MODELS],
                "default": None,
                "live_switch": False,
                "source": "static",
                "accepts_prefix": _CLAUDE_MODEL_ID_PREFIX,
            }
        # devin + opencode share the live probe: any pooled conn that
        # already learned options wins, else spawn the conn for the
        # session's agent user and ask for configOptions.
        pool, connect = (
            (self._opencode_conns, self._opencode_connection)
            if agent == "opencode"
            else (self._devin_conns, self._devin_connection)
        )
        conn = next(
            (c for c in pool.values() if c.model_options),
            None,
        )
        if conn is None:
            user, probe_cwd = self._model_probe_target(agent_user, cwd)
            conn = connect(user)
            await conn.ensure_model_options(probe_cwd)
        models = [
            {
                "value": str(o.get("value")),
                "name": str(o.get("name") or o.get("value")),
                **(
                    {"description": o["description"]}
                    if o.get("description")
                    else {}
                ),
            }
            for o in flatten_model_options(conn.model_options)
        ]
        return {
            "models": models,
            "default": getattr(conn, "model_default", None),
            "live_switch": True,
            "source": "acp",
        }

    async def _validate_model(
        self,
        agent: str,
        model: str,
        *,
        agent_user: str | None = None,
        cwd: str | None = None,
    ) -> None:
        """Raise InvalidModelError when ``model`` isn't offered by the
        backend. An unavailable list (probe failure) doesn't block —
        the backend itself rejects or ignores a bad value."""
        try:
            rep = await self.models(agent, agent_user=agent_user, cwd=cwd)
        except Exception as e:
            log.warning(
                "model list unavailable for %s (%s) — %r not validated",
                agent, e, model,
            )
            return
        valid = [m.get("value") for m in rep.get("models") or []]
        prefix = rep.get("accepts_prefix")
        if not valid or model in valid:
            return
        if prefix and model.startswith(prefix):
            return
        raise InvalidModelError(agent, model, valid)

    async def set_model(self, blue_id: str, model: str | None) -> dict:
        """Change a session's model. Devin applies it hot on an
        attached CLI session (``applied: live``); claude — or a
        detached devin session — persists it and the backend picks it
        up on the next connect (``applied: reconnect``, conversation
        resumed). Claude refuses while a turn is in flight."""
        model = (model or "").strip()
        if not model:
            raise BlueError("model is required")
        entry = await self._entry(blue_id)
        await self._validate_model(
            entry.agent,
            model,
            agent_user=entry.store.header.get("agent_user"),
            cwd=entry.cwd,
        )
        setter = getattr(entry.session, "set_model", None)
        try:
            if setter is not None:
                applied = await setter(model)
            else:
                entry.store.set_model(blue_id, model)
                applied = "reconnect"
        except RuntimeError as e:
            raise SessionBusyError(
                f"session {blue_id} has a turn in flight — "
                f"interrupt it or wait to change the model ({e})"
            ) from e
        header = entry.store.header
        return {
            "blue_id": blue_id,
            "model": header.get("effective_model") or model,
            "requested_model": model,
            "applied": applied,
        }

    async def respond_permission(
        self,
        blue_id: str,
        request_id: str,
        decision: str,
        option_id: str | None = None,
        message: str | None = None,
    ) -> dict:
        entry = await self._entry(blue_id)
        await entry.session.respond_to_permission(
            request_id, decision, message=message, option_id=option_id
        )
        return {"ok": True}

    async def close(self, blue_id: str) -> dict:
        """Detach the live session — journal and index remain, so the
        session can be re-attached later by id."""
        entry = self._entries.pop(blue_id, None)
        if entry is not None:
            await entry.session.close()
        return {"ok": True}

    async def delete_session(self, blue_id: str) -> dict:
        """Real delete — not a detach. Removes the session's journal,
        its ``SessionIndex`` entry and the CLI-side state:

        - devin/opencode -> ``session/delete`` on the pooled
          ``AcpConnection`` for the session's agent user. When that
          ``acp`` proc is down the purge brings it up itself
          (``ensure_started``) — deleting a finished session must not
          require a message to wake the stack first. A conn started
          this way stays up for reuse, like every lazily spawned conn.
        - claude -> every ``~/.claude/projects/*/<cli_session_id>.jsonl``
          transcript unlinked (resume= has nothing left to bind).
        - no ``cli_session_id`` (never attached) -> remote step skipped.

        Rejects outright — journal and index untouched — when the
        session has a turn in flight (no force flag; a journal deleted
        under a running turn would write orphaned events), when the
        ``acp`` proc cannot be started, or when ``session/delete``
        itself fails."""
        async with self._lock:
            info = await self._resolve_info(blue_id)
            entry = self._entries.get(blue_id)
            sess = entry.session if entry else None
            if sess is not None and (
                getattr(sess, "status", None) == "running"
                or getattr(sess, "_pending", None)
            ):
                raise SessionBusyError(
                    f"session {blue_id} has a turn in flight — "
                    "interrupt it before deleting"
                )
            path = Path(info["path"])
            agent = info.get("agent") or ""
            store = JournalStore.open(path)
            header = store.header if store is not None else {}
            if sess is None and store is not None:
                # Provably-live check mirroring _checkout_busy: a
                # detached journal still waiting on a permission has
                # a turn in flight on the CLI side.
                if store.state() == "waiting_permission":
                    raise SessionBusyError(
                        f"session {blue_id} is waiting on a "
                        "permission — resolve or interrupt it before "
                        "deleting"
                    )
            cli_sid = info.get("cli_session_id") or header.get(
                "cli_session_id"
            )
            agent_user = info.get("agent_user") or header.get("agent_user")
            conv = info.get("conversation") or header.get("conversation")
            conn: AcpConnection | None = None
            pool: dict[tuple[str, str], AcpConnection] | None = None
            if cli_sid and agent in ("devin", "opencode"):
                pool = (
                    self._devin_conns
                    if agent == "devin"
                    else self._opencode_conns
                )
                conn = pool.get((agent_user or "", conv or ""))
                if (
                    conn is None
                    or conn.proc is None
                    or conn.proc.returncode is not None
                ):
                    # Proc down (or never spawned): bring the stack up
                    # internally so session/delete can reach the
                    # CLI-side session record — a down proc is not a
                    # refusal. A real spawn failure (no creds, missing
                    # binary, sudo denied) stays purge_unavailable.
                    try:
                        connect = (
                            self._devin_connection
                            if agent == "devin"
                            else self._opencode_connection
                        )
                        conn = connect(agent_user, conv)
                        await conn.ensure_started()
                    except Exception as e:
                        raise PurgeUnavailableError(
                            f"cannot purge session {blue_id}: the "
                            f"{agent} acp process could not be "
                            f"started: {e}"
                        ) from e
            # Remote cleanup BEFORE local state: a session/delete RPC
            # failure aborts the purge with journal + index intact, so
            # the cli-side session is never orphaned without a handle
            # to retry against.
            remote: dict[str, Any] = {}
            if conn is not None and cli_sid:
                try:
                    await conn.request(
                        "session/delete", {"sessionId": cli_sid}
                    )
                except Exception as e:
                    raise PurgeUnavailableError(
                        f"cannot purge session {blue_id}: remote "
                        f"session/delete failed: {e} — journal and "
                        "index kept for a retry"
                    ) from e
                remote[agent] = "deleted"
                conn.loaded_sessions.discard(cli_sid)
                conn.unregister_session(cli_sid)
                # The purge is the natural end of a conn's usefulness:
                # with no other live session bound to it the pooled
                # proc goes down instead of lingering for a reuse that
                # may never come — detached/journal-only sessions
                # re-attach via session/load on the lazy respawn.
                if not self._conn_has_live_session(conn, exclude=blue_id):
                    conn_key = (agent_user or "", conv or "")
                    if pool is not None and pool.get(conn_key) is conn:
                        pool.pop(conn_key, None)
                    try:
                        await conn.shutdown()
                    except Exception:
                        log.exception(
                            "acp conn shutdown after purge failed: %s",
                            conn_key,
                        )
            elif cli_sid and agent == "claude":
                removed = delete_session_transcripts(cli_sid)
                remote["claude"] = (
                    "transcripts removed" if removed else "no transcripts"
                )
                remote["transcripts"] = [str(p) for p in removed]
            if entry is not None:
                self._entries.pop(blue_id, None)
                try:
                    await sess.close()
                except Exception:
                    log.exception("close failed for %s", blue_id)
            self._store_cache.pop(blue_id, None)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                log.exception("journal unlink failed: %s", path)
            self._index.unregister(blue_id)
            log.info(
                "session purged: %s (remote: %s)", blue_id, remote or "n/a"
            )
            return {
                "ok": True,
                "purged": True,
                "cli_session_id": cli_sid,
                "remote": remote,
            }

    async def list_sessions(
        self, cwd: str, include_worktrees: bool = False
    ) -> list[dict]:
        """Journal headers under ``cwd``; ``include_worktrees`` unions
        every verified worktree checkout of the repo (`git worktree
        list`), each header tagged with its ``checkout`` dir. Other
        declared project dirs are excluded — they get their own
        listing, so unioning them would double-report sessions."""
        dirs = [Path(cwd)]
        if include_worktrees:
            main = Path(os.path.realpath(cwd))
            declared = self._declared_project_dirs()
            for wt in await self._worktree_list(main):
                if wt == main or str(wt) in declared:
                    continue
                dirs.append(wt)
        out: list[dict] = []
        for d in dirs:
            self._journal_dirs.add(str(d))
            for h in list_journals(d):
                h["checkout"] = str(d)
                # A journal the index lost must stay addressable by
                # the id this listing reports — heal the locator.
                self._reindex(h)
                out.append(h)
        out.sort(key=lambda h: h.get("created_at") or 0, reverse=True)
        return out

    # -- repo administration ---------------------------------------------------
    # Privileged repo ops on the broker/sidecar boundary: callers name a
    # CONFIGURED project (`name` or `user/name`), never a raw path, and
    # every mutating op re-runs setup_project.sh-style permission
    # fixups so the agent user keeps write access to what the
    # caller-side git ops touched. The configured `repo:` source is
    # used as an explicit fetch/push URL — `origin` (the canonical
    # store URL on provisioned checkouts) is only touched under
    # publish_origin, preserving setup_plan.sh's semantics.

    async def _resolve_repo_project(
        self, project: str
    ) -> "tuple[AgentUser, AgentProject, Path]":
        """Configured project ref (``name`` or ``user/name``) ->
        (user, project, main checkout dir). Never accepts paths."""
        cfg = self._agent_users
        if cfg is None:
            raise RepoError(
                "no_agent_users",
                "repo administration requires agent_users config "
                "(legacy mode has no declared projects)",
            )
        matches = [
            (u, p)
            for u in cfg.users.values()
            for p in u.projects.values()
            if project == p.name or project == f"{u.name}/{p.name}"
        ]
        if not matches:
            names = sorted(
                p.name
                for u in cfg.users.values()
                for p in u.projects.values()
            )
            raise RepoError(
                "unknown_project",
                f"unknown project {project!r} — configured projects: "
                + ", ".join(names),
            )
        if len(matches) > 1:
            cand = ", ".join(f"{u.name}/{p.name}" for u, p in matches)
            raise RepoError(
                "ambiguous_project",
                f"project ref {project!r} is ambiguous — qualify it: "
                + cand,
            )
        user, proj = matches[0]
        await self._harden_source(proj)
        return user, proj, self._project_dir(user, proj)

    async def _harden_source(self, proj: AgentProject) -> None:
        """Assert ``_SOURCE_DENY_CONFIG`` on a local configured
        source — once per repo per broker run. Best-effort: a
        source the caller can't write only loses the belt; the
        suspenders (the ff pre-check + git's own receive refusal)
        still hold."""
        src, is_local = self._repo_source(proj)
        if not is_local or src in self._hardened_sources:
            return
        d = Path(src)
        if not (d / ".git").exists() and not (d / "HEAD").is_file():
            return
        for key, value in _SOURCE_DENY_CONFIG.items():
            rc, _, err = await self._git(d, "config", key, value)
            if rc != 0:
                log.warning(
                    "source hardening %s=%s failed on %s: %s",
                    key, value, src, err.decode(errors="replace")[-200:],
                )
                return
        self._hardened_sources.add(src)

    @staticmethod
    def _repo_source(proj: AgentProject) -> "tuple[str, bool]":
        """(location, is_local) of the configured `repo:` source —
        same local-path shape test as setup_project.sh. Local paths
        resolve against the broker cwd, like the scripts."""
        repo = (proj.repo or "").strip()
        if not repo:
            return "", False
        if repo.startswith(("/", "./", "../", "~")):
            p = Path(repo).expanduser()
            if not p.is_absolute():
                p = p.resolve()
            return str(p), True
        return repo, False

    async def _select_repo_checkout(
        self, proj: AgentProject, project_dir: Path, checkout: str | None
    ) -> Path:
        """``checkout`` -> one verified dir: "main" (default) or a
        ``<project>-N`` sibling verified via ``git worktree list`` —
        same verification rule as _resolve_worktree_lifecycle."""
        if not checkout or str(checkout).strip() in ("", "main"):
            return project_dir
        name = str(checkout).strip()
        if name.isdigit():
            name = f"{proj.name}-{name}"
        if not name.startswith(f"{proj.name}-"):
            raise BlueError(
                f"unknown checkout {checkout!r} — expected 'main' or "
                f"'{proj.name}-N'"
            )
        cand = project_dir.parent / name
        if Path(os.path.realpath(cand)) not in await self._worktree_list(
            project_dir
        ):
            raise BlueError(
                f"{name} is not a verified worktree of project "
                f"{proj.name!r}"
            )
        return cand

    async def _repo_checkout_dirs(
        self, proj: AgentProject, project_dir: Path, checkout: str | None
    ) -> list[Path]:
        """``checkout`` -> dirs to report: ``all`` adds each verified
        ``<project>-N`` worktree after the main dir."""
        if checkout != "all":
            return [
                await self._select_repo_checkout(proj, project_dir, checkout)
            ]
        main_real = Path(os.path.realpath(project_dir))
        out = [project_dir]
        for wt in await self._worktree_list(project_dir):
            base, sep, n = wt.name.rpartition("-")
            if (
                sep
                and n.isdigit()
                and base == proj.name
                and wt.parent == main_real.parent
                and wt != main_real
            ):
                out.append(wt)
        return out

    async def _current_branch(self, d: Path) -> str:
        # symbolic-ref names the branch HEAD points at even when it is
        # unborn (no commits yet) — rev-parse can't see those.
        rc, out, _ = await self._git(
            d, "symbolic-ref", "--quiet", "--short", "HEAD"
        )
        b = out.decode(errors="replace").strip() if rc == 0 else ""
        if not b:
            rc, out, _ = await self._git(
                d, "rev-parse", "--abbrev-ref", "HEAD"
            )
            b = out.decode(errors="replace").strip() if rc == 0 else ""
        return "" if b in ("", "HEAD") else b

    async def _unborn_head(self, d: Path) -> bool:
        """True when HEAD is symbolic to a branch that has no commits
        yet — symbolic-ref resolves while rev-parse HEAD fails."""
        branch = await self._current_branch(d)
        return bool(branch) and not await self._ref_exists(d, "HEAD")

    async def _ref_exists(self, d: Path, ref: str) -> bool:
        rc, _, _ = await self._git(
            d, "rev-parse", "--verify", "--quiet", ref
        )
        return rc == 0

    async def _ref_sha(self, d: Path, ref: str) -> str:
        rc, out, _ = await self._git(d, "rev-parse", ref)
        return out.decode(errors="replace").strip() if rc == 0 else ""

    async def _is_bare(self, d: Path) -> bool:
        rc, out, _ = await self._git(
            d, "rev-parse", "--is-bare-repository"
        )
        return rc == 0 and out.decode(errors="replace").strip() == "true"

    async def _ahead_behind(
        self, d: Path, base_ref: str, side_ref: str
    ) -> "tuple[int | None, int | None]":
        """(ahead, behind): commits unique to side_ref / base_ref."""
        rc, out, _ = await self._git(
            d,
            "rev-list",
            "--left-right",
            "--count",
            f"{base_ref}...{side_ref}",
        )
        if rc != 0:
            return None, None
        parts = out.decode(errors="replace").split()
        if len(parts) < 2:
            return None, None
        return int(parts[1]), int(parts[0])

    async def _remote_head(self, src: str) -> "tuple[bool, str]":
        """(reachable, HEAD branch) of a remote/URL source via
        ls-remote — best-effort, never prompts for credentials."""
        rc, out, _ = await self._git(
            Path.cwd(),
            "ls-remote",
            "--symref",
            src,
            "HEAD",
            _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if rc != 0:
            return False, ""
        branch = ""
        for line in out.decode(errors="replace").splitlines():
            if line.startswith("ref:"):
                branch = line.split()[1].removeprefix("refs/heads/")
        return True, branch

    async def _source_default_ref(
        self, src: str, is_local: bool
    ) -> str:
        """``source_ref`` default: the source's current branch, else
        its HEAD sha (detached). "" when the source is unreachable or
        its HEAD is unborn (repo_status marks those ``unborn``) —
        the caller then asks for an explicit ref."""
        if is_local:
            if not Path(src).exists():
                return ""
            b = await self._current_branch(Path(src))
            # An unborn symbolic HEAD names a branch that does not
            # exist yet — there is no ref to default to.
            if b and await self._ref_exists(Path(src), f"refs/heads/{b}"):
                return b
            return await self._ref_sha(Path(src), "HEAD")
        ok, b = await self._remote_head(src)
        return b if ok else ""

    async def _fetch_source_refs(self, d: Path, src: str) -> bool:
        """Mirror the configured source's branch tips into
        ``refs/blue-agent/source/*`` of the agent checkout — the
        bookkeeping namespace status/sync comparisons read."""
        rc, _, err = await self._git(
            d,
            "fetch",
            "--quiet",
            src,
            f"+refs/heads/*:{_SOURCE_TRACK}/*",
            _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if rc != 0:
            log.info(
                "source fetch %s -> %s failed: %s",
                src,
                d,
                err.strip()[-200:],
            )
        return rc == 0

    async def _repo_info(self, d: Path) -> dict:
        """branch/head/dirty/remotes/last-commit for one repo dir —
        dirty stats reuse the clean-checkout gate's probe."""
        out: dict[str, Any] = {"path": str(d), "exists": d.exists()}
        if not d.exists():
            out["provisioned"] = False
            return out
        out["provisioned"] = (d / ".git").exists()
        if not out["provisioned"]:
            # Tolerate bare repos: still report branch/head/remotes,
            # there is just no worktree to probe for dirt.
            if await self._is_bare(d):
                out["bare"] = True
            else:
                return out
        out["branch"] = await self._current_branch(d)
        out["head"] = await self._ref_sha(d, "HEAD") or None
        # Symbolic HEAD with no commit yet — the branch name reports
        # but there is no ref/sha to sync against.
        out["unborn"] = out["head"] is None and bool(out["branch"])
        probe = await self._checkout_probe(d)
        out["dirty"] = probe["dirty"] if probe else None
        out["files"] = probe["files"] if probe else 0
        out["bytes"] = probe["bytes"] if probe else 0
        out["large"] = probe["large"] if probe else False
        rc, remotes, _ = await self._git(d, "remote", "-v")
        out["remotes"] = {}
        if rc == 0:
            for line in remotes.decode(errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] not in out["remotes"]:
                    out["remotes"][parts[0]] = parts[1]
        out["last_commit"] = None
        rc, log_line, _ = await self._git(
            d, "log", "-1", "--format=%H%x00%ct%x00%s"
        )
        if rc == 0:
            sha, _, rest = (
                log_line.decode(errors="replace").strip().partition("\x00")
            )
            ts, _, subject = rest.partition("\x00")
            out["last_commit"] = {
                "sha": sha,
                "ts": int(ts or 0),
                "subject": subject,
            }
        return out

    async def _source_info(self, proj: AgentProject) -> dict:
        src, is_local = self._repo_source(proj)
        out: dict[str, Any] = {
            "repo": proj.repo or "",
            "local": is_local,
            "location": src or None,
        }
        if not src:
            return out
        if is_local:
            p = Path(src)
            out["exists"] = p.exists()
            if p.exists():
                info = await self._repo_info(p)
                info["path"] = str(p)
                info["exists"] = True
                info.update(out)
                out = info
        else:
            ok, branch = await self._remote_head(src)
            out["reachable"] = ok
            out["branch"] = branch or None
        return out

    async def _branch_worktree(self, d: Path, branch: str) -> str | None:
        """Worktree path that has ``branch`` checked out, or None —
        sibling-worktree conflicts must fail loudly (git's own
        checkout guard fires too late to produce a clean error)."""
        rc, out, _ = await self._git(d, "worktree", "list", "--porcelain")
        if rc != 0:
            return None
        wt = None
        for line in out.decode(errors="replace").splitlines():
            if line.startswith("worktree "):
                wt = line[len("worktree "):]
            elif line.startswith("branch ") and wt is not None:
                if line[len("branch "):] == f"refs/heads/{branch}":
                    return wt
        return None

    async def _branch_list(self, d: Path) -> list[dict]:
        """Local branches with upstream, last commit and worktree
        attribution."""
        fmt = (
            "%(refname:short)%00%(objectname:short)%00"
            "%(upstream:short)%00%(committerdate:unix)%00"
            "%(contents:subject)"
        )
        rc, out, _ = await self._git(
            d, "for-each-ref", f"--format={fmt}", "refs/heads"
        )
        branches: list[dict] = []
        if rc == 0:
            for line in out.decode(errors="replace").splitlines():
                fields = (line.split("\x00") + ["", "", "", "", ""])[:5]
                name, sha, upstream, ts, subject = fields
                branches.append(
                    {
                        "name": name,
                        "sha": sha,
                        "upstream": upstream or None,
                        "ts": int(ts or 0),
                        "subject": subject,
                    }
                )
        cur = await self._current_branch(d)
        self_real = os.path.realpath(d)
        for b in branches:
            b["current"] = b["name"] == cur
            wt = await self._branch_worktree(d, b["name"])
            if wt is not None and os.path.realpath(wt) != self_real:
                b["checked_out_in"] = wt
        return branches

    async def _default_refs(
        self, d: Path, proj: AgentProject
    ) -> "tuple[str, list[str], set[str]]":
        """(default branch name, verified default refnames, default
        names) — the same ref family the secretary's merge probe
        computes (``repo_refs.main_refs``): a local-path source's own
        checked-out branch, else ``origin/HEAD`` with a main/master
        fallback; refs verified under ``refs/remotes/origin/*``, the
        ``refs/blue-agent/source/*`` mirror, and ``refs/heads/*``."""
        src, is_local = self._repo_source(proj)
        name = ""
        if is_local:
            if src and Path(src).exists():
                name = await self._current_branch(Path(src))
        else:
            rc, out, _ = await self._git(
                d,
                "symbolic-ref",
                "--quiet",
                "--short",
                "refs/remotes/origin/HEAD",
            )
            if rc == 0:
                name = (
                    out.decode(errors="replace").strip().split("/", 1)[-1]
                )
            if not name:
                for b in ("main", "master"):
                    for ref in (
                        f"refs/remotes/origin/{b}",
                        f"refs/heads/{b}",
                    ):
                        if await self._ref_exists(d, ref):
                            name = b
                            break
                    if name:
                        break
        names = {b for b in (name, "main", "master") if b}
        refs: list[str] = []
        for b in dict.fromkeys((name, "main", "master")):
            if not b:
                continue
            for refname in (
                f"refs/remotes/origin/{b}",
                f"{_SOURCE_TRACK}/{b}",
                f"refs/heads/{b}",
            ):
                if refname not in refs and await self._ref_exists(
                    d, refname
                ):
                    refs.append(refname)
        return name, refs, names

    async def _unmerged_branches(
        self, d: Path, refs: list[str], default_names: set
    ) -> list[str]:
        """``refs/heads/*`` branch names whose tip is NOT an ancestor
        of any default ref — the broker-side mirror of the
        secretary's ``repo_refs.unmerged_branches`` (defaults
        themselves and ``archive/*`` / ``DELETEME--*`` refs are
        excluded)."""
        out: list[str] = []
        for b in await self._branch_list(d):
            n = b["name"]
            if n in default_names or n.startswith(
                (_ARCHIVE_PREFIX, _DELETEME_PREFIX)
            ):
                continue
            merged = False
            for ref in refs:
                rc, _, _ = await self._git(
                    d,
                    "merge-base",
                    "--is-ancestor",
                    f"refs/heads/{n}",
                    ref,
                )
                if rc == 0:
                    merged = True
                    break
            if not merged:
                out.append(n)
        return out

    async def _checkout_cleanup(
        self,
        d: Path,
        default_name: str,
        store_ref: str,
        candidates: "list[str]",
        keep: bool = False,
    ) -> dict:
        """Post-merge housekeeping on ONE checkout — never touches the
        canonical store: land on the default branch fast-forwarded to
        the synced store tip, then ``git branch -d`` each candidate
        already merged into it. ``keep`` instead leaves the checked-out
        branch alone (the drained-queue path — the worker stays on its
        last branch): merged candidates still drop via ``-D``, with
        ``branch -d``'s two protections — merged-into-HEAD and
        no-worktree-occupancy — re-verified by hand (store-side
        ancestry proves the merge; HEAD is the kept branch, so
        merged-into-HEAD would refuse wrongly). Best-effort
        housekeeping: every skip carries a reason and nothing raises
        past this point."""
        out: dict[str, Any] = {
            "default": default_name,
            "store_ref": store_ref,
            "deleted": [],
            "skipped": [],
        }

        def _skip(reason: str, branch: str | None = None) -> None:
            item: dict[str, Any] = {"reason": reason}
            if branch:
                item["branch"] = branch
            out["skipped"].append(item)

        if not default_name or not store_ref:
            _skip("no resolved default ref")
            return out
        if await self._checkout_busy(d):
            _skip("checkout has a live agent session")
            return out
        cur = await self._current_branch(d)
        out["before_branch"] = cur
        # Keep origin's remote-tracking refs fresh for the agent's own
        # `git pull`/status view — best-effort; ``store_ref`` (the
        # source mirror) stays the authoritative compare/ff ref.
        rc, _, _ = await self._git(d, "remote", "get-url", "origin")
        if rc == 0:
            await self._git(
                d,
                "fetch",
                "--quiet",
                "origin",
                _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        if not keep:
            if cur != default_name:
                probe = await self._checkout_probe(d)
                if probe and probe["dirty"]:
                    _skip(f"checkout dirty on {cur!r} — leaving it", cur)
                    return out
                if await self._ref_exists(d, f"refs/heads/{default_name}"):
                    rc, _, err = await self._git(
                        d, "checkout", default_name
                    )
                else:
                    # No local default yet — create it at the synced
                    # tip; origin/<name> as the start point when
                    # present so the new branch tracks the store.
                    start = store_ref
                    if await self._ref_exists(
                        d, f"refs/remotes/origin/{default_name}"
                    ):
                        start = f"origin/{default_name}"
                    rc, _, err = await self._git(
                        d, "checkout", "-b", default_name, start
                    )
                if rc != 0:
                    _skip(
                        f"cannot land on {default_name!r}: "
                        f"{err.strip()[-200:]}"
                    )
                    return out
            if store_ref != f"refs/heads/{default_name}":
                rc, _, err = await self._git(
                    d, "merge", "--ff-only", store_ref
                )
                if rc != 0:
                    _skip(
                        f"cannot fast-forward {default_name!r} to "
                        f"{store_ref}: {err.strip()[-200:]}"
                    )
            out["default_head"] = await self._ref_sha(d, "HEAD") or None
        else:
            # No switch — the synced tip answers "where is the
            # default".
            out["default_head"] = (
                await self._ref_sha(d, store_ref) or None
            )
        defaults = {default_name, "main", "master"}
        for b in candidates:
            b = (b or "").strip()
            if (
                not b
                or b in defaults
                or b.startswith((_ARCHIVE_PREFIX, _DELETEME_PREFIX))
            ):
                continue
            if not await self._ref_exists(d, f"refs/heads/{b}"):
                _skip("no local ref", b)
                continue
            # Only a merge that actually landed is deletable — the
            # source mirror holds the store's default tip.
            rc, _, _ = await self._git(
                d,
                "merge-base",
                "--is-ancestor",
                f"refs/heads/{b}",
                store_ref,
            )
            if rc != 0:
                _skip(f"not merged into {store_ref} — kept", b)
                continue
            if keep:
                # `branch -d`'s merged-into-HEAD check is meaningless
                # on a kept branch — the worktree-occupancy half is
                # re-verified here and the store-ancestry above
                # replaces the rest.
                if b == cur:
                    _skip("checked out here — kept", b)
                    continue
                wt = await self._branch_worktree(d, b)
                if wt is not None:
                    _skip(f"checked out in {wt} — kept", b)
                    continue
                rc, _, err = await self._git(d, "branch", "-D", b)
            else:
                # `git branch -d` re-checks merged-into-HEAD (and
                # refuses a branch checked out in a sibling worktree)
                # — it is the delete safety, never -D.
                rc, _, err = await self._git(d, "branch", "-d", b)
            if rc == 0:
                out["deleted"].append(b)
            else:
                _skip(err.strip()[-200:], b)
        out["after_branch"] = await self._current_branch(d)
        return out

    async def _repo_perm_roots(
        self, d: Path, *, worktree: bool = True
    ) -> list[str]:
        """Directories the group-shared model must re-assert after
        caller-side git writes: the worktree itself plus — for linked
        worktrees, whose ``.git`` is a FILE — the shared common dir
        (objects/refs/logs) and the per-worktree admin dir when they
        live outside. ``worktree=False`` returns the git dirs only —
        secretary-home checkouts keep their stricter worktree matrix
        (setup_secretary_project.sh) while their ``.git`` still needs
        the shared model so the agent can commit."""
        real_d = os.path.realpath(d)
        git_roots: list[str] = []
        rc, out, err = await self._git(
            d, "rev-parse", "--git-common-dir"
        )
        if rc != 0:
            raise BlueError(
                f"repo perm fixup: gitdir probe failed on {d}: "
                f"{err.strip()[-200:]}"
            )
        common = out.decode(errors="replace").strip()
        if common:
            if not os.path.isabs(common):
                common = os.path.join(real_d, common)
            # The common dir also holds worktrees/<name> admin dirs —
            # it covers --absolute-git-dir for standard layouts.
            git_roots.append(os.path.realpath(common))
        rc, out, _ = await self._git(
            d, "rev-parse", "--absolute-git-dir"
        )
        if rc == 0:
            gitdir = out.decode(errors="replace").strip()
            if gitdir:
                gitdir = os.path.realpath(gitdir)
                if not any(
                    gitdir == r or gitdir.startswith(r + os.sep)
                    for r in git_roots
                ):
                    git_roots.append(gitdir)
        if not worktree:
            return git_roots
        return [real_d] + [
            r for r in git_roots
            if r != real_d and not r.startswith(real_d + os.sep)
        ]

    async def _repo_perms(
        self, d: Path, agent_user: str, *, worktree: bool = True
    ) -> None:
        """setup_project.sh-style group fixups after caller-side
        writes under an agent checkout — scoped to caller-owned files
        (the agent's own objects already carry group-write via its
        umask). Skipped for the break-glass self-user and when
        AGENT_GROUP is missing. ``worktree=False`` fixes the gitdirs
        only — secretary-home checkouts keep their stricter worktree
        matrix (setup_secretary_project.sh)."""
        try:
            me = pwd.getpwuid(os.getuid()).pw_name
        except (KeyError, OSError):
            me = ""
        if agent_user == me or _docker_root_self():
            return
        group = os.environ.get("AGENT_GROUP", _AGENT_GROUP)
        try:
            grp.getgrnam(group)
        except KeyError:
            log.warning(
                "group %r missing — skipping repo perm fixups", group
            )
            return
        cmds: list[list[str]] = []
        for root in await self._repo_perm_roots(d, worktree=worktree):
            cmds += [
                ["find", root, "!", "-type", "l", "-user", me,
                 "-exec", "chgrp", group, "{}", "+"],
                ["find", root, "!", "-type", "l", "-user", me,
                 "-exec", "chmod", "g+rwX", "{}", "+"],
                ["find", root, "-type", "d", "-user", me,
                 "-exec", "chmod", "g+s", "{}", "+"],
            ]
        for cmd in cmds:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise BlueError(
                    f"repo perm fixup failed on {d}: "
                    f"{' '.join(cmd)}: {err.decode()[-200:]}"
                )

    async def _perms_probe(self, d: Path) -> dict | None:
        """Count worktree/gitdir entries that lost group-write —
        caller-side mutations (checkouts, fetches, IDE writes)
        recreate them 644/755 against the shared model. None when the
        dir isn't a repo. Reported, never blocking: ``doctor --fix``
        and the post-mutation fixups do the repairing."""
        try:
            roots = await self._repo_perm_roots(d)
        except BlueError:
            return None

        def _count() -> int:
            n = 0
            for root in roots:
                for dirpath, dirnames, filenames in os.walk(root):
                    for name in (*dirnames, *filenames):
                        p = os.path.join(dirpath, name)
                        try:
                            st = os.lstat(p)
                        except OSError:
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            continue
                        if not st.st_mode & stat.S_IWGRP:
                            n += 1
            return n

        return {
            "missing_group_write": await asyncio.to_thread(_count)
        }

    async def _repo_dirty_guard(
        self,
        user: AgentUser,
        proj: AgentProject,
        pdir: Path,
        d: Path,
        dirty: str,
    ) -> str | None:
        """Dirty-target policy shared by sync/branch ops — returns the
        snapshot branch name when ``dirty="preserve"`` ran, None for a
        clean tree. ``dirty="fail"`` on a dirty tree raises the same
        structured 409 the session gate produces (preserve only —
        repo ops never wipe)."""
        probe = await self._checkout_probe(d)
        if not probe or not probe["dirty"]:
            return None
        branch = probe.get("branch") or "HEAD"
        snap = slugify(branch if branch != "HEAD" else "sync")
        snap = snap[:60].strip("-") + "--pre-setup"
        if dirty != "preserve":
            raise DirtyCheckoutError(
                {
                    "code": "dirty_checkout",
                    "project": proj.name,
                    "branch": branch,
                    "files": probe["files"],
                    "bytes": probe["bytes"],
                    "large": probe["large"],
                    "pre_setup_branch": snap,
                    "options": ["preserve"],
                }
            )
        lc = _LifecycleContext(
            user, proj, pdir, checkout_dir=d, pre_setup="preserve"
        )
        lc.branch_name = snap[: -len("--pre-setup")]
        await self._apply_checkout_remedy(lc, probe)
        after = await self._checkout_probe(d)
        if after and after["dirty"]:
            raise BlueError(
                f"dirty=preserve left {d} dirty — refusing to continue"
            )
        return snap

    async def _repo_checkout_guard(
        self, d: Path, proj: AgentProject
    ) -> None:
        """Shared refusal checks for mutating repo ops: provisioned
        git checkout + no provably-live session on it."""
        if not (d / ".git").exists():
            raise RepoError(
                "not_provisioned",
                f"{d} is not a provisioned checkout — run "
                "project_provision first",
                project=proj.name,
            )
        if await self._checkout_busy(d):
            raise RepoError(
                "checkout_busy",
                f"{d} has an active agent session — refusing repo "
                "operation on a checkout in use",
                status=409,
                project=proj.name,
                checkout=str(d),
            )

    async def repo_status(
        self, project: str, checkout: str | None = "main"
    ) -> dict[str, Any]:
        """Source + checkout state for a configured project — answers
        "which refs would a sync compare" before one runs."""
        user, proj, pdir = await self._resolve_repo_project(project)
        src, is_local = self._repo_source(proj)
        src_ref = await self._source_default_ref(src, is_local)
        out: dict[str, Any] = {
            "project": proj.name,
            "agent_user": user.name,
            "source": await self._source_info(proj),
            "checkouts": [],
        }
        main_real = Path(os.path.realpath(pdir))
        for d in await self._repo_checkout_dirs(proj, pdir, checkout):
            info = await self._repo_info(d)
            d_real = Path(os.path.realpath(d))
            info["worktree"] = d_real != main_real
            info["name"] = "main" if not info["worktree"] else d.name
            provisioned = bool(
                info.get("provisioned") or info.get("bare")
            )
            info["busy"] = (
                await self._checkout_busy(d) if info.get("provisioned")
                else False
            )
            info["sessions"] = (
                [
                    {
                        "blue_id": h.get("blue_id"),
                        "agent": h.get("agent"),
                        "state": h.get("state"),
                        "name": h.get("name"),
                    }
                    for h in list_journals(d)
                    if h.get("state") in ("running", "waiting_permission")
                ]
                if info.get("provisioned")
                else []
            )
            if provisioned:
                # Drift report BEFORE the comparison fetch — it counts
                # what the caller/IDE left degraded. secretary-home
                # keeps its own matrix (644 configs by design), so the
                # shared-model count does not apply.
                if proj.kind != KIND_SECRETARY_HOME:
                    info["perms"] = await self._perms_probe(d)
                info["comparison"] = await self._repo_comparison(
                    d, src, is_local, src_ref
                )
                if info["comparison"].get("fetched"):
                    # The bookkeeping fetch wrote objects/refs as the
                    # caller — re-assert before returning.
                    await self._repo_perms(
                        d,
                        user.name,
                        worktree=proj.kind != KIND_SECRETARY_HOME,
                    )
            out["checkouts"].append(info)
        # Flat fields mirror the main checkout (back-compat with
        # project_status' shape).
        main = out["checkouts"][0] if out["checkouts"] else {}
        for k in (
            "path", "provisioned", "branch", "head", "unborn", "dirty",
            "files", "bytes", "large", "remotes", "last_commit", "busy",
            "sessions", "comparison", "perms",
        ):
            if k in main:
                out[k] = main[k]
        return out

    async def _repo_comparison(
        self, d: Path, src: str, is_local: bool, src_ref: str
    ) -> dict:
        """Effective ref pair + ahead/behind for one checkout.

        ``ahead``/``behind`` are relative to the receiving checkout:
        ``behind`` = commits the source has that the target lacks.
        ``origin`` compares the target branch against the cached
        remote-tracking ref (no fetch — status is a snapshot)."""
        out: dict[str, Any] = {
            "source_ref": src_ref or None,
            "target_ref": None,
            "fetched": False,
        }
        if not src or not src_ref:
            return out
        out["fetched"] = await self._fetch_source_refs(d, src)
        target = None if _is_sha(src_ref) else src_ref
        out["target_ref"] = target
        track = f"{_SOURCE_TRACK}/{src_ref}"
        have_src = (
            out["fetched"] and await self._ref_exists(d, track)
        )
        if out["fetched"]:
            out["source_exists"] = have_src
        if not target:
            return out
        have_tgt = await self._ref_exists(d, f"refs/heads/{target}")
        out["target_exists"] = have_tgt
        if have_src and have_tgt:
            a, b = await self._ahead_behind(
                d, track, f"refs/heads/{target}"
            )
            out["ahead"], out["behind"] = a, b
        origin_ref = f"refs/remotes/origin/{target}"
        if have_tgt and await self._ref_exists(d, origin_ref):
            a, b = await self._ahead_behind(
                d, origin_ref, f"refs/heads/{target}"
            )
            out["origin"] = {
                "ref": f"origin/{target}",
                "ahead": a,
                "behind": b,
            }
        return out

    async def repo_sync(
        self,
        project: str,
        direction: str,
        *,
        source_ref: str | None = None,
        target_ref: str | None = None,
        checkout: str | None = "main",
        switch_to_target: bool = False,
        dirty: str = "fail",
        mode: str = "ff_only",
        publish_origin: bool = False,
    ) -> dict[str, Any]:
        """Synchronize the configured source repo with an agent
        checkout — source_to_agent fetches+ffs into the checkout,
        agent_to_source pushes an agent ref into the source repo.
        ``publish_origin`` additionally pushes the synced ref to the
        checkout's ``origin`` — the canonical store URL on provisioned
        checkouts."""
        direction = (direction or "").strip()
        if direction not in _REPO_DIRECTIONS:
            raise BlueError(
                f"invalid direction {direction!r} (expected one of "
                f"{', '.join(_REPO_DIRECTIONS)})"
            )
        if (mode or "ff_only").replace("-", "_") != "ff_only":
            raise BlueError(
                f"invalid sync mode {mode!r} "
                f"(expected one of {', '.join(_REPO_SYNC_MODES)})"
            )
        if dirty not in _REPO_DIRTY_MODES:
            raise BlueError(
                f"invalid dirty mode {dirty!r} (expected one of "
                f"{', '.join(_REPO_DIRTY_MODES)})"
            )
        user, proj, pdir = await self._resolve_repo_project(project)
        src, is_local = self._repo_source(proj)
        if not src:
            raise RepoError(
                "no_source",
                f"project {proj.name!r} has no configured repo source",
                project=proj.name,
            )
        d = await self._select_repo_checkout(proj, pdir, checkout)
        await self._repo_checkout_guard(d, proj)
        warnings: list[str] = []
        # The dirty guard only applies to the AGENT checkout — pushing
        # out of it (agent_to_source) never touches its worktree.
        pre_setup_branch = None
        if direction == "source_to_agent":
            pre_setup_branch = await self._repo_dirty_guard(
                user, proj, pdir, d, dirty
            )
            out = await self._sync_source_to_agent(
                user, proj, d, src, is_local,
                source_ref=source_ref, target_ref=target_ref,
                switch_to_target=switch_to_target,
                publish_origin=publish_origin, warnings=warnings,
            )
        else:
            out = await self._sync_agent_to_source(
                user, proj, pdir, d, src, is_local,
                source_ref=source_ref, target_ref=target_ref,
                switch_to_target=switch_to_target,
                publish_origin=publish_origin, warnings=warnings,
                dirty=dirty,
            )
        out["pre_setup_branch"] = (
            out.get("pre_setup_branch") or pre_setup_branch
        )
        out["warnings"] = warnings
        return out

    async def _sync_source_to_agent(
        self,
        user: AgentUser,
        proj: AgentProject,
        d: Path,
        src: str,
        is_local: bool,
        *,
        source_ref: str | None,
        target_ref: str | None,
        switch_to_target: bool,
        publish_origin: bool,
        warnings: list[str],
    ) -> dict[str, Any]:
        """fetch the configured source ref into the agent checkout and
        fast-forward (or create) ``target_ref`` — the primary
        "main user -> agent" operation."""
        src_ref = (source_ref or "").strip()
        if not src_ref:
            src_ref = await self._source_default_ref(src, is_local)
        if not src_ref:
            raise RepoError(
                "missing_source_ref",
                f"cannot resolve a source ref for {src} — pass "
                "source_ref explicitly (unreachable source, unborn "
                "HEAD, or detached HEAD)",
                project=proj.name,
            )
        tgt = (target_ref or "").strip()
        if tgt.startswith("refs/heads/"):
            tgt = tgt[len("refs/heads/"):]
        if not tgt:
            if _is_sha(src_ref):
                raise RepoError(
                    "missing_target_ref",
                    "target_ref is required — the resolved source_ref "
                    f"is commit {src_ref[:12]}, not a branch",
                    project=proj.name,
                    source_ref=src_ref,
                )
            tgt = src_ref
        before_branch = await self._current_branch(d)
        before_head = await self._ref_sha(d, "HEAD") or None
        before_tgt = await self._ref_sha(d, f"refs/heads/{tgt}") or None
        # Resolve the pair BEFORE writing: fetch the source ref into
        # the receiving checkout (explicit URL — never origin).
        rc, _, err = await self._git(
            d,
            "fetch",
            "--quiet",
            src,
            src_ref,
            _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if rc != 0:
            raise RepoError(
                "source_fetch_failed",
                f"cannot fetch {src_ref!r} from {src} into {d}: "
                f"{err.strip()[-300:]}",
                project=proj.name,
                source_ref=src_ref,
                target_ref=tgt,
            )
        new_sha = await self._ref_sha(d, "FETCH_HEAD")
        a0 = b0 = None
        if before_tgt:
            a0, b0 = await self._ahead_behind(
                d, new_sha, f"refs/heads/{tgt}"
            )
        if before_tgt:
            other = await self._branch_worktree(d, tgt)
            if before_branch == tgt:
                # Checked out HERE — ff the worktree's branch.
                rc, _, err = await self._git(
                    d, "merge", "--ff-only", new_sha
                )
                if rc != 0:
                    raise RepoError(
                        "non_fast_forward",
                        f"cannot fast-forward {tgt!r} on {d} to "
                        f"{new_sha[:12]}: {err.strip()[-300:]}",
                        project=proj.name,
                        source_ref=src_ref,
                        target_ref=tgt,
                    )
            elif other and os.path.realpath(other) != os.path.realpath(d):
                raise RepoError(
                    "branch_checked_out",
                    f"branch {tgt!r} is checked out in another "
                    f"worktree ({other}) — refusing to move it",
                    status=409,
                    project=proj.name,
                    target_ref=tgt,
                    worktree=other,
                )
            else:
                # Unchecked-out branch — update the ref only when the
                # move is a fast-forward.
                rc, _, _ = await self._git(
                    d, "merge-base", "--is-ancestor", before_tgt, new_sha
                )
                if rc != 0:
                    raise RepoError(
                        "non_fast_forward",
                        f"{tgt!r} has diverged from source {src_ref!r} "
                        "— refusing to move it (ff_only)",
                        project=proj.name,
                        source_ref=src_ref,
                        target_ref=tgt,
                    )
                rc, _, err = await self._git(
                    d, "update-ref", f"refs/heads/{tgt}", new_sha
                )
                if rc != 0:
                    raise RepoError(
                        "update_failed",
                        f"update-ref refs/heads/{tgt} failed: "
                        f"{err.strip()[-200:]}",
                        project=proj.name,
                        target_ref=tgt,
                    )
        else:
            rc, _, err = await self._git(
                d, "update-ref", f"refs/heads/{tgt}", new_sha
            )
            if rc != 0:
                raise RepoError(
                    "update_failed",
                    f"cannot create refs/heads/{tgt}: "
                    f"{err.strip()[-200:]}",
                    project=proj.name,
                    target_ref=tgt,
                )
        switched = False
        if switch_to_target and before_branch != tgt:
            other = await self._branch_worktree(d, tgt)
            if other and os.path.realpath(other) != os.path.realpath(d):
                raise RepoError(
                    "branch_checked_out",
                    f"cannot check out {tgt!r} — it is checked out in "
                    f"another worktree ({other})",
                    status=409,
                    project=proj.name,
                    target_ref=tgt,
                    worktree=other,
                )
            rc, _, err = await self._git(d, "checkout", tgt)
            if rc != 0:
                raise RepoError(
                    "checkout_failed",
                    f"git checkout {tgt} on {d} failed: "
                    f"{err.strip()[-300:]}",
                    project=proj.name,
                    target_ref=tgt,
                )
            switched = True
        origin = await self._publish_origin(
            d, tgt, publish_origin, warnings
        )
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        after_branch = await self._current_branch(d)
        after_tgt = await self._ref_sha(d, f"refs/heads/{tgt}")
        a1, b1 = await self._ahead_behind(
            d, new_sha, f"refs/heads/{tgt}"
        )
        return {
            "project": proj.name,
            "agent_user": user.name,
            "direction": "source_to_agent",
            "checkout": str(d),
            "source": {
                "repo": proj.repo,
                "location": src,
                "ref": src_ref,
                "sha": new_sha,
            },
            "target": {"ref": tgt, "exists_before": bool(before_tgt)},
            "before": {
                "branch": before_branch,
                "head": before_head,
                "target_sha": before_tgt,
                "ahead": a0,
                "behind": b0,
            },
            "after": {
                "branch": after_branch,
                "head": await self._ref_sha(d, "HEAD") or None,
                "target_sha": after_tgt or None,
                "ahead": a1,
                "behind": b1,
            },
            "on_target": after_branch == tgt,
            "switched": switched,
            "origin": origin,
        }

    async def _sync_agent_to_source(
        self,
        user: AgentUser,
        proj: AgentProject,
        pdir: Path,
        d: Path,
        src: str,
        is_local: bool,
        *,
        source_ref: str | None,
        target_ref: str | None,
        switch_to_target: bool,
        publish_origin: bool,
        warnings: list[str],
        dirty: str,
    ) -> dict[str, Any]:
        """push an agent branch/ref into the configured source repo
        under an explicit target ref (default: a namespaced
        ``<agent-user>/<branch>`` head) — the primary
        "agent -> main user" operation."""
        src_ref = (source_ref or "").strip()
        cur = await self._current_branch(d)
        if not src_ref:
            if not cur:
                raise RepoError(
                    "missing_source_ref",
                    f"{d} is on a detached HEAD — pass source_ref "
                    "explicitly",
                    project=proj.name,
                )
            src_ref = cur
        src_name = (
            src_ref[len("refs/heads/"):]
            if src_ref.startswith("refs/heads/")
            else src_ref
        )
        if _is_sha(src_name):
            push_src = src_name
        else:
            push_src = f"refs/heads/{src_name}"
            if not await self._ref_exists(d, push_src):
                raise RepoError(
                    "missing_source_ref",
                    f"unknown agent ref {src_ref!r} on {d}",
                    project=proj.name,
                    source_ref=src_ref,
                )
        src_sha = await self._ref_sha(d, push_src)
        tgt = (target_ref or "").strip()
        if tgt.startswith("refs/heads/"):
            tgt = tgt[len("refs/heads/"):]
        if not tgt:
            # Namespaced default — an agent never writes the source's
            # own branch names unless the caller asked for it.
            tgt = f"{user.name}/{src_name}"
        # Track the source's current target tip inside the agent repo
        # for before/after reporting (bookkeeping refs only).
        await self._fetch_source_refs(d, src)
        track = f"{_SOURCE_TRACK}/{tgt}"
        before_tgt = await self._ref_sha(d, track) or None
        a0 = b0 = None
        if before_tgt:
            a0, b0 = await self._ahead_behind(d, track, push_src)
            if b0:
                # The source's tip has commits the pushed ref lacks —
                # landing would rewrite history. Source repos only
                # accept fast-forwards (receive.denyNonFastForwards is
                # also asserted on them); the clear refusal goes out
                # before any transport runs.
                raise RepoError(
                    "non_fast_forward",
                    f"pushing {src_name!r} to source ref {tgt!r} would "
                    f"rewrite history — the source tip is {b0} "
                    "commit(s) ahead. Source repos only accept "
                    "fast-forward updates and never lose branches; "
                    "history rewrites stay a manual secretary "
                    "operation.",
                    project=proj.name,
                    source_ref=src_ref,
                    target_ref=tgt,
                )
        src_cur = ""
        src_unborn = False
        bare = False
        if is_local and Path(src).exists():
            src_dir = Path(src)
            bare = await self._is_bare(src_dir)
            src_cur = await self._current_branch(src_dir)
            # _current_branch names unborn branches too — a checked-out
            # unborn target must hit the branch_checked_out refusal
            # below instead of a raw push_failed.
            src_unborn = bool(src_cur) and await self._unborn_head(
                src_dir
            )
        else:
            src_dir = None
        pushed_ref = None
        switched = False
        pre_setup_branch = None
        if src_dir is not None and not bare and src_cur == tgt:
            # git refuses pushes to the branch a non-bare repo has
            # checked out — the only safe update is an opt-in ff
            # merge inside the source worktree.
            if not switch_to_target:
                raise RepoError(
                    "branch_checked_out",
                    f"target ref {tgt!r} is the branch checked out in "
                    f"the source worktree {src} — pass "
                    "switch_to_target=true to fast-forward it in "
                    "place",
                    status=409,
                    project=proj.name,
                    target_ref=tgt,
                )
            pre_setup_branch = await self._repo_dirty_guard(
                user, proj, pdir, src_dir, dirty
            )
            rc, _, err = await self._git(
                src_dir, "fetch", "--quiet", str(d), push_src
            )
            if rc != 0:
                raise RepoError(
                    "agent_fetch_failed",
                    f"cannot fetch {push_src} from {d} into {src}: "
                    f"{err.strip()[-300:]}",
                    project=proj.name,
                    source_ref=src_ref,
                    target_ref=tgt,
                )
            new_sha = await self._ref_sha(src_dir, "FETCH_HEAD")
            rc, _, err = await self._git(
                src_dir, "merge", "--ff-only", new_sha
            )
            if rc != 0:
                raise RepoError(
                    "non_fast_forward",
                    f"cannot fast-forward {tgt!r} on the source "
                    f"worktree {src} to {new_sha[:12]}: "
                    f"{err.strip()[-300:]}",
                    project=proj.name,
                    source_ref=src_ref,
                    target_ref=tgt,
                )
            switched = True
        else:
            rc, _, err = await self._git(
                d,
                "push",
                "--quiet",
                src,
                f"{push_src}:refs/heads/{tgt}",
                _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if rc != 0:
                raise RepoError(
                    "push_failed",
                    f"push {push_src} -> {src}:refs/heads/{tgt} "
                    f"failed: {err.strip()[-300:]}",
                    project=proj.name,
                    source_ref=src_ref,
                    target_ref=tgt,
                )
            pushed_ref = f"refs/heads/{tgt}"
            if (
                switch_to_target
                and src_dir is not None
                and not bare
                and src_cur
            ):
                # Opt-in: fast-forward the source's checked-out branch
                # to the pushed ref — clean worktree + ff only.
                probe = await self._checkout_probe(src_dir)
                if probe and probe["dirty"]:
                    warnings.append(
                        f"source worktree {src} is dirty — "
                        f"checked-out branch {src_cur!r} left "
                        "untouched"
                    )
                else:
                    # An unborn checked-out branch is trivially
                    # fast-forwardable — its ref does not exist yet,
                    # so the ancestor probe can't name it.
                    rc = 0
                    if not src_unborn:
                        rc, _, _ = await self._git(
                            src_dir,
                            "merge-base",
                            "--is-ancestor",
                            src_cur,
                            f"refs/heads/{tgt}",
                        )
                    if rc != 0:
                        warnings.append(
                            f"source branch {src_cur!r} is not "
                            f"fast-forwardable to {tgt!r} — left "
                            "untouched"
                        )
                    else:
                        rc, _, err = await self._git(
                            src_dir,
                            "merge",
                            "--ff-only",
                            f"refs/heads/{tgt}",
                        )
                        if rc == 0:
                            switched = True
                        else:
                            warnings.append(
                                f"source branch {src_cur!r} "
                                "fast-forward failed: "
                                f"{err.strip()[-200:]}"
                            )
        origin = None
        if publish_origin:
            if src_dir is not None:
                origin = await self._publish_origin(
                    src_dir, tgt, True, warnings
                )
            else:
                warnings.append(
                    "publish_origin ignored — the configured source "
                    "is already the remote"
                )
        # Refresh the bookkeeping mirror for after-reporting.
        await self._fetch_source_refs(d, src)
        # Caller-side writes under both repos — bookkeeping refs and
        # fetched/pushed objects — get the same group fixups the
        # source_to_agent path runs on the agent checkout.
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        if src_dir is not None:
            await self._repo_perms(src_dir, user.name)
        after_tgt = await self._ref_sha(d, track) or None
        a1 = b1 = None
        if after_tgt:
            a1, b1 = await self._ahead_behind(d, track, push_src)
        out: dict[str, Any] = {
            "project": proj.name,
            "agent_user": user.name,
            "direction": "agent_to_source",
            "checkout": str(d),
            "source": {
                "repo": proj.repo,
                "location": src,
                "ref": src_ref,
                "sha": src_sha,
            },
            "target": {"ref": tgt, "exists_before": bool(before_tgt)},
            "before": {
                "branch": cur,
                "head": await self._ref_sha(d, "HEAD") or None,
                "target_sha": before_tgt,
                "ahead": a0,
                "behind": b0,
            },
            "after": {
                "target_sha": after_tgt,
                "ahead": a1,
                "behind": b1,
            },
            "pushed_ref": pushed_ref,
            "switched": switched,
            "pre_setup_branch": pre_setup_branch,
            "origin": origin,
        }
        # A push that lands on the source's default branch (a merge to
        # main) leaves the agent checkout on the pushed plan branch —
        # land it back on the synced default and drop the merged local
        # branch. LOCAL only; every skip carries a reason.
        name, _, _ = await self._default_refs(d, proj)
        if name and tgt == name:
            out["post_merge"] = await self._checkout_cleanup(
                d, name, f"{_SOURCE_TRACK}/{name}", [src_name]
            )
        return out

    async def _publish_origin(
        self, d: Path, ref: str, requested: bool, warnings: list[str]
    ) -> dict | None:
        """Opt-in publish of a synced ref to the checkout's `origin` —
        on provisioned checkouts that IS the canonical store URL
        (clone/setup_project pins it; there is no second canonical
        remote). The only place repo admin touches `origin`,
        preserving setup_plan.sh semantics; a distinct upstream push
        must use an explicit URL, never a remote name."""
        if not requested:
            return None
        rc, out, _ = await self._git(d, "remote", "get-url", "origin")
        url = out.decode(errors="replace").strip() if rc == 0 else ""
        if not url:
            warnings.append(
                "publish_origin requested but the checkout has no "
                "'origin' remote"
            )
            return {"verified": False, "url": None}
        rc, _, err = await self._git(
            d,
            "push",
            "--quiet",
            "origin",
            f"refs/heads/{ref}:refs/heads/{ref}",
            _env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        result = {"verified": rc == 0, "url": url}
        if rc != 0:
            warnings.append(
                f"origin publish failed: {err.strip()[-200:]}"
            )
            result["error"] = err.strip()[-200:]
        return result

    async def repo_branch(
        self,
        project: str,
        action: str,
        *,
        branch: str | None = None,
        start_ref: str | None = None,
        checkout: str | None = "main",
        dirty: str = "fail",
        all_unmerged: bool = False,
        branches: "list[str] | None" = None,
        keep_branch: bool = False,
    ) -> dict[str, Any]:
        """Minimal branch administration on an agent checkout —
        list / guarded checkout / local create (never published),
        plus the divergence-guard probes: ``unmerged`` reports local
        branches ahead of the default, ``archive`` renames them into
        the ``archive/`` namespace (never a delete — the commits stay
        reachable), and ``cleanup`` lands the checkout on the synced
        default branch and drops the ``branches`` candidates already
        merged into it (LOCAL only — the store is never touched);
        ``keep_branch`` skips the switch — drained queues keep the
        worker's branch and only drop merged candidates."""
        action = (action or "").strip()
        if action not in _REPO_BRANCH_ACTIONS:
            raise BlueError(
                f"invalid repo_branch action {action!r} (expected one "
                f"of {', '.join(_REPO_BRANCH_ACTIONS)})"
            )
        if dirty not in _REPO_DIRTY_MODES:
            raise BlueError(
                f"invalid dirty mode {dirty!r} (expected one of "
                f"{', '.join(_REPO_DIRTY_MODES)})"
            )
        user, proj, pdir = await self._resolve_repo_project(project)
        d = await self._select_repo_checkout(proj, pdir, checkout)
        await self._repo_checkout_guard(d, proj)
        out: dict[str, Any] = {
            "project": proj.name,
            "agent_user": user.name,
            "checkout": str(d),
            "action": action,
        }
        if action == "list":
            out["current"] = await self._current_branch(d)
            out["branches"] = await self._branch_list(d)
            return out
        if action == "unmerged":
            name, refs, names = await self._default_refs(d, proj)
            out["default"] = name or None
            out["refs"] = refs
            # No resolved default ref -> the divergence question is
            # unverifiable; None (not []) says so to fail-open callers.
            out["unmerged"] = (
                await self._unmerged_branches(d, refs, names)
                if refs
                else None
            )
            return out
        if action == "archive":
            return await self._repo_branch_archive(
                out, user, proj, d, branch, all_unmerged
            )
        if action == "cleanup":
            return await self._repo_branch_cleanup(
                out, user, proj, d, branches or [], keep_branch
            )
        name = (branch or "").strip()
        if name.startswith("refs/heads/"):
            name = name[len("refs/heads/"):]
        if not name:
            raise BlueError(f"repo_branch {action} requires branch")
        out["branch"] = name
        pre_setup_branch = None
        if action == "checkout":
            pre_setup_branch = await self._repo_dirty_guard(
                user, proj, pdir, d, dirty
            )
            other = await self._branch_worktree(d, name)
            if other and os.path.realpath(other) != os.path.realpath(d):
                raise RepoError(
                    "branch_checked_out",
                    f"branch {name!r} is checked out in another "
                    f"worktree ({other})",
                    status=409,
                    project=proj.name,
                    branch=name,
                    worktree=other,
                )
            rc, _, err = await self._git(d, "checkout", name)
            if rc != 0:
                raise RepoError(
                    "checkout_failed",
                    f"git checkout {name} on {d} failed: "
                    f"{err.strip()[-300:]}",
                    project=proj.name,
                    branch=name,
                )
        else:  # create
            if await self._ref_exists(d, f"refs/heads/{name}"):
                raise RepoError(
                    "branch_exists",
                    f"branch {name!r} already exists on {d}",
                    status=409,
                    project=proj.name,
                    branch=name,
                )
            base = (start_ref or "HEAD").strip() or "HEAD"
            if not await self._ref_exists(d, base):
                raise RepoError(
                    "missing_source_ref",
                    f"unknown start_ref {base!r} on {d}",
                    project=proj.name,
                    start_ref=base,
                )
            rc, _, err = await self._git(
                d, "branch", "--no-track", name, base
            )
            if rc != 0:
                raise RepoError(
                    "create_failed",
                    f"git branch {name} {base} on {d} failed: "
                    f"{err.strip()[-300:]}",
                    project=proj.name,
                    branch=name,
                    start_ref=base,
                )
            out["start_ref"] = base
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        out["current"] = await self._current_branch(d)
        out["pre_setup_branch"] = pre_setup_branch
        out["branches"] = await self._branch_list(d)
        return out

    async def _repo_branch_archive(
        self,
        out: dict,
        user: AgentUser,
        proj: AgentProject,
        d: Path,
        branch: "str | None",
        all_unmerged: bool,
    ) -> dict[str, Any]:
        """``repo_branch archive``: rename unmerged branches into the
        ``archive/`` namespace — parked, never deleted, so the
        commits stay reachable and recoverable. ``all_unmerged``
        sweeps every ``refs/heads`` branch ahead of the default in
        one call; a bare ``branch`` archives that one."""
        def _clean(n: str) -> str:
            n = (n or "").strip()
            if n.startswith("refs/heads/"):
                n = n[len("refs/heads/"):]
            return n

        name, refs, default_names = await self._default_refs(d, proj)
        out["default"] = name or None
        if all_unmerged:
            targets = (
                await self._unmerged_branches(d, refs, default_names)
                if refs
                else []
            )
            out["unmerged"] = list(targets)
        else:
            n = _clean(branch)
            if not n:
                raise BlueError("repo_branch archive requires branch")
            targets = [n]
        archived: list[dict] = []
        skipped: list[dict] = []
        for n in targets:
            if n in default_names:
                raise RepoError(
                    "default_branch",
                    f"refusing to archive the default branch {n!r}",
                    project=proj.name,
                    branch=n,
                )
            if n.startswith((_ARCHIVE_PREFIX, _DELETEME_PREFIX)):
                if all_unmerged:
                    continue  # already parked — nothing to do
                raise RepoError(
                    "already_archived",
                    f"branch {n!r} is already archived",
                    status=409,
                    project=proj.name,
                    branch=n,
                )
            if not await self._ref_exists(d, f"refs/heads/{n}"):
                raise RepoError(
                    "unknown_branch",
                    f"unknown branch {n!r} on {d}",
                    status=404,
                    project=proj.name,
                    branch=n,
                )
            dest = f"{_ARCHIVE_PREFIX}{n}"
            if await self._ref_exists(d, f"refs/heads/{dest}"):
                if all_unmerged:
                    skipped.append(
                        {"branch": n, "reason": f"{dest} exists"}
                    )
                    continue
                raise RepoError(
                    "archive_exists",
                    f"branch {dest!r} already exists on {d}",
                    status=409,
                    project=proj.name,
                    branch=n,
                )
            rc, _, err = await self._git(d, "branch", "-m", n, dest)
            if rc != 0:
                raise RepoError(
                    "archive_failed",
                    f"git branch -m {n} {dest} on {d} failed: "
                    f"{err.strip()[-300:]}",
                    project=proj.name,
                    branch=n,
                )
            archived.append({"from": n, "to": dest})
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        out["archived"] = archived
        if skipped:
            out["skipped"] = skipped
        out["current"] = await self._current_branch(d)
        out["branches"] = await self._branch_list(d)
        return out

    async def _repo_branch_cleanup(
        self,
        out: dict,
        user: AgentUser,
        proj: AgentProject,
        d: Path,
        branches: "list[str]",
        keep: bool = False,
    ) -> dict[str, Any]:
        """``repo_branch cleanup``: post-merge housekeeping on one
        checkout — LOCAL only, the canonical store is never touched.
        Refresh the source mirror, land the checkout on the default
        branch fast-forwarded to the synced store tip (``keep`` skips
        the switch — the checked-out branch stays), and drop each
        candidate local branch already merged into it."""
        src, _ = self._repo_source(proj)
        if src:
            await self._fetch_source_refs(d, src)
        name, _, _ = await self._default_refs(d, proj)
        if not name:
            out.update(
                {
                    "default": None,
                    "deleted": [],
                    "skipped": [
                        {"reason": "no resolved default ref"}
                    ],
                    "branches": await self._branch_list(d),
                }
            )
            return out
        out.update(
            await self._checkout_cleanup(
                d, name, f"{_SOURCE_TRACK}/{name}", branches, keep=keep
            )
        )
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        out["branches"] = await self._branch_list(d)
        return out

    async def repo_commit(
        self,
        project: str,
        *,
        checkout: str | None = "main",
        message: str | None = None,
    ) -> dict[str, Any]:
        """Commit a checkout's pending work on its current branch via
        `git branch-commit` — the plan queue's chain step. The script's
        own convention keeps `.plans/` and `.plans-history/` out of the
        commit; a clean checkout is a no-op."""
        user, proj, pdir = await self._resolve_repo_project(project)
        d = await self._select_repo_checkout(proj, pdir, checkout)
        await self._repo_checkout_guard(d, proj)
        script = _branch_commit_script()
        if script is None:
            raise RepoError(
                "commit_tool_missing",
                "git-branch-commit not found — install blue-utils "
                "scripts (`scripts/install`) or put it on PATH",
                project=proj.name,
            )
        before = await self._ref_sha(d, "HEAD") or None
        proc = await asyncio.create_subprocess_exec(
            str(script),
            message or "plan work",
            cwd=str(d),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_bytes, err_bytes = await proc.communicate()
        if proc.returncode != 0:
            raise RepoError(
                "commit_failed",
                f"git branch-commit on {d} failed: "
                f"{(err_bytes or out_bytes).decode(errors='replace').strip()[-300:]}",
                project=proj.name,
                checkout=str(d),
            )
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        after = await self._ref_sha(d, "HEAD") or None
        probe = await self._checkout_probe(d)
        return {
            "project": proj.name,
            "agent_user": user.name,
            "checkout": str(d),
            "branch": await self._current_branch(d),
            "committed": bool(after and after != before),
            "before_sha": before,
            "head": after,
            "dirty": probe["dirty"] if probe else None,
            "output": out_bytes.decode(errors="replace").strip()[-400:],
        }

    async def repo_archive_dirty(
        self, project: str, checkout: str | None = "main"
    ) -> dict[str, Any]:
        """Snapshot a checkout's uncommitted work onto an
        ``archive-dirty/<branch>/<n>`` branch — the drawer's
        shelve-style remedy for a dirty checkout. The worktree keeps
        its original ref and comes back clean; ``<n>`` is the smallest
        free positive int (always numbered — git cannot hold both
        ``archive-dirty/b`` and ``archive-dirty/b/2``). A clean tree
        refuses with ``not_dirty``."""
        user, proj, pdir = await self._resolve_repo_project(project)
        d = await self._select_repo_checkout(proj, pdir, checkout)
        await self._repo_checkout_guard(d, proj)
        probe = await self._checkout_probe(d)
        if probe is None:
            raise RepoError(
                "probe_failed",
                f"cannot read git state on {d}",
                project=proj.name,
                checkout=str(d),
            )
        if not probe["dirty"]:
            raise RepoError(
                "not_dirty",
                f"{d} has no uncommitted work to archive",
                status=409,
                project=proj.name,
                checkout=str(d),
            )
        branch = probe.get("branch") or ""
        if not branch:
            sha = await self._ref_sha(d, "HEAD")
            branch = f"detached-{sha[:7] or 'unborn'}"
        n = 1
        while await self._ref_exists(
            d, f"refs/heads/archive-dirty/{branch}/{n}"
        ):
            n += 1
        target = f"archive-dirty/{branch}/{n}"
        await self._snapshot_dirty(d, target, "archive dirty work")
        await self._repo_perms(
            d, user.name, worktree=proj.kind != KIND_SECRETARY_HOME
        )
        await self._ensure_safe_directories(user.name, d)
        after = await self._checkout_probe(d)
        return {
            "project": proj.name,
            "agent_user": user.name,
            "checkout": str(d),
            "archive_branch": target,
            "head": await self._ref_sha(d, "HEAD") or None,
            "files": probe["files"],
            "bytes": probe["bytes"],
            "dirty": bool(after and after["dirty"]),
        }

    async def provision_project(
        self,
        project: str,
        steps: "list[str] | None" = None,
        checkout: str | None = "main",
    ) -> dict[str, Any]:
        """Run the provisioning lifecycle (setup_user/setup_project)
        on demand — no plan dispatch, same env contract and
        structured lifecycle errors."""
        if self._lifecycle is None:
            raise RepoError(
                "no_agent_users",
                "provisioning requires agent_users config (legacy "
                "mode has no lifecycle)",
            )
        user, proj, pdir = await self._resolve_repo_project(project)
        if checkout not in (None, "", "main"):
            raise BlueError(
                "project_provision provisions the main checkout only"
            )
        steps = list(steps or _PROVISION_STEPS)
        bad = [s for s in steps if s not in _PROVISION_STEPS]
        if bad:
            raise BlueError(
                f"invalid provision step(s) {bad} — allowed: "
                f"{', '.join(_PROVISION_STEPS)}"
            )
        lc = _LifecycleContext(user, proj, pdir)
        scripts = self._effective_scripts(lc)
        results: list[dict[str, Any]] = []
        for step in steps:
            if step == "setup_user":
                # Per-backend provisioning: each backend's binary+auth
                # checks run under its own env contract.
                for backend in AGENTS:
                    backend_lc = replace(lc, agent=backend)
                    results.append(
                        await self._lifecycle.run(
                            step,
                            self._script_env(backend_lc, step=step),
                            scripts=scripts,
                        )
                    )
                    self._setup_users_done.add((backend, user.name))
                continue
            results.append(
                await self._lifecycle.run(
                    step,
                    self._script_env(lc, step=step),
                    scripts=scripts,
                )
            )
            if step == "setup_project":
                self._setup_projects_done.add((user.name, proj.name))
        out: dict[str, Any] = {
            "project": proj.name,
            "agent_user": user.name,
            "checkout": str(pdir),
            "steps": steps,
            "results": results,
        }
        if "setup_project" in steps:
            # Explicit admin op: always re-assert (and report) the
            # agent's safe.directory entry — the helper is idempotent.
            self._safe_dirs_done.discard((user.name, str(pdir)))
            out[SAFE_DIR_STEP] = await self._ensure_safe_directories(
                user.name, pdir
            )
        return out

    # -- worker exec ---------------------------------------------------------
    # Arbitrary shell command inside this sidecar's runtime (the worker
    # container for docker users) — the secretary's escape hatch for
    # checkout states the fixed repo ops can't repair. Privileged like
    # repo_admin: no allowlist; the bounds are the configured-project
    # cwd resolution, a capped timeout and bounded output.

    async def exec(
        self,
        project: str,
        command: str,
        *,
        checkout: str | None = "main",
        cwd: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Run ``command`` through ``bash -lc`` as the sidecar's own
        user. The working dir is the project's checkout (``main`` or a
        verified ``<project>-N``); ``cwd`` overrides it — absolute, or
        relative to that checkout. A non-zero exit is a normal result
        (``exit_code``), not an error."""
        command = command or ""
        if not command.strip():
            raise RepoError("invalid_command", "command is empty")
        try:
            timeout = (
                _EXEC_DEFAULT_TIMEOUT_S
                if timeout_s is None
                else float(timeout_s)
            )
        except (TypeError, ValueError):
            raise RepoError(
                "invalid_timeout", f"invalid timeout_s {timeout_s!r}"
            ) from None
        if not timeout > 0:
            raise RepoError(
                "invalid_timeout", f"timeout_s must be > 0 (got {timeout})"
            )
        timeout = min(timeout, _EXEC_MAX_TIMEOUT_S)
        user, proj, pdir = await self._resolve_repo_project(project)
        d = await self._select_repo_checkout(proj, pdir, checkout)
        wd = d
        if cwd and str(cwd).strip():
            p = Path(str(cwd).strip()).expanduser()
            wd = p if p.is_absolute() else d / p
        if not wd.is_dir():
            raise RepoError(
                "cwd_missing",
                f"working directory {wd} does not exist"
                + ("" if cwd else " — the checkout is not provisioned "
                   "(pass cwd to run elsewhere)"),
                project=proj.name,
                cwd=str(wd),
            )
        env = {
            k: v
            for k, v in session_env().items()
            if not k.startswith(_EXEC_ENV_DROP_PREFIXES)
        }
        shell = shutil.which("bash") or "/bin/sh"
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            shell, "-lc", command,
            cwd=str(wd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Own process group so a timeout kills the whole tree.
            start_new_session=True,
        )
        out_cap, err_cap = _BoundedCapture(), _BoundedCapture()
        readers = [
            asyncio.ensure_future(out_cap.drain(proc.stdout)),
            asyncio.ensure_future(err_cap.drain(proc.stderr)),
        ]
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            timed_out = True
            _kill_group(proc.pid)
            await proc.wait()
        except asyncio.CancelledError:
            _kill_group(proc.pid)
            for r in readers:
                r.cancel()
            raise
        _, pending = await asyncio.wait(
            readers, timeout=_EXEC_DRAIN_GRACE_S
        )
        for r in pending:
            r.cancel()
        duration = round(time.monotonic() - started, 3)
        warnings: list[str] = []
        if (d / ".git").exists():
            # The command ran as the caller — re-assert the shared
            # group-perm model on the checkout like every mutating
            # repo op does. Best-effort: report, never fail the call.
            try:
                await self._repo_perms(
                    d,
                    user.name,
                    worktree=proj.kind != KIND_SECRETARY_HOME,
                )
            except BlueError as e:
                warnings.append(f"perm fixup on {d} failed: {e}")
        log.info(
            "exec project=%s cwd=%s rc=%s timed_out=%s duration=%.1fs",
            proj.name, wd, proc.returncode, timed_out, duration,
        )
        return {
            "project": proj.name,
            "agent_user": user.name,
            "cwd": str(wd),
            "command": command,
            "exit_code": proc.returncode,
            "stdout": out_cap.text(),
            "stderr": err_cap.text(),
            "duration_s": duration,
            "timed_out": timed_out,
            "timeout_s": timeout,
            "truncated": out_cap.truncated or err_cap.truncated,
            **({"warnings": warnings} if warnings else {}),
        }

    async def shutdown(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        self._store_cache.clear()
        for entry in entries:
            try:
                await entry.session.close()
            except Exception:
                log.exception("error closing session %s", entry.blue_id)
        # The idle-conn reaper is perpetual — cancel it before the
        # bg-task gather or shutdown would wait on it forever. Same
        # for pending process sweeps (an up-to-`user_delay_s` sleep).
        if self._acp_reaper_task is not None:
            self._acp_reaper_task.cancel()
            self._acp_reaper_task = None
        for task in self._sweep_tasks:
            task.cancel()
        self._user_sweep_tasks.clear()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        for key, conn in list(self._devin_conns.items()):
            try:
                await conn.shutdown()
            except Exception:
                log.exception("error shutting down devin acp connection %s", key)
        self._devin_conns.clear()
        for key, conn in list(self._opencode_conns.items()):
            try:
                await conn.shutdown()
            except Exception:
                log.exception("error shutting down opencode acp connection %s", key)
        self._opencode_conns.clear()
        for key, conn in list(self._echo_conns.items()):
            try:
                await conn.shutdown()
            except Exception:
                log.exception("error shutting down echo acp connection %s", key or "<caller>")
        self._echo_conns.clear()

    # convenience for tests / CLI ---------------------------------------------------
    @property
    def project_dir(self, cwd: str) -> Path:
        return blue_agent_dir(cwd)
