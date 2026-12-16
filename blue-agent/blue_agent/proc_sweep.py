"""Post-turn leftover-process scans + verified kill (stdlib `ps`/`lsof`).

Two scan shapes:

- ``sweep_tree(root_pid)`` — descendants of a session's backend proc
  (the pooled ``devin acp``/``echo-acp`` conn, or a claude SDK
  transport). Exact attribution: anything still in the tree was
  spawned by that session's turn.
- ``sweep_user(user)`` — every process owned by an OS user, for
  leftovers that escaped the tree (setsid/double-fork). Only
  attributable by uid, so it runs only in agent-user mode where the
  uid is a dedicated agent account.

Both keep only dev-server-shaped processes: cmdline PATTERNS or a
dev-runtime binary holding a LISTEN port — the heuristics are vendored
from ``port-keeper/scripts/devservers.py`` (keep the two in sync by
hand; the script isn't importable). Everything else — the conn proc
itself, ACP plumbing, plain CLI tools — never matches.

``kill_reported`` re-verifies each reported pid's start-time before
signalling (the devservers guard against PID reuse), then kills
same-uid directly or cross-uid through ``sudo -n kill`` — the
privileged path devservers ``-S`` uses.
"""
from __future__ import annotations

import logging
import os
import pwd
import re
import signal
import subprocess
from typing import Iterable

log = logging.getLogger("blue_agent.proc_sweep")

# (kind, regex over the full cmdline). First match wins; dedup by PID.
PATTERNS: list[tuple[str, str]] = [
    ("fastapi", r"uvicorn|plc_agent\.webapi|fastapi\b|gunicorn"),
    ("npm",     r"npm(-cli\.js)?\s.*\b(dev|preview|start)\b"),
    ("vite",    r"\bvite\b"),
    ("node-fw", r"next dev|webpack-dev-server|nuxt|astro dev"),
    ("py-web",  r"flask run|manage\.py runserver|http\.server|"
                r"streamlit|gradio|jupyter\b|\bserve\b"),
    ("ruby",    r"rails s|puma\b|sidekiq"),
    ("php",     r"artisan (serve|octane)|php -S"),
]

# Cmdlines that only *contain* the pattern (greps, editors), not servers.
IGNORE_RE = re.compile(r"^\s*(grep|rg|pgrep|ag|ack|vim|nvim|less|cat)\b")

# Reported cmdlines are truncated — the journal record needs enough
# to identify the server, not the whole argv.
_CMD_CHARS = 300

# "Dev runtime" binaries: if one of these holds a LISTEN port it gets
# listed even when the cmdline doesn't match PATTERNS. The argv[0]
# basename decides.
# `node(js)?` not upstream's `nodejs?` — the latter matches "nodej"/
# "nodejs" but never plain "node", the actual binary name.
RUNTIME_RE = re.compile(
    r"^(python[\d.]*|node(js)?|npm|npx|bun|deno|ruby|rails|puma|php|java|"
    r"perl|uv|uvicorn|gunicorn|flask|poetry|pipenv|pdm)$", re.I)

_RUNTIME_KIND = {"node": "node", "nodejs": "node", "npx": "node"}


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True).stdout


def _parse_ps(line: str) -> dict | None:
    """'pid ppid user dow mon day hh:mm:ss year cmd' -> dict. lstart = 5 tokens."""
    parts = line.split(None, 8)
    if len(parts) < 9 or not parts[0].isdigit():
        return None
    return {"pid": int(parts[0]), "ppid": int(parts[1]),
            "user": parts[2],
            "start": " ".join(parts[3:8]), "cmd": parts[8]}


def ps_table() -> list[dict]:
    out = _run(["ps", "-axo", "pid=,ppid=,user=,lstart=,command="])
    return [p for l in out.splitlines() if (p := _parse_ps(l))]


def proc(pid: int) -> dict | None:
    out = _run(["ps", "-o", "pid=,ppid=,user=,lstart=,command=",
                "-p", str(pid)])
    line = out.strip()
    return _parse_ps(line) if line else None


def _norm_start(s: str) -> str:
    return " ".join((s or "").split())


def descendants(root: int, table: list[dict] | None = None) -> list[int]:
    kids: dict[int, list[int]] = {}
    for p in (table or ps_table()):
        kids.setdefault(p["ppid"], []).append(p["pid"])
    out, stack = [], [root]
    while stack:
        for c in kids.pop(stack.pop(), []):
            out.append(c)
            stack.append(c)
    return out


def _kind_for(cmd: str) -> str | None:
    if IGNORE_RE.match(cmd):
        return None
    for kind, pat in PATTERNS:
        if re.search(pat, cmd):
            return kind
    return None


def detect_kind(cmd: str, plist: list[int]) -> str | None:
    """Kind from cmdline (PATTERNS) or, if the process holds a port,
    from the argv[0] basename (RUNTIME_RE)."""
    kind = _kind_for(cmd)
    if kind is not None:
        return kind
    exe = os.path.basename(cmd.split(None, 1)[0]) if cmd.strip() else ""
    if plist and RUNTIME_RE.match(exe):
        return (_RUNTIME_KIND.get(exe.lower())
                or re.sub(r"[\d.]+$", "", exe.lower()))
    return None


