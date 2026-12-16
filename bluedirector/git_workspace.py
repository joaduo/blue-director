"""Secretary-side scratch git workspace (docker runtime).

A containerized secretary cannot see the agent users' checkouts —
no host paths exist inside the container — but it may still need
git refs of its own: plan-queue merge detection ("did this head
land on main?"), and eventually merge/commit/push operations the
secretary runs in its own context.

``BLUE_GIT_WORKSPACE`` (set by ``bsec docker secretary up``) points
at a scratch dir — the ``blue-director-<env>-git`` named volume —
where the secretary keeps plain clones of the projects' canonical
sources: the gitserver is the source of truth for every agent
user, so cloning it answers "landed on main" exactly. Sources are
reached over ``host.docker.internal:<keeper port>`` — the
gitserver is external to every docker daemon (the retired
``gitserver`` net alias still resolves via ~/.ssh/config for
pre-migration ``repo:`` entries). Unset (host mode) every helper
degrades to None and callers probe the declared checkout dir like
before.

Repo-layer boundary: this is the in-container twin of the host
helpers in ``bsec.gitserver`` (``delete_merged_branch`` exists in
both — ``secretary/tools.py`` picks by importability, since ``bsec``
isn't staged in the image). ``repo_manager`` owns director-side
blue-repo ops on the mounted worker volumes; ``repo_refs`` owns
read-only probes. The map: ``docs/project-features/bluedirector.md``.
"""

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

ENV_VAR = "BLUE_GIT_WORKSPACE"

# The ONE destructive-shaped wire op the gitserver allows — its
# precondition (branch merged into the repo's default) is enforced
# inside the container by docker/gitserver/blue-gitserver-delete-merged.
DELETE_MERGED_VERB = "blue-gitserver-delete-merged"
# The metadata wire verb — annotated `session/<id>` tags on pushed
# worker heads (namespace + immutability enforced server-side).
TAG_VERB = "blue-gitserver-tag"
# The fast-forward-only merge verb — CAS update-ref moving
# refs/heads/<target> onto refs/heads/<branch>'s tip.
MERGE_VERB = "blue-gitserver-merge"


