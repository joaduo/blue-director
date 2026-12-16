"""Shared conversation — in-memory, persisted through a Session."""

import re
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

_MEMORY_KIND = "memory"


def slugify(
    text: str,
    *,
    keep_underscore: bool = False,
    fold: bool = True,
    max_len: Optional[int] = None,
) -> str:
    """The shared slug core — plan-dir names (``secretary.core``) and
    memory section names (``_slug_section``) differ only in policy:
    unicode folding, whether ``_`` survives, a length cap. Returns ""
    when nothing usable remains; callers pick their fallback."""
    if fold:
        text = unicodedata.normalize("NFKD", text.lower()).encode(
            "ascii", "ignore"
        ).decode()
    else:
        text = (text or "").lower()
    pattern = r"[^a-z0-9_]+" if keep_underscore else r"[^a-z0-9]+"
    slug = re.sub(pattern, "-", text).strip("-_")
    if keep_underscore:
        slug = slug.lstrip("_")
    if not slug:
        return ""
    return slug[:max_len] if max_len is not None else slug


def _slug_section(name: str) -> str:
    """Section names -> ``[a-z0-9][a-z0-9_-]{0,39}``; "" when invalid."""
    return slugify(name, keep_underscore=True, fold=False, max_len=40)


@dataclass
class Message:
    role: str  # "user" | "agent" | "system"
    source: str  # "cli" | "voice" | "agent" | "task"
    text: str
    ts: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> dict:
        return {
            "kind": "msg",
            "role": self.role,
            "source": self.source,
            "text": self.text,
            "ts": self.ts.isoformat(),
        }


@dataclass
class ToolCall:
    name: str
    args: dict
    response: dict
    ts: datetime = field(default_factory=datetime.now)
    call_id: Optional[str] = None

    def to_dict(self) -> dict:
        rec = {
            "kind": "tool",
            "name": self.name,
            "args": self.args,
            "response": self.response,
            "ts": self.ts.isoformat(),
        }
        if self.call_id:
            rec["call_id"] = self.call_id
        return rec


def _from_record(r: dict):
    ts = (
        datetime.fromisoformat(r["ts"])
        if r.get("ts")
        else datetime.now()
    )
    if r.get("kind") == "tool":
        return ToolCall(
            r.get("name", ""),
            r.get("args") or {},
            r.get("response") or {},
            ts,
            r.get("call_id"),
        )
    return Message(
        r.get("role", "user"),
        r.get("source", ""),
        r.get("text", ""),
        ts,
    )


class Conversation:
    """Ordered list of records; single source of truth.

    Bound to a ``sessions.Session``, every added record is appended to
    the conversation's JSONL file. ``load`` replaces contents without
    re-persisting (the records are already on disk).
    """

    def __init__(self) -> None:
        self._messages: list = []
        self._memory: dict = {}
        self._lock = threading.Lock()
        self._session = None

    def bind(self, session) -> None:
        """Persist future records to ``session`` (or None to unbind)."""
        with self._lock:
            self._session = session

    def add(self, role: str, source: str, text: str) -> Message:
        msg = Message(role=role, source=source, text=text)
        with self._lock:
            self._messages.append(msg)
            self._persist(msg)
        return msg

    def add_tool(
        self,
        name: str,
        args: dict,
        response: dict,
        call_id: Optional[str] = None,
    ) -> ToolCall:
        rec = ToolCall(
            name=name, args=args, response=response, call_id=call_id
        )
        with self._lock:
            self._messages.append(rec)
            self._persist(rec)
        return rec

    def load(self, records: list[dict]) -> None:
        """Replace contents from stored records (resume)."""
        with self._lock:
            self._messages = [
                _from_record(r)
                for r in records
                if r.get("kind") in ("msg", "tool")
            ]
            self._memory = {}
            for r in records:
                if r.get("kind") != _MEMORY_KIND:
                    continue
                section = r.get("section")
                content = r.get("content") or ""
                if not section:
                    continue
                if content:
                    self._memory[section] = {
                        "content": content,
                        "ts": r.get("ts"),
                    }
                else:
                    self._memory.pop(section, None)

    def last_message(self, role: str) -> Optional[Message]:
        """Most recent Message with ``role``, or None."""
        with self._lock:
            for m in reversed(self._messages):
                if isinstance(m, Message) and m.role == role:
                    return m
        return None

    def count(self, role: str) -> int:
        with self._lock:
            return sum(
                1
                for m in self._messages
                if isinstance(m, Message) and m.role == role
            )

    def history(self) -> list[dict]:
        with self._lock:
            return [m.to_dict() for m in self._messages]

    def memory(self, section: Optional[str] = None) -> dict:
        """Memory sections: all of them, or one (``{}`` when absent)."""
        with self._lock:
            if section is None:
                return {
                    s: dict(e) for s, e in self._memory.items()
                }
            entry = self._memory.get(section)
            return {section: dict(entry)} if entry else {}

    def set_memory(self, section: str, content: str) -> dict:
        """Replace a memory section; empty content deletes it.

        Persisted as a ``kind:"memory"`` record in the conversation
        JSONL — latest write per section wins on reload.
        """
        slug = _slug_section(section)
        if not slug:
            return {"error": f"invalid memory section {section!r}"}
        content = (content or "").strip()
        with self._lock:
            if content:
                rec = {
                    "kind": _MEMORY_KIND,
                    "section": slug,
                    "content": content,
                    "ts": datetime.now().isoformat(timespec="seconds"),
                }
                self._memory[slug] = {
                    "content": content,
                    "ts": rec["ts"],
                }
            else:
                rec = {
                    "kind": _MEMORY_KIND,
                    "section": slug,
                    "content": "",
                    "ts": datetime.now().isoformat(timespec="seconds"),
                }
                self._memory.pop(slug, None)
            if self._session is not None:
                self._session.append(rec)
        return {"ok": True, "section": slug, "memory": self.memory()}

    def reset(self) -> None:
        with self._lock:
            self._messages.clear()
            self._memory.clear()
            self._session = None

    def _persist(self, rec) -> None:
        if self._session is not None:
            self._session.append(rec.to_dict())
