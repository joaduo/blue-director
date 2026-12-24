"""Project file browsing — the mention picker's server side.

The web client cannot read a project's checkout directly, so the
director lists files and serves contents/snippets over
``GET /projects/{project}/files`` + ``GET /projects/{project}/file``.

Two access paths, mirroring checkout probing
(``secretary.checkout._probes_sidecar``):

- ``agent_users`` projects are read through their own sidecar's
  ``POST /exec`` (``worker_exec`` capability) — the checkout may live
  in another OS user's home or inside a container the director cannot
  see.
- Legacy ``projects_paths`` projects are read off the local
  filesystem.

Listings are git-aware (``git ls-files -co --exclude-standard`` —
tracked + untracked, ``.gitignore`` respected) with a plain directory
walk as the non-repo fallback; both cap at ``MAX_LIST`` entries.
Reads cap at ``MAX_LINES`` lines / ``MAX_BYTES`` bytes and report
``truncated``.
"""

import logging
import os
import shlex
import subprocess
from pathlib import Path

from .dispatcher import RunnerError
from .sidecar_client import BlueApiError

logger = logging.getLogger(__name__)

#: Entries a `files` listing returns at most — one more is fetched to
#: detect truncation.
MAX_LIST = 9000
#: Lines / bytes a `file` read returns at most.
MAX_LINES = 4000
MAX_BYTES = 256 * 1024

#: Directory names the non-git walk skips (VCS internals + the usual
#: dependency/build noise — mention targets are source files).
_PRUNE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".idea",
    ".gradle",
    "dist",
    "build",
    "target",
}

#: Same prune set as a find(1) expression for the sidecar path.
_FIND_PRUNE = (
    "-type d \\( -name .git -o -name node_modules -o -name .venv "
    "-o -name venv -o -name __pycache__ -o -name .gradle "
    "-o -name dist -o -name build -o -name target \\) -prune"
)

_LIST_CMD = (
    "{ git ls-files -co --exclude-standard 2>/dev/null || "
    f"find . {_FIND_PRUNE} -o -type f -print | sed 's|^\\./||'; "
    f"}} | head -n {MAX_LIST + 1}"
)


def _err(code: str, message: str) -> dict:
    return {"error": code, "message": message}


def _valid_rel(path: str) -> bool:
    """A safe checkout-relative path — non-empty, not absolute, no
    ``..`` segments."""
    if not path or path.startswith("/") or "\\" in path:
        return False
    return all(seg not in ("", ".", "..") for seg in path.split("/"))


def _git_ls(root: Path) -> "list[str] | None":
    """``git ls-files`` under ``root`` — None when ``root`` is not a
    work tree (or git fails)."""
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-co",
             "--exclude-standard"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return [line for line in r.stdout.splitlines() if line]


