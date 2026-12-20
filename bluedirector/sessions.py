"""Session storage: per-day JSONL conversation files + MRU index.

Layout:

    conversations/
      index.json                 # MRU of every stored conversation
      2026-10-29/
        001.jsonl                # {"kind":"meta"} then {"kind":"msg"|"tool"}

All file I/O goes through lazy_io: ``JsonlList`` for conversations,
``JsonFile`` for the index. The file path says when a conversation
*started*; ``index.json`` says when it was *last used*.
"""

import logging
import re
import threading
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

from .lazy_io import JsonFile, JsonlList
from .search import text_hit

logger = logging.getLogger(__name__)

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REF_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[#:/](\d{1,3})$")

_WEEKDAYS = (
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday",
)
_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

# Held on-call verdicts cap — oldest drop first (``index.json``
# ``verdicts`` key).
_VERDICTS_MAX = 100


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _default_label(day: str, num: int) -> str:
    """Creation-time title, e.g. ``Friday Oct 30 - N2``."""
    d = date.fromisoformat(day)
    return f"{_WEEKDAYS[d.weekday()]} {_MONTHS[d.month - 1]} {d.day} - N{num}"


def archived_view(entries: list[dict], mode: Optional[str]) -> list[dict]:
    """Filter a listing by the ``archived`` flag.

    ``only`` keeps archived rows, ``all`` (also ``include``/``true``)
    keeps everything; anything else — including no mode — drops
    archived rows (the default view).
    """
    m = (mode or "").strip().lower()
    if m == "only":
        return [e for e in entries if e.get("archived")]
    if m in ("all", "include", "true"):
        return list(entries)
    return [e for e in entries if not e.get("archived")]


def _as_list(v) -> list[str]:
    """A comma string, a JSON list or None -> a clean string list."""
    if v is None:
        return []
    items = v.split(",") if isinstance(v, str) else v
    return [s for s in (str(x).strip() for x in items) if s]


def organize_view(
    entries: list[dict],
    project: "str | list[str] | None" = None,
    tags: "str | list[str] | None" = None,
) -> list[dict]:
    """Filter a listing by project/tag filing — every requested name
    must sit on the entry (AND). ``project`` is one name or a list;
    ``tags`` a comma string or a list."""
    projs = _as_list(project)
    taglist = _as_list(tags)
    if not projs and not taglist:
        return list(entries)
    return [
        e
        for e in entries
        if all(p in (e.get("projects") or []) for p in projs)
        and all(t in (e.get("tags") or []) for t in taglist)
    ]


def _lists_of(records: list[dict]) -> "tuple[list[str], list[str]]":
    """Effective (projects, tags) merged over meta records — last
    record carrying a field wins, fields absent from a record keep
    their earlier value."""
    projects: list[str] = []
    tags: list[str] = []
    for r in records:
        if r.get("kind") != "meta":
            continue
        if "projects" in r:
            projects = _as_list(r.get("projects"))
        if "tags" in r:
            tags = _as_list(r.get("tags"))
    return projects, tags


def _meta_of(
    records: list[dict],
) -> "tuple[Optional[str], str, Optional[str]]":
    """Effective (title, title_source, id) merged over all meta records.

    Files predating ``title_source``: titled -> "explicit" (never
    retitled), untitled -> "auto" (reminder-eligible). Legacy files may
    also lack ``id``.
    """
    title, source, meta_id = None, None, None
    for r in records:
        if r.get("kind") != "meta":
            continue
        if r.get("title"):
            title = r["title"]
        if r.get("title_source"):
            source = r["title_source"]
        if r.get("id"):
            meta_id = r["id"]
    if source is None:
        source = "explicit" if title else "auto"
    return title, source, meta_id


class Session:
    """One open conversation file; appends bump the index's last_used_at."""

    def __init__(
        self,
        store: "SessionStore",
        ref: str,
        lines: JsonlList,
        title: Optional[str] = None,
        title_source: str = "auto",
        meta_id: Optional[str] = None,
        projects: "list[str] | None" = None,
        tags: "list[str] | None" = None,
    ) -> None:
        self._store = store
        self.ref = ref
        self.lines = lines
        self.title = title
        self.title_source = title_source
        self.meta_id = meta_id
        self.projects = list(projects or [])
        self.tags = list(tags or [])

    def append(self, record: dict) -> None:
        self.lines.append(record)
        self._store._touch(self.ref)

    def set_title(self, title: str, source: str = "explicit") -> None:
        self.title = title
        self.title_source = source
        self.lines.append(
            {"kind": "meta", "title": title, "title_source": source}
        )
        self._store._index_title(self.ref, title)
        self._store._title_changed(self.ref, title)

    def set_archived(self, archived: bool) -> None:
        # Straight append — archiving is visual only: no index bump,
        # no renames, the conversation stays resumable.
        self.lines.append({"kind": "meta", "archived": bool(archived)})
        self._store._archived_changed(self.ref, archived)

    def set_organization(
        self,
        projects: "list[str] | None" = None,
        tags: "list[str] | None" = None,
    ) -> None:
        """Append the projects/tags meta record — like
        ``set_archived``: visual filing only, no index bump. Only the
        provided fields change; ``[]`` clears one."""
        rec: dict = {"kind": "meta"}
        if projects is not None:
            self.projects = _as_list(projects)
            rec["projects"] = self.projects
        if tags is not None:
            self.tags = _as_list(tags)
            rec["tags"] = self.tags
        if len(rec) == 1:
            return
        self.lines.append(rec)
        self._store._organized_changed(self.ref)

    def close(self) -> None:
        self._store._open.discard(self)
        self.lines.close()


class SessionStore:
    """Creates/opens/lists conversation files; owns ``index.json``."""

    def __init__(
        self,
        root: str | Path,
        write_delay_s: float = 0,
        index_delay_s: float = 2.0,
    ) -> None:
        self._root = Path(root)
        self._write_delay = write_delay_s
        self._lock = threading.RLock()
        self._open: set[Session] = set()
        self._index = JsonFile(
            self._root / "index.json", delay_s=index_delay_s
        )
        # Optional callback ``(ref, new_title)`` fired after any title
        # change — lets the secretary move conversation-scoped dirs.
        self.on_title_changed: Optional[Callable[[str, str], None]] = None
        # Optional callback ``(ref, archived)`` fired after any archive
        # flag change — lets the secretary tell every client at once.
        self.on_archived_changed: Optional[
            Callable[[str, bool], None]
        ] = None
        # Optional callback ``(ref, projects, tags)`` fired after an
        # organize change — lets the secretary tell every client at
        # once; the lists are the merged effective filing.
        self.on_organize_changed: Optional[
            Callable[[str, list, list], None]
        ] = None
        self._reconcile_index()

    # -- lifecycle ---------------------------------------------------

    def create(
        self,
        title: Optional[str] = None,
        projects: "list[str] | None" = None,
    ) -> Session:
        """Open a new ``YYYY-MM-DD/NNN.jsonl`` (next free number).
        ``projects`` files the conversation from record one ("new
        conversation already filed under project X")."""
        with self._lock:
            day = date.today().isoformat()
            day_dir = self._root / day
            nums = [
                int(p.stem)
                for p in day_dir.glob("*.jsonl")
                if p.stem.isdigit()
            ]
            num = (max(nums) + 1) if nums else 1
            ref = f"{day}#{num:03d}"
            if title is None:
                title, source = _default_label(day, num), "auto"
            else:
                source = "explicit"
            lines = JsonlList(
                day_dir / f"{num:03d}.jsonl",
                write_delay_s=self._write_delay,
            )
            meta_id = uuid.uuid4().hex[:6]
            meta: dict = {
                "kind": "meta",
                "id": meta_id,
                "created_at": _now(),
                "title": title,
                "title_source": source,
            }
            projects = _as_list(projects)
            if projects:
                meta["projects"] = projects
            lines.append(meta)
            session = Session(
                self, ref, lines, title, source, meta_id, projects=projects
            )
            self._open.add(session)
            self._touch(ref, title)
            logger.info("session created: %s (%s)", ref, title)
            return session

    def open(self, ref: str) -> "tuple[Session, list[dict]]":
        """Resolve ``ref`` and open it for continued appending."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            lines = JsonlList(
                self._path_for(canonical),
                write_delay_s=self._write_delay,
            )
            records = list(lines)
            title, source, meta_id = _meta_of(records)
            projects, tags = _lists_of(records)
            session = Session(
                self,
                canonical,
                lines,
                title,
                source,
                meta_id,
                projects=projects,
                tags=tags,
            )
            self._open.add(session)
            self._touch(canonical, session.title)
            return session, records

    def read(self, ref: str) -> list[dict]:
        """All records of a stored conversation (read-only open)."""
        canonical = self.resolve(ref)
        if canonical is None:
            raise KeyError(f"unknown conversation {ref!r}")
        lines = JsonlList(self._path_for(canonical))
        try:
            return list(lines)
        finally:
            lines.close()

    def records(self, ref: str) -> list[dict]:
        """All records of a conversation — an open session's buffered
        appends included (a fresh ``read`` on a live session can miss
        the flusher's pending lines)."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            session = next(
                (s for s in self._open if s.ref == canonical), None
            )
            if session is not None:
                return list(session.lines)
            lines = JsonlList(self._path_for(canonical))
            try:
                return list(lines)
            finally:
                lines.close()

    def rename(self, ref: str, title: str, source: str = "explicit") -> str:
        """Rename a conversation: appends a meta record to its JSONL
        and updates the index. Works on open and closed sessions."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            session = next(
                (s for s in self._open if s.ref == canonical), None
            )
            if session is not None:
                session.set_title(title, source)
            else:
                lines = JsonlList(self._path_for(canonical))
                try:
                    lines.append(
                        {
                            "kind": "meta",
                            "title": title,
                            "title_source": source,
                        }
                    )
                finally:
                    lines.close()
                self._index_title(canonical, title)
                self._title_changed(canonical, title)
            return canonical

    def archive(self, ref: str, archived: bool) -> str:
        """Set a conversation's ``archived`` flag: appends a meta
        record to its JSONL. Works on open and closed sessions;
        everything else (resume, dispatch, queues) is unaffected."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            session = next(
                (s for s in self._open if s.ref == canonical), None
            )
            if session is not None:
                session.set_archived(archived)
            else:
                lines = JsonlList(self._path_for(canonical))
                try:
                    lines.append(
                        {"kind": "meta", "archived": bool(archived)}
                    )
                finally:
                    lines.close()
                self._archived_changed(canonical, archived)
            return canonical

    def organize(
        self,
        ref: str,
        projects: "list[str] | None" = None,
        tags: "list[str] | None" = None,
    ) -> str:
        """Set a conversation's ``projects``/``tags`` filing: appended
        as a meta record to its JSONL. Works on open and closed
        sessions; only the provided fields are replaced — pass ``[]``
        to clear one. Visual grouping only; everything else (resume,
        dispatch, queues) is unaffected."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            session = next(
                (s for s in self._open if s.ref == canonical), None
            )
            if session is not None:
                session.set_organization(projects, tags)
            else:
                rec: dict = {"kind": "meta"}
                if projects is not None:
                    rec["projects"] = _as_list(projects)
                if tags is not None:
                    rec["tags"] = _as_list(tags)
                if len(rec) > 1:
                    lines = JsonlList(self._path_for(canonical))
                    try:
                        lines.append(rec)
                    finally:
                        lines.close()
                self._organized_changed(canonical)
            return canonical

    def delete(self, ref: str) -> dict:
        """Delete a stored conversation: index entry + JSONL file.

        An open session for the ref is closed first (the caller
        refuses the active conversation anyway — this covers stale
        opens). Returns ``{"ref", "meta_id"}`` so the caller can
        clean up conversation-scoped dirs; the meta id must be read
        before the file is unlinked."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            path = self._path_for(canonical)
            day, _, _ = canonical.partition("#")
            entry = self._entry(day, path)
            session = next(
                (s for s in self._open if s.ref == canonical), None
            )
            if session is not None:
                session.close()
            self._index_remove(canonical)
            path.unlink()
            try:
                path.parent.rmdir()  # drop the day dir if left empty
            except OSError:
                pass
            logger.info("session deleted: %s", canonical)
            return {"ref": canonical, "meta_id": entry.get("id")}

    def append(self, ref: str, record: dict) -> None:
        """Append one record to a conversation file whether or not it
        is open — events of a turn whose conversation was released
        (switched away and idle) still land in its file."""
        with self._lock:
            session = next((s for s in self._open if s.ref == ref), None)
            if session is not None:
                session.append(record)
                return
            path = self._path_for(ref)
            if not path.exists():
                raise KeyError(f"unknown conversation {ref!r}")
            lines = JsonlList(path)
            try:
                lines.append(record)
            finally:
                lines.close()

    # -- per-conversation prompt queues --------------------------------

    def queued(self) -> "dict[str, list[dict]]":
        """Persisted prompt queues ``{ref: [item, ...]}`` — messages
        sent to a conversation that was busy, not yet started."""
        doc = self._index.data().get("queued") or {}
        return {r: list(items) for r, items in doc.items() if items}

    def save_queue(self, ref: str, items: "list[dict]") -> None:
        """Replace ``ref``'s persisted queue (empty drops the key)."""

        def upd(doc: dict) -> None:
            q = doc.setdefault("queued", {})
            if items:
                q[ref] = [dict(i) for i in items]
            else:
                q.pop(ref, None)

        self._index.update(upd)

    # -- plan dispatch queues ------------------------------------------

    def plan_queues(self) -> "dict[str, list[dict]]":
        """Persisted plan queues ``{key: [entry, ...]}`` keyed
        ``<project>:<checkout>`` — chained plan dispatches per
        checkout, surviving restarts."""
        doc = self._index.data().get("plan_queues") or {}
        return {k: [dict(e) for e in v] for k, v in doc.items() if v}

    def save_plan_queue(self, key: str, entries: "list[dict]") -> None:
        """Replace ``key``'s persisted plan queue (empty drops it)."""

        def upd(doc: dict) -> None:
            q = doc.setdefault("plan_queues", {})
            if entries:
                q[key] = [dict(e) for e in entries]
            else:
                q.pop(key, None)

        self._index.update(upd)

    # -- per-checkout agent claims -------------------------------------

    def checkout_claims(self) -> "dict[str, dict]":
        """Persisted checkout claims ``{key: claim}`` keyed
        ``<project>:<checkout>`` — the last agent dispatched on each
        checkout plus the state it left, surviving restarts and
        session deletes."""
        doc = self._index.data().get("checkout_claims") or {}
        return {k: dict(v) for k, v in doc.items() if v}

    def save_checkout_claim(self, key: str, claim: "dict | None") -> None:
        """Replace ``key``'s persisted claim (None drops it)."""

        def upd(doc: dict) -> None:
            claims = doc.setdefault("checkout_claims", {})
            if claim:
                claims[key] = dict(claim)
            else:
                claims.pop(key, None)

        self._index.update(upd)

    # -- message bookmarks ----------------------------------------------

    def bookmarks(self) -> "dict[str, dict]":
        """Persisted message bookmarks ``{id: entry}`` — the web
        client's saved bubbles. They live in the index, not the
        conversation files: archival never touches them and a deleted
        conversation only marks them dead (computed on read)."""
        doc = self._index.data().get("bookmarks") or {}
        return {k: dict(v) for k, v in doc.items()}

    def save_bookmark(
        self, bookmark_id: str, entry: "dict | None"
    ) -> None:
        """Replace one bookmark (None drops it)."""

        def upd(doc: dict) -> None:
            bms = doc.setdefault("bookmarks", {})
            if entry:
                bms[bookmark_id] = dict(entry)
            else:
                bms.pop(bookmark_id, None)

        self._index.update(upd)

    def close(self) -> None:
        """Flush/close every open session and the index."""
        for s in list(self._open):
            try:
                s.close()
            except Exception:
                logger.exception("session close failed: %s", s.ref)
        self._index.close()

    # -- listing -----------------------------------------------------

    def list_days(self) -> list[str]:
        """Day dir names, newest first."""
        if not self._root.exists():
            return []
        return sorted(
            (
                d.name
                for d in self._root.iterdir()
                if d.is_dir() and DAY_RE.match(d.name)
            ),
            reverse=True,
        )

    def list_day(
        self, day: Optional[str] = None
    ) -> "tuple[Optional[str], list[dict]]":
        """Meta entries for one day; ``day=None`` -> latest active day
        (even if it was weeks ago — the latest ones get grouped)."""
        with self._lock:
            if day is None:
                days = self.list_days()
                if not days:
                    return None, []
                day = days[0]
            day_dir = self._root / day
            entries = [
                self._entry(day, p)
                for p in sorted(day_dir.glob("*.jsonl"))
                if p.stem.isdigit()
            ]
            return day, entries

    def recent(self) -> list[dict]:
        """MRU index entries — every stored conversation, most
        recently used first. The index mirrors the files on disk
        (reconciled at boot) and only shrinks on delete."""
        return list(self._index.data().get("recent") or [])

    def search(
        self, needle: str, kinds: "set[str]", hits_per: int = 5
    ) -> list[dict]:
        """Grep event records across every stored conversation — one
        pass per file, open sessions' buffered appends included.
        ``needle`` is lowercased here; ``kinds`` selects the event
        types to match. Each result is ``{ref, title, hits}`` in
        day/file order, ``hits`` the first ``hits_per`` matches as
        ``{id, type, snippet}``."""
        needle = needle.lower()
        if not needle:
            return []
        with self._lock:
            out = []
            for day in self.list_days():
                for path in sorted(
                    (self._root / day).glob("*.jsonl")
                ):
                    if not path.stem.isdigit():
                        continue
                    ref = f"{day}#{path.stem}"
                    session = next(
                        (s for s in self._open if s.ref == ref), None
                    )
                    lines = (
                        session.lines
                        if session is not None
                        else JsonlList(path)
                    )
                    try:
                        title, hits = None, []
                        for r in lines:
                            kind = r.get("kind")
                            if kind == "meta":
                                if r.get("title"):
                                    title = r["title"]
                                continue
                            if (
                                kind != "event"
                                or r.get("type") not in kinds
                            ):
                                continue
                            snip = text_hit(
                                str(r.get("text") or ""), needle
                            )
                            if snip is not None:
                                hits.append(
                                    {
                                        "id": r.get("id"),
                                        "type": r.get("type"),
                                        "snippet": snip,
                                    }
                                )
                    finally:
                        if session is None:
                            lines.close()
                    if hits:
                        out.append(
                            {
                                "ref": ref,
                                "title": title,
                                "hits": hits[:hits_per],
                            }
                        )
            return out

    # -- era stamp -------------------------------------------------------

    def mode(self) -> Optional[str]:
        """Stored era stamp (``"journal"`` | ``"records"``), or None."""
        return self._index.data().get("mode")

    def check_mode(self, mode: str) -> Optional[dict]:
        """Compare the configured era stamp against the store's.

        Match -> ``None``. Missing stamp (pre-stamp install) -> stamped
        with ``mode``, ``None``. Mismatch -> a conflict descriptor and
        nothing is touched: the caller must refuse to use the store
        until the user fixes the directory by hand."""
        with self._lock:
            stored = self.mode()
            if stored == mode:
                return None
            if stored is None:
                self._index.update(
                    lambda doc: doc.setdefault("mode", mode)
                )
                return None
            return {
                "stored": stored,
                "configured": mode,
                "store_dir": str(self._root),
            }

    def entry(self, ref: str) -> Optional[dict]:
        """Resolved meta entry for ``ref``, or None (single-file read)."""
        with self._lock:
            canonical = self.resolve(ref)
            if canonical is None:
                return None
            day, _, _ = canonical.partition("#")
            return self._entry(day, self._path_for(canonical))

    # -- refs ----------------------------------------------------------

    def resolve(self, ref: str) -> Optional[str]:
        """``ref`` -> canonical ``YYYY-MM-DD#NNN``, or None.

        Accepts ``YYYY-MM-DD#N`` (also ``:`` or ``/``), a bare number
        (of the latest day), ``latest``, or a title substring.
        """
        ref = (ref or "").strip()
        if not ref:
            return None
        m = REF_RE.match(ref)
        if m:
            canonical = f"{m.group(1)}#{int(m.group(2)):03d}"
            # An open session counts even before its first (delayed)
            # write reaches the disk.
            if self._path_for(canonical).exists() or any(
                s.ref == canonical for s in list(self._open)
            ):
                return canonical
            return None
        if ref.isdigit():
            days = self.list_days()
            if days:
                canonical = f"{days[0]}#{int(ref):03d}"
                if self._path_for(canonical).exists():
                    return canonical
            return None
        if ref.lower() in ("latest", "last"):
            recent = self.recent()
            return recent[0]["ref"] if recent else None
        return self._resolve_title(ref)

    # -- pending on-call verdicts ---------------------------------------

    def pending_verdicts(self) -> "list[dict]":
        """Verdicts the on-call secretary is holding for the next
        client connect — oldest first."""
        return [
            dict(v) for v in self._index.data().get("verdicts") or []
        ]

    def save_verdict(self, rec: dict) -> None:
        """Hold a verdict record for the next client connect."""

        def upd(doc: dict) -> None:
            vs = doc.setdefault("verdicts", [])
            vs.append(dict(rec))
            del vs[:-_VERDICTS_MAX]

        self._index.update(upd)

    def take_verdicts(self) -> "list[dict]":
        """Pop every held verdict — the server replays them to the
        first client hello that surfaces them (deliver-once)."""
        out: "list[dict]" = []

        def upd(doc: dict) -> None:
            out.extend(doc.pop("verdicts", []) or [])

        self._index.update(upd)
        return out

    # -- internals -----------------------------------------------------

    def _path_for(self, canonical: str) -> Path:
        day, _, num = canonical.partition("#")
        return self._root / day / f"{num}.jsonl"

    def _entry(self, day: str, path: Path) -> dict:
        # An open session may still hold buffered appends (write_delay_s)
        # — a fresh disk read would miss e.g. a just-renamed title.
        ref = f"{day}#{path.stem}"
        session = next((s for s in self._open if s.ref == ref), None)
        lines = session.lines if session is not None else JsonlList(path)
        try:
            meta, msg_count, last_ts = {}, 0, None
            for r in lines:
                kind = r.get("kind")
                if kind == "meta":
                    meta.update(r)
                else:
                    if kind == "msg":
                        msg_count += 1
                    if r.get("ts"):
                        last_ts = r["ts"]
            title = meta.get("title")
            return {
                "ref": f"{day}#{path.stem}",
                "id": meta.get("id"),
                "title": title,
                "title_source": meta.get("title_source")
                or ("explicit" if title else "auto"),
                "msg_count": msg_count,
                "created_at": meta.get("created_at"),
                "last_ts": last_ts,
                "archived": bool(meta.get("archived")),
                # Project/tag filing — real project names + free-form
                # tags, last meta record carrying a field wins.
                "projects": _as_list(meta.get("projects")),
                "tags": _as_list(meta.get("tags")),
                "blue_id": meta.get("blue_id")
                or meta.get("devin_blue_id"),
                # Per-conversation agent session choice (None before
                # per-conversation agents / on the testing backends).
                "agent": meta.get("agent"),
                "model": meta.get("model"),
            }
        finally:
            if session is None:
                lines.close()

    def _resolve_title(self, needle: str) -> Optional[str]:
        n = needle.lower()
        for e in self.recent():
            if e.get("title") and n in e["title"].lower():
                return e["ref"]
        for day in self.list_days():
            for p in sorted((self._root / day).glob("*.jsonl")):
                if not p.stem.isdigit():
                    continue
                entry = self._entry(day, p)
                if entry["title"] and n in entry["title"].lower():
                    return entry["ref"]
        return None

    def _touch(self, ref: str, title: Optional[str] = None) -> None:
        def upd(doc: dict) -> None:
            entries = doc.setdefault("recent", [])
            old = next((e for e in entries if e["ref"] == ref), None)
            if old is not None:
                entries.remove(old)
            entries.insert(
                0,
                {
                    "ref": ref,
                    "title": (
                        title
                        if title is not None
                        else (old or {}).get("title")
                    ),
                    "last_used_at": _now(),
                },
            )

        self._index.update(upd)

    def _title_changed(self, ref: str, title: str) -> None:
        cb = self.on_title_changed
        if cb is not None:
            try:
                cb(ref, title)
            except Exception:
                logger.exception("on_title_changed failed: %s", ref)

    def _archived_changed(self, ref: str, archived: bool) -> None:
        cb = self.on_archived_changed
        if cb is not None:
            try:
                cb(ref, bool(archived))
            except Exception:
                logger.exception(
                    "on_archived_changed failed: %s", ref
                )

    def _organized_changed(self, ref: str) -> None:
        cb = self.on_organize_changed
        if cb is None:
            return
        # The event carries the merged filing, not the delta that
        # landed — readers don't have to replay meta history.
        entry = self.entry(ref) or {}
        try:
            cb(
                ref,
                list(entry.get("projects") or []),
                list(entry.get("tags") or []),
            )
        except Exception:
            logger.exception("on_organize_changed failed: %s", ref)

    def _index_remove(self, ref: str) -> None:
        def upd(doc: dict) -> None:
            entries = doc.setdefault("recent", [])
            doc["recent"] = [
                e for e in entries if e.get("ref") != ref
            ]
            # Persisted prompt queue goes too — a deleted conversation
            # must not re-arm stale prompts on the next boot.
            (doc.get("queued") or {}).pop(ref, None)

        self._index.update(upd)

    def _index_title(self, ref: str, title: str) -> None:
        def upd(doc: dict) -> None:
            for e in doc.setdefault("recent", []):
                if e["ref"] == ref:
                    e["title"] = title

        self._index.update(upd)

    def _reconcile_index(self) -> None:
        """Boot-time index repair: ``recent`` must mirror the files
        on disk.

        Rows are inserted for unindexed conversations — the migration
        path for installs whose index was capped: aged-out
        conversations reappear in the listing. ``last_used_at`` comes
        from the file's meta (``last_ts``, then ``created_at``, then
        file mtime), so backfilled order is approximate. Rows whose
        file is gone (out-of-band deletes) are dropped. Only missing
        files are read — a complete index costs one directory scan.
        """
        on_disk: "dict[str, tuple[str, Path]]" = {}
        for day in self.list_days():
            for p in sorted((self._root / day).glob("*.jsonl")):
                if p.stem.isdigit():
                    on_disk[f"{day}#{p.stem}"] = (day, p)
        entries = self._index.data().get("recent") or []
        known = {e.get("ref") for e in entries}
        missing = [ref for ref in on_disk if ref not in known]
        stale = [
            e.get("ref") for e in entries if e.get("ref") not in on_disk
        ]
        if not missing and not stale:
            return
        by_ref = {e.get("ref"): e for e in entries}
        for ref in missing:
            day, path = on_disk[ref]
            info = self._entry(day, path)
            by_ref[ref] = {
                "ref": ref,
                "title": info.get("title"),
                "last_used_at": (
                    info.get("last_ts")
                    or info.get("created_at")
                    or datetime.fromtimestamp(
                        path.stat().st_mtime
                    ).isoformat(timespec="seconds")
                ),
            }
        for ref in stale:
            by_ref.pop(ref, None)
        merged = sorted(
            by_ref.values(),
            key=lambda e: e.get("last_used_at") or "",
            reverse=True,
        )

        def upd(doc: dict) -> None:
            doc["recent"] = merged

        self._index.update(upd)
        logger.info(
            "index reconciled: +%d backfilled, -%d stale",
            len(missing),
            len(stale),
        )
