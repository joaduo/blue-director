"""Structured file mentions — the ``mentions`` array a prompt may
carry alongside its text.

A mention is a compact reference the web composer builds from its
picker state::

    {"kind": "file"|"plan", "project": <name>, "path": <rel path>,
     "line_start"?: int, "line_end"?: int, "label"?: str}

``kind:"plan"`` (or the ``#plans`` pseudo-project) resolves inside the
secretary's plan-draft store, not a checkout; ``kind:"file"`` resolves
through the project registry like the ``/projects/{p}/file``
endpoint. A ``path`` ending in ``/`` is a directory mention: it
expands to a bounded listing of the paths under it instead of file
content.

At turn time :func:`expand_mentions` renders the references into an
append-only ``[System note: file mentions …]`` block on the prompt the
backend sees (the stored user text stays clean): the ``@`` lines at
its head echo the chip labels — clients re-parse them to render the
chips inside the user bubble — and one ``---`` section per mention
carries the resolved location plus its content when it fits.
"""

import logging
from typing import Optional

from . import project_files

logger = logging.getLogger(__name__)

#: Pseudo-project name the client uses for plan drafts (files of the
#: secretary store, not a checkout).
PLANS_PROJECT = "#plans"

#: Per-mention content caps — enough for a focused range, small enough
#: that a handful of mentions cannot flood a prompt.
MAX_MENTION_LINES = 150
MAX_MENTION_CHARS = 16_000
#: The whole expansion block never exceeds this.
MAX_BLOCK_CHARS = 48_000

#: Header line of the prompt add-on — the client's journal renderer
#: keys on it (chips re-parse) and ``TRAILING_NOTE_RE`` strips the
#: whole block from the bubble text.
NOTE_HEADER = "[System note: file mentions"


def normalize_mention(m) -> Optional[dict]:
    """Validate/coerce one mention entry — None when unusable."""
    if not isinstance(m, dict):
        return None
    path = m.get("path")
    if not isinstance(path, str) or not path.strip():
        return None
    path = path.strip().lstrip("/")
    if path.endswith("/"):
        # A directory mention keeps exactly one trailing slash so
        # `chat` (a file) and `chat/` (its tree) cannot collide.
        path = path.rstrip("/") + "/"
    project = str(m.get("project") or "").strip()
    kind = m.get("kind")
    if kind not in ("file", "plan"):
        kind = "plan" if project == PLANS_PROJECT else "file"
    if kind == "file" and not project:
        return None
    out = {"kind": kind, "project": project, "path": path}
    for k in ("line_start", "line_end"):
        v = m.get(k)
        if v in (None, ""):
            continue
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v >= 1:
            out[k] = v
    if (
        out.get("line_start")
        and out.get("line_end")
        and out["line_end"] < out["line_start"]
    ):
        out["line_start"], out["line_end"] = (
            out["line_end"],
            out["line_start"],
        )
    label = m.get("label")
    if isinstance(label, str) and label.strip():
        out["label"] = label.strip()
    return out


def normalize_mentions(mentions) -> list[dict]:
    """Coerce a raw ``mentions`` payload into valid entries."""
    if not isinstance(mentions, list):
        return []
    return [m for m in (normalize_mention(x) for x in mentions) if m]


def _compact_path(path: str) -> str:
    """Last links of a mention path — ``a/b/c.py`` → ``b c.py``, a
    directory keeps its trailing slash (``a/b/`` → ``b/``)."""
    if path.endswith("/"):
        return path.rstrip("/").rsplit("/", 1)[-1] + "/"
    return " ".join(path.split("/")[-2:])


def mention_label(m: dict) -> str:
    """The chip text — ``<project> <parent> <basename>`` compressed
    (dirs keep ``/``, plans keep the ``#plans`` sigil) plus any
    ``:a-b``/``:a`` range. ``m["label"]`` wins when set."""
    if m.get("label"):
        return m["label"]
    project = m.get("project") or (
        PLANS_PROJECT if m["kind"] == "plan" else ""
    )
    label = f"{project} {_compact_path(m['path'])}" if project else (
        _compact_path(m["path"])
    )
    if m.get("line_start"):
        end = m.get("line_end")
        label += (
            f":{m['line_start']}-{end}" if end and end != m["line_start"]
            else f":{m['line_start']}"
        )
    return label