def _walk(root: Path) -> list[str]:
    """Non-git fallback: a plain walk pruning noise dirs."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in _PRUNE_DIRS and not d.startswith(".")
        ]
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            try:
                rel = (Path(dirpath) / name).relative_to(root)
            except ValueError:
                continue
            out.append(str(rel))
    return sorted(out)


def _local_list(root: Path) -> dict:
    files = _git_ls(root)
    if files is None:
        if not root.is_dir():
            return _err("not_found", "project checkout does not exist")
        try:
            files = _walk(root)
        except OSError as e:
            return _err("unreadable", str(e))
    # `git ls-files` order is index-driven — sort for a stable picker.
    files = sorted(files)
    truncated = len(files) > MAX_LIST
    return {"files": files[:MAX_LIST], "truncated": truncated}


def _local_read(root: Path, path: str) -> dict:
    if not _valid_rel(path):
        return _err("bad_path", f"invalid path {path!r}")
    f = (root / path).resolve()
    try:
        if not f.is_relative_to(root.resolve()) or not f.is_file():
            return _err("not_found", f"unknown file {path!r}")
    except OSError:
        return _err("not_found", f"unknown file {path!r}")
    try:
        with f.open("rb") as fh:
            data = fh.read(MAX_BYTES + 1)
    except OSError as e:
        return _err("unreadable", str(e))
    truncated = len(data) > MAX_BYTES
    text = data[:MAX_BYTES].decode("utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES]
        truncated = True
    return {
        "path": path,
        "lines": lines,
        "total_lines": len(text.splitlines()),
        "truncated": truncated,
    }


def _exec_list(runner, project: str) -> dict:
    try:
        runner.require_worker_exec(project)
        res = runner.client_for(project).exec(
            project, _LIST_CMD, timeout_s=60.0
        )
    except RunnerError as e:
        return _err("capability_old_sidecar", str(e))
    except BlueApiError as e:
        return _err("sidecar_error", str(e.detail or e))
    if res.get("exit_code") not in (0, None) and not res.get("stdout"):
        return _err(
            "unreadable",
            (res.get("stderr") or "listing failed").strip()[:300],
        )
    files = [
        line.strip()
        for line in str(res.get("stdout") or "").splitlines()
        if line.strip()
    ]
    truncated = len(files) > MAX_LIST
    return {"files": files[:MAX_LIST], "truncated": truncated}


def _exec_read(runner, project: str, path: str) -> dict:
    if not _valid_rel(path):
        return _err("bad_path", f"invalid path {path!r}")
    q = shlex.quote(path)
    cmd = (
        f"wc -l -- {q} ; "
        f"sed -n '1,{MAX_LINES + 1}p' -- {q} | head -c {MAX_BYTES + 1}"
    )
    try:
        runner.require_worker_exec(project)
        res = runner.client_for(project).exec(
            project, cmd, timeout_s=60.0
        )
    except RunnerError as e:
        return _err("capability_old_sidecar", str(e))
    except BlueApiError as e:
        return _err("sidecar_error", str(e.detail or e))
    out = str(res.get("stdout") or "")
    # `wc -l` leads with the total line count, then the body follows
    # on the next line.
    head, sep, body = out.partition("\n")
    total = None
    if sep:
        try:
            total = int(head.strip().split()[0])
        except (ValueError, IndexError):
            body = out  # wc said nothing parseable — keep it all
    else:
        body = out
    if res.get("exit_code") not in (0, None) and not body:
        return _err(
            "not_found",
            (res.get("stderr") or f"unknown file {path!r}").strip()[:300],
        )
    truncated = len(body.encode("utf-8", errors="replace")) > MAX_BYTES
    text = body.encode("utf-8", errors="replace")[:MAX_BYTES].decode(
        "utf-8", errors="replace"
    )
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES]
        truncated = True
    if total is None:
        total = len(lines)
    return {
        "path": path,
        "lines": lines,
        "total_lines": total,
        "truncated": truncated,
    }


def _via_sidecar(runner, project: str) -> bool:
    """Same delegation rule as checkout probing: every ``agent_users``
    project answers through its own sidecar; legacy ``projects_paths``
    entries stay local."""
    entry = runner.project_entry(project)
    return bool((entry or {}).get("agent_user"))


def list_files(runner, project: str) -> dict:
    """``{"files": [checkout-relative paths], "truncated"}`` or an
    ``{"error", "message"}`` mapping."""
    entry = runner.project_entry(project)
    if entry is None:
        return _err("unknown_project", f"unknown project {project!r}")
    if _via_sidecar(runner, project):
        return _exec_list(runner, project)
    return _local_list(Path(entry["path"]))


def read_file(
    runner, project: str, path: str, *, start=None, end=None
) -> dict:
    """Whole file (bounded) or a 1-based inclusive line range —
    ``{"path", "lines", "total_lines", "truncated"}`` or an error
    mapping. ``lines`` is a list so callers render numbers."""
    entry = runner.project_entry(project)
    if entry is None:
        return _err("unknown_project", f"unknown project {project!r}")
    result = (
        _exec_read(runner, project, path)
        if _via_sidecar(runner, project)
        else _local_read(Path(entry["path"]), path)
    )
    if "error" in result:
        return result
    lines = result["lines"]
    total = result["total_lines"]
    if start is not None or end is not None:
        try:
            s = max(1, int(start)) if start is not None else 1
            e = (
                min(int(end), total)
                if end is not None
                else min(s + MAX_LINES - 1, total)
            )
        except (TypeError, ValueError):
            return _err("bad_range", "start/end must be line numbers")
        if e < s:
            return _err("bad_range", "end precedes start")
        if e - s + 1 > MAX_LINES:
            e = s + MAX_LINES - 1
            result["truncated"] = True
        lines = lines[s - 1 : e]
        result["start"] = s
        result["end"] = s + len(lines) - 1 if lines else s - 1
        return {**result, "lines": lines}
    result["start"] = 1
    result["end"] = len(lines)
    return result


def read_snippet(
    runner, project: str, path: str, start=None, end=None
) -> "dict | None":
    """``read_file`` flattened to ``{"content", "truncated"}`` for the
    mention expansion — None when the file is unreadable."""
    r = read_file(runner, project, path, start=start, end=end)
    if "error" in r:
        return None
    return {
        "content": "\n".join(r["lines"]),
        "truncated": r["truncated"],
    }
