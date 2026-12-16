"""Director-side repo manager for ``agent.runner.docker_git: secagent``.

The director — not the secagent — is the git actor for docker-managed
projects. Worker ``*-projects`` volumes mount into the director
container rw at the SAME absolute path the worker sees (worktree
``gitdir:``/``commondir`` metadata stores absolute paths); the
secagent keeps them read-only for journal/state inspection.

Every op is a subprocess call to ``scripts/repo/blue-repo`` — the
bash script baked into the director image (``/usr/local/bin/blue-repo``)
and shipped in-repo for host runs and manual parity. The module is a
thin caller: it resolves the managed user/project to the script's
``--root/--project/--repo`` args, serializes ops per worker (one lock
per managed user — the script is invoked one at a time), parses the
JSON result, and maps the script's ``{"code","message","status"}``
stderr contract onto :class:`BlueApiError` so callers keep the same
error surface the secagent endpoint produced.

The managed-user map mirrors the old ``repo_manager.users`` config
block, built here from the runner payload's ``agent_users`` (docker
entries only — host users' repos are served by their sidecar's own
``/repo/*`` verbs)::

    {"<worker>": {"projects_root": "/home/<worker>/projects",
                  "projects": {"<project>": {"repo": ..., "branch": ...}}}}

Repo-layer boundary — siblings with deliberately separate scopes
(merging would couple the host and docker paths; see the module map
in ``docs/project-features/bluedirector.md``): ``bsec.gitserver`` owns
the canonical store's lifecycle and the host-side wire-verb callers;
``git_workspace`` owns the secretary's scratch clones inside the
director container (incl. the in-container ``delete_merged_branch``
twin — ``bsec`` isn't staged there); ``repo_refs`` owns read-only
``git -C`` probes shared by dispatch and plan queues.
"""

import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path

from .sidecar_client import BlueApiError

log = logging.getLogger(__name__)

# dispatcher.DOCKER_RUNTIME — duplicated literally because dispatcher
# imports this module (no import cycle).
_DOCKER_RUNTIME = "docker"

# The in-repo script — also installed into the director image as
# /usr/local/bin/blue-repo. BLUE_REPO_SCRIPT overrides for tests.
_REPO_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "repo" / "blue-repo"
)


def _script_path() -> str:
    override = (os.environ.get("BLUE_REPO_SCRIPT") or "").strip()
    if override:
        return override
    on_path = shutil.which("blue-repo")
    if on_path:
        return on_path
    if _REPO_SCRIPT.is_file():
        return str(_REPO_SCRIPT)
    raise BlueApiError(
        400,
        {
            "code": "repo_manager_disabled",
            "message": "blue-repo script not found (PATH, "
            "BLUE_REPO_SCRIPT, scripts/repo/blue-repo)",
            "status": 400,
        },
    )


def _container_projects_root(user: str, spec: dict) -> "str | None":
    """The worker's projects dir as seen inside every container —
    same path math the compose seed used for the secagent's
    ``repo_manager`` block: ``path`` relative resolves under
    ``/home/<user>``."""
    p = ((spec or {}).get("path") or "~/projects").strip() or "~/projects"
    home = f"/home/{user}"
    if p.startswith("~/"):
        p = home + p[1:]
    if not p.startswith("/"):
        p = f"{home}/{p}"
    # Normalize `.`/`..`/duplicate separators without touching the fs.
    return os.path.normpath(p)


