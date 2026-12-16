"""Reply-text directives the agent embeds in its messages — parsed by
the director before a message reaches the bus (docs/reference/event-bus.md,
"Message directives").

- ``__QUIET__ <body>`` — for the text conversation only: emitted and
  stored, never spoken (``agent_message`` carries ``quiet: true``). A
  bare ``__QUIET__`` is the fully-silent sentinel: nothing is emitted
  or stored.
- ``__WAIT_ON__`` + a YAML mapping — registers a wake condition and
  ends the turn cleanly. The message itself is quiet and kept
  verbatim so the transcript shows the registered directive.

The double-underscore shape never occurs in natural text, so a plain
prefix test is safe. ``__QUIET__`` is mirrored client-side (Blue
Client, BlueSmart) as defense in depth against an old server.
"""

from dataclasses import dataclass
from typing import Optional

import yaml

QUIET = "__QUIET__"
WAIT_ON = "__WAIT_ON__"

#: Wake conditions ``__WAIT_ON__`` accepts (v1).
PLAN_QUEUE_EMPTY = "plan_queue_empty"
DISPATCH_FINISHED = "dispatch_finished"
WAIT_CONDITIONS = (PLAN_QUEUE_EMPTY, DISPATCH_FINISHED)

TEXT = "text"
DROP = "drop"
QUIET_KIND = "quiet"
WAIT = "wait"


@dataclass
class Directive:
    """One agent message, classified.

    ``kind``: ``text`` (normal, spoken), ``quiet`` (emit + store
    ``text``, never speak), ``drop`` (swallow entirely) or ``wait``
    (quiet + register ``wait``; ``error`` set when the directive is
    malformed — the agent must be told)."""

    kind: str
    text: str
    wait: Optional[dict] = None
    error: Optional[str] = None

    @property
    def quiet(self) -> bool:
        return self.kind in (QUIET_KIND, WAIT)


def parse_wait(body: str) -> "tuple[Optional[dict], Optional[str]]":
    """``(spec, None)`` for a valid ``__WAIT_ON__`` body, else
    ``(None, why)``. Shape checks only — whether the named queue or
    session exists is the registry's call."""
    try:
        spec = yaml.safe_load(body) if body.strip() else None
    except yaml.YAMLError as e:
        first = str(e).strip().splitlines()[0] if str(e).strip() else ""
        return None, f"malformed YAML ({first or type(e).__name__})"
    if not isinstance(spec, dict):
        return None, "expected a YAML mapping with a `condition` key"
    spec = {str(k): v for k, v in spec.items()}
    condition = str(spec.get("condition") or "").strip()
    if not condition:
        return None, "missing required key `condition`"
    if condition not in WAIT_CONDITIONS:
        return None, (
            f"unknown condition {condition!r} (expected one of: "
            f"{', '.join(WAIT_CONDITIONS)})"
        )
    out = {"condition": condition}
    for key in ("project", "checkout", "blue_id", "description"):
        value = spec.get(key)
        if value is not None and str(value).strip():
            out[key] = str(value).strip()
    if condition == PLAN_QUEUE_EMPTY and not out.get("project"):
        return None, f"`{PLAN_QUEUE_EMPTY}` needs `project`"
    return out, None


def classify(text: str) -> Directive:
    """Classify one agent message by its leading token."""
    stripped = (text or "").strip()
    if stripped.startswith(WAIT_ON):
        spec, error = parse_wait(stripped[len(WAIT_ON):])
        return Directive(WAIT, stripped, wait=spec, error=error)
    if stripped.startswith(QUIET):
        body = stripped[len(QUIET):].strip()
        if not body:
            return Directive(DROP, "")
        return Directive(QUIET_KIND, body)
    return Directive(TEXT, text)
