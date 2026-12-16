"""Running-checkout identity — which code the process actually runs.

The launcher (scripts/run_blue_director.sh) freezes BLUE_REPO_* into
each service window at boot; servers expose it via GET /version. A
hand-started server falls back to asking git about the repo that
ships this package.
"""

import os
import subprocess
from pathlib import Path
from typing import Optional

SHA_ENV_VAR = "BLUE_REPO_SHA"
BRANCH_ENV_VAR = "BLUE_REPO_BRANCH"
DATE_ENV_VAR = "BLUE_REPO_DATE"
DIRTY_ENV_VAR = "BLUE_REPO_DIRTY"


def _git(root: Path, *args: str) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def checkout_version() -> dict:
    """{sha, branch, date, dirty?} of the checkout this code came
    from. The launcher's frozen BLUE_REPO_* wins — it keeps
    describing the running code even if the checkout moved after
    boot; without it (server started by hand), resolve live against
    the repo on the package path."""
    sha = os.environ.get(SHA_ENV_VAR)
    if sha:
        out = {
            "sha": sha,
            "branch": os.environ.get(BRANCH_ENV_VAR) or "unknown",
            "date": os.environ.get(DATE_ENV_VAR) or "unknown",
        }
        dirty = os.environ.get(DIRTY_ENV_VAR)
        if dirty in ("0", "1"):
            out["dirty"] = dirty == "1"
        return out
    root = Path(__file__).resolve().parent
    sha = _git(root, "rev-parse", "HEAD")
    if sha is None:
        return {"sha": "unknown", "branch": "unknown", "date": "unknown"}
    return {
        "sha": sha,
        "branch": _git(root, "symbolic-ref", "--short", "HEAD") or "unknown",
        "date": _git(root, "show", "-s", "--format=%cI", "HEAD") or "unknown",
        "dirty": bool(_git(root, "status", "--porcelain")),
    }
