"""Secretary tool surface: ``run_tool`` + the ``_tool_*`` handlers
the agent CLI reaches over REST ``/tools/*`` (mixed into ``Secretary``).
"""

import logging
import os
import uuid
from typing import Optional
from ..dispatcher import (
    AgentUnavailableError,
    InvalidModelError,
    RunnerError,
)
from ..plan_paths import write_plan_project
from ..plan_queue import (
    PlanQueueError,
    lane_key,
)
from ..sessions import (
    _as_list,
    archived_view,
    organize_view,
)
from ..sidecar_client import BlueApiError
from ..version import checkout_version
from .core import (
    SECRETARY_AGENTS,
    ActiveConversationError,
    ConvContext,
    ConversationChoiceError,
    _ERROR_CODE_ALIASES,
    _event_snippet,
    _parse_day,
    _parse_int,
    _sidecar_error,
    _slugify,
    _truthy,
)
from .fork import HISTORY_TOOL_MAX


logger = logging.getLogger(__name__)


class ToolsMixin:
    """The ``_tool_*`` REST surface and its dispatcher."""

    def _resolve_tool_context(self) -> Optional[ConvContext]:
        """Conversation a tool call acts on when the caller didn't say:
        the thread's bound one (an in-process call), else — for REST
        ``/tools/*`` calls from the agent CLI, which carry no
        conversation — the single conversation with an agent turn in
        flight, else the current one."""
        bound = getattr(self._tls, "ctx", None)
        if bound is not None:
            return bound
        with self._lock:
            running = [c for c in self._contexts.values() if c.in_turn]
            if len(running) == 1:
                return running[0]
            return self._ctx

    def _run_tool(
        self,
        name: str,
        args: dict,
        call_id: Optional[str] = None,
        ctx: Optional[ConvContext] = None,
    ) -> dict:
        call_id = call_id or uuid.uuid4().hex[:8]
        ctx = ctx or self._resolve_tool_context()
        meta = (ctx.turn_meta if ctx is not None else None) or {}
        self._emit(
            ctx, "tool_call", name=name, args=args, call_id=call_id, **meta
        )
        try:
            fn = getattr(self, f"_tool_{name}")
        except AttributeError:
            result = {"error": f"unknown tool {name!r}"}
        else:
            try:
                with self._using(ctx):
                    result = fn(**args)
            except Exception as e:
                logger.exception("tool %s failed", name)
                result = {"error": str(e)}
        if not isinstance(result, dict):
            result = {"result": result}
        self._emit(
            ctx,
            "tool_result",
            name=name,
            response=result,
            call_id=call_id,
            **meta,
        )
        return result

    def run_tool(
        self, name: str, args: dict, conv: Optional[str] = None
    ) -> dict:
        """REST ``/tools/{name}``: run a tool against the caller's
        conversation and record the call+result in it.

        Scope resolution: an explicit ``conv`` arg wins, then the
        ``X-Blue-Conversation`` header (``conv`` — the session's
        ``BLUE_CONVERSATION_ID`` forwarded by secretary-tools). A
        named conversation is validated against the store — an
        unknown one errors, never silently re-scopes. No scope at
        all falls back to ``_resolve_tool_context`` (host calls)."""
        args = dict(args or {})
        scope = (args.pop("conv", None) or conv or "").strip() or None
        ctx = None
        background = False
        if scope is not None:
            canonical = self.store.resolve(scope) if self.store else None
            if canonical is None:
                return {"error": f"unknown conversation {scope!r}"}
            with self._lock:
                ctx = self._contexts.get(canonical)
                if ctx is None:
                    # Scoped call into a conversation that isn't open —
                    # open it in the background just for this call.
                    try:
                        ctx = self._ctx_for(canonical)
                    except KeyError:
                        return {
                            "error": f"unknown conversation {scope!r}"
                        }
                    background = True
        else:
            ctx = self._resolve_tool_context()
        call_id = uuid.uuid4().hex[:8]
        result = self._run_tool(name, args, call_id=call_id, ctx=ctx)
        convo = ctx.conversation if ctx is not None else self.conversation
        convo.add_tool(name, args, result, call_id=call_id)
        if background:
            # Nothing else bound this ctx — close it if the call left
            # it idle (a queued note/wait keeps it open).
            self._release(ctx)
        return result

    # -- tools ----------------------------------------------------------

    def _tool_create_plan_draft(
        self,
        title: str,
        body: str,
        project: Optional[str] = None,
    ) -> dict:
        """Write a plan draft into the current conversation's plans
        dir. ``project`` bakes a dispatch-default association into the
        file — validated against the project registry."""
        project = (project or "").strip() or None
        try:
            self._check_project_names([project] if project else None)
        except ConversationChoiceError as e:
            return {"error": str(e), **e.detail}
        d = self._plans_subdir()
        d.mkdir(parents=True, exist_ok=True)
        slug = _slugify(title)
        path = d / f"{slug}.md"
        n = 2
        while path.exists():
            path = d / f"{slug}-{n}.md"
            n += 1
        header = f"<!-- project: {project} -->\n\n" if project else ""
        path.write_text(f"{header}# {title}\n\n{body}\n")
        rel = path.relative_to(self.base_dir)
        logger.info("plan draft written: %s", rel)
        self._emit(self._cur(), "draft_created", path=str(rel))
        out = {"path": str(rel)}
        if project:
            out["project"] = project
        return out

    def _tool_set_plan_project(
        self, plan_path: str, project: Optional[str] = None
    ) -> dict:
        """Associate a plan draft with a project — the dispatch
        default for its enqueue/dispatch buttons and the drawers'
        group/filter dimension. ``project=None`` clears it; an
        unknown name is rejected (registry validation)."""
        project = (project or "").strip() or None
        try:
            self._check_project_names([project] if project else None)
            path = self._resolve_plan_path(plan_path)
        except RunnerError as e:
            return {"error": str(e)}
        except ConversationChoiceError as e:
            return {"error": str(e), **e.detail}
        if not path.is_file():
            return {"error": f"plan not found: {plan_path}"}
        try:
            write_plan_project(path, project)
        except OSError as e:
            return {"error": f"cannot write {plan_path}: {e}"}
        out: dict = {"path": plan_path, "project": project}
        logger.info("plan project set: %s -> %s", plan_path, project)
        return out

    def _tool_list_plans(self) -> dict:
        """Drafts of the *current* conversation only — other sessions'
        plans are invisible to the model."""
        plans = [
            self._plan_info(p)
            for p in sorted(self._plans_subdir().glob("*.md"))
        ]
        return {"plans": plans}

    def _tool_dispatch_plan(
        self,
        plan_path: str,
        project: Optional[str] = None,
        agent: Optional[str] = None,
        branch_mode: Optional[str] = None,
        branch_base: Optional[str] = None,
        branch_name: Optional[str] = None,
        branch_fetch: Optional[str] = None,
        pre_setup: Optional[str] = None,
        worktree: Optional[str] = None,
        model: Optional[str] = None,
        divergence: Optional[str] = None,
    ) -> dict:
        """Dispatch a plan to a worker. Branching: default
        ``branch_mode="new"`` branches off the store's default;
        ``branch_mode="from"`` + ``branch_base`` continues an existing
        branch — resolved as a local branch, ``origin/<base>``, then
        the namespaced store form ``origin/<agent_user>/<base>`` (the
        ``<user>/<name>`` refs finish-publish writes — that is how a
        finished plan's branch is continued); ``branch_name``
        overrides the target name and also tracks an existing store
        branch. ``branch_fetch="false"`` skips the fetch before
        resolution (chain links use local refs deliberately)."""
        try:
            path = self._resolve_plan_path(plan_path)
        except RunnerError as e:
            return {"error": str(e)}
        project = project or self._plan_associated_project(path)
        try:
            cur = self._cur()
            d = self.runner.start(
                path,
                project=project,
                agent=agent,
                model=model,
                # The dispatch's tool calls scope to the conversation
                # that dispatched it — carried to the sidecar session.
                conversation=cur.ref if cur is not None else None,
                branch_mode=branch_mode,
                branch_base=branch_base,
                branch_name=branch_name,
                branch_fetch=branch_fetch,
                pre_setup=pre_setup,
                worktree=worktree,
                divergence=divergence,
            )
        except Exception as e:
            return self._map_dispatch_error(e)
        out = {
            "dispatch_id": d.id,
            "blue_id": d.blue_id,
            "agent": d.agent,
            "model": d.model,
            "project": d.project,
            "checkout": d.checkout,
        }
        if d.worktree:
            out["worktree"] = True
        if d.warnings:
            out["warnings"] = d.warnings
        return out

    def _map_dispatch_error(self, e: Exception) -> dict:
        """Dispatch/commit exception -> structured tool result.
        Structured sidecar errors pass through under their own `code`
        — the secretary relays `message`/`step`/tails."""
        if isinstance(e, BlueApiError):
            if isinstance(e.detail, dict):
                code = e.detail.get("code") or "sidecar_error"
                return {
                    "error": _ERROR_CODE_ALIASES.get(code, code),
                    "status": e.status_code,
                    **e.detail,
                }
            return {"error": str(e)}
        if isinstance(e, AgentUnavailableError):
            return {
                "error": "agent_unavailable",
                "agent": e.agent,
                "enabled": e.allowed,
            }
        if isinstance(e, InvalidModelError):
            return e.to_result()
        if isinstance(e, RunnerError):
            msg = str(e)
            if msg.startswith("project_busy:"):
                out = {"error": "project_busy", "message": msg}
                # The secretary may offer a parallel <project>-N
                # checkout — only when the sidecar advertises it.
                if self.runner.supports_worktree():
                    out["offer_worktree"] = True
                return out
            if msg.startswith("divergent_branches:"):
                out = {
                    "error": "divergent_branches",
                    "message": msg,
                }
                branches = getattr(e, "branches", None)
                if branches:
                    out["branches"] = branches
                return out
            return {"error": msg}
        logger.exception("dispatch failed", exc_info=e)
        return {"error": f"dispatch failed: {e}"}

    def _tool_plan_queue(
        self,
        action: str,
        plan_path: Optional[str] = None,
        project: Optional[str] = None,
        checkout: Optional[str] = None,
        agent: Optional[str] = None,
        branch_mode: Optional[str] = None,
        branch_base: Optional[str] = None,
        branch_name: Optional[str] = None,
        branch_fetch: Optional[str] = None,
        pre_setup: Optional[str] = None,
        worktree: Optional[str] = None,
        entry: Optional[str] = None,
        position: Optional[str] = None,
        reason: Optional[str] = None,
        note: Optional[str] = None,
        model: Optional[str] = None,
        divergence: Optional[str] = None,
        drain: Optional[str] = None,
    ) -> dict:
        """Plan dispatch queues — serialize plans per
        ``<project>:<checkout>``. Entries that actually queue chain
        by default (unset branch options stamp
        ``branch_mode="chain"`` — branches off the previous entry's
        committed work, re-basing onto the default when that tip
        already merged; contradicts ``branch_base`` — rejected at
        enqueue); a named ``branch_base`` or ``branch_mode="new"``
        opts out, and an idle-lane enqueue is a new chain start.
        ``divergence="allow"`` is the consent flag the dispatch-side
        guard reads for a fresh-off-default dispatch. ``drain``
        prunes the lane's ``done`` entries around an enqueue —
        ``"auto"`` (default) on a fully finished lane, ``"always"``
        mid-chain, ``"never"`` keeps the record; the ``drain``
        action does the same prune on demand. When a lane's chain
        finishes out, its checkout STAYS on the worker's branch —
        only the chain's already-merged branches drop LOCALLY (the
        store keeps ``<agent>/<branch>`` + ``session/*`` tags as the
        record); the merge action or the drawer's return-to-main
        moves it back to the default branch."""
        action = (action or "").strip().lower()
        q = self.plan_queue
        try:
            if action == "enqueue":
                if not plan_path:
                    return {
                        "error": "plan_path is required for enqueue"
                    }
                try:
                    path = self._resolve_plan_path(plan_path)
                except RunnerError as e:
                    return {"error": str(e)}
                project = project or self._plan_associated_project(path)
                if not project:
                    return {"error": "project is required for enqueue"}
                cur = self._cur()
                result = q.enqueue(
                    str(path),
                    project,
                    checkout=checkout,
                    agent=agent,
                    conversation=cur.ref if cur is not None else None,
                    branch_mode=branch_mode,
                    branch_base=branch_base,
                    branch_name=branch_name,
                    branch_fetch=branch_fetch,
                    pre_setup=pre_setup,
                    worktree=worktree,
                    note=note,
                    model=model,
                    divergence=divergence,
                    drain=drain,
                )
                # A head dispatch that raised mid-enqueue still left
                # the entry queued — surface both facts.
                err = result.pop("dispatch_error", None)
                if err is not None:
                    result["dispatch_error"] = (
                        self._map_dispatch_error(err)
                    )
                return result
            if action == "list":
                return {"queues": q.lanes(project or None)}
            if action == "reorder":
                if not entry:
                    return {"error": "entry is required for reorder"}
                return q.reorder(entry, position)
            if action == "remove":
                if not entry:
                    return {"error": "entry is required for remove"}
                return q.remove(entry)
            if action in ("clear", "advance", "fail", "drain"):
                if not project:
                    return {
                        "error": f"project is required for {action}"
                    }
                key = lane_key(project, checkout)
                if action == "clear":
                    return q.clear(key)
                if action == "drain":
                    return q.drain(key)
                if action == "advance":
                    return q.advance(key)
                return q.fail(key, reason or "")
        except PlanQueueError as e:
            return {"error": str(e)}
        except Exception as e:
            return self._map_dispatch_error(e)
        return {
            "error": f"unknown action {action!r} — "
            "enqueue|list|reorder|remove|clear|advance|fail|drain"
        }

    def _tool_agent_backend(
        self, action: str = "list", backend: Optional[str] = None
    ) -> dict:
        """Coding-agent backend control — supported + enabled
        backends, the runtime default, and per-backend spawn/auth
        readiness probed live by the sidecar.

        ``set`` changes the runner's in-memory default for future
        dispatches only; persistence is an explicit config change
        (``agent.runner.default_agent``), never implicit."""
        action = (action or "list").strip().lower()
        if action == "models":
            try:
                return {
                    "models": self.runner.models(
                        (backend or "").strip().lower() or None
                    )
                }
            except AgentUnavailableError as e:
                return {
                    "error": "agent_unavailable",
                    "agent": e.agent,
                    "enabled": e.allowed,
                }
        if action == "set":
            backend_name = (backend or "").strip().lower()
            if not backend_name:
                return {"error": "backend is required for set"}
            try:
                self.runner.set_default_agent(backend_name)
            except AgentUnavailableError as e:
                return {
                    "error": "agent_unavailable",
                    "agent": e.agent,
                    "enabled": e.allowed,
                }
            return {
                "default": self.runner.default_agent,
                "enabled": self.runner.agents,
                "persisted": False,
                "note": "runtime default until the next config reload "
                "— persistence lives in agent_config.yaml "
                "(agent.runner.default_agent)",
            }
        if action not in ("list", "get"):
            return {
                "error": f"unknown action {action!r} — "
                "use list|get|set|models"
            }
        out = {
            "supported": list(SECRETARY_AGENTS),
            "enabled": self.runner.agents,
            "default": self.runner.default_agent,
        }
        backends = {}
        errors = {}
        for label, client in self.runner.sidecar_clients():
            try:
                rep = client.backends()
            except BlueApiError as e:
                errors[label or "env"] = _sidecar_error(e)
                continue
            except Exception as e:
                errors[label or "env"] = {"error": str(e)}
                continue
            # Per-user reports keyed by their owner — the env
            # sidecar's report stays at top level (back-compat);
            # docker sidecars land under their published URL.
            if not label:
                backends.update(rep)
            else:
                backends[label] = rep
        if backends:
            out["backends"] = backends
        if errors:
            out["backends_error"] = errors
        return out

    def _tool_project_status(self, project: str) -> dict:
        """Read-only git + agent state of a project's checkouts —
        the main dir plus each verified `<project>-N` worktree.

        Keep the dirty definition in sync with the broker's
        clean-checkout gate (`_CONTRACT_DIRS`, diff-size metric,
        1 MiB warning threshold)."""
        path = self.runner.projects.resolve(project)
        if path is None:
            return {"error": f"unknown project {project!r}"}
        out = {"project": project, "path": str(path)}
        try:
            sessions = self.runner.sessions(project)
        except Exception:
            sessions = []
        checkouts = []
        pentry = self.runner.project_entry(project)
        if self._probes_sidecar(pentry):
            # Delegated probing — docker and host agent_users alike;
            # the sidecar owning the checkout answers repo_status.
            for info in self._checkout_infos(pentry) or []:
                row = {
                    "path": str(info.get("path") or path),
                    "worktree": bool(info.get("worktree")),
                    "provisioned": info.get("provisioned", False),
                    "branch": info.get("branch"),
                    "head": info.get("head"),
                    "dirty": info.get("dirty"),
                    "files": info.get("files"),
                    "bytes": info.get("bytes"),
                    "large": info.get("large"),
                }
                row["agents"] = [
                    {
                        "blue_id": s.get("blue_id"),
                        "state": s.get("state"),
                        "name": s.get("name"),
                    }
                    for s in sessions
                    if s.get("state")
                    in ("running", "waiting_permission")
                    and os.path.realpath(
                        s.get("checkout") or str(path)
                    ) == os.path.realpath(row["path"])
                ]
                checkouts.append(row)
            out["checkouts"] = checkouts
            for k in ("provisioned", "branch", "dirty", "files",
                      "bytes", "large", "agents"):
                if checkouts and k in checkouts[0]:
                    out[k] = checkouts[0][k]
            return out
        for i, c in enumerate(self._project_checkouts(path)):
            info = {"path": str(c), "worktree": i > 0}
            info.update(self._checkout_git_info(c))
            info["agents"] = [
                {
                    "blue_id": s.get("blue_id"),
                    "state": s.get("state"),
                    "name": s.get("name"),
                }
                for s in sessions
                if s.get("state") in ("running", "waiting_permission")
                and (s.get("checkout") or str(path)) == str(c)
            ]
            checkouts.append(info)
        out["checkouts"] = checkouts
        # Flat fields mirror the main checkout (back-compat).
        for k in ("provisioned", "branch", "dirty", "files", "bytes",
                  "large", "agents"):
            if k in checkouts[0]:
                out[k] = checkouts[0][k]
        return out

    # -- repo administration ------------------------------------------
    # All four tools are privileged broker ops keyed by configured
    # project name — require_repo_admin() fails loudly on sidecars
    # that predate the `repo_admin` capability, BlueApiError detail
    # passes through as the structured `error`.

    def _tool_repo_status(
        self, project: str, checkout: Optional[str] = None
    ) -> dict:
        """Canonical-remote-vs-checkout status incl. the resolved ref
        pair."""
        try:
            self.runner.require_repo_admin(project)
            return self.runner.client_for(project).repo_status(
                project, checkout=checkout or "main"
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def _tool_repo_sync(
        self,
        project: str,
        direction: str,
        source_ref: Optional[str] = None,
        target_ref: Optional[str] = None,
        checkout: Optional[str] = None,
        switch_to_target=None,
        dirty: Optional[str] = None,
        mode: Optional[str] = None,
        publish_origin=None,
    ) -> dict:
        """Sync the configured canonical git remote (``repo:``) with
        an agent checkout — ``source_to_agent`` fetches+ffs into the
        checkout, ``agent_to_source`` pushes a ref to the remote.
        ``publish_origin`` pushes the synced ref to the checkout's
        ``origin``, which is the canonical gitserver store URL on
        provisioned checkouts."""
        try:
            if self.runner.managed_git(project):
                # The secagent repo manager owns the remote — publish
                # pushes the checkout ref, pull fetches + ff's it.
                # switch_to_target/dirty/mode don't apply: the source
                # is the bare gitserver and publish is ff-only by
                # construction.
                if direction == "agent_to_source":
                    return self.runner.repo_publish(
                        project,
                        source_ref=source_ref or None,
                        target_ref=target_ref or None,
                        checkout=checkout or "main",
                    )
                return self.runner.repo_pull(
                    project,
                    source_ref=source_ref or None,
                    checkout=checkout or "main",
                )
            self.runner.require_repo_admin(project)
            return self.runner.client_for(project).repo_sync(
                project,
                direction,
                source_ref=source_ref or None,
                target_ref=target_ref or None,
                checkout=checkout or "main",
                switch_to_target=_truthy(switch_to_target),
                dirty=dirty or "fail",
                mode=mode or "ff_only",
                publish_origin=_truthy(publish_origin),
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def _tool_repo_branch(
        self,
        project: str,
        action: str,
        branch: Optional[str] = None,
        start_ref: Optional[str] = None,
        checkout: Optional[str] = None,
        dirty: Optional[str] = None,
        all_unmerged=None,
        branches: Optional[str] = None,
    ) -> dict:
        """List/checkout/create branches on an agent checkout, plus
        the divergence probes: ``unmerged`` reports branches ahead of
        the default, ``archive`` parks them under ``archive/``, and
        ``cleanup`` lands the checkout on the synced default branch
        and drops each comma-separated ``branches`` candidate already
        merged into it — LOCAL only, the canonical store is never
        touched (``<agent>/<name>`` refs + ``session/*`` tags stay);
        ``keep_branch`` skips the switch — drained queues keep the
        worker's branch."""
        try:
            self.runner.require_repo_admin(project)
            return self.runner.client_for(project).repo_branch(
                project,
                action,
                branch=branch or None,
                start_ref=start_ref or None,
                checkout=checkout or "main",
                dirty=dirty or "fail",
                all_unmerged=_truthy(all_unmerged) or None,
                branches=[
                    b.strip()
                    for b in (branches or "").split(",")
                    if b.strip()
                ] or None,
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def _tool_repo_delete_merged_branch(
        self, project: str, branch: Optional[str] = None
    ) -> dict:
        """Delete a MERGED branch on the canonical git remote — not
        a sidecar call: the secretary (host or director container)
        applies the guarded delete to the configured ``repo:``
        directly. Unmerged branches and non-gitserver remotes fail."""
        if not branch:
            return {"error": "branch_required"}
        entry = self.runner.project_entry(project)
        if entry is None:
            return {"error": "unknown_project", "project": project}
        repo = (entry.get("repo") or "").strip()
        if not repo:
            return {"error": "no_source_repo", "project": project}
        try:
            # Host secretary — bsec owns the ssh-target resolution
            # (gitserver alias -> 127.0.0.1:<keeper port> + the env
            # keypair) and the local-path guard.
            from bsec.gitserver import delete_merged_branch
        except ImportError:
            # Inside the director container bsec isn't staged — the
            # gitserver's guarded verb goes over the seeded ssh
            # identity instead.
            from ..git_workspace import delete_merged_branch
        try:
            return delete_merged_branch(repo, branch)
        except Exception as e:
            return {"error": "delete_refused", "message": str(e)}

    def _tool_repo_refs(self, project: str) -> dict:
        """Branches + ``session/*`` tags on the project's canonical
        store repo — the session -> branch -> commits view. Read-only
        ``ls-remote``; no checkout, no sidecar."""
        repo = self._store_repo(project)
        if repo is None:
            return {"error": "unknown_project", "project": project}
        try:
            return self._gitserver_fn("remote_refs")(repo)
        except Exception as e:
            return {"error": "refs_failed", "message": str(e)}

    def _tool_project_provision(
        self,
        project: str,
        steps: Optional[str] = None,
        checkout: Optional[str] = None,
    ) -> dict:
        """Run setup_user/setup_project without dispatching a plan."""
        step_list = (
            [s.strip() for s in steps.split(",") if s.strip()]
            if steps
            else None
        )
        try:
            self.runner.require_repo_admin(project)
            return self.runner.client_for(project).project_provision(
                project,
                steps=step_list,
                checkout=checkout or "main",
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    # -- worker exec ---------------------------------------------------
    # Privileged like repo_admin: arbitrary shell inside the project's
    # worker (its OWN sidecar — never the secagent repo manager, even
    # under docker_git: secagent).

    def _tool_worker_exec(
        self,
        project: str,
        command: str,
        checkout: Optional[str] = None,
        cwd: Optional[str] = None,
        timeout_s=None,
    ) -> dict:
        """Run an arbitrary shell command inside a project's worker
        (login shell, in the checkout) — the recovery path for
        dirty/locked/broken checkouts. Returns exit_code, stdout,
        stderr, duration_s, timed_out, truncated."""
        timeout = None
        if timeout_s not in (None, ""):
            try:
                timeout = float(timeout_s)
            except (TypeError, ValueError):
                return {"error": "invalid_timeout",
                        "message": f"invalid timeout_s {timeout_s!r}"}
        try:
            self.runner.require_worker_exec(project)
            return self.runner.client_for(project).exec(
                project,
                command,
                checkout=checkout or "main",
                cwd=cwd or None,
                timeout_s=timeout,
            )
        except BlueApiError as e:
            return _sidecar_error(e)
        except RunnerError as e:
            return {"error": "capability_old_sidecar",
                    "message": str(e)}

    def _tool_project_create(
        self,
        name: str,
        agent_user: Optional[str] = None,
        repo_url: Optional[str] = None,
        github=None,
        visibility: Optional[str] = None,
        canonical: Optional[str] = None,
        template: Optional[str] = None,
        adopt=None,
        empty=None,
    ) -> dict:
        """Mint or import the project's canonical git remote +
        register it — runs as the server (secretary) user against
        agent_config.yaml, which ConfigWatcher hot-reloads. The repo
        lands on the shared gitserver store by default
        (``canonical="host"`` is the local-only escape hatch);
        ``repo_url`` imports a remote onto it — on an existing
        registration it is the late-import path and lands only while
        the store repo still has no commits; ``adopt`` only
        registers a repo already on the store (nothing is minted,
        cloned or pushed — the store repo must exist and have a
        ``main`` branch); ``github`` is opt-in — only an explicit
        ``github=true`` creates the GitHub remote (and still
        requires a configured identity); ``empty`` mints the store
        repo with NO seed commit so real history can be pushed or
        imported later without an unrelated-history merge (dispatch
        refuses until the repo has commits)."""
        try:
            from bsec.projects import BsecError, create_project
        except ImportError as e:
            return {"error": f"project_create unavailable: {e}"}
        from ..config import agent_config_path

        adopt_flag = _truthy(adopt)
        try:
            return create_project(
                name,
                user=agent_user or None,
                repo_url=repo_url or None,
                # github is opt-in: a bare call mints gitserver-only;
                # an explicit github=true still reaches create_project
                # (which probes the identity — and refuses github
                # under adopt).
                github=_truthy(github),
                visibility=visibility or "private",
                canonical=canonical or "gitserver",
                template=template or None,
                adopt=adopt_flag,
                empty=_truthy(empty),
                config_path=str(agent_config_path()),
            )
        except BsecError as e:
            return {"error": str(e)}

    def _tool_gitserver_mirror(self, project: Optional[str] = None) -> dict:
        """Push the store's recorded upstreams (or one project) to
        GitHub — the publish bridge. Runs as the server (secretary)
        user with the ``agent.projects.github`` credentials; nothing
        credentialed ever enters a container."""
        try:
            from bsec.gitserver import _load_remotes, cmd_mirror
            from bsec.users import BsecError
        except ImportError as e:
            return {"error": f"gitserver_mirror unavailable: {e}"}
        from ..config import agent_config_path

        project = (project or "").strip() or None
        try:
            remotes = _load_remotes()
            cmd_mirror(project, config_path=str(agent_config_path()))
        except BsecError as e:
            return {"error": str(e)}
        mirrored = (
            {project: remotes.get(project)} if project else remotes
        )
        return {"ok": True, "mirrored": mirrored}

    def _tool_task_status(self, task_id: Optional[str] = None) -> dict:
        if task_id:
            try:
                return {"session": self.runner.status(task_id)}
            except Exception as e:
                return {"error": str(e)}
        return {
            "sessions": [
                d.to_dict() for d in self.runner.registry.all()
            ]
        }

    def _tool_list_projects(self) -> dict:
        return {"projects": self.runner.projects.list()}

    def _tool_version(self) -> dict:
        """Checkout this server's code runs ({sha, branch, date, dirty?})."""
        return checkout_version()

    def _tool_host_sleep(
        self, wake_at: Optional[str] = None, delay_s: Optional[str] = None
    ) -> dict:
        from .. import host_sleep

        storage = self.base_dir / ".storage"
        try:
            storage.mkdir(parents=True, exist_ok=True)
        except OSError:
            log_path = None
        else:
            log_path = storage / "host-sleep.log"
        return host_sleep.request_sleep(
            wake_at,
            _parse_int(delay_s, host_sleep.DEFAULT_DELAY_S),
            log_path=log_path,
        )

    def _tool_music_mode(
        self, action: str, text: Optional[str] = None
    ) -> dict:
        """Music mode on the phone (Blue Smart): ``enter`` hands the
        headset back to the music player — replies stay silent — and
        ``interrupt`` returns to conversation, speaking ``text`` right
        away. Emits a live ``music_mode`` bus event; going back to the
        music afterwards is the agent's call (emit ``enter`` again)."""
        action = (action or "").strip().lower()
        if action not in ("enter", "interrupt"):
            return {
                "error": f"unknown action {action!r} — use enter or interrupt"
            }
        self.bus.emit(
            "music_mode",
            action=action,
            **({"text": str(text)} if text else {}),
        )
        return {"ok": True, "action": action}

    def _tool_sms_session_end(self) -> dict:
        """End the live SMS session: the phone holding it stops
        receiving replies and notifications until its next inbound SMS
        opens a session again. Emits a live ``sms_session`` bus event —
        the SMS client (a bus subscriber) applies the close; the call
        succeeds even when no session is live."""
        self.bus.emit("sms_session", action="end")
        return {"ok": True, "action": "end"}

    def _tool_agent_sessions(
        self, project: Optional[str] = None
    ) -> dict:
        try:
            return {"sessions": self.runner.sessions(project)}
        except Exception as e:
            return {"error": str(e)}

    def _tool_agent_message(
        self, session_id: str, text: str
    ) -> dict:
        try:
            d = self.runner.send(session_id, text)
            return {"ok": True, "blue_id": d.blue_id, "state": d.state}
        except Exception as e:
            return {"error": str(e)}

    def _tool_agent_model(self, session_id: str, model: str) -> dict:
        """Change an existing session's model (devin hot, claude on
        reconnect)."""
        if not (model or "").strip():
            return {"error": "model is required"}
        try:
            return self.runner.set_model(session_id, model.strip())
        except Exception as e:
            return self._map_dispatch_error(e)

    def _tool_agent_notify(self, session_id: str, notify: str) -> dict:
        """Mute/unmute secretary notifications for one agent session.
        While muted the turn-end note (and its ``notice`` bus event)
        is still recorded but no automated secretary turn runs.
        Per-session and in-memory — a restarted/adopted session
        reverts to notifying."""
        try:
            d = self.runner._resolve(session_id)
            flag = _truthy(notify)
            self.runner.set_notify(d.blue_id, flag)
            return {"ok": True, "blue_id": d.blue_id, "notify": flag}
        except Exception as e:
            return {"error": str(e)}

    def _tool_interrupt_agent(self, session_id: str) -> dict:
        try:
            return self.runner.interrupt(session_id)
        except Exception as e:
            return {"error": str(e)}

    def _tool_agent_delete(self, session_id: str) -> dict:
        """DESTRUCTIVE — purge an agent session for real (sidecar
        ``DELETE ?purge=true``): journal, index entry and CLI-side
        state are removed, and the session's plan draft goes with it
        (the work lives on its branch). Confirm with the user
        first."""
        try:
            d = self.runner._resolve(session_id)
            plan_path = d.plan_path or next(
                (
                    s.get("plan_path")
                    for s in self.runner.sessions()
                    if s.get("blue_id") == d.blue_id
                ),
                None,
            )
            draft = self._session_plan_draft(plan_path)
            out = self.runner.delete_session(session_id)
        except Exception as e:
            return {"error": str(e)}
        out["plan_deleted"] = draft is not None and not draft.exists()
        return out

    def _tool_agent_events(
        self, session_id: str, n: Optional[str] = None
    ) -> dict:
        try:
            events = self.runner.events(
                session_id, limit=_parse_int(n, 15)
            )
        except Exception as e:
            return {"error": str(e)}
        lines = []
        for e in events:
            kind = e.get("kind")
            snippet = _event_snippet(kind, e.get("data") or {})
            lines.append(f"#{e.get('seq')} {kind}: {snippet}")
        return {"count": len(lines), "events": lines}

    def _tool_agent_history(
        self,
        session_id: str,
        view: Optional[str] = None,
        n: Optional[str] = None,
        kinds: Optional[str] = None,
        before_seq: Optional[str] = None,
        max_chars: Optional[str] = None,
    ) -> dict:
        view = (view or "turns").strip().lower()
        if view not in ("turns", "messages"):
            return {
                "error": f"unknown view {view!r} — use turns or messages"
            }
        try:
            result = self.runner.history(
                session_id,
                view=view,
                n=_parse_int(n, 5),
                before_seq=_parse_int(before_seq),
                kinds=kinds,
                max_chars=_parse_int(max_chars, 1600),
            )
        except Exception as e:
            return {"error": str(e)}
        if result.get("has_more") and result.get("oldest_seq") is not None:
            result["hint"] = (
                "older items exist — call again with "
                f"before_seq={result['oldest_seq']}"
            )
        return result

    def _tool_memory_read(self, section: Optional[str] = None) -> dict:
        return {"memory": self.conversation.memory(section)}

    def _tool_memory_write(self, section: str, content: str) -> dict:
        return self.conversation.set_memory(section, content)

    def _tool_new_conversation(
        self,
        title: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[str] = None,
        projects: Optional[str] = None,
    ) -> dict:
        """Start a new conversation and switch to it — optional
        ``agent`` (devin | claude | echo | opencode) and ``model`` pick
        the agent session
        serving it (default: the configured secretary agent/model);
        ``projects`` (comma names from list_projects) files it under
        them from the start.

        Asked by a decoupled (pinned) client, the new conversation is
        theirs alone: created without activating, announced on a
        ``focus_directive`` — the global conversation does not move
        (docs/reference/event-bus.md §11)."""
        client = self._decoupled_requester()
        try:
            out = self.new_session(
                title or None,
                agent=agent,
                model=model,
                activate=client is None,
                origin=self._tool_origin() if client is None else None,
                projects=_as_list(projects) or None,
            )
        except ConversationChoiceError as e:
            return {"error": str(e), **e.detail}
        if client is not None:
            return self._focus_directive(client, out, "created")
        return self._switch_note(out)

    def _tool_list_conversations(
        self,
        date: Optional[str] = None,
        archived: Optional[str] = None,
        project: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> dict:
        """``archived``: ``only`` lists archived conversations, ``all``
        mixes them in; the default view hides them. ``project``/``tag``
        filter by filing — every comma name must sit on the
        conversation."""
        view = (
            lambda es: organize_view(
                archived_view(es, archived), project=project, tags=tag
            )
        )
        if not date:
            day, entries = self.store.list_day(None)
            return {
                "day": day,
                "conversations": view(entries),
            }
        date = date.strip()
        if ".." in date:
            start, end = date.split("..", 1)
            days = [
                d for d in self.store.list_days() if start <= d <= end
            ]
            convs = []
            for d in days:
                _, entries = self.store.list_day(d)
                convs.extend(entries)
            return {
                "days": days,
                "conversations": view(convs),
            }
        day, entries = self.store.list_day(_parse_day(date))
        return {
            "day": day,
            "conversations": view(entries),
        }

    def _tool_conversation_history(
        self,
        ref: str,
        n: Optional[str] = None,
        before: Optional[str] = None,
    ) -> dict:
        """Messages of ANY conversation, read-only — look up what a
        forked or quoted conversation came from, or any earlier
        discussion list_conversations surfaced. ``ref`` accepts what
        list_conversations shows (``YYYY-MM-DD#NNN``, a title,
        ``latest``). ``n`` (default 20, max 100) most recent
        user/agent/system messages; ``before`` pages back — pass the
        smallest ``i`` of the previous page."""
        canonical = self.store.resolve(ref) if self.store else None
        if canonical is None:
            return {
                "error": f"unknown conversation {ref!r}",
                "recent": self.store.recent()[:5],
            }
        msgs = []
        for r in self.store.records(canonical):
            if r.get("kind") == "msg" and r.get("role") in (
                "user",
                "agent",
                "system",
            ):
                msgs.append(
                    {
                        "i": len(msgs),
                        "role": r["role"],
                        "text": str(r.get("text") or ""),
                        "ts": r.get("ts"),
                    }
                )
        try:
            page_size = max(1, min(int(n or 20), HISTORY_TOOL_MAX))
        except (TypeError, ValueError):
            page_size = 20
        try:
            cutoff = int(before) if before is not None else len(msgs)
        except (TypeError, ValueError):
            cutoff = len(msgs)
        page = [m for m in msgs if m["i"] < cutoff][-page_size:]
        for m in page:
            m["text"] = m["text"][:4000]
        entry = self.store.entry(canonical) or {}
        return {
            "ref": canonical,
            "title": entry.get("title"),
            "total": len(msgs),
            "has_more": bool(page) and page[0]["i"] > 0,
            "messages": page,
        }

    def _tool_organize_conversation(
        self,
        ref: Optional[str] = None,
        projects: Optional[str] = None,
        tags: Optional[str] = None,
    ) -> dict:
        """File a conversation under project names and/or free-form
        tags — drawer grouping/filtering, nothing more. ``ref``
        defaults to the conversation this call runs in. ``projects``
        are comma names from list_projects (unknown ones rejected);
        ``tags`` pass through unchecked. Pass an empty value to clear
        a field — leave it out to keep it."""
        target = (ref or "").strip() or self._tool_origin()
        if not target:
            return {"error": "no conversation to organize"}
        # ""/empty after cleaning = an explicit clear ([]) — only a
        # None arg leaves the field alone.
        pvals = None if projects is None else _as_list(projects)
        tvals = None if tags is None else _as_list(tags)
        try:
            return self.organize_conversation(
                target, projects=pvals, tags=tvals
            )
        except ConversationChoiceError as e:
            return {"error": str(e), **e.detail}
        except KeyError:
            return {"error": f"unknown conversation {ref!r}"}

    @staticmethod
    def _switch_note(out: dict) -> dict:
        """Tell the secretary where the user is looking now: clients
        showing the calling conversation follow the switch, so the
        rest of this reply lands in the old one, out of sight."""
        out["note"] = (
            "the user is now looking at this conversation; the rest of "
            "your current reply stays in the previous one"
        )
        return out

    def _tool_origin(self) -> Optional[str]:
        """The conversation the running tool call acts in."""
        ctx = self._cur()
        return ctx.ref if ctx is not None else None

    def _decoupled_requester(self) -> Optional[str]:
        """The requesting client when this tool call runs in a user
        turn a *decoupled* (pinned) web/mobile client started — its
        stamped key, else None: coupled clients and every non-client
        source take the global path (docs/reference/event-bus.md §11). The pin
        lookup lives in the server layer (``client_focus``)."""
        ctx = self._cur()
        meta = (ctx.turn_meta if ctx is not None else None) or {}
        if meta.get("source_kind") != "user":
            return None
        source = meta.get("source")
        lookup = self.client_focus
        if not source or lookup is None:
            return None
        try:
            return source if lookup(source) else None
        except Exception:
            logger.exception("client_focus lookup failed")
            return None

    def _focus_directive(self, client: str, out: dict, verb: str) -> dict:
        """A create/resume isolated to the requesting (decoupled)
        client: the global conversation did not move — name the client
        on a non-stored ``focus_directive`` and tell the secretary the
        rest of this reply lands in the old conversation, out of the
        user's sight."""
        self.bus.emit(
            "focus_directive",
            client_id=client,
            ref=out.get("ref"),
            title=out.get("title"),
        )
        out["note"] = (
            f"the conversation was {verb} for the requesting client "
            "only — the global conversation did not move; the rest of "
            "your current reply stays in the previous one, out of the "
            "user's sight"
        )
        return out

    def _tool_resume_conversation(self, ref: str) -> dict:
        client = self._decoupled_requester()
        if client is not None:
            # Isolated path (§11): validate the ref only — no resume,
            # the global conversation does not move.
            entry = self.store.entry(ref) if self.store else None
            if entry is None:
                return {
                    "error": f"unknown conversation {ref!r}",
                    "recent": self.store.recent()[:5],
                }
            return self._focus_directive(
                client,
                {"ref": entry["ref"], "title": entry.get("title")},
                "resumed",
            )
        try:
            origin = self._tool_origin()
            out = self.resume(ref, origin=origin)
        except KeyError:
            return {
                "error": f"unknown conversation {ref!r}",
                "recent": self.store.recent()[:5],
            }
        return self._switch_note(out) if out.get("ref") != origin else out

    def _tool_delete_conversation(
        self, ref: str, confirm: Optional[str] = None
    ) -> dict:
        """DESTRUCTIVE — delete a conversation: pending plans move to
        Archive General (``archive-general/<slug>/``), realized plans are deleted and their agent
        sessions purged. Without ``confirm`` this only returns the
        summary — ask the user, then call again with confirm='true'."""
        try:
            return self.delete_conversation(
                ref, confirm=_truthy(confirm)
            )
        except KeyError:
            return {
                "error": f"unknown conversation {ref!r}",
                "recent": self.store.recent()[:5],
            }
        except ActiveConversationError as e:
            return {"error": str(e)}

    def _tool_rename_conversation(self, ref: str, title: str) -> dict:
        try:
            canonical = self.store.rename(ref, title)
        except KeyError:
            return {
                "error": f"unknown conversation {ref!r}",
                "recent": self.store.recent()[:5],
            }
        return {"ref": canonical, "title": title}

    def _tool_archive_conversation(
        self, ref: str, archived: Optional[str] = None
    ) -> dict:
        flag = True if archived is None else _truthy(archived)
        try:
            canonical = self.store.archive(ref, flag)
        except KeyError:
            return {
                "error": f"unknown conversation {ref!r}",
                "recent": self.store.recent()[:5],
            }
        return {"ref": canonical, "archived": flag}
