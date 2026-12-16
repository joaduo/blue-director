"""Resolve stored plan paths gone stale through a conversation rename.

Queue entries and dispatches record an absolute ``plan_path`` under a
conversation's plans dir ``<plans_dir>/<title-slug>-<conv-id>/``. A
rename moves that dir to the new title's slug — the ``-<conv-id>``
suffix survives (it is the conversation's meta id), so a stale path
resolves by searching ``plans_dir`` for the same basename under the
sibling dir carrying the same hash segment.

:func:`resolve_plan_path` is the single resolver wherever a stored
plan path is consumed — ``plan_queue`` enqueue, ``dispatch_plan`` and
the lane's ``_dispatch_head``. The literal path wins when it exists;
exactly one hash match resolves (callers write it back — the stored
path self-heals); zero or several fail with the search that ran.
Resolution always happens director-side BEFORE the dispatch reaches
the sidecar — ``setup_plan.sh`` never sees the stale path.
"""

import re
from pathlib import Path
from typing import Optional

from .dispatcher import RunnerError

#: A draft's associated project rides inside the plan file as one
#: HTML comment line (``<!-- project: name -->`` at the top) — it
#: survives conversation renames and archive moves without any
#: bookkeeping, renders as nothing in markdown previews, and is
#: inert context for the dispatched worker that reads the file.
_PLAN_PROJECT_RE = re.compile(
    r"^<!--\s*project:\s*(.*?)\s*-->[ \t]*$", re.MULTILINE
)


def plan_project(text: str) -> Optional[str]:
    """The ``<!-- project: name -->`` marker's name, or None."""
    m = _PLAN_PROJECT_RE.search(text)
    return m.group(1).strip() if m else None


def write_plan_project(path: Path, project: Optional[str]) -> None:
    """Insert/update/remove the project marker at the top of a plan
    file — ``None`` drops it."""
    text = path.read_text(encoding="utf-8")
    body = _PLAN_PROJECT_RE.sub("", text).lstrip("\n")
    if project:
        body = f"<!-- project: {project} -->\n\n{body}"
    path.write_text(body, encoding="utf-8")


def resolve_plan_path(
    plan_path: str, plans_dir: Optional[Path]
) -> Path:
    """The live path for a possibly-stale ``plan_path``.

    1. The literal file exists -> it wins (returned resolved).
    2. Missing, with the file seated one dir deep under ``plans_dir``
       in a ``<slug>-<id>`` layout -> every sibling dir whose trailing
       ``-<id>`` segment matches is searched for the same basename:
       exactly one hit resolves; zero or several raise
       ``RunnerError`` naming the search.
    3. Missing without a plans-dir context (``plans_dir=None``) ->
       the literal path stands — the sidecar's ``setup_plan`` stays
       the validator.
    """
    path = Path(plan_path)
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    if resolved.is_file():
        return resolved
    if plans_dir is None:
        return resolved
    try:
        root = Path(plans_dir).resolve()
    except OSError:
        root = Path(plans_dir).absolute()
    parent = resolved.parent
    if parent.parent != root or "-" not in parent.name:
        raise RunnerError(f"plan not found: {plan_path}")
    conv_id = parent.name.rsplit("-", 1)[-1]
    hits = sorted(
        d / resolved.name
        for d in root.iterdir()
        if d.is_dir()
        and d.name.rsplit("-", 1)[-1] == conv_id
        and (d / resolved.name).is_file()
    ) if root.is_dir() else []
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise RunnerError(
            f"plan {plan_path} resolves ambiguously — {len(hits)} "
            f"matches under {root}/*-{conv_id}/: "
            + ", ".join(str(h) for h in hits)
        )
    raise RunnerError(
        f"plan not found: {plan_path} "
        f"(searched {root}/*-{conv_id}/{resolved.name})"
    )
