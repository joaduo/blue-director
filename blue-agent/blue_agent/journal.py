"""`.blue_agent` JSONL journals — per-project session persistence.

Layout::

    <project>/.blue_agent/
        devin/sessions/<blue_id>.jsonl
        claude/sessions/<blue_id>.jsonl

Each journal is JSONL: line 1 is a header object, the rest are event
frames ``{"seq", "ts", "kind", "data"}`` — exactly what the backend
sessions emit through ``SessionStore.add_event``. Live-only kinds
(``message_delta``, ``status``, ``tool_call_update``, ``system_*``,
``usage_update``) never reach the journal, matching the *-acp packages'
persisted/live split.

``JournalStore`` implements the ``SessionStore`` protocol the *-acp
packages expect, so ``DevinSession``/``ClaudeSession`` write straight
into the journal — no adapter needed for persistence.

A broker-level ``SessionIndex`` at ``~/.blue_agent/index.json`` (override
with ``BLUE_AGENT_STATE_DIR``) maps ``blue_id`` -> ``{cwd, agent, path,
cli_session_id, agent_user}`` so sessions can be addressed by id alone,
across projects — and purged even when the checkout dir is gone.
"""
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("blue_agent.journal")

HEADER_VERSION = 1
AGENTS = ("devin", "claude", "echo", "opencode")

# In-RAM tail of persisted frames per JournalStore — seeded by the
# open-time scan, appended by add_event. Answers "last n" window
# queries without re-parsing the JSONL.
TAIL_CACHE = 100

# History view bounds (broker/api clamp to these).
HISTORY_MAX_N = 50
HISTORY_MAX_CHARS_DEFAULT = 1600
HISTORY_MAX_CHARS_CEILING = 8000

# messages_view default kinds — user-facing stream only; thoughts and
# tool frames are opt-in drill-down.
MESSAGE_VIEW_KINDS = ("user_message", "message")

# Kinds that decide a journal's derived state when scanning backwards.
_STATE_TURN_RESULT = "turn_result"
_STATE_INTERRUPTED = "interrupted"
_STATE_ERROR = "error"
_STATE_USER_MESSAGE = "user_message"


def blue_agent_dir(cwd: str | Path) -> Path:
    return Path(cwd) / ".blue_agent"


def agent_sessions_dir(cwd: str | Path, agent: str) -> Path:
    return blue_agent_dir(cwd) / agent / "sessions"


def journal_path(cwd: str | Path, agent: str, blue_id: str) -> Path:
    return agent_sessions_dir(cwd, agent) / f"{blue_id}.jsonl"


def state_dir() -> Path:
    """Broker-global state dir (session index). ``BLUE_AGENT_STATE_DIR``
    overrides; default ``~/.blue_agent``."""
    override = os.environ.get("BLUE_AGENT_STATE_DIR")
    return Path(override).expanduser() if override else Path.home() / ".blue_agent"


def index_path() -> Path:
    return state_dir() / "index.json"


