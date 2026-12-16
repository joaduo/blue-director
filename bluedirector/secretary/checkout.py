"""Secretary checkout/repo ops: project checkouts, merges, the
projects-drawer overview probes and dispatch start/finish publish
(mixed into ``Secretary``).
"""

import logging
import os
import subprocess
import threading
from pathlib import Path
from typing import Optional
from .. import finish_mark
from ..claims import CheckoutClaims
from ..dispatcher import (
    AgentDispatch,
    RunnerError,
)
from ..events import now_ms
from ..plan_queue import lane_key
from ..sidecar_client import BlueApiError
from .core import (
    MERGE_OFFER_TTL_MS,
    _sidecar_error,
)


logger = logging.getLogger(__name__)


class CheckoutMixin:
    """Project checkouts, merges, overview probes and dispatch-notify publishing."""

    def _claim_probe(self, d: AgentDispatch):
        """``probe(path) -> {branch, head, ...}`` for the claim
        registry — routed to the project's sidecar for every
        ``agent_users`` project (a containerized secretary can't see
        any checkout — docker users' containers or host users'
        dirs alike)."""
        entry = self.runner.project_entry(d.project)
        if entry and self._probes_sidecar(entry):
            def probe(path):
                # ``path`` came back through Path.resolve — compare
                # realpaths so macOS firmlinks (``/home`` ->
                # ``/System/Volumes/Data/home``) still match the
                # paths the sidecar reports.
                want = os.path.realpath(str(path))
                for info in self._checkout_infos(entry) or []:
                    if os.path.realpath(str(info.get("path"))) == want:
                        return info
                return {}

            return probe
        return lambda p: self._checkout_git_info(Path(p))

    def notify_started(self, d: AgentDispatch) -> None:
        """A dispatch took ownership of its checkout — write the
        claim the projects drawer's actions gate on, and reset the
        checkout's plan-queue lane when the dispatch is not the
        queue's own advance (fired by the runner at session create
        and for adopted live sessions)."""
        try:
            self.claims.claim(
                self.plan_queue.lane_key_for(
                    d.project, d.checkout or ""
                ),
                d,
                probe=self._claim_probe(d),
            )
        except Exception:
            logger.exception(
                "checkout claim failed for %s", d.blue_id
            )
        try:
            self.plan_queue.note_started(d)
        except Exception:
            logger.exception(
                "plan queue reset failed for %s", d.blue_id
            )

    def notify_resumed(self, d: AgentDispatch) -> None:
        """A follow-up message re-activated a terminal session —
        revive its plan-queue entry when an interrupt failed it."""
        try:
            self.plan_queue.note_resumed(d)
        except Exception:
            logger.exception(
                "plan queue resume failed for %s", d.blue_id
            )

    def _project_checkouts(self, path: Path) -> list:
        """Main checkout + verified `<name>-N` sibling worktrees —
        `git worktree list` is the source of truth (never naming alone,
        and other declared projects sharing the repo are excluded)."""
        out = [path]
        try:
            r = subprocess.run(
                ["git", "-C", str(path), "worktree", "list", "--porcelain"],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode != 0:
                return out
        except Exception:
            return out
        try:
            main = path.resolve()
        except OSError:
            main = path
        declared = set()
        for p in self.runner.projects.list():
            try:
                declared.add(str(Path(p["path"]).resolve()))
            except OSError:
                continue
        for line in r.stdout.splitlines():
            if not line.startswith("worktree "):
                continue
            try:
                wt = Path(line.split(" ", 1)[1]).resolve()
            except OSError:
                continue
            if wt == main or str(wt) in declared:
                continue
            base, sep, n = wt.name.rpartition("-")
            if (
                sep
                and n.isdigit()
                and base == main.name
                and wt.parent == main.parent
            ):
                out.append(wt)
        return out

    def _checkout_git_info(self, path: Path) -> dict:
        """branch + uncommitted stats for one checkout dir (same
        metric as the broker's clean-checkout gate)."""
        out = {"provisioned": (path / ".git").exists()}
        if not out["provisioned"]:
            return out
        git = lambda *a: subprocess.run(  # noqa: E731
            ["git", "-C", str(path), *a],
            capture_output=True, text=True, timeout=15,
        )
        r = git("rev-parse", "--abbrev-ref", "HEAD")
        branch = r.stdout.strip() if r.returncode == 0 else ""
        out["branch"] = branch if branch != "HEAD" else ""
        r = git("rev-parse", "HEAD")
        out["head"] = r.stdout.strip() if r.returncode == 0 else None
        r = git("status", "--porcelain", "-uall")
        entries = []
        for line in r.stdout.splitlines():
            if len(line) < 4:
                continue
            p = line[3:]
            if " -> " in p:
                p = p.split(" -> ", 1)[1]
            p = p.strip().strip('"')
            top = p.split("/", 1)[0]
            if not p or top in (".plans", ".plans-history", ".blue_agent"):
                continue
            if top == "plans" and line[:2] == "??":
                continue  # legacy plan drop dir, untracked (broker parity)
            entries.append((line[:2], p))
        out["dirty"] = bool(entries)
        out["files"] = len(entries)
        bytes_ = 0
        has_tracked = False
        for xy, p in entries:
            if xy == "??":
                try:
                    bytes_ += (path / p).stat().st_size
                except OSError:
                    pass
            else:
                has_tracked = True
        if has_tracked:
            r = git("diff", "HEAD")
            bytes_ += len(r.stdout.encode())
        out["bytes"] = bytes_
        out["large"] = bytes_ > 1024 * 1024
        return out

    @staticmethod
    def _probes_sidecar(p: "dict | None") -> bool:
        """Checkout probing is delegated for every ``agent_users``
        project — docker users via their container sidecar, host
        users via the env sidecar. Legacy ``projects_paths``
        entries (no ``agent_user``) have no sidecar that knows them
        and keep the local probe."""
        return bool((p or {}).get("agent_user"))

    def _live_repo_status(self, p: dict) -> "dict | None":
        """``repo_status(checkout="all")`` on the project's sidecar —
        the delegated probe. None when the sidecar is unreachable —
        the project then shows no checkouts, same as an
        unprovisioned project."""
        try:
            return self.runner.client_for(p["name"]).repo_status(
                p["name"], checkout="all"
            )
        except Exception:
            return None

    def _checkout_infos(self, p: dict) -> "list[dict] | None":
        """The delegated probe's checkout rows — the same live git
        fields the local ``_checkout_git_info`` probes
        (provisioned/branch/head/dirty/files/bytes + name/path/
        worktree), main checkout first."""
        st = self._live_repo_status(p)
        if st is None:
            return None
        return st.get("checkouts") or []

    def _status_default_branch(self, st: "dict | None") -> Optional[str]:
        """The drawer's merge target from a ``repo_status`` payload —
        the configured source's default ref, same rule as
        ``_merge_target`` minus a second sidecar call. None when
        unresolvable."""
        target = ((st or {}).get("comparison") or {}).get(
            "source_ref"
        ) or ((st or {}).get("source") or {}).get("branch")
        if not target or self._looks_like_sha(str(target)):
            return None
        return str(target)

    def _project_default_branch(
        self, p: dict, main_dir: Path
    ) -> Optional[str]:
        """The branch ``checkout_merge`` would target — the
        configured source's default, resolved the way the broker
        does: a local-path ``repo:``'s own checked-out branch; a
        remote source (or none configured) via the checkout's
        ``origin/HEAD`` with a main/master probe as fallback. None
        when unresolvable — the drawer's merge button then defers to
        the claim gate alone."""

        def git(*a, d=main_dir):
            try:
                return subprocess.run(
                    ["git", "-C", str(d), *a],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
            except Exception:
                return None

        src = (p.get("repo") or "").strip()
        if src.startswith(("/", "./", "../", "~")):
            d = Path(src).expanduser()
            if not d.is_absolute():
                d = d.resolve()
            r = git(
                "symbolic-ref", "--quiet", "--short", "HEAD", d=d
            )
            name = (
                r.stdout.strip() if r and r.returncode == 0 else ""
            )
            return name or None
        r = git(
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
        if not name:
            for b in ("main", "master"):
                for refname in (
                    f"refs/remotes/origin/{b}",
                    f"refs/heads/{b}",
                ):
                    r = git(
                        "rev-parse", "--verify", "--quiet", refname
                    )
                    if r and r.returncode == 0:
                        name = b
                        break
                if name:
                    break
        return name or None

    # -- projects drawer ------------------------------------------------
    # Live per-project checkout state + queues + claims — probed per
    # call (git can change outside the system), never cached. Two
    # tiers: an instant skeleton (registry, worktree enumeration,
    # in-memory queue lanes + claims) and a per-project detail probe
    # (sessions, git state, default branch) run concurrently on a
    # bounded pool and streamed as each finishes.

    _OVERVIEW_WORKERS = 8

    _overview_pool = None

    _overview_pool_lock = threading.Lock()

    @classmethod
    def _overview_executor(cls):
        """Process-wide bounded pool for overview probes — git
        subprocesses and sidecar HTTP are blocking I/O; threads
        overlap them, and a shared bound keeps several open drawers
        from starving the server."""
        from concurrent.futures import ThreadPoolExecutor

        with cls._overview_pool_lock:
            if cls._overview_pool is None:
                cls._overview_pool = ThreadPoolExecutor(
                    max_workers=cls._OVERVIEW_WORKERS,
                    thread_name_prefix="overview-probe",
                )
            return cls._overview_pool

    def _overview_skeleton(self) -> list:
        """Instant tier: every registered project with its checkout
        shells (name/path/worktree + queue lane + claim), ``probed:
        false``. Local projects enumerate checkouts via one ``git
        worktree list``; sidecar-probed projects can't be enumerated
        without the sidecar, so their skeleton has no checkouts."""
        lanes = {
            l["key"]: l for l in self.plan_queue.lanes(probe=False)
        }
        projects = []
        for p in self.runner.projects.list():
            checkouts = []
            if not self._probes_sidecar(p):
                for i, c in enumerate(
                    self._project_checkouts(Path(p["path"]))
                ):
                    name = "main" if i == 0 else c.name
                    key = lane_key(p["name"], name)
                    checkouts.append(
                        {
                            "name": name,
                            "path": str(c),
                            "worktree": i > 0,
                            "queue": lanes.get(key),
                            "claim": self.claims.get(key),
                            "probed": False,
                        }
                    )
            projects.append(
                {**p, "checkouts": checkouts, "probed": False}
            )
        return projects

    def _overview_project_detail(self, p: dict) -> dict:
        """Slow tier for ONE project: live sessions, per-checkout git
        state, default branch and the claim/busy actions gate —
        local git or the delegated ``repo_status`` probe."""
        lanes = {
            l["key"]: l for l in self.plan_queue.lanes(p["name"])
        }
        path = Path(p["path"])
        try:
            sessions = self.runner.sessions(p["name"])
        except Exception:
            sessions = []

        def row(name, cpath, worktree, info, same_checkout):
            live_sessions = [
                {
                    "blue_id": s.get("blue_id"),
                    "agent": s.get("agent"),
                    "state": s.get("state"),
                    "name": s.get("name"),
                    "plan_path": s.get("plan_path"),
                }
                for s in sessions
                if same_checkout(s.get("checkout") or str(path))
            ]
            busy = any(
                s.get("state") in ("running", "waiting_permission")
                for s in live_sessions
            )
            key = lane_key(p["name"], name)
            claim = self.claims.get(key)
            enabled, reason = CheckoutClaims.gate(claim, info, busy)
            return {
                "name": name,
                "path": cpath,
                "worktree": worktree,
                "provisioned": info.get("provisioned", False),
                "branch": info.get("branch"),
                "head": info.get("head"),
                "dirty": info.get("dirty"),
                "files": info.get("files"),
                "bytes": info.get("bytes"),
                "busy": busy,
                "sessions": live_sessions,
                "queue": lanes.get(key),
                "claim": claim,
                "actions": {"enabled": enabled, "reason": reason},
                "probed": True,
            }

        checkouts = []
        if self._probes_sidecar(p):
            # Probing delegated to the project's sidecar — a
            # containerized secretary can't see any agent_users
            # checkout (docker containers and host user dirs alike).
            st = self._live_repo_status(p)
            default_branch = self._status_default_branch(st)
            for info in (st or {}).get("checkouts") or []:
                cpath = str(info.get("path") or path)
                real = os.path.realpath(cpath)
                checkouts.append(
                    row(
                        info.get("name") or "main",
                        cpath,
                        bool(info.get("worktree")),
                        info,
                        lambda c, real=real: os.path.realpath(c) == real,
                    )
                )
        else:
            for i, c in enumerate(self._project_checkouts(path)):
                checkouts.append(
                    row(
                        "main" if i == 0 else c.name,
                        str(c),
                        i > 0,
                        self._checkout_git_info(c),
                        lambda s, c=str(c): s == c,
                    )
                )
            default_branch = self._project_default_branch(p, path)
        return {
            **p,
            "checkouts": checkouts,
            "default_branch": default_branch,
            "probed": True,
        }

    def projects_overview_stream(self):
        """Progressive overview: yields ``("skeleton", {"projects":
        [...]})`` at once, then ``("project", {"project": {...}})``
        per project as its concurrent probe finishes, then
        ``("done", {})``. A failed probe yields the project's
        skeleton entry with ``probe_error`` — it never sinks the
        stream. Closing the generator cancels still-queued probes."""
        from concurrent.futures import as_completed

        skeleton = self._overview_skeleton()
        yield "skeleton", {"projects": skeleton}
        pool = self._overview_executor()
        futures = {}
        try:
            for sk in skeleton:
                p = {
                    k: v
                    for k, v in sk.items()
                    if k not in ("checkouts", "probed")
                }
                futures[pool.submit(self._overview_project_detail, p)] = sk
            for f in as_completed(futures):
                sk = futures[f]
                try:
                    detail = f.result()
                except Exception as e:
                    logger.warning(
                        "overview probe failed for %s: %s",
                        sk.get("name"), e,
                    )
                    detail = {**sk, "probe_error": str(e) or repr(e)}
                yield "project", {"project": detail}
            yield "done", {}
        finally:
            for f in futures:
                f.cancel()

    def projects_overview(self) -> dict:
        """Every registered project with its checkouts (main +
        verified worktrees): live branch/HEAD/dirty, running sessions,
        the plan-queue lane and the checkout claim with the actions
        gate verdict — the stream collected to ``done``."""
        projects = []
        index = {}
        for event, data in self.projects_overview_stream():
            if event == "skeleton":
                projects = list(data["projects"])
                index = {p["name"]: i for i, p in enumerate(projects)}
            elif event == "project":
                d = data["project"]
                projects[index[d["name"]]] = d
        return {"projects": projects}

    def checkout_gate(self, project: str, checkout: str) -> dict:
        """Re-verify a checkout's actions enablement server-side —
        the buttons' enable state the client renders is advice; the
        action itself re-checks the claim against live git."""
        path = self.runner.projects.resolve(project)
        if path is None:
            return {
                "enabled": False,
                "reason": f"unknown project {project!r}",
            }
        name = (checkout or "").strip() or "main"
        pentry = self.runner.project_entry(project)
        if self._probes_sidecar(pentry):
            if name.isdigit():
                name = f"{pentry.get('project') or pentry['name']}-{name}"
            infos = self._checkout_infos(pentry)
            if infos is None:
                return {
                    "enabled": False,
                    "reason": "the project's sidecar is unreachable",
                }
            info = next(
                (
                    i
                    for i in infos
                    if (i.get("name") or "main") == name
                ),
                None,
            )
            if info is None:
                return {
                    "enabled": False,
                    "reason": f"unknown checkout {name!r} — not a "
                    "verified worktree",
                }
            try:
                sessions = self.runner.sessions(project)
            except Exception:
                sessions = []
            ipath = os.path.realpath(str(info.get("path")))
            busy = any(
                s.get("state") in ("running", "waiting_permission")
                and os.path.realpath(s.get("checkout") or str(path))
                == ipath
                for s in sessions
            )
            key = lane_key(project, name)
            claim = self.claims.get(key)
            enabled, reason = CheckoutClaims.gate(claim, info, busy)
            return {
                "enabled": enabled,
                "reason": reason,
                "claim": claim,
                "live": info,
                "busy": busy,
                "checkout": name,
            }
        try:
            _, cdir, _ = self.runner.resolve_checkout(project, name)
        except RunnerError as e:
            return {"enabled": False, "reason": str(e)}
        try:
            cdir = cdir.resolve()
        except OSError:
            pass
        if cdir not in self._project_checkouts(path):
            return {
                "enabled": False,
                "reason": f"unknown checkout {name!r} — not a "
                "verified worktree",
            }
        live = self._checkout_git_info(cdir)
        try:
            sessions = self.runner.sessions(project)
        except Exception:
            sessions = []
        busy = any(
            s.get("state") in ("running", "waiting_permission")
            and (s.get("checkout") or str(path)) == str(cdir)
            for s in sessions
        )
        key = lane_key(project, name)
        claim = self.claims.get(key)
        enabled, reason = CheckoutClaims.gate(claim, live, busy)
        return {
            "enabled": enabled,
            "reason": reason,
            "claim": claim,
            "live": live,
            "busy": busy,
            "checkout": name,
        }

    def checkout_sync(self, project: str, checkout: str) -> dict:
        """Drawer 'sync with main repo': push the checkout's branch
        into the principal repo (repo_sync agent_to_source — the
        default namespaced target ref)."""
        gate = self.checkout_gate(project, checkout)
        if not gate["enabled"]:
            return {"error": "actions_disabled",
                    "reason": gate["reason"]}
        name = gate["checkout"]
        branch = (gate.get("live") or {}).get("branch") or None
        try:
            return self.runner.repo_publish(
                project, source_ref=branch, checkout=name
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def checkout_cleanup(self, project: str, checkout: str) -> dict:
        """Drawer 'return to main': land the checkout on the synced
        default branch and drop the lane's already-merged local
        branches — the manual form of what drained queues used to do
        (drain keeps the worker's branch now). Same claim gate as the
        other checkout actions."""
        gate = self.checkout_gate(project, checkout)
        if not gate["enabled"]:
            return {"error": "actions_disabled",
                    "reason": gate["reason"]}
        name = gate["checkout"]
        branches = self.plan_queue.done_branches(
            lane_key(project, name)
        )
        try:
            return self.runner.repo_cleanup(
                project, checkout=name, branches=branches
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    @staticmethod
    def _looks_like_sha(ref: str) -> bool:
        return (
            bool(ref)
            and len(ref) >= 7
            and all(c in "0123456789abcdef" for c in ref.lower())
        )

    def _merge_target(self, project: str) -> Optional[str]:
        """The principal repo's default branch via the sidecar's
        repo_status — the ref ``checkout_merge``/``checkout_finalize``
        push onto. None when unresolvable or a bare sha."""
        if self.runner.managed_git(project):
            return self.runner.repo_default_ref(project)
        st = self.runner.client_for(project).repo_status(
            project, checkout="main"
        )
        target = (st.get("comparison") or {}).get(
            "source_ref"
        ) or (st.get("source") or {}).get("branch")
        if not target or self._looks_like_sha(str(target)):
            return None
        return str(target)

    def _is_store_repo(self, project: str) -> bool:
        """The project's canonical ``repo:`` is an ssh:// gitserver
        URL — merges on those run on the store itself via the
        ``blue-gitserver-merge`` wire verb (local-path repos keep the
        worktree merge)."""
        repo = self._store_repo(project) or ""
        return repo.startswith("ssh://")

    def _store_merge(
        self, project: str, branch: str, target: "Optional[str]" = None
    ) -> dict:
        """Merge ``refs/heads/<branch>`` onto ``refs/heads/<target>``
        (the store's default when None) — the
        ``blue-gitserver-merge`` wire verb: a fast-forward-only CAS
        ``update-ref`` inside the store, no worktree involved.
        Managed projects go through ``blue-repo merge`` (the
        director-side lock + allowlist); the rest through the
        bsec/git_workspace ssh helper. Refusals land as
        ``{"error": <verb code>}`` — ``non_fast_forward``,
        ``target_moved``, ``missing_ref``…"""
        try:
            if self.runner.managed_git(project):
                return self.runner.repo_merge(
                    project, branch=branch, target_ref=target
                )
            repo = self._store_repo(project) or ""
            return self._gitserver_fn("merge_branch")(
                repo, branch, target
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except Exception as e:
            return {
                "error": getattr(e, "code", None) or "merge_refused",
                "message": str(e),
            }

    def _post_merge_cleanup(
        self, project: str, name: str, branch: "Optional[str]"
    ) -> dict:
        """Best-effort checkout housekeeping after a store merge —
        the same 'return to main' the drawer runs: land the checkout
        on the synced default and drop the lane's merged LOCAL
        branches. Only runs while the checkout sits idle (a busy
        worker's worktree is left alone — the merge never touched
        it)."""
        branches = self.plan_queue.done_branches(lane_key(project, name))
        if branch and branch not in branches:
            branches = [branch, *branches]
        try:
            return self.runner.repo_cleanup(
                project, checkout=name, branches=branches
            )
        except Exception as e:
            return {"post_merge_error": str(e)}

    def checkout_merge(self, project: str, checkout: str) -> dict:
        """Drawer 'merge to main': on an ssh:// gitserver ``repo:``
        run the merge ON the store — move the default ref onto the
        published ``<agent>/<branch>`` tip via the
        ``blue-gitserver-merge`` wire verb (no worktree touch: busy
        and dirty checkouts no longer refuse, only the structural
        "which checkout/branch" resolution stays). On a local-path
        ``repo:`` keep the worktree merge (repo_sync agent_to_source
        + switch_to_target)."""
        store = self._is_store_repo(project)
        gate = self.checkout_gate(project, checkout)
        if store:
            live = gate.get("live")
            if live is None:
                # The checkout name never resolved — unknown project /
                # unverified worktree stays refused either way.
                return {"error": "actions_disabled",
                        "reason": gate["reason"]}
            claim = gate.get("claim") or {}
            branch = claim.get("branch") or live.get("branch")
            if not branch:
                return {
                    "error": "missing_branch",
                    "message": "no branch to merge — the checkout has "
                    "no recorded agent state",
                }
            user = (
                self.runner.project_entry(project) or {}
            ).get("agent_user") or ""
            # The published ref is namespaced ``<agent>/<branch>`` —
            # the finish publish wrote it; merging reads the store's
            # copy, never the (possibly moved) worktree head.
            store_branch = f"{user}/{branch}" if user else branch
            merged = self._store_merge(project, store_branch)
            if "error" in merged:
                return merged
            # Idle checkouts get the same return-to-main the drawer
            # cleanup runs; a busy worker's worktree is untouched.
            if gate.get("enabled"):
                merged["post_merge"] = self._post_merge_cleanup(
                    project, gate["checkout"], branch
                )
            return merged
        if not gate["enabled"]:
            return {"error": "actions_disabled",
                    "reason": gate["reason"]}
        name = gate["checkout"]
        branch = (gate.get("live") or {}).get("branch") or None
        managed = self.runner.managed_git(project)
        try:
            if not managed:
                self.runner.require_repo_admin(project)
            target = self._merge_target(project)
            if not target:
                return {
                    "error": "missing_target_ref",
                    "message": "cannot resolve the principal repo's "
                    "default branch",
                }
            if managed:
                # The source IS the core-net gitserver (bare) — the
                # secagent push merges directly onto its default ref;
                # there is no source worktree to fast-forward.
                return self.runner.repo_publish(
                    project,
                    source_ref=branch,
                    target_ref=target,
                    checkout=name,
                )
            return self.runner.client_for(project).repo_sync(
                project,
                "agent_to_source",
                source_ref=branch,
                target_ref=target,
                checkout=name,
                switch_to_target=True,
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def checkout_finalize(self, project: str, checkout: str) -> dict:
        """Drawer 'merge and sync': publish the checkout's branch
        under the default namespaced ref, then merge it onto the
        principal repo's default branch — the combined 'the agent is
        done' action (same claim gate as merge; publish first, then
        merge, because the merge's post-merge cleanup deletes the
        local branch the publish resolves). On an ssh:// ``repo:``
        the merge step is the gitserver wire verb — it fast-forwards
        the store's default ref onto the just-published namespaced
        ref, no worktree involved."""
        gate = self.checkout_gate(project, checkout)
        if not gate["enabled"]:
            return {"error": "actions_disabled",
                    "reason": gate["reason"]}
        name = gate["checkout"]
        branch = (gate.get("live") or {}).get("branch") or None
        managed = self.runner.managed_git(project)
        store = self._is_store_repo(project)
        try:
            if not managed:
                self.runner.require_repo_admin(project)
            target = self._merge_target(project) if not store else None
            if not store and not target:
                return {
                    "error": "missing_target_ref",
                    "message": "cannot resolve the principal repo's "
                    "default branch",
                }
            # Publish the namespaced worker ref FIRST: the merge to
            # the default branch runs post-merge cleanup on the
            # checkout (return to default + drop the merged local
            # branch), which needs the branch already recorded under
            # <agent>/<branch> on the store — and the local ref must
            # still exist while the namespaced push resolves it. A
            # merge failure afterwards leaves the publish in place
            # (the work is on the store, retry merges).
            if managed:
                published = self.runner.repo_publish(
                    project, source_ref=branch, checkout=name
                )
            else:
                published = self.runner.client_for(project).repo_sync(
                    project,
                    "agent_to_source",
                    source_ref=branch,
                    checkout=name,
                )
            published_ref = (published.get("target") or {}).get("ref")
            if store:
                # The published ref IS the store branch to merge —
                # the verb resolves the target's default itself.
                merged = self._store_merge(
                    project, published_ref or ""
                )
                if "error" in merged:
                    return {**merged, "published_ref": published_ref}
                merged["post_merge"] = self._post_merge_cleanup(
                    project, name, branch
                )
                return {**merged, "published_ref": published_ref}
            if managed:
                merged = self.runner.repo_publish(
                    project,
                    source_ref=branch,
                    target_ref=target,
                    checkout=name,
                )
            else:
                merged = self.runner.client_for(project).repo_sync(
                    project,
                    "agent_to_source",
                    source_ref=branch,
                    target_ref=target,
                    checkout=name,
                    switch_to_target=True,
                )
            return {**merged, "published_ref": published_ref}
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def _checkout_name_for(
        self, project: str, checkout_path: str
    ) -> Optional[str]:
        """A session's checkout PATH -> the checkout NAME the actions
        endpoints take (``main`` or the sidecar's reported name).
        Sidecar-probed projects match realpaths against the
        ``repo_status`` checkout rows; everyone else reuses the plan
        queue's dir-name rule. None only when the project itself is
        unresolvable."""
        entry = self.runner.project_entry(project)
        if checkout_path and entry and self._probes_sidecar(entry):
            want = os.path.realpath(str(checkout_path))
            for info in self._checkout_infos(entry) or []:
                ipath = info.get("path")
                if ipath and os.path.realpath(str(ipath)) == want:
                    return info.get("name") or "main"
        path = self.runner.projects.resolve(project)
        if path is None:
            return None
        key = self.plan_queue.lane_key_for(
            project, checkout_path or ""
        )
        return key.partition(":")[2] or "main"

    def _session_for_merge(self, ref: str) -> dict:
        """Session ``ref`` (dispatch id or blue_id) -> ``{project,
        checkout_path, blue_id, dispatch_id}`` — successful finishes
        (``exit_kind`` turn_result/idle), plus still-running sessions
        on gitserver-backed projects (the store merge reads published
        refs, never the busy worktree): anything ended another way
        refuses here; the claim gate re-checks the rest
        downstream."""
        try:
            sessions = self.runner.sessions()
        except RunnerError as e:
            return {"error": "internal", "message": str(e)}
        match = next(
            (
                s
                for s in sessions
                if ref in (s.get("blue_id"), s.get("dispatch_id"))
            ),
            None,
        )
        if match is None:
            return {
                "error": "unknown_session",
                "message": f"unknown session {ref!r}",
            }
        state = match.get("state") or "unknown"
        if not match.get("done") and self._is_store_repo(
            match.get("project") or ""
        ):
            # A still-running session may merge on a gitserver-backed
            # project — the merge reads published store refs only and
            # never touches the busy worktree (it merges whatever head
            # was last pushed).
            pass
        elif not match.get("done"):
            return {
                "error": "session_busy",
                "message": f"session {ref!r} is still working "
                f"(state {state!r})",
            }
        elif state != "idle":
            return {
                "error": "not_successful",
                "state": state,
                "message": f"session {ref!r} ended as {state!r} — "
                "only successful finishes merge to main",
            }
        return {
            "project": match.get("project"),
            "checkout_path": match.get("checkout"),
            "blue_id": match.get("blue_id"),
            "dispatch_id": match.get("dispatch_id"),
        }

    def session_merge(self, ref: str) -> dict:
        """Agent-finish 'merge to main' — the session-scoped twin of
        ``checkout_merge``: resolve the session's project + checkout
        NAME server-side (its checkout claim first — it names the
        checkout the session actually owned — then the recorded
        checkout path matched against the project's checkouts), then
        delegate to the same gate + action. Same result shape as the
        checkout merge. A session whose claim a later dispatch
        superseded (its plan-queue entry survives) refuses — the
        lane's claim now answers for the new owner, so merging
        through it would merge the wrong session's work."""
        session = self._session_for_merge(ref)
        if "error" in session:
            return session
        claim = self.claims.for_session(
            session.get("blue_id"), session.get("dispatch_id"), ref
        )
        if claim is not None and claim.get("checkout"):
            project = claim.get("project") or session["project"]
            name = claim["checkout"]
        else:
            entry = self.plan_queue.find_session_entry(
                session.get("blue_id"), session.get("dispatch_id"), ref
            )
            if entry is not None:
                # The session DID own a checkout — a later dispatch's
                # claim superseded it. Merging through the lane now
                # would merge the NEW owner's work under this
                # session's ref; refuse instead.
                return {
                    "error": "checkout_superseded",
                    "message": f"session {ref!r}'s checkout has since "
                    "been claimed by newer work — merge it from that "
                    "session's own offer or the projects drawer",
                }
            project = session["project"]
            if not project:
                return {
                    "error": "unknown_session",
                    "message": f"session {ref!r} names no project",
                }
            name = self._checkout_name_for(
                project, session.get("checkout_path") or ""
            )
            if name is None:
                return {
                    "error": "unknown_checkout",
                    "message": f"session {ref!r}'s checkout is not a "
                    f"verified worktree of {project}",
                }
        return self.checkout_merge(project, name)

    def _merge_offer_emit(self, d: AgentDispatch, note_ref: str) -> None:
        """Store + broadcast the inline merge-to-main offer of a
        successful finish — a record in the dispatch's own
        conversation (``d.conversation``, else the note's), not a
        turn, so it lands regardless of the session's notify flag.
        Status is derived on read (:meth:`session_merge_status`),
        never stored."""
        ref = d.conversation or note_ref or self.bus.ref
        if not ref:
            return
        payload = {
            "ref": ref,
            "blue_id": d.blue_id,
            "dispatch_id": d.id,
            "agent": d.agent,
            "project": d.project,
            "plan_path": d.plan_path,
            "checkout": d.checkout,
        }
        try:
            claim = self.claims.for_session(d.blue_id, d.id)
            name = (claim or {}).get("checkout") or (
                self._checkout_name_for(d.project or "", d.checkout or "")
            )
        except Exception:
            name = None
        if name:
            payload["checkout_name"] = name
        try:
            self.bus.emit("merge_offer", **payload)
        except Exception:
            logger.exception("merge_offer emit failed for %s", d.blue_id)

    def session_merge_status(self, ref: str, offer_id: Optional[int] = None) -> dict:
        """Read-only status of a stored ``merge_offer`` — derived,
        never stored: ``expired`` past :data:`MERGE_OFFER_TTL_MS`
        (``offer_id`` is the offer event's id — its ms timestamp
        supplies the age), ``merged`` when the session's recorded head
        already reached the main refs (the claim's head first, the
        surviving plan-queue entry's once a later dispatch supersedes
        the claim), ``gone`` when the session, checkout or project is
        no longer there — or when the checkout was claimed by newer
        work, making the lane gate meaningless for this offer —
        ``error`` with the gate's refusal reason, ``pending``
        otherwise."""
        if offer_id:
            if now_ms() - int(offer_id) // 1000 > MERGE_OFFER_TTL_MS:
                return {
                    "status": "expired",
                    "detail": "this offer is too old to merge",
                }
        session = self._session_for_merge(ref)
        if "error" in session:
            status = (
                "gone"
                if session["error"] == "unknown_session"
                else "error"
            )
            return {"status": status, "detail": session.get("message")}
        claim = self.claims.for_session(
            session.get("blue_id"), session.get("dispatch_id"), ref
        )
        entry = self.plan_queue.find_session_entry(
            session.get("blue_id"), session.get("dispatch_id"), ref
        )
        superseded = False
        if claim is not None and claim.get("checkout"):
            project = claim.get("project") or session["project"]
            name = claim["checkout"]
        elif entry is not None:
            # The session owned a checkout whose claim a later
            # dispatch superseded — the lane's claim now answers for
            # the NEW owner, so the gate below must not run for this
            # offer. The queue entry still records the session's own
            # head: merged is decidable, pending is not (the checkout
            # no longer holds the session's state).
            project = entry.get("project") or session["project"]
            name = None
            superseded = True
        elif claim is None:
            return {
                "status": "gone",
                "detail": "no record of this session's checkout "
                "state",
            }
        else:
            project = session["project"]
            if not project:
                return {
                    "status": "gone",
                    "detail": f"session {ref!r} names no project",
                }
            name = self._checkout_name_for(
                project, session.get("checkout_path") or ""
            )
            if name is None:
                return {
                    "status": "gone",
                    "detail": f"session {ref!r}'s checkout is not a "
                    f"verified worktree of {project}",
                }
        head = (claim or {}).get("head") or (entry or {}).get("head")
        try:
            if head and self.plan_queue.is_merged(project, head):
                return {"status": "merged"}
        except Exception as e:
            return {"status": "error", "detail": str(e)}
        if superseded:
            return {
                "status": "gone",
                "detail": "the checkout has since been claimed by "
                "newer work",
            }
        if self.runner.projects.resolve(project) is None:
            return {"status": "gone", "detail": "repository removed"}
        gate = self.checkout_gate(project, name)
        if gate.get("enabled"):
            return {"status": "pending"}
        reason = gate.get("reason")
        if gate.get("live") is None and reason and "unknown" in reason:
            # An early refusal naming something unknown — the
            # checkout (a deleted branch/worktree lands here too) or
            # the project itself is gone.
            return {"status": "gone", "detail": reason}
        if self._is_store_repo(project) and gate.get("live") is not None:
            # The gitserver merge never touches the worktree — the
            # gate's worktree-state refusals (busy, dirty, HEAD
            # moved, unfinished claim) don't block it, so the offer
            # stays pending rather than erroring.
            return {"status": "pending"}
        return {"status": "error", "detail": reason}

    def checkout_archive_dirty(
        self, project: str, checkout: str
    ) -> dict:
        """Drawer 'archive dirty work': shelve the checkout's
        uncommitted state onto an ``archive-dirty/<branch>/<n>``
        branch — the remedy for the dirty gate. Lighter gate than
        the actions: provisioned + verified worktree + not busy +
        dirty — no claim needed (archiving preserves state and
        moves no ref the claim tracks)."""
        gate = self.checkout_gate(project, checkout)
        live = gate.get("live")
        if live is None:
            return {"error": "actions_disabled",
                    "reason": gate["reason"]}
        if not live.get("provisioned"):
            return {"error": "actions_disabled",
                    "reason": "checkout is not provisioned yet"}
        if gate.get("busy"):
            return {"error": "actions_disabled",
                    "reason": "an agent session is still working here"}
        if not live.get("dirty"):
            return {
                "error": "not_dirty",
                "reason": "checkout has no uncommitted work to "
                "archive",
            }
        name = gate["checkout"]
        try:
            self.runner.require_repo_admin(project)
            return self.runner.client_for(project).repo_archive_dirty(
                project, checkout=name
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def _store_repo(self, project: str) -> "Optional[str]":
        """The project's configured ``repo:`` — the canonical remote
        the tag/refs helpers address."""
        entry = self.runner.project_entry(project)
        if entry is None:
            return None
        return (entry.get("repo") or "").strip() or None

    @staticmethod
    def _gitserver_fn(name: str):
        """``bsec.gitserver`` on the host (it owns ssh-target
        resolution), ``.git_workspace`` inside the director container —
        bsec isn't staged in the image."""
        try:
            import bsec.gitserver as gs
        except ImportError:
            from .. import git_workspace as gs
        return getattr(gs, name)

    def _session_tag(
        self, repo: str, tag: str, target: str, message: str = ""
    ) -> dict:
        """Annotate ``session/<id>`` on the canonical store — the
        publish step's traceability marker. Errors surface in the
        returned dict instead of raising."""
        try:
            return self._gitserver_fn("tag_session")(
                repo, tag, target, message
            )
        except Exception as e:
            return {"error": "tag_refused", "message": str(e)}

    def _finish_publish(self, d: AgentDispatch) -> dict:
        """Publish a finished worker's branch to the canonical store
        and tag the pushed head ``session/<blue_id>`` — the hub data
        flow: every successful dispatch leaves its work on the
        gitserver, session-tagged for the ``repo_refs`` view. Runs on
        ``turn_result`` only; a missing marker, a non-done status, or
        a local-path/unreachable source degrades to a note, never a
        raised failure."""
        mark = d.finish or {}
        branch = str(mark.get("branch") or "").strip()
        if not branch:
            return {"note": "no finish marker — work left unpublished"}
        status = str(mark.get("status") or "done").strip().lower()
        if status not in finish_mark.DONE_STATUSES:
            return {
                "note": f"finish marker reported {status!r} — "
                        "work left unpublished",
                "branch": branch,
                "status": status,
            }
        checkout = "main"
        if d.checkout:
            cname = Path(d.checkout).name
            # `<project>-N` worktree checkouts carry the suffix; the
            # principal checkout is "main" or the project dir itself.
            if cname not in ("main", d.project):
                checkout = cname
        try:
            pub = self.runner.repo_publish(
                d.project,
                source_ref=branch,
                checkout=checkout,
            )
        except BlueApiError as e:
            return {
                "note": f"branch {branch} publish refused: {e}",
                "error": "publish_refused",
                "branch": branch,
            }
        except RunnerError as e:
            return {
                "note": f"branch {branch} publish unavailable: {e}",
                "error": "publish_unavailable",
                "branch": branch,
            }
        sha = (
            ((pub.get("target") or {}).get("sha"))
            or ((pub.get("source") or {}).get("sha"))
            or str(mark.get("head") or "")
        )
        repo = self._store_repo(d.project) or ""
        tag = finish_mark.session_tag(d.blue_id)
        tagged = self._session_tag(
            repo,
            tag,
            sha or branch,
            f"dispatch {d.id} on {d.project}: "
            f"agent={d.agent} model={d.model or 'default'} "
            f"plan={d.plan_path}",
        )
        if tagged.get("error"):
            return {
                "note": f"published {branch} but tag {tag} failed: "
                        f"{tagged.get('message')}",
                "error": "tag_refused",
                "branch": branch,
                "published": pub,
            }
        return {
            "note": f"published {branch} to the canonical store, "
                    f"tagged {tag}",
            "branch": branch,
            "tag": tag,
            "sha": tagged.get("sha") or sha,
            "published": pub,
            "tagged": tagged,
        }

    def _queue_commit_publish(
        self, entry: dict, committed: dict
    ) -> dict:
        """The plan queue's post-commit publish hook — a chain's
        ``git branch-commit`` can land commits AFTER
        ``_finish_publish`` already pushed the worker's declared
        branch, so the store's namespaced ref would lag the real head.
        Re-pushes the committed branch and re-tags
        ``session/<blue_id>`` on it (a same-sha tag reports ``exists``;
        an earlier tag on a different target refuses — session tags
        are immutable). Best-effort like ``_finish_publish``: every
        failure lands in the result, nothing raises."""
        branch = str(committed.get("branch") or "").strip()
        if not branch:
            return {"note": "chain commit reported no branch — "
                            "nothing republished"}
        project = str(entry.get("project") or "")
        key = self.plan_queue.lane_key_for(
            project, entry.get("resolved_checkout") or ""
        )
        checkout = key.partition(":")[2] or "main"
        try:
            pub = self.runner.repo_publish(
                project, source_ref=branch, checkout=checkout
            )
        except BlueApiError as e:
            return {
                "note": f"committed branch {branch} re-publish "
                        f"refused: {e}",
                "error": "publish_refused",
                "branch": branch,
            }
        except RunnerError as e:
            return {
                "note": f"committed branch {branch} re-publish "
                        f"unavailable: {e}",
                "error": "publish_unavailable",
                "branch": branch,
            }
        sha = (
            ((pub.get("target") or {}).get("sha"))
            or ((pub.get("source") or {}).get("sha"))
            or str(committed.get("head") or "")
        )
        blue_id = str(entry.get("blue_id") or "").strip()
        if not blue_id:
            return {
                "note": f"republished {branch} at the committed head",
                "branch": branch,
                "published": pub,
            }
        repo = self._store_repo(project) or ""
        tag = finish_mark.session_tag(blue_id)
        tagged = self._session_tag(
            repo,
            tag,
            sha or branch,
            f"queue advance on {project}: "
            f"plan={entry.get('plan_path')} branch={branch}",
        )
        if tagged.get("error"):
            return {
                "note": f"republished {branch}; session tag {tag} "
                        f"kept its earlier target "
                        f"({tagged.get('message')})",
                "branch": branch,
                "tag": tag,
                "published": pub,
            }
        return {
            "note": f"republished {branch} at the committed head, "
                    f"tagged {tag} ({tagged.get('state') or 'tagged'})",
            "branch": branch,
            "tag": tag,
            "sha": tagged.get("sha") or sha,
            "published": pub,
            "tagged": tagged,
        }
