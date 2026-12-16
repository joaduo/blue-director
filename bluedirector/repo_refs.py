"""Shared "merged vs ahead" ref probes for plan queues and dispatch.

One computation answers both questions the queue/dispatch layer asks
of a checkout repo: "did this head reach the main line?" (plan-queue
merge detection, rebase-on-merge) and "which local branches still
hold work the default hasn't seen?" (the fresh-dispatch divergence
guard). All probes are read-only ``git -C`` calls; any failure
(missing dir, not a repo, no git binary) degrades to 'no refs to
compare' — callers decide which direction is safe.

Repo-layer boundary: this module is the read-only probe surface.
Writes live elsewhere — ``bsec.gitserver`` (host wire verbs +
store lifecycle), ``git_workspace`` (in-container twin),
``repo_manager`` (blue-repo ops on mounted volumes). See the
module map in ``docs/project-features/bluedirector.md``.
"""

import subprocess
from pathlib import Path
from typing import Optional

# The bookkeeping namespace repo_status/repo_sync/dispatch fetches
# mirror the configured source's branch tips into — same constant as
# the broker (`refs/blue-agent/source/*`).
SOURCE_TRACK = "refs/blue-agent/source"

MAIN = "main"

# Archived-branch namespaces — refs under these are abandoned work,
# never divergence blockers. `archive/<name>` is what repo_branch's
# `archive` action writes; `DELETEME--*` is the manual prefix already
# used in the checkouts.
ARCHIVE_PREFIX = "archive/"
DELETEME_PREFIX = "DELETEME--"


def archived_branch(name: str) -> bool:
    """A branch name already parked out of the way."""
    return name.startswith(ARCHIVE_PREFIX) or name.startswith(
        DELETEME_PREFIX
    )


def _git(d: Path, *args: str):
    """One read-only ``git -C d`` probe — CompletedProcess or None.
    Mirrors the secretary's ``_checkout_git_info`` probes: any failure
    (missing dir, not a repo, no git binary) just means 'no refs to
    compare'."""
    try:
        return subprocess.run(
            ["git", "-C", str(d), *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        return None


def repo_source(repo: str) -> "tuple[str, bool]":
    """(location, is_local) of a project's configured ``repo:`` —
    same local-path shape test as the broker (``_repo_source``)."""
    repo = (repo or "").strip()
    if repo.startswith(("/", "./", "../", "~")):
        p = Path(repo).expanduser()
        return str(p if p.is_absolute() else p.resolve()), True
    return repo, False


def default_branch(pdir: Path, src: str, is_local: bool) -> str:
    """The repo's default branch name, resolved like the broker's
    dispatch base (``setup_plan.sh`` mode=new): a local-path
    source's own checked-out branch, else the checkout's
    ``origin/HEAD`` with a main/master probe as fallback."""
    if is_local:
        r = _git(
            Path(src), "symbolic-ref", "--quiet", "--short", "HEAD"
        )
        return r.stdout.strip() if r and r.returncode == 0 else ""
    r = _git(
        pdir,
        "symbolic-ref",
        "--quiet",
        "--short",
        "refs/remotes/origin/HEAD",
    )
    name = (
        r.stdout.strip().split("/", 1)[-1]
        if r and r.returncode == 0
        else ""
    )
    if name:
        return name
    for b in (MAIN, "master"):
        for ref in (f"refs/remotes/origin/{b}", f"refs/heads/{b}"):
            r = _git(pdir, "rev-parse", "--verify", "--quiet", ref)
            if r and r.returncode == 0:
                return b
    return ""


def default_names(resolved: str) -> "set[str]":
    """The branch names treated as the main line itself — never
    divergence blockers, never archivable."""
    return {b for b in (resolved, MAIN, "master") if b}


def main_refs(pdir: Path, src: str, is_local: bool) -> "tuple[str, list]":
    """(default branch name, verified refnames) the head being an
    ancestor of means 'already landed upstream' — the same ref
    family a fresh dispatch bases on: the remote-tracking default,
    the configured source's mirror, and the local branch."""
    name = default_branch(pdir, src, is_local)
    refs: list = []
    for b in dict.fromkeys((name, MAIN, "master")):
        if not b:
            continue
        for refname in (
            f"refs/remotes/origin/{b}",
            f"{SOURCE_TRACK}/{b}",
            f"refs/heads/{b}",
        ):
            if refname in refs:
                continue
            r = _git(
                pdir, "rev-parse", "--verify", "--quiet", refname
            )
            if r and r.returncode == 0:
                refs.append(refname)
    return name, refs


def is_ancestor(pdir: Path, head: str, refs: list) -> bool:
    """``head`` is reachable from at least one ref — merged."""
    for ref in refs:
        r = _git(pdir, "merge-base", "--is-ancestor", head, ref)
        if r is not None and r.returncode == 0:
            return True
    return False


def local_branches(pdir: Path) -> "Optional[list[str]]":
    """Names under ``refs/heads/*`` — None when the dir can't be
    probed (not a repo, no git)."""
    r = _git(
        pdir,
        "for-each-ref",
        "--format=%(refname:strip=2)",
        "refs/heads",
    )
    if r is None or r.returncode != 0:
        return None
    return [n.strip() for n in r.stdout.splitlines() if n.strip()]


def unmerged_branches(
    pdir: Path, refs: list, resolved_default: str = ""
) -> "Optional[list[str]]":
    """Local branch names whose tip is NOT an ancestor of any
    default ref — work a fresh dispatch would strand. The default
    names themselves and archived (``archive/*`` / ``DELETEME--*``)
    refs are excluded. None when the repo is unverifiable (no
    default refs resolved, or the dir can't be probed) — callers
    fail open, never hard-block on a repo they can't see."""
    if not refs:
        return None
    names = local_branches(pdir)
    if names is None:
        return None
    defaults = default_names(resolved_default)
    return [
        n
        for n in names
        if n not in defaults
        and not archived_branch(n)
        and not is_ancestor(pdir, f"refs/heads/{n}", refs)
    ]