def slugify(name: str | None, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug[:max_len].strip("-") or "session"


def make_blue_id(agent: str, name: str | None = None) -> str:
    """Readable id: ``<agent>-<slug>-<rand6>`` (filesystem-safe)."""
    return f"{agent}-{slugify(name)}-{secrets.token_hex(3)}"


class JournalError(Exception):
    pass


class JournalStore:
    """`SessionStore` protocol impl backed by one journal file.

    The header doubles as the session row: it carries `cwd`,
    `cli_session_id`, `permission_mode`, `model` and `allowed_tools` —
    the keys `DevinSession`/`ClaudeSession` read — plus blue-agent
    metadata (`blue_id`, `agent`, `name`, `plan_path`, ...).
    """

    def __init__(self, path: Path, header: dict[str, Any]):
        self.path = path
        self._header = header
        self._seq = 0
        self._lock = threading.Lock()
        self._tail: deque[dict[str, Any]] = deque(maxlen=TAIL_CACHE)
        # Optional (blue_id, cli_session_id) hook — the broker wires it
        # to SessionIndex so the index learns the CLI id as soon as the
        # backend binds one (a deleted checkout must not lose it).
        self.on_cli_session_id = None
        self._scan_seq()

    # -- construction ---------------------------------------------------------
    @classmethod
    def create(
        cls,
        path: Path,
        header: dict[str, Any],
        *,
        mkdir: bool = True,
    ) -> "JournalStore":
        if mkdir:
            path.parent.mkdir(parents=True, exist_ok=True)
        header = {"v": HEADER_VERSION, "type": "header", **header}
        path.write_text(json.dumps(header, ensure_ascii=False) + "\n")
        return cls(path, header)

    @classmethod
    def open(cls, path: Path) -> "JournalStore | None":
        try:
            first = path.open("r", encoding="utf-8").readline()
        except OSError:
            return None
        try:
            header = json.loads(first)
        except json.JSONDecodeError:
            log.warning("journal %s has an invalid header", path)
            return None
        if header.get("type") != "header":
            return None
        return cls(path, header)

    def _scan_seq(self) -> None:
        """Recover the last seq so appends continue numbering, and seed
        the tail cache with the most recent frames."""
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                next(fh, None)  # header
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        frame = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    seq = frame.get("seq") or 0
                    if seq:
                        self._tail.append(frame)
                    if seq > self._seq:
                        self._seq = seq
        except OSError:
            pass

    # -- SessionStore protocol --------------------------------------------------
    @property
    def header(self) -> dict[str, Any]:
        return dict(self._header)

    @property
    def blue_id(self) -> str:
        return self._header.get("blue_id") or self._header.get("id") or ""

    def get_session(self, sid: str) -> dict | None:
        # Single-session file — the header IS the row for any sid.
        return dict(self._header) if self.path.exists() else None

    def _patch_header(self, **fields: Any) -> None:
        with self._lock:
            self._header.update(fields)
            self._rewrite()

    def _rewrite(self) -> None:
        """Rewrite header line, preserving event lines. Rare operation
        (title / cli_session_id binds) — whole-file rewrite is fine."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            lines = []
        header_line = json.dumps(
            {"v": HEADER_VERSION, "type": "header", **{
                k: v for k, v in self._header.items()
                if k not in ("v", "type")
            }},
            ensure_ascii=False,
        ) + "\n"
        rest = lines[1:] if lines else []
        tmp = self.path.with_suffix(".jsonl.tmp")
        tmp.write_text(header_line + "".join(rest), encoding="utf-8")
        os.replace(tmp, self.path)

    def set_cli_session_id(self, sid: str, cli_session_id: str | None) -> None:
        self._patch_header(cli_session_id=cli_session_id)
        cb = self.on_cli_session_id
        if cb is not None:
            try:
                cb(self.blue_id, cli_session_id)
            except Exception:
                log.exception(
                    "on_cli_session_id hook failed for %s", self.blue_id
                )

    def set_title(self, sid: str, title: str) -> None:
        if not self._header.get("title"):
            self._patch_header(title=title)

    def set_effective_model(self, sid: str, model: str | None) -> None:
        """Model the backend reports it is actually running (claude's
        init message, devin's model config option) — includes the
        resolved default when no model was requested. Optional
        SessionStore hook: adapters call it only when present."""
        if model and model != self._header.get("effective_model"):
            self._patch_header(effective_model=model)

    def set_model(self, sid: str, model: str | None) -> None:
        """Requested model (what the adapter passes the backend on
        connect). A change invalidates the reported effective model
        until the backend reports again."""
        self._patch_header(model=model, effective_model=None)

    def add_event(self, sid: str, kind: str, data: dict) -> int:
        with self._lock:
            self._seq += 1
            frame = {
                "seq": self._seq,
                "ts": time.time(),
                "kind": kind,
                "data": data,
            }
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(frame, ensure_ascii=False) + "\n")
            self._tail.append(frame)
            return self._seq

    # -- reads -----------------------------------------------------------------
    def events(self, since_seq: int = 0) -> list[dict[str, Any]]:
        return read_events(self.path, since_seq)

    def window(
        self,
        *,
        since_seq: int = 0,
        before_seq: int | None = None,
        limit: int | None = None,
        kinds=None,
    ) -> list[dict[str, Any]]:
        """Seq-windowed, kind-filtered event read — the tail-cache
        fast path for "last n" queries.

        Bounds are exclusive: ``seq > since_seq`` and ``seq <
        before_seq``. ``kinds`` accepts a name, csv string, iterable,
        or ``"all"``/None (no filter). ``limit`` returns the *most
        recent* matching frames within the window (ascending seq).

        The cache holds the journal's highest seqs contiguously, so it
        answers any query whose matches all live in the suffix — a
        "last n" query is cache-served whenever the cache yields >= n
        matches; a full-range query (no limit) additionally requires
        ``since_seq`` below the cache floor. Anything else falls back
        to a disk scan.
        """
        since_seq = since_seq or 0
        hi = self._seq
        if since_seq >= hi or (
            before_seq is not None and before_seq <= since_seq + 1
        ):
            return []
        wanted = _normalize_kinds(kinds)

        def match(f: dict) -> bool:
            seq = f.get("seq") or 0
            if seq <= since_seq:
                return False
            if before_seq is not None and seq >= before_seq:
                return False
            return wanted is None or f.get("kind") in wanted

        cached = [f for f in self._tail if match(f)]
        if cached:
            if limit is not None:
                if len(cached) >= limit:
                    return cached[-limit:]
            else:
                lo = self._tail[0].get("seq") or 0
                if since_seq >= lo - 1:
                    return cached
        frames = [f for f in read_events(self.path, since_seq) if match(f)]
        return frames[-limit:] if limit is not None else frames

    def messages_view(
        self,
        *,
        n: int = 5,
        before_seq: int | None = None,
        kinds=None,
        max_chars: int = HISTORY_MAX_CHARS_DEFAULT,
    ) -> dict[str, Any]:
        """Last ``n`` message-ish events as projected items.

        Default kinds are user-facing only (``user_message`` +
        ``message``); pass ``kinds`` (csv/list/``"all"``) to drill
        into thoughts, tool calls/results, etc. ``before_seq`` +
        ``has_more``/``oldest_seq`` page backward into the past.
        """
        n = _clamp_int(n, 1, HISTORY_MAX_N, 5)
        max_chars = _clamp_int(
            max_chars, 1, HISTORY_MAX_CHARS_CEILING, HISTORY_MAX_CHARS_DEFAULT
        )
        kind_set = (
            set(MESSAGE_VIEW_KINDS) if kinds is None else _normalize_kinds(kinds)
        )
        matches = self.window(kinds=kind_set)
        if before_seq is not None:
            matches = [
                f for f in matches if (f.get("seq") or 0) < before_seq
            ]
        total = len(matches)
        page = matches[-n:]
        items = [
            _project_event(f, max_chars)
            for f in page
        ]
        return {
            "view": "messages",
            "items": items,
            "total": total,
            "has_more": total > n,
            "oldest_seq": page[0].get("seq") if page else None,
            "newest_seq": page[-1].get("seq") if page else None,
        }

    def state(self) -> str:
        return derive_state(self.events())


# -- module-level helpers -----------------------------------------------------


def create_journal(
    cwd: str | Path,
    agent: str,
    blue_id: str,
    *,
    name: str | None = None,
    title: str | None = None,
    plan_path: str | None = None,
    permission: dict | None = None,
    model: str | None = None,
    allowed_tools: list[str] | None = None,
    agent_user: str | None = None,
    setup_spec: dict | None = None,
    warnings: list | None = None,
    conversation: str | None = None,
    forked_from: dict | None = None,
) -> JournalStore:
    """Create `<cwd>/.blue_agent/<agent>/sessions/<blue_id>.jsonl`."""
    if agent not in AGENTS:
        raise JournalError(f"unknown agent {agent!r} (expected one of {AGENTS})")
    header = {
        "blue_id": blue_id,
        "id": blue_id,
        "agent": agent,
        "name": name,
        "title": title,
        "cwd": str(Path(cwd).resolve()),
        "plan_path": plan_path,
        "agent_user": agent_user,
        "conversation": conversation,
        "permission": permission or {},
        "permission_mode": (permission or {}).get("mode"),
        "model": model,
        "allowed_tools": allowed_tools or [],
        "cli_session_id": None,
        "created_at": time.time(),
    }
    if setup_spec:
        header["setup"] = setup_spec
    if warnings:
        header["warnings"] = list(warnings)
    if forked_from:
        header["forked_from"] = dict(forked_from)
    path = journal_path(cwd, agent, blue_id)
    return JournalStore.create(path, header)


def open_journal(cwd: str | Path, agent: str, blue_id: str) -> JournalStore | None:
    return JournalStore.open(journal_path(cwd, agent, blue_id))


def delete_journal(cwd: str | Path, agent: str, blue_id: str) -> bool:
    """Unlink the session's journal file — a missing file or dir is
    fine (deleted checkout, never-created). Returns whether a file
    was removed."""
    try:
        journal_path(cwd, agent, blue_id).unlink()
        return True
    except FileNotFoundError:
        return False


def read_events(path: str | Path, since_seq: int = 0) -> list[dict[str, Any]]:
    """Parse event lines with seq > since_seq. Tolerates a truncated
    final line (crash mid-append)."""
    out: list[dict[str, Any]] = []
    try:
        with Path(path).open("r", encoding="utf-8") as fh:
            next(fh, None)  # header
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (frame.get("seq") or 0) > since_seq:
                    out.append(frame)
    except OSError:
        pass
    return out


def derive_state(events: list[dict[str, Any]]) -> str:
    """State from the journal tail — used for sessions that are not
    live in this process. Mirrors the backend status vocabulary plus
    `waiting_permission`, `interrupted` and `unknown`."""
    resolved: set[str] = set()
    for frame in reversed(events):
        kind = frame.get("kind")
        data = frame.get("data") or {}
        if kind == "permission_resolved":
            rid = data.get("request_id")
            if rid is not None:
                resolved.add(str(rid))
            continue
        if kind == "permission_request":
            rid = data.get("request_id")
            if rid is not None and str(rid) not in resolved:
                return "waiting_permission"
            continue
        if kind == _STATE_TURN_RESULT:
            return "idle"
        if kind == _STATE_INTERRUPTED:
            return "interrupted"
        if kind == _STATE_ERROR:
            return "error"
        if kind == _STATE_USER_MESSAGE:
            # Prompt sent, turn never produced a terminal event — the
            # process died mid-turn.
            return "interrupted"
        # message / thought / tool_* / status-ish kinds: keep scanning.
    return "unknown"


def list_journals(cwd: str | Path) -> list[dict[str, Any]]:
    """All journal headers under `<cwd>/.blue_agent`, newest first."""
    out: list[dict[str, Any]] = []
    root = blue_agent_dir(cwd)
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*/sessions/*.jsonl")):
        store = JournalStore.open(path)
        if store is None:
            continue
        header = store.header
        header["path"] = str(path)
        header["state"] = store.state()
        try:
            header["mtime"] = path.stat().st_mtime
        except OSError:
            header["mtime"] = None
        out.append(header)
    out.sort(key=lambda h: h.get("created_at") or 0, reverse=True)
    return out


def last_usage(events: list[dict[str, Any]]) -> dict | None:
    """Most recent turn_result usage (normalized `usage_norm` when the
    broker adapter ran, else raw `usage`)."""
    for frame in reversed(events):
        if frame.get("kind") == _STATE_TURN_RESULT:
            data = frame.get("data") or {}
            return data.get("usage_norm") or data.get("usage")
    return None


# -- broker-global session index ------------------------------------------------


class SessionIndex:
    """`blue_id -> {cwd, agent, path}` map at ``~/.blue_agent/index.json``.

    Write-through, whole-file JSON under a lock — the map is tiny
    (one entry per session ever created). Journals on disk remain the
    source of truth; this is only a locator.
    """

    def __init__(self, path: Path | None = None):
        self.path = path or index_path()
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def register(
        self,
        blue_id: str,
        *,
        cwd: str,
        agent: str,
        path: str,
        name: str | None = None,
        title: str | None = None,
        cli_session_id: str | None = None,
        agent_user: str | None = None,
        conversation: str | None = None,
    ) -> None:
        with self._lock:
            data = self._load()
            entry = data.get(blue_id) or {}
            entry.update(
                {
                    "blue_id": blue_id,
                    "cwd": cwd,
                    "agent": agent,
                    "path": path,
                    "name": name,
                    "title": title,
                    "created_at": entry.get("created_at") or time.time(),
                }
            )
            if cli_session_id is not None:
                entry["cli_session_id"] = cli_session_id
            if agent_user is not None:
                entry["agent_user"] = agent_user
            if conversation is not None:
                entry["conversation"] = conversation
            data[blue_id] = entry
            self._save(data)

    def set_cli_session_id(
        self, blue_id: str, cli_session_id: str | None
    ) -> None:
        """Record the CLI-bound session id on the index entry — the
        journal's ``set_cli_session_id`` hook calls this so a purge
        still finds the id when the checkout dir is gone."""
        with self._lock:
            data = self._load()
            entry = data.get(blue_id)
            if entry is None:
                return
            entry["cli_session_id"] = cli_session_id
            self._save(data)

    def unregister(self, blue_id: str) -> bool:
        """Drop the index entry — the other half of journal deletion."""
        with self._lock:
            data = self._load()
            if data.pop(blue_id, None) is None:
                return False
            self._save(data)
            return True

    def get(self, blue_id: str) -> dict | None:
        return self._load().get(blue_id)

    def resolve(self, blue_id: str) -> tuple[Path, str] | None:
        """-> (journal_path, agent) or None."""
        entry = self.get(blue_id)
        if not entry:
            return None
        return Path(entry["path"]), entry.get("agent") or ""

    def entries(self) -> Iterator[dict]:
        return iter(self._load().values())


def iter_jsonl(path: str | Path) -> Iterator[dict[str, Any]]:
    """Yield every parsed JSON object in a file (header + events)."""
    try:
        with Path(path).open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


# -- history views -------------------------------------------------------------


def _normalize_kinds(kinds) -> set[str] | None:
    """-> set of kind names, or None for "no filter". Accepts a csv
    string, an iterable, ``"all"``, or None."""
    if kinds is None:
        return None
    if isinstance(kinds, str):
        kinds = kinds.strip()
        if kinds.lower() == "all":
            return None
        kinds = [k.strip() for k in kinds.split(",") if k.strip()]
    out = {str(k) for k in kinds if k}
    return out or None


def _clamp_int(value, lo: int, hi: int, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(v, hi))


def _cap(text, limit: int) -> str:
    s = "" if text is None else str(text)
    return s[:limit] + ("…" if len(s) > limit else "")


def _flat(text, limit: int) -> str:
    """Whitespace-flattened one-line excerpt (turn summaries)."""
    return _cap(" ".join(str(text or "").split()), limit)


def _usage_tokens(data: dict) -> dict | None:
    """Compact token triple from a turn_result — prefers the broker's
    normalized ``usage_norm``, falls back to agent-native ``usage``."""
    usage = data.get("usage_norm") or data.get("usage")
    if not isinstance(usage, dict):
        return None

    def pick(*keys):
        for k in keys:
            v = usage.get(k)
            if v is not None:
                return v
        return None

    tokens = {
        "input": pick("input_tokens", "inputTokens"),
        "output": pick("output_tokens", "outputTokens"),
        "total": pick("total_tokens", "totalTokens"),
    }
    return tokens if any(v is not None for v in tokens.values()) else None


def _project_event(frame: dict, max_chars: int) -> dict[str, Any]:
    """Compact per-kind projection for the messages view — whitelisted
    fields with server-side text caps so drill-down stays bounded."""
    kind = frame.get("kind")
    data = frame.get("data") or {}
    item: dict[str, Any] = {
        "seq": frame.get("seq"),
        "ts": frame.get("ts"),
        "kind": kind,
    }
    if kind in ("user_message", "message", "thought"):
        item["role"] = (
            "user" if kind == "user_message"
            else "assistant" if kind == "message"
            else "thought"
        )
        item["text"] = _cap(data.get("text"), max_chars)
    elif kind == "tool_call":
        item["name"] = data.get("name") or data.get("title")
        if data.get("title"):
            item["title"] = _cap(data.get("title"), 200)
    elif kind == "tool_result":
        item["status"] = data.get("status")
        item["is_error"] = bool(data.get("is_error"))
        item["content"] = _cap(data.get("content"), max_chars)
    elif kind == "turn_result":
        item["stop_reason"] = data.get("stop_reason")
        item["duration_ms"] = data.get("duration_ms")
        tokens = _usage_tokens(data)
        if tokens:
            item["tokens"] = tokens
    elif kind in ("error", "interrupted"):
        item["message"] = _cap(
            data.get("message") or data.get("reason"), max_chars
        )
    elif kind == "permission_request":
        item["tool_name"] = data.get("tool_name")
        item["description"] = _cap(data.get("description"), max_chars)
    elif kind == "permission_resolved":
        item["decision"] = data.get("decision")
        item["option_name"] = data.get("option_name")
    elif kind == "lifecycle":
        item["phase"] = data.get("phase")
        item["step"] = data.get("step")
        item["ok"] = not data.get("error") and data.get("rc") in (0, None)
        if data.get("error"):
            item["error"] = _cap(data.get("error"), 200)
    else:
        item["preview"] = _cap(
            json.dumps(data, ensure_ascii=False, default=str), max_chars
        )
    return item


_TURN_OUTCOMES = {
    "turn_result": "finished",
    "error": "error",
    "interrupted": "interrupted",
}


def _turn_from_span(frames: list[dict], has_prompt: bool) -> dict[str, Any]:
    """One turn summary from its event span (user_message → next
    user_message / EOF). Terminal kinds set ``outcome`` — the last one
    wins, mirroring ``derive_state``'s backwards scan."""
    prompt_text = None
    outcome = "open"
    stop_reason = duration_ms = None
    tokens = None
    tool_calls = 0
    tools: list[str] = []
    reply_parts: list[str] = []
    lifecycle: list[dict] = []
    for f in frames:
        kind = f.get("kind")
        data = f.get("data") or {}
        if kind == "user_message":
            prompt_text = data.get("text")
        elif kind == "message":
            if data.get("text"):
                reply_parts.append(str(data["text"]))
        elif kind == "tool_call":
            tool_calls += 1
            name = data.get("name") or data.get("title")
            if name and name not in tools:
                tools.append(str(name))
        elif kind == "turn_result":
            outcome = _TURN_OUTCOMES[kind]
            stop_reason = data.get("stop_reason")
            duration_ms = data.get("duration_ms")
            tokens = _usage_tokens(data)
        elif kind in ("error", "interrupted"):
            outcome = _TURN_OUTCOMES[kind]
        elif kind == "lifecycle":
            entry = {
                "phase": data.get("phase"),
                "step": data.get("step"),
                "ok": not data.get("error") and data.get("rc") in (0, None),
            }
            if data.get("error"):
                entry["error"] = _cap(data["error"], 120)
            lifecycle.append(entry)
    return {
        "seq_start": frames[0].get("seq"),
        "seq_end": frames[-1].get("seq"),
        "prompt": _flat(prompt_text, 160) if has_prompt else None,
        "outcome": outcome,
        "stop_reason": stop_reason,
        "duration_ms": duration_ms,
        "tokens": tokens,
        "tool_calls": tool_calls,
        "tools": tools[:8],
        "reply": _flat(" ".join(reply_parts), 300) if reply_parts else None,
        "lifecycle": lifecycle,
    }


def group_turns(events: list[dict]) -> list[dict[str, Any]]:
    """Group a journal's frames into turn summaries.

    A turn opens at ``user_message`` and runs to the next one (or EOF);
    terminal kinds inside set the outcome. Frames before the first
    ``user_message`` — broker ``lifecycle`` setup events are written
    before ``session.send`` — form a leading pseudo-turn with
    ``prompt=None``.
    """
    turns: list[dict] = []
    span: list[dict] = []
    has_prompt = False
    for f in events:
        if f.get("kind") == "user_message":
            if span:
                turns.append(_turn_from_span(span, has_prompt))
            span = [f]
            has_prompt = True
        else:
            span.append(f)
    if span:
        turns.append(_turn_from_span(span, has_prompt))
    return turns