class RepoManager:
    """Thin per-worker-serialized caller of the ``blue-repo`` script."""

    def __init__(self, users: "dict | None" = None):
        self._users = dict(users or {})
        self._locks: "dict[str, threading.Lock]" = {}

    @classmethod
    def from_agent_users(cls, agent_users: dict) -> "RepoManager":
        """Build the managed map from a runner ``agent_users`` block —
        docker-runtime users only."""
        users = {}
        for name, spec in (agent_users or {}).items():
            spec = spec or {}
            if spec.get("runtime") != _DOCKER_RUNTIME:
                continue
            users[name] = {
                "projects_root": _container_projects_root(name, spec),
                "projects": {
                    p: {
                        "repo": (ps or {}).get("repo") or "",
                        "branch": (ps or {}).get("branch"),
                    }
                    for p, ps in (spec.get("projects") or {}).items()
                },
            }
        return cls(users)

    # -- resolution ------------------------------------------------------

    def _resolve(self, user: str, project: str) -> "tuple[str, str]":
        """(projects_root, configured repo) or raise the same codes the
        secagent endpoint used."""
        muser = self._users.get(user)
        if muser is None:
            raise BlueApiError(
                404,
                {
                    "code": "unknown_user",
                    "message": f"{user!r} is not a managed worker — "
                    "managed users: "
                    f"{', '.join(sorted(self._users)) or '(none)'}",
                    "status": 404,
                },
            )
        root = (muser.get("projects_root") or "").strip()
        if not root:
            raise BlueApiError(
                400,
                {
                    "code": "invalid_config",
                    "message": f"managed user {user!r} has no "
                    "projects_root",
                    "status": 400,
                },
            )
        mproj = (muser.get("projects") or {}).get(project)
        if mproj is None:
            raise BlueApiError(
                404,
                {
                    "code": "unknown_project",
                    "message": f"unknown managed project {project!r} "
                    f"for {user!r} — configured: "
                    f"{', '.join(sorted(muser.get('projects') or {})) or '(none)'}",
                    "status": 404,
                },
            )
        return root, mproj.get("repo") or ""

    # -- process spawn ----------------------------------------------------

    def _run(self, user: str, argv: "list[str]") -> dict:
        """Serialize per worker, spawn the script, map the error
        contract. stdout is one JSON object; a non-zero exit carries a
        JSON ``{"code","message","status",...}`` on stderr (plain text
        for the old ``BlueError``-shaped refusals)."""
        cmd = [_script_path(), *argv]
        lock = self._locks.setdefault(user, threading.Lock())
        with lock:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=600,
                    env={
                        **os.environ,
                        "GIT_TERMINAL_PROMPT": "0",
                    },
                )
            except FileNotFoundError as e:
                raise BlueApiError(
                    400,
                    {
                        "code": "repo_manager_disabled",
                        "message": f"blue-repo failed to launch: {e}",
                        "status": 400,
                    },
                ) from e
        if proc.returncode != 0:
            self._raise(proc)
        try:
            return json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            raise BlueApiError(
                400,
                {
                    "code": "repo_script_output",
                    "message": "blue-repo emitted unparseable stdout: "
                    f"{(proc.stdout or '').strip()[-200:]}",
                    "status": 400,
                },
            )

    @staticmethod
    def _raise(proc: subprocess.CompletedProcess) -> None:
        err = (proc.stderr or "").strip()
        try:
            details = json.loads(err)
        except json.JSONDecodeError:
            details = None
        if isinstance(details, dict) and details.get("code"):
            status = details.pop("status", 400) or 400
            raise BlueApiError(status, details)
        # Plain-text refusal — the BlueError shape (always a 400).
        raise BlueApiError(
            400, err or f"blue-repo exited {proc.returncode}"
        )

    # -- operations ---------------------------------------------------------

    def prepare(
        self,
        user: str,
        project: str,
        *,
        worktree: "str | None" = None,
        checkout: "str | None" = None,
        source_ref: "str | None" = None,
        fetch: bool = True,
        pull: bool = False,
    ) -> dict:
        """Clone/fetch + resolve the dispatch checkout — the managed
        ``repo_prepare`` (``pull`` is the managed source_to_agent)."""
        root, repo = self._resolve(user, project)
        argv = [
            "prepare",
            "--root", root,
            "--project", project,
            "--repo", repo,
            "--agent-user", user,
        ]
        if worktree:
            argv += ["--worktree", str(worktree)]
        if checkout:
            argv += ["--checkout", str(checkout)]
        if source_ref:
            argv += ["--source-ref", str(source_ref)]
        if not fetch:
            argv += ["--no-fetch"]
        if pull:
            argv += ["--pull"]
        out = self._run(user, argv)
        out.setdefault("agent_user", user)
        out.setdefault("project", project)
        return out

    def publish(
        self,
        user: str,
        project: str,
        *,
        ref: "str | None" = None,
        target_ref: "str | None" = None,
        checkout: str = "main",
    ) -> dict:
        """Push the checkout's ref to the core-net gitserver — the
        managed agent_to_source."""
        root, repo = self._resolve(user, project)
        argv = [
            "publish",
            "--root", root,
            "--project", project,
            "--repo", repo,
            "--agent-user", user,
            "--checkout", checkout or "main",
        ]
        if ref:
            argv += ["--ref", str(ref)]
        if target_ref:
            argv += ["--target-ref", str(target_ref)]
        out = self._run(user, argv)
        out.setdefault("agent_user", user)
        out.setdefault("project", project)
        return out

    def commit(
        self,
        user: str,
        project: str,
        *,
        checkout: str = "main",
        message: "str | None" = None,
    ) -> dict:
        """``git branch-commit`` on the checkout — the plan queue's
        chain step."""
        root, _ = self._resolve(user, project)
        argv = [
            "commit",
            "--root", root,
            "--project", project,
            "--checkout", checkout or "main",
        ]
        if message:
            argv += ["--message", str(message)]
        out = self._run(user, argv)
        out.setdefault("project", project)
        return out

    def cleanup(
        self,
        user: str,
        project: str,
        *,
        checkout: str = "main",
        branches: "list[str] | None" = None,
        keep_branch: bool = False,
    ) -> dict:
        """Post-merge housekeeping on the checkout — land on the
        synced default branch and drop the merged LOCAL branches
        (``branches`` are the delete candidates; the store is never
        touched). ``keep_branch`` skips the switch — the drained-queue
        path keeps the worker's branch and only deletes."""
        root, repo = self._resolve(user, project)
        argv = [
            "cleanup",
            "--root", root,
            "--project", project,
            "--repo", repo,
            "--checkout", checkout or "main",
        ]
        for b in branches or []:
            argv += ["--branch", str(b)]
        if keep_branch:
            argv += ["--keep-branch"]
        out = self._run(user, argv)
        out.setdefault("project", project)
        return out

    def merge(
        self,
        user: str,
        repo: str,
        branch: str,
        target: "str | None" = None,
    ) -> dict:
        """The gitserver-side merge verb — fast-forward
        refs/heads/<target> (the repo default when omitted) onto
        refs/heads/<branch>'s tip, no checkout involved. Refusals
        (``non_fast_forward``, ``target_moved``…) arrive as
        BlueApiError with the verb's code."""
        argv = ["merge", "--repo", repo, "--branch", branch]
        if target:
            argv += ["--target", target]
        return self._run(user, argv)
