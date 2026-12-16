"""The ``__FINISH_PLAN__`` worker finish marker — parse + tag naming.

A worker's final message ends with the marker line followed by a
fenced yaml block carrying the publish contract::

    __FINISH_PLAN__
    ```yaml
    branch: <plan branch name>
    status: done
    head: <tip commit sha>
    ```

At dispatch finalize the director scans the session's message frames
newest-first, parses the LAST marker, and the secretary publishes the
declared branch to the canonical store and tags the pushed head
``session/<blue_id>`` — the session -> branch -> commits link the
``repo_refs`` tool serves. A turn without the marker (failure,
interruption, an old worker contract) just leaves ``finish`` None —
nothing publishes.
"""

import logging
import re

log = logging.getLogger(__name__)

MARKER = "__FINISH_PLAN__"
TAG_PREFIX = "session/"

# Statuses the publish flow honors — anything else ("failed",
# "blocked", ...) is reported verbatim instead of publishing.
DONE_STATUSES = {"done", "success", "completed", "ok"}

# Marker line alone or inside a fenced block; the yaml body may be a
# `yaml`/`yml`/bare fence and end at its own closing fence or at
# end-of-text (truncated tail still parses what arrived).
_MARKER_RE = re.compile(
    r"__FINISH_PLAN__[^\n]*\n+"
    r"(?:```[ \t]*(?:ya?ml)?[ \t]*\n(.*?)(?:\n?[ \t]*```|\Z))?",
    re.DOTALL,
)
_KV_RE = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:[ \t]*(.*)$")


def _strip_scalar(value: str) -> str:
    """One-line yaml scalar — quotes + trailing comments removed."""
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    elif " #" in v:
        v = v.split(" #", 1)[0].rstrip()
    return v


def _yaml_block(body: str) -> dict:
    """Parse the marker's yaml block — PyYAML when the shape survives
    it, else a flat `key: value` reader (the marker only carries
    scalars; a truncated tail shouldn't lose what arrived)."""
    body = body or ""
    if not body.strip():
        return {}
    try:
        import yaml

        out = yaml.safe_load(body)
        if isinstance(out, dict):
            return {str(k): v for k, v in out.items() if v is not None}
        return {}
    except Exception:
        pass
    out = {}
    for line in body.splitlines():
        m = _KV_RE.match(line)
        if m:
            val = _strip_scalar(m.group(2))
            if val:
                out[m.group(1)] = val
    return out


def parse(text: str) -> "dict | None":
    """The LAST ``__FINISH_PLAN__`` marker in a message — an earlier
    partial marker superseded by the final one (retries, appended
    status). None when absent or when the block carries no values."""
    if not text or MARKER not in text:
        return None
    out = None
    for m in _MARKER_RE.finditer(text):
        block = m.group(1)
        if block is None:
            # Marker with no fenced body — still a valid declaration.
            out = out or {}
            continue
        fields = _yaml_block(block)
        if fields or out is None:
            out = fields
    return out


def collect(frames: "list[dict]") -> "dict | None":
    """The finish marker from journal event frames — scan message
    frames newest-first; the first hit wins (the marker belongs to
    the turn's final message)."""
    for frame in reversed(frames or []):
        if frame.get("kind") != "message":
            continue
        text = ((frame.get("data") or {}).get("text") or "")
        found = parse(text)
        if found is not None:
            return found
    return None


def session_tag(blue_id: str) -> str:
    """``session/<blue_id>`` — the annotated tag the director plants
    on the published head; immutable, so a blue_id never retags."""
    return f"{TAG_PREFIX}{blue_id}"