class MergeRefused(RuntimeError):
    """A wire-verb merge refusal carrying the verb's first-word
    stdout code (``non_fast_forward``, ``target_moved``,
    ``missing_ref``…) so API callers can relay it."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
_SSH_URL_RE = re.compile(
    r"^ssh://[^/@\s]+@(?P<host>[A-Za-z0-9.-]+)"
    r"(?::(?P<port>[0-9]+))?/(?P<path>\S+)$"
)
# Hosts that mean "the shared gitserver" inside a container — the
# canonical host-gateway form and the retired net alias (the ssh
# config maps both to the seeded key + host.docker.internal).
_STORE_HOSTS = ("gitserver", "host.docker.internal")


def _store_ssh_argv(m: "re.Match") -> list:
    """``ssh`` argv prefix targeting the store URL's host + port —
    the ~/.ssh/config Host entries supply the seeded identity."""
    argv = ["ssh", "-o", "BatchMode=yes"]
    if m.group("port"):
        argv += ["-p", m.group("port")]
    argv.append(f"git@{m.group('host')}")
    return argv


def workspace() -> "Optional[Path]":
    """The configured scratch dir, or None (host mode)."""
    spec = (os.environ.get(ENV_VAR) or "").strip()
    return Path(spec).expanduser() if spec else None


def scratch_checkout(project: str, src: str) -> "Optional[Path]":
    """A scratch clone of the project's canonical source inside the
    workspace — cloned on first use, fetched (best-effort) on each
    call. ``src`` is the project's ``repo:`` URL (typically
    ``ssh://git@host.docker.internal:<port>/<project>.git``);
    local-path sources are
    refused — inside the container they don't exist, and on the
    host the workspace is never set. None when the workspace is
    unset, ``src`` is empty, or the clone/fetch fails — a False
    downstream ("not merged") is the safe direction."""
    ws = workspace()
    if ws is None or not src:
        return None
    if src.startswith(("/", "./", "../", "~")):
        return None
    d = ws / project
    if not (d / ".git").exists():
        if d.exists():
            return None  # unexpected content — never clobber
        try:
            ws.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        try:
            r = subprocess.run(
                ["git", "clone", "--quiet", src, str(d)],
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except Exception as e:
            logger.warning("git_workspace: clone %s failed: %s", src, e)
            return None
        if r.returncode != 0:
            logger.warning(
                "git_workspace: clone %s failed: %s",
                src,
                (r.stderr or "").strip()[-200:],
            )
            return None
    else:
        try:
            subprocess.run(
                ["git", "-C", str(d), "fetch", "--quiet", "origin"],
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except Exception:
            pass  # stale refs are fine — a false negative just keeps chaining
    return d


def delete_merged_branch(repo: str, branch: str) -> dict:
    """Container-side merged-branch delete — issues the gitserver's
    guarded ``blue-gitserver-delete-merged`` verb over the seeded
    ssh identity (the ``gitserver``/``host.docker.internal`` Host
    entries in ~/.ssh/config). Host callers
    use ``bsec.gitserver.delete_merged_branch`` — bsec isn't staged
    in the director image. Raises on refusal (unmerged branch,
    unknown repo, non-gitserver source) — the precondition is
    enforced server-side either way."""
    if not branch:
        raise ValueError("branch required")
    m = _SSH_URL_RE.match((repo or "").strip())
    if m is None or m.group("host") not in _STORE_HOSTS:
        raise ValueError(
            "delete-merged needs an ssh:// gitserver source "
            f"(host.docker.internal:<port>) inside the container: "
            f"{repo!r}"
        )
    name = Path(m.group("path")).name
    if not name.endswith(".git"):
        raise ValueError(f"repo URL path is not a bare repo: {repo!r}")
    r = subprocess.run(
        [
            *_store_ssh_argv(m),
            f"{DELETE_MERGED_VERB} {name} {branch}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"delete-merged refused: "
            f"{(r.stderr or r.stdout or '').strip()[-300:]}"
        )
    return {
        "repo": name,
        "deleted": branch,
        "via": f"ssh://git@{m.group('host')}",
        "output": (r.stdout or "").strip(),
    }


def merge_branch(
    repo: str, branch: str, target: "Optional[str]" = None
) -> dict:
    """Container-side branch merge — issues the gitserver's
    ``blue-gitserver-merge`` verb over the seeded ssh identity: a
    fast-forward-only compare-and-swap ``update-ref`` on
    refs/heads/<target> (the repo's default branch when target is
    omitted). No worktree is involved — the merge reads store refs
    only, so it can run while the owning worker is still busy (it
    merges whatever head was last pushed). Host callers use
    ``bsec.gitserver.merge_branch`` — bsec isn't staged in the
    director image. ``MergeRefused.code`` carries the verb's
    refusal word (``non_fast_forward``, ``target_moved``…)."""
    branch = (branch or "").strip()
    if not branch or any(c in branch for c in " \t\n"):
        raise ValueError(f"bad branch name: {branch!r}")
    target = (target or "").strip()
    if any(c in target for c in " \t\n"):
        raise ValueError(f"bad merge target: {target!r}")
    m = _SSH_URL_RE.match((repo or "").strip())
    if m is None or m.group("host") not in _STORE_HOSTS:
        raise ValueError(
            "gitserver merge needs an ssh:// gitserver source "
            f"(host.docker.internal:<port>) inside the container: "
            f"{repo!r}"
        )
    name = Path(m.group("path")).name
    if not name.endswith(".git"):
        raise ValueError(f"repo URL path is not a bare repo: {repo!r}")
    wire = f"{MERGE_VERB} {name} {branch} {target}".strip()
    r = subprocess.run(
        [*_store_ssh_argv(m), wire],
        capture_output=True,
        text=True,
        timeout=30,
    )
    out = (r.stdout or "").strip()
    if r.returncode != 0:
        words = out.split()
        code = words[0] if words else "merge_refused"
        detail = (r.stderr or "").strip() or out
        raise MergeRefused(code, detail[-300:])
    words = out.split()
    return {
        "repo": name,
        "branch": branch,
        "target": target or None,
        "sha": words[-1] if words else "",
        "state": words[0] if words else "merged",
        "via": f"ssh://git@{m.group('host')}",
        "output": out,
    }


def tag_session(
    repo: str, tag: str, target: str, message: str = ""
) -> dict:
    """Container-side session tag — issues the gitserver's
    ``blue-gitserver-tag`` verb over the seeded ssh identity after a
    finished worker's branch is published. Host callers use
    ``bsec.gitserver.tag_session`` — bsec isn't staged in the
    director image. Same rules as the wire verb: ``session/<id>``
    names only, immutable tags (same-target re-runs report
    ``exists``)."""
    if not tag.startswith("session/") or len(tag) == len("session/") \
            or any(c in tag for c in " \t\n"):
        raise ValueError(f"tag must be session/<id>: {tag!r}")
    m = _SSH_URL_RE.match((repo or "").strip())
    if m is None or m.group("host") not in _STORE_HOSTS:
        raise ValueError(
            "session tagging needs an ssh:// gitserver source "
            f"(host.docker.internal:<port>) inside the container: "
            f"{repo!r}"
        )
    name = Path(m.group("path")).name
    if not name.endswith(".git"):
        raise ValueError(f"repo URL path is not a bare repo: {repo!r}")
    if any(c in (target or "") for c in " \t\n"):
        raise ValueError(f"bad tag target: {target!r}")
    wire_msg = " ".join((message or "").split())
    r = subprocess.run(
        [
            *_store_ssh_argv(m),
            f"{TAG_VERB} {name} {tag} {target} {wire_msg}".strip(),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    out = (r.stdout or "").strip()
    if r.returncode != 0:
        raise RuntimeError(
            f"session tag refused: "
            f"{(r.stderr or out or '').strip()[-300:]}"
        )
    words = out.split()
    return {
        "repo": name,
        "tag": tag,
        "sha": words[-1] if words else "",
        "state": words[0] if words else "tagged",
        "via": f"ssh://git@{m.group('host')}",
    }


def remote_refs(repo: str) -> dict:
    """Container-side heads + ``session/*`` tags listing — read-only
    ``git ls-remote`` over the default ssh config (the ``gitserver``
    host alias resolves the seeded key). Host callers use
    ``bsec.gitserver.remote_refs``. Works against any ssh:// source —
    local paths simply fail (no host paths exist in here)."""
    repo = (repo or "").strip()
    if not repo:
        raise ValueError("project has no configured repo")
    r = subprocess.run(
        ["git", "ls-remote", repo,
         "HEAD", "refs/heads/*", "refs/tags/session/*"],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"ls-remote failed: {(r.stderr or '').strip()[-300:]}"
        )
    head = None
    heads: dict = {}
    session_tags: dict = {}
    for line in (r.stdout or "").splitlines():
        sha, _, ref = line.partition("\t")
        if ref == "HEAD":
            head = sha
        elif ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/"):]] = sha
        elif ref.startswith("refs/tags/session/"):
            name = ref[len("refs/tags/"):]
            if name.endswith("^{}"):
                session_tags[name[:-3]] = sha   # annotated → peeled commit
            elif name not in session_tags:
                session_tags[name] = sha        # lightweight → tip commit
    return {
        "repo": repo,
        "head": head,
        "heads": heads,
        "session_tags": session_tags,
    }