def _dir_listing(files: "list[str]", prefix: str) -> str:
    """``prefix``-relative subtree, paths only, bounded like a file
    mention (the agent sees the tree, not file bodies)."""
    names = [f for f in files if f.startswith(prefix)]
    body = "\n".join(names[:MAX_MENTION_LINES])
    if len(names) > MAX_MENTION_LINES:
        body += f"\n… ({len(names) - MAX_MENTION_LINES} more)"
    return body


def _mention_content(secretary, m: dict) -> "tuple[str | None, str]":
    """``(content, location)`` — the snippet text (None when
    unavailable) plus a human target line for the section header."""
    start = m.get("line_start")
    end = m.get("line_end") or (
        start + MAX_MENTION_LINES - 1 if start else MAX_MENTION_LINES
    )
    if m["kind"] == "plan":
        plans_dir = getattr(secretary, "plans_dir", None)
        target = (
            (plans_dir / m["path"].rstrip("/")).resolve()
            if plans_dir
            else None
        )
        location = f"{PLANS_PROJECT}: {m['path']}"
        if target is None or not str(target).startswith(
            str(plans_dir.resolve())
        ):
            return None, location
        if m["path"].endswith("/"):
            # Directory mention — a bounded plan listing under it.
            if not target.is_dir():
                return None, location
            names = sorted(
                str(p.relative_to(plans_dir))
                for p in target.rglob("*")
                if p.is_file()
            )
            location += f" ({target})"
            return _dir_listing(names, m["path"]), location
        if target.suffix != ".md" or not target.is_file():
            return None, location
        try:
            text = target.read_text(errors="replace")
        except OSError:
            return None, location
        lines = text.splitlines()
        location += f" ({target})"
        if start:
            lines = lines[start - 1 : end]
        else:
            lines = lines[:MAX_MENTION_LINES]
        return "\n".join(lines), location
    entry = secretary.runner.project_entry(m["project"])
    location = f"{m['project']}: {m['path']}"
    if entry is None:
        return None, location
    if m["path"].endswith("/"):
        # Directory mention — the bounded project file listing under
        # the prefix (paths only, via the same listing the picker uses).
        r = project_files.list_files(secretary.runner, m["project"])
        location += f" ({entry['path']})"
        if "error" in r:
            return None, location
        return _dir_listing(r["files"], m["path"]), location
    r = project_files.read_file(
        secretary.runner, m["project"], m["path"], start=start, end=end
    )
    if start:
        location += (
            f" (lines {start}-{m.get('line_end') or r.get('end', '?')})"
        )
    location += f" ({entry['path']})"
    if "error" in r:
        return None, location
    return "\n".join(r["lines"]), location


def expand_mentions(secretary, mentions) -> str:
    """Render mentions into the prompt add-on — the ``[System note:
    file mentions …]`` trailing block, or "" when there is nothing
    valid to attach. Bounded by ``MAX_BLOCK_CHARS``."""
    items = normalize_mentions(mentions)
    if not items:
        return ""
    labels = "\n".join(f"@{mention_label(m)}" for m in items)
    head = (
        f"{NOTE_HEADER} — references the user attached "
        f"(resolved locations and content follow):\n{labels}\n"
    )
    sections = []
    used = len(head)
    for m in items:
        content, location = _mention_content(secretary, m)
        body = content if content is not None else "(unavailable)"
        section = f"\n--- {location}\n{body[:MAX_MENTION_CHARS]}"
        if len(body) > MAX_MENTION_CHARS:
            section += "\n… (truncated)"
        if used + len(section) > MAX_BLOCK_CHARS:
            break
        sections.append(section)
        used += len(section)
    return f"{head}{''.join(sections)}\n]"
