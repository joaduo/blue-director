"""Secretary plan dirs: the per-conversation ``docs/plans`` subdir,
plan groups, rename-retarget handlers and plan-queue entry views
(mixed into ``Secretary``).
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
from ..dispatcher import RunnerError
from ..plan_paths import (
    plan_project,
    resolve_plan_path,
)
from ..plan_queue import entry_phase
from .core import (
    ActiveConversationError,
    _ARCHIVE_DIR_LABEL,
    _ARCHIVE_DIR_NAME,
    _slugify,
)


logger = logging.getLogger(__name__)


class PlansMixin:
    """Plan dirs, plan groups and plan-queue entry views."""

    def _conv_plans_dir(
        self, canonical: str, entry: Optional[dict]
    ) -> Optional[Path]:
        """The conversation's plans dir ``<slug>-<meta_id>`` — exact
        ``-<id>`` suffix (the slug prefix varies with renames); None
        when it doesn't exist."""
        suffix = (entry or {}).get("id") or canonical.partition("#")[2]
        for d in sorted(self.plans_dir.glob(f"*-{suffix}")):
            if d.is_dir():
                return d
        return None

    def _plan_sessions_index(self) -> "dict[str, list[dict]]":
        """basename(plan_path) -> every runner session bound to a plan
        file of that name (journal truth across projects/worktrees)."""
        try:
            sessions = self.runner.sessions()
        except Exception:
            logger.exception("runner session list failed")
            return {}
        by_name: "dict[str, list[dict]]" = {}
        for s in sessions:
            pp = s.get("plan_path")
            if pp:
                by_name.setdefault(Path(pp).name, []).append(s)
        return by_name

    def _plan_sessions_for(
        self, p: Path, by_name: "dict[str, list[dict]]"
    ) -> "list[dict]":
        """Agent sessions linked to plan file ``p``: registry
        dispatches and journal rows whose ``plan_path`` is the draft
        itself; a basename-only hit inside ANOTHER conversation's
        plans dir does not count (checkout copies may share names)."""
        found: "dict[str, dict]" = {}
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        try:
            rel = str(p.relative_to(self.base_dir))
        except ValueError:
            rel = str(p)
        for d in self.runner.registry.all():
            if not d.blue_id or not d.plan_path:
                continue
            same = d.plan_path in (str(resolved), rel)
            if not same:
                try:
                    dp = Path(d.plan_path)
                    same = (
                        dp.is_absolute() and dp.resolve() == resolved
                    ) or (
                        dp.name == p.name and dp.parent.name == ".plans"
                    )
                except OSError:
                    same = False
            if same:
                found[d.blue_id] = {
                    "blue_id": d.blue_id,
                    "agent": d.agent,
                    "state": d.state,
                    "dispatch_id": d.id,
                    "live": not d.done,
                }
        for s in by_name.get(p.name, []):
            pp = s.get("plan_path") or ""
            bid = s.get("blue_id")
            if not pp or not bid or bid in found:
                continue
            try:
                ppath = Path(pp).resolve()
            except OSError:
                continue
            if ppath == resolved:
                found[bid] = dict(s)
                continue
            # Checkout-copy fallback: dispatch setup drops the draft
            # into ``<checkout>/.plans/<name>`` — sessions bound to one
            # of those copies count too; a same-named file anywhere
            # else does NOT link this session.
            if ppath.parent.name == ".plans":
                found[bid] = dict(s)
        return list(found.values())

    # -- plan/session delete cascade -----------------------------------

    def _session_plan_draft(
        self, plan_path: Optional[str]
    ) -> Optional[Path]:
        """The live draft file a session's ``plan_path`` points at —
        the file the purge cascade may delete.

        The stored path (the draft itself on dispatches and adopted
        sessions; older journals may carry the checkout's ``.plans``
        copy) resolves like every consumer — a renamed plans dir
        heals through its ``-<id>`` suffix. A path landing OUTSIDE
        ``plans_dir`` falls back to a uniquely-named draft under a
        conversation dir; inside but gone, ambiguous or unresolvable
        -> ``None``: the cascade skips.
        """
        if not plan_path:
            return None
        p = Path(plan_path)
        if not p.is_absolute():
            p = self.base_dir / p
        try:
            resolved = resolve_plan_path(str(p), self.plans_dir)
        except RunnerError:
            resolved = None
        if resolved is not None and resolved.is_relative_to(
            self.plans_dir
        ):
            return (
                resolved
                if resolved.suffix == ".md" and resolved.is_file()
                else None
            )
        try:
            intended = resolved if resolved is not None else p.resolve()
        except OSError:
            intended = p.absolute()
        if intended.is_relative_to(self.plans_dir):
            return None  # a plans-dir draft that's gone — never guess
        if p.suffix != ".md" or not self.plans_dir.is_dir():
            return None
        hits = [
            h
            for h in sorted(self.plans_dir.glob(f"*/{p.name}"))
            if h.is_file()
        ]
        return hits[0] if len(hits) == 1 else None

    def _on_agent_purged(self, d) -> None:
        """Agent→plan cascade — the runner's ``on_purge`` hook: a
        deleted session takes its plan draft with it (the work
        already lives on the session's branch, so the draft is
        disposable — no archive). A draft still bound to other
        sessions stays, as does anything outside ``plans_dir``."""
        path = self._session_plan_draft(getattr(d, "plan_path", None))
        if path is None:
            return
        if self._plan_sessions_for(path, self._plan_sessions_index()):
            return  # shared draft — other sessions still bound
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("plan draft delete failed: %s", path)
            return
        dropped = self.plan_queue.drop_for_plans({str(path)})
        logger.info(
            "plan draft deleted with purged session %s: %s "
            "(%d queue entries dropped)",
            getattr(d, "blue_id", "?"),
            path,
            dropped,
        )

    def delete_plan_draft(self, path: Path) -> dict:
        """Plan→agent cascade — ``DELETE /plans/{name}``: the draft
        file goes and every agent session bound to it is purged
        through ``runner.purge_session`` (whose own ``on_purge``
        cascade may remove the file first — the unlink below
        tolerates that, no recursion: the hook touches the
        filesystem only).

        Refuses while a linked session still works (``plan_busy``);
        a ``purge_unavailable`` session is skipped like conversation
        delete — the draft still goes and its journal keeps the
        retry handle. Pending queue entries bound to the draft drop
        with it."""
        linked = self._plan_sessions_for(
            path, self._plan_sessions_index()
        )
        busy = sorted(
            s["blue_id"]
            for s in linked
            if s.get("blue_id")
            and (
                s.get("live")
                or s.get("state") in ("running", "waiting_permission")
            )
        )
        if busy:
            return {
                "error": "plan_busy",
                "sessions": busy,
                "message": (
                    f"plan {path.name} has agent sessions still "
                    f"working ({', '.join(busy)}) — interrupt them "
                    "before deleting it"
                ),
            }
        purge = {s["blue_id"]: s for s in linked if s.get("blue_id")}
        try:
            purged, skipped = self._purge_linked_sessions(
                purge, str(path)
            )
        except ActiveConversationError as e:
            return {"error": "plan_busy", "message": str(e)}
        try:
            path.unlink()
        except FileNotFoundError:
            pass  # the last purge's cascade already removed it
        except OSError as e:
            return {
                "error": f"plan delete failed: {e}",
                "sessions_purged": purged,
                "sessions_skipped": skipped,
            }
        dropped = self.plan_queue.drop_for_plans({str(path)})
        return {
            "ok": True,
            "sessions_purged": purged,
            "sessions_skipped": skipped,
            "queue_entries_dropped": dropped,
        }

    # -- plan dirs -----------------------------------------------------

    def _plans_subdir(self) -> Path:
        """Current conversation's plan dir ``<title-slug>-<id>``.

        Prefers the dir derived from the live title; falls back to any
        ``*-<id>`` dir so a stale slug (crash between meta append and
        rename, or a failed rename) keeps resolving.
        """
        s = self._session
        if s is None:
            return self.plans_dir / "_unscoped"
        suffix = s.meta_id or s.ref.partition("#")[2]
        want = self.plans_dir / self._plans_dir_name(s.title, suffix)
        if want.is_dir():
            return want
        for p in sorted(self.plans_dir.glob(f"*-{suffix}")):
            if p.is_dir():
                return p
        return want

    @staticmethod
    def _plans_dir_name(title: Optional[str], suffix: str) -> str:
        base = _slugify(title) if title else "untitled"
        return f"{base}-{suffix}"

    @staticmethod
    def _plans_dir_slug(
        dir_name: Optional[str], title: Optional[str]
    ) -> str:
        """The ``<slug>`` half of a ``<slug>-<id>`` plans dir — the
        archive bucket name. Falls back to the title's slug."""
        if dir_name and "-" in dir_name:
            return dir_name.rsplit("-", 1)[0]
        return _slugify(title) if title else "untitled"

    def _ensure_plans_subdir(self) -> None:
        """Create the current conversation's plans dir up front so
        plan files can be dropped in by hand before any draft exists."""
        if self._session is None:
            return
        try:
            self._plans_subdir().mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.exception("plans dir create failed")

    def _plan_session_map(self) -> dict:
        """basename(plan_path) -> newest runner session row.

        Journal ``plan_path`` is the checkout's copy
        (``<project>/plans/foo.md``) — matching is by filename only,
        newest session wins so a re-dispatched plan shows its latest
        run.
        """
        try:
            sessions = self.runner.sessions()
        except Exception:
            logger.exception("runner session list failed")
            return {}
        by_plan = {}
        for s in sorted(
            sessions, key=lambda x: x.get("created_at") or 0
        ):
            if s.get("plan_path"):
                by_plan[Path(s["plan_path"]).name] = s
        return by_plan

    def _plan_info(self, p: Path, by_plan: Optional[dict] = None) -> dict:
        rel = str(p.relative_to(self.base_dir))
        name = str(p.relative_to(self.plans_dir))
        dispatch = self.runner.registry.for_plan(str(p.resolve()))
        if dispatch is None:
            dispatch = self.runner.registry.for_plan(rel)
        if dispatch is not None:
            dispatch_info = {
                "id": dispatch.id,
                "done": dispatch.done,
                "state": dispatch.state,
                "agent": dispatch.agent,
                "blue_id": dispatch.blue_id,
                "checkout": dispatch.checkout,
            }
        elif by_plan is not None and p.name in by_plan:
            s = by_plan[p.name]
            dispatch_info = {
                "id": s.get("dispatch_id") or s.get("blue_id"),
                "done": bool(s.get("done")),
                "state": s.get("state") or "unknown",
                "agent": s.get("agent") or "agent",
                "blue_id": s.get("blue_id"),
                "checkout": s.get("checkout"),
            }
        else:
            dispatch_info = None
        # The associated project rides inside the file itself
        # (``<!-- project: name -->``) — read it back for the
        # drawers' group/filter chips and the enqueue/dispatch
        # defaults. Head-only: the marker lives at the top.
        try:
            with p.open(encoding="utf-8", errors="replace") as fh:
                head = fh.read(4096)
        except OSError:
            head = ""
        return {
            "path": rel,
            "name": name,
            "modified": datetime.fromtimestamp(
                p.stat().st_mtime
            ).isoformat(timespec="seconds"),
            "project": plan_project(head),
            "dispatch": dispatch_info,
        }

    def list_plan_groups(self) -> dict:
        """All drafts grouped by directory for the web drawer.

        Conversation dirs resolve to their ``ref``/``title`` via the
        meta ``id`` suffix; foreign dirs (manual buckets) and loose
        ``.md`` files show up as unscoped groups.
        """
        current = (
            self._plans_subdir().name if self._session else None
        )
        owners = self._plan_dir_owners()
        by_plan = self._plan_session_map()
        groups, unscoped = [], []
        if self.plans_dir.is_dir():
            for d in sorted(self.plans_dir.iterdir()):
                if d.is_dir():
                    suffix = d.name.rsplit("-", 1)[-1]
                    owner = owners.get(suffix)
                    is_archive = d.name == _ARCHIVE_DIR_NAME
                    # Archive buckets are per-conversation subdirs.
                    files = sorted(
                        d.rglob("*.md") if is_archive else d.glob("*.md")
                    )
                    if not files and d.name != current:
                        continue  # eagerly created, still empty
                    if is_archive:
                        label = _ARCHIVE_DIR_LABEL
                    elif d.name == current and self._session:
                        label = self._session.title or d.name
                    else:
                        label = (
                            (owner or {}).get("title") or d.name
                        )
                    groups.append(
                        {
                            "key": d.name,
                            "label": label,
                            "ref": (owner or {}).get("ref"),
                            "current": d.name == current,
                            "plans": [
                                self._plan_info(f, by_plan) for f in files
                            ],
                        }
                    )
                elif d.suffix == ".md":
                    unscoped.append(self._plan_info(d, by_plan))
        if unscoped:
            groups.append(
                {
                    "key": "unscoped",
                    "label": "Unscoped",
                    "ref": None,
                    "current": False,
                    "plans": unscoped,
                }
            )
        return {"groups": groups}

    def annotate_plan_origins(self, sessions: list[dict]) -> list[dict]:
        """Stamp runner sessions with the conversation that owns their
        plan — ``conversation: {ref, title}`` or ``None``.

        The plan dir's ``-<id>`` suffix names the conversation (same
        mapping as ``list_plan_groups``). The dispatch registry keeps
        the original draft path; journal ``plan_path`` may be the
        checkout's copy, so an unmatched path falls back to looking the
        filename up across the conversation plan dirs (newest wins).
        """
        if not any(s.get("plan_path") for s in sessions):
            for s in sessions:
                s.setdefault("conversation", None)
            return sessions
        owners = self._plan_dir_owners()
        live = self._session
        live_suffix = (
            (live.meta_id or live.ref.partition("#")[2]) if live else None
        )
        root = self.plans_dir.resolve() if self.plans_dir.is_dir() else None
        by_name: dict[str, str] = {}
        if root is not None:
            hits = sorted(
                (p for p in root.glob("*/*.md")),
                key=lambda p: p.stat().st_mtime,
            )
            for p in hits:
                by_name[p.name] = p.parent.name

        def suffix_for(path: Optional[str]) -> Optional[str]:
            if not path or root is None:
                return None
            try:
                parent = Path(path).resolve().parent
            except OSError:
                return None
            if parent.parent == root:
                return parent.name.rsplit("-", 1)[-1]
            return None

        for s in sessions:
            pp = s.get("plan_path")
            d = self.runner.registry.get(s.get("blue_id") or "")
            suffix = suffix_for(d.plan_path if d else None) or suffix_for(pp)
            if suffix is None and pp and Path(pp).name in by_name:
                suffix = by_name[Path(pp).name].rsplit("-", 1)[-1]
            owner = owners.get(suffix) if suffix else None
            if owner is None:
                s["conversation"] = None
                continue
            title = owner.get("title")
            if live is not None and suffix == live_suffix:
                title = live.title or title
            s["conversation"] = {"ref": owner["ref"], "title": title}
        return sessions

    def _plan_dir_owners(self) -> dict:
        """Map meta ``id`` -> {ref, title} across all conversations."""
        owners = {}
        for day in self.store.list_days():
            _, entries = self.store.list_day(day)
            for e in entries:
                if e.get("id"):
                    owners[e["id"]] = {
                        "ref": e["ref"],
                        "title": e.get("title"),
                    }
        return owners

    def _on_title_changed(self, ref: str, title: str) -> None:
        """Every title change — HTTP rename or the secretary's own
        ``rename_conversation`` tool — tells every client at once,
        then renames the conversation's plan dir to match."""
        self.bus.emit(
            "conversation_titled",
            ref=ref,
            title=title,
            conversation_version=self._conversation_version,
        )
        self._rename_plan_dir(ref, title)

    def _on_archived_changed(self, ref: str, archived: bool) -> None:
        """Every archive flag change — HTTP or the
        ``archive_conversation`` tool — tells every client at once so
        their conversation lists refilter."""
        self.bus.emit(
            "conversation_archived",
            ref=ref,
            archived=bool(archived),
            conversation_version=self._conversation_version,
        )

    def _on_organize_changed(
        self, ref: str, projects: list, tags: list
    ) -> None:
        """Every projects/tags filing change — HTTP or the
        ``organize_conversation`` tool — tells every client at once so
        their chips/grouped views update."""
        self.bus.emit(
            "conversation_organized",
            ref=ref,
            projects=list(projects),
            tags=list(tags),
            conversation_version=self._conversation_version,
        )

    def _rename_plan_dir(self, ref: str, title: str) -> None:
        """Rename the conversation's plan dir to match its new title."""
        ctx = self._contexts.get(ref)
        if ctx is not None:
            suffix = ctx.session.meta_id or ref.partition("#")[2]
        else:
            entry = self.store.entry(ref)
            suffix = (
                (entry.get("id") if entry else None)
                or ref.partition("#")[2]
            )
        old = next(
            (
                p
                for p in sorted(self.plans_dir.glob(f"*-{suffix}"))
                if p.is_dir()
            ),
            None,
        )
        if old is None:
            return
        new = self.plans_dir / self._plans_dir_name(title, suffix)
        if new == old:
            return
        if new.exists():
            logger.warning(
                "plan dir rename skipped, target exists: %s", new
            )
            return
        try:
            old.rename(new)
        except OSError:
            logger.exception(
                "plan dir rename failed: %s -> %s", old, new
            )
            return
        logger.info("plan dir renamed: %s -> %s", old.name, new.name)
        self._retarget_tasks(old, new)

    def _retarget_tasks(self, old: Path, new: Path) -> None:
        for d in self.runner.registry.all():
            if not d.plan_path:
                continue
            p = Path(d.plan_path)
            if p.is_absolute() and p.is_relative_to(old):
                d.plan_path = str(new / p.relative_to(old))

    def _resolve_plan_path(self, plan_path: str) -> Path:
        """The dispatch-ready plan path — relative resolves under the
        secretary base dir; a stale one (its conversation's plans dir
        was renamed) resolves by the dir's ``-<id>`` suffix."""
        path = Path(plan_path)
        if not path.is_absolute():
            path = self.base_dir / path
        return resolve_plan_path(path, self.plans_dir)

    def _plan_associated_project(self, path: Path) -> Optional[str]:
        """The draft's baked ``<!-- project: name -->`` — the default
        every dispatch path (``/dispatch``, enqueue, the tool) uses
        when no explicit ``project`` was given."""
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                return plan_project(fh.read(4096))
        except OSError:
            return None

    def restore_plan_queues(self) -> dict:
        """Restart reconcile for the persisted plan queues — called by
        the server after the runner re-adopts live sessions."""
        return self.plan_queue.restore()

    def plan_queue_entry(self, entry_id: str) -> dict:
        """One queue entry + its plan file's content — the projects
        drawer's plan detail column."""
        key, _, e = self.plan_queue.find(entry_id)
        if e is None:
            return {"error": f"unknown entry {entry_id!r}"}
        e = dict(e)
        e["phase"] = entry_phase(e)
        e["merged"] = self.plan_queue.is_merged(
            e.get("project") or "", e.get("head") or ""
        )
        out = {"key": key, "entry": e}
        path = Path(e.get("plan_path") or "")
        if not path.is_file():
            # A renamed plans dir resolves by its -<id> suffix; an
            # unresolvable entry shows its stored path with no plan.
            try:
                healed = resolve_plan_path(str(path), self.plans_dir)
            except RunnerError:
                healed = None
            if healed is not None and healed != path:
                path = healed
                e["plan_path"] = str(healed)
        if path.is_file():
            try:
                out["plan"] = {
                    "path": str(path),
                    "content": path.read_text(),
                }
            except OSError:
                out["plan"] = {"path": str(path), "content": None}
        else:
            out["plan"] = None
        return out