def listen_ports(sudo: bool = False) -> dict[int, list[int]]:
    """pid -> [ports] in a single lsof. sudo=True (``sudo -n`` — the
    caller is never interactive) sees other users' sockets; a failed
    sudo falls back to the unprivileged scan."""
    argv = ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]
    out = ""
    if sudo:
        r = subprocess.run(["sudo", "-n", *argv],
                           capture_output=True, text=True)
        if r.returncode == 0:
            out = r.stdout
        else:
            log.debug("sudo -n lsof failed (%s); unprivileged scan",
                      r.stderr.strip()[:120])
    if not out:
        out = _run(argv)
    ports: dict[int, list[int]] = {}
    for line in out.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 9 or not cols[1].isdigit():
            continue
        if m := re.search(r":(\d+)\s*(\(LISTEN\))?\s*$", line):
            ports.setdefault(int(cols[1]), []).append(int(m.group(1)))
    return ports


def _excluded_pids(table: list[dict]) -> set[int]:
    """This process, its ancestors and its children — the sweep never
    reports the sidecar's own plumbing (or the ps/lsof it just ran)."""
    by_pid = {p["pid"]: p for p in table}
    excl = {os.getpid()}
    p = by_pid.get(os.getpid())
    while p and p["ppid"] in by_pid:
        p = by_pid[p["ppid"]]
        excl.add(p["pid"])
    excl.update(descendants(os.getpid(), table))
    return excl


def _compile_ignore(ignore_patterns: Iterable[str] | None):
    """Extra cmdline regexes from config (`process_sweep_ignore`) —
    a match vetoes the entry (known-good leftovers)."""
    out = []
    for pat in ignore_patterns or []:
        try:
            out.append(re.compile(pat))
        except re.error as e:
            log.warning("process_sweep_ignore %r doesn't compile: %s",
                        pat, e)
    return out


def _collect(
    pids: set[int],
    table: list[dict],
    *,
    exclude_pids: Iterable[int] = (),
    ignore_patterns: Iterable[str] | None = None,
) -> list[dict]:
    """Filter a candidate pid set down to dev-server-shaped entries."""
    by_pid = {p["pid"]: p for p in table}
    excl = _excluded_pids(table) | set(exclude_pids)
    cands = [by_pid[pid] for pid in sorted(pids) if pid in by_pid]
    if not cands:
        return []
    foreign = any(
        p["user"] != _me() for p in cands
    )
    ports = listen_ports(sudo=foreign)
    ignore = _compile_ignore(ignore_patterns)
    out = []
    for p in cands:
        if p["pid"] in excl:
            continue
        if any(rx.search(p["cmd"]) for rx in ignore):
            continue
        plist = sorted(ports.get(p["pid"], []))
        kind = detect_kind(p["cmd"], plist)
        if kind is None:
            continue
        out.append({"pid": p["pid"], "ppid": p["ppid"],
                    "user": p["user"], "start": p["start"],
                    "kind": kind, "ports": plist,
                    "cmd": p["cmd"][:_CMD_CHARS]})
    return out


def sweep_tree(root_pid: int, **kw) -> list[dict]:
    """Dev-server-shaped descendants of ``root_pid`` (the root itself
    is never reported — it's the conn/CLI plumbing)."""
    table = ps_table()
    return _collect(set(descendants(root_pid, table)) - {root_pid},
                    table, **kw)


def sweep_user(user: str, **kw) -> list[dict]:
    """Dev-server-shaped processes owned by ``user`` — the last-agent-
    out sweep catching setid/double-fork escapes."""
    table = ps_table()
    pids = {p["pid"] for p in table if p["user"] == user}
    return _collect(pids, table, **kw)


def _me() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return ""


def verify(pid: int, start: str) -> tuple[str, dict | None]:
    """('ok', proc) | ('gone'|'stale', None) — the reported pid must
    still exist AND carry the same start-time (PID-reuse guard)."""
    cur = proc(pid)
    if cur is None:
        return "gone", None
    if _norm_start(cur["start"]) != _norm_start(start):
        return "stale", None
    return "ok", cur


def _signal(pid: int, user: str, sig: int) -> dict:
    """Same-uid kill direct; cross-uid through `sudo -n kill` — the
    privileged path devservers `-S` uses."""
    if user == _me():
        try:
            os.kill(pid, sig)
            return {"pid": pid, "status": "killed"}
        except ProcessLookupError:
            return {"pid": pid, "status": "gone"}
        except PermissionError:
            pass  # fall through to sudo
    r = subprocess.run(
        ["sudo", "-n", "kill", f"-{int(sig)}", str(pid)],
        capture_output=True, text=True,
    )
    if r.returncode == 0:
        return {"pid": pid, "status": "killed"}
    if proc(pid) is None:
        return {"pid": pid, "status": "gone"}
    detail = (r.stderr or "").strip() or f"sudo kill rc={r.returncode}"
    return {"pid": pid, "status": "error", "detail": detail[-200:]}


def kill_reported(
    entries: Iterable[dict], sig: int = int(signal.SIGTERM)
) -> list[dict]:
    """Kill exactly the reported pids — never a blanket sweep. Each
    entry's `start` is re-verified before signalling."""
    results = []
    for e in entries:
        try:
            pid = int(e.get("pid"))
        except (TypeError, ValueError):
            results.append({"pid": e.get("pid"), "status": "error",
                            "detail": "bad pid"})
            continue
        st, cur = verify(pid, str(e.get("start") or ""))
        if st != "ok" or cur is None:
            results.append({"pid": pid, "status": st})
            continue
        results.append(_signal(pid, cur["user"], sig))
    return results
