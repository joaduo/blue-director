#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer", "pyyaml"]
# ///
"""devservers — list and kill forgotten dev servers (FastAPI/uvicorn, npm, vite).

  devservers.py              lists dev processes holding a port (indices
                             0..n) and persists the order in
                             ~/.jutils/.devservers.json; -P also shows
                             portless ones
  devservers.py 2 3          re-scans, re-persists and shows only
                             entries 2 and 3 (filtered refresh)
  devservers.py 2 3 -k       kills entries 2 and 3 — full tree by
                             default (--no-tree only the PID, -9 SIGKILL)
  devservers.py -k           kills ALL entries from the last listing
  devservers.py -A           lists ANY process holding a LISTEN port, no
                             cmdline filter (with -P also portless ones)
  devservers.py -S           scans ports/cwds via sudo lsof — sees
                             processes owned by other users; the flag
                             is persisted so -k then uses sudo kill

Running Docker containers are listed too (kind "docker", PID column
shows the container id) and -k stops them with `docker stop` — or
`docker kill` with -9 — never with a signal. With -S, or when the
script itself runs as root, every local user's Docker endpoint is
scanned as well (registered contexts plus the usual colima /
Docker Desktop / OrbStack / Lima sockets); foreign containers get a
@user tag and are inspected/stopped through their own endpoint.
The exact command run is printed for each kill; signal kills print
the equivalent shell command so you can script it yourself later.

The PKEEPER column shows the group/env/role registered in port-keeper's
registry.yaml for each LISTEN port. It's only a hint — the process may
hold a port it never registered — and the column disappears when the
registry can't be read.

Before killing it verifies PID + start-time against the persisted state:
if the PID was reused or the process already died, it refuses and asks
to re-list. That way the order never drifts between `list` and `-k`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

import typer

STATE_DIR = Path.home() / ".jutils"
STATE_FILE = ".devservers.json"
KILL_WAIT_S = 2.0

# Real path to the port-keeper package dir (<repo>/src); resolves the
# ~/.local/bin/devservers symlink like the pkeeper shim's `readlink -f`.
_PK_SRC = Path(__file__).resolve().parent.parent / "src"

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

# "Dev runtime" binaries: if one of these holds a LISTEN port it gets
# listed even when the cmdline doesn't match PATTERNS (e.g.
# `python -m gtext_server`, `rails s`, `php artisan serve`). The
# argv[0] basename decides.
RUNTIME_RE = re.compile(
    r"^(python[\d.]*|nodejs?|npm|npx|bun|deno|ruby|rails|puma|php|java|"
    r"perl|uv|uvicorn|gunicorn|flask|poetry|pipenv|pdm)$", re.I)

_RUNTIME_KIND = {"nodejs": "node", "npx": "node"}


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True).stdout


def _run_rc(argv: list[str]) -> tuple[int, str]:
    r = subprocess.run(argv, capture_output=True, text=True)
    return r.returncode, r.stdout


def _parse_ps(line: str) -> dict | None:
    """'pid ppid user dow mon day hh:mm:ss year cmd' -> dict. lstart = 5 tokens."""
    parts = line.split(None, 8)
    if len(parts) < 9 or not parts[0].isdigit():
        return None
    return {"pid": int(parts[0]), "ppid": int(parts[1]),
            "user": parts[2],
            "start": " ".join(parts[3:8]), "cmd": parts[8]}


def _ps_table() -> list[dict]:
    out = _run(["ps", "-axo", "pid=,ppid=,user=,lstart=,command="])
    return [p for l in out.splitlines() if (p := _parse_ps(l))]


def _proc(pid: int) -> dict | None:
    out = _run(["ps", "-o", "pid=,ppid=,user=,lstart=,command=",
                "-p", str(pid)])
    line = out.strip()
    return _parse_ps(line) if line else None


def _kind_for(cmd: str) -> str | None:
    if IGNORE_RE.match(cmd):
        return None
    for kind, pat in PATTERNS:
        if re.search(pat, cmd):
            return kind
    return None


def _detect_kind(cmd: str, plist: list[int],
                 loose: bool = False) -> str | None:
    """Kind from cmdline (PATTERNS) or, if it holds a port, from argv[0]
    basename. loose=True (-A) skips both requirements: the kind falls
    back to the exe name so unpatterned processes still get listed."""
    kind = _kind_for(cmd)
    if kind is not None:
        return kind
    exe = os.path.basename(cmd.split(None, 1)[0])
    if (plist or loose) and RUNTIME_RE.match(exe):
        return (_RUNTIME_KIND.get(exe.lower())
                or re.sub(r"[\d.]+$", "", exe.lower()))
    if loose:
        return re.sub(r"[\d.]+$", "", exe.lower())[:8] or "other"
    return None


def _listen_ports(sudo: bool = False) -> dict[int, list[int]]:
    """pid -> [ports] in a single lsof. sudo=True sees all users."""
    argv = ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]
    rc, out = _run_rc((["sudo"] if sudo else []) + argv)
    if sudo and rc != 0:
        typer.secho("sudo lsof failed; falling back to unprivileged scan.",
                    fg=typer.colors.YELLOW)
        _, out = _run_rc(argv)
    ports: dict[int, list[int]] = {}
    for line in out.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 9 or not cols[1].isdigit():
            continue
        if m := re.search(r":(\d+)\s*(\(LISTEN\))?\s*$", line):
            ports.setdefault(int(cols[1]), []).append(int(m.group(1)))
    return ports


def _docker_bin() -> str:
    """Absolute docker path — sudo's secure_path lacks /opt/homebrew/bin."""
    return (shutil.which("docker")
            or next((p for p in ("/opt/homebrew/bin/docker",
                                 "/usr/local/bin/docker",
                                 "/usr/bin/docker")
                     if Path(p).exists()), "docker"))


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _docker_cmd(host: str | None = None, sudo: bool = False) -> list[str]:
    argv = [_docker_bin()] + (["--host", host] if host else [])
    return (["sudo"] + argv) if sudo else argv


def _docker_endpoints() -> list[tuple[str, str]]:
    """(host, owner) for every local unix-socket Docker endpoint.

    Sources: /var/run/docker.sock, each local user's docker contexts
    (~/.docker/contexts/meta/*/meta.json) and well-known socket paths
    (colima, Docker Desktop, OrbStack, Lima). tcp/ssh endpoints are
    skipped — they may be remote daemons. Unreadable homes are
    skipped; callers run the `docker --host` probes through sudo."""
    def key(host: str) -> str:
        if host.startswith("unix://"):
            return "unix://" + os.path.realpath(host[7:])
        return host

    seen: set[str] = set()
    out: list[tuple[str, str]] = []

    def add(host: str, owner: str) -> None:
        host = host.strip()
        if not host:
            return
        k = key(host)
        if k not in seen:
            seen.add(k)
            out.append((host, owner))

    if Path("/var/run/docker.sock").exists():
        add("unix:///var/run/docker.sock", "")

    homes = []
    for base in (Path("/Users"), Path("/home")):
        try:
            homes += [h for h in base.iterdir() if h.is_dir()]
        except OSError:
            continue
    homes.sort(key=lambda h: h != Path.home())
    for home in homes:
        if home.name == "Shared" or home.name.startswith("."):
            continue
        try:
            metas = list((home / ".docker" / "contexts" / "meta")
                         .glob("*/meta.json"))
        except OSError:
            metas = []
        for mj in metas:
            try:
                data = json.loads(mj.read_text())
            except (OSError, ValueError):
                continue
            for ep in (data.get("Endpoints") or {}).values():
                host = ep.get("Host") if isinstance(ep, dict) else None
                if host and str(host).startswith("unix://"):
                    add(str(host), home.name)
        for pat in (".colima/*/docker.sock", ".lima/*/sock/docker.sock",
                    ".docker/run/docker.sock",
                    ".docker/desktop/docker.sock",
                    ".orbstack/run/docker.sock"):
            try:
                socks = [s for s in home.glob(pat) if s.exists()]
            except OSError:
                continue
            for s in socks:
                add(f"unix://{s}", home.name)
    return out


def _docker_ps(sudo: bool = False) -> list[dict] | None:
    """Running containers as dicts (docker ps --format '{{json .}}'),
    or None when docker isn't installed.

    The current context is always probed first (untagged). With
    sudo=True or when running as root, every local user's Docker
    endpoint is probed too — via `sudo docker --host` in the former
    case — and containers first seen there get docker_host/docker_from
    tags so inspect/stop hit the right daemon."""
    if _docker_bin() == "docker":
        return None
    root = _is_root()
    seen: set[str] = set()
    out: list[dict] = []

    def collect(host: str | None, owner: str, privileged: bool) -> None:
        rc, ps_out = _run_rc(
            _docker_cmd(host, privileged) + ["ps", "--format", "{{json .}}"])
        if rc != 0:
            return
        for line in ps_out.splitlines():
            if not line.strip():
                continue
            try:
                c = json.loads(line)
            except ValueError:
                continue
            cid = c.get("ID", "")
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            c["docker_host"] = host
            c["docker_from"] = owner
            out.append(c)

    collect(None, "", False)
    if sudo or root:
        for host, owner in _docker_endpoints():
            collect(host, owner, sudo and not root)
    return out


def _docker_running(cid: str, host: str | None = None,
                    sudo: bool = False) -> bool | None:
    """True only when `docker inspect` reports the container running."""
    rc, out = _run_rc(
        _docker_cmd(host, sudo)
        + ["inspect", "-f", "{{.State.Running}}", cid])
    return rc == 0 and out.strip() == "true"


def _cwd_of(pid: int, sudo: bool = False) -> str:
    argv = (["sudo"] if sudo else []) + [
        "lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"]
    out = _run(argv)
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:]
    return ""


def _pkeeper_map() -> dict[int, str] | None:
    """port -> 'group/env/role' from port-keeper's registry.yaml.

    None when the package or the registry is unavailable (the column
    is then hidden). Lazy: only the list/show paths call this, so -k
    never pays the import cost. Imports just port_keeper.settings
    (yaml) — no FastAPI/uvicorn, no pydantic: a hand-edited bad entry
    must not hide every row."""
    try:
        from port_keeper.settings import ConfigError, load_settings
    except ImportError:
        if not _PK_SRC.is_dir():
            return None
        sys.path.insert(0, str(_PK_SRC))
        try:
            from port_keeper.settings import ConfigError, load_settings
        except ImportError:
            return None
    import yaml  # safe: port_keeper.settings itself imports yaml
    try:
        raw = yaml.safe_load(load_settings().registry_path.read_text()) or {}
    except (ConfigError, OSError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None
    out: dict[int, str] = {}
    for s in raw.get("services") or []:
        if not isinstance(s, dict):
            continue
        try:
            port = int(s["port"])
        except (KeyError, TypeError, ValueError):
            continue
        out.setdefault(
            port,
            f"{s.get('group', '?')}/{s.get('env', '?')}/{s.get('role', '?')}",
        )
    return out or None


def _pk_label(e: dict, pk: dict[int, str]) -> str:
    """Dedup'd 'g/e/r' labels for an entry's ports, or '-'."""
    labels = dict.fromkeys(pk[p] for p in sorted(e["ports"]) if p in pk)
    return ",".join(labels) or "-"


def _descendants(root: int, table: list[dict] | None = None) -> list[int]:
    kids: dict[int, list[int]] = {}
    for p in (table or _ps_table()):
        kids.setdefault(p["ppid"], []).append(p["pid"])
    out, stack = [], [root]
    while stack:
        for c in kids.pop(stack.pop(), []):
            out.append(c)
            stack.append(c)
    return out


def _norm_start(s: str) -> str:
    return " ".join(s.split())


def _excluded_pids(table: list[dict]) -> set[int]:
    """This script, its ancestors and its children (the ps/lsof we ran)."""
    by_pid = {p["pid"]: p for p in table}
    excl = {os.getpid()}
    p = by_pid.get(os.getpid())
    while p and p["ppid"] in by_pid:
        p = by_pid[p["ppid"]]
        excl.add(p["pid"])
    excl.update(_descendants(os.getpid(), table))
    return excl


def _tilde(path: str) -> str:
    """/Users/foo/x -> ~foo/x; own home -> ~/x."""
    home = str(Path.home())
    if path.startswith(home):
        return "~" + path[len(home):]
    return re.sub(r"^/Users/([^/]+)(?=/|$)", r"~\1", path)


def _short(path: str) -> str:
    return _tilde(path)


def _shortcwd(path: str) -> str:
    """Fish-style CWD (`prompt_pwd`): ~myuser/src/blue-secretary/port-keeper
    -> ~j/s/b/port-keeper. The last component stays whole; ~user is
    compressed to ~first-letter."""
    p = _tilde(path)
    comps = p.split("/")
    return "/".join(
        c[:2] if c.startswith("~") and i < len(comps) - 1
        else c[:1] if i < len(comps) - 1 and c else c
        for i, c in enumerate(comps))


def _state_path() -> Path:
    return STATE_DIR / STATE_FILE


def _save_state(data: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _header(show_user: bool = False, pk_w: int = 0) -> str:
    ucol = f"{'USER':<10} " if show_user else ""
    pkcol = f"{'PKEEPER':<{pk_w}} " if pk_w else ""
    return (f"{'#':>2}  {'KIND':<8} {ucol}{'PID':>6}  "
            f"{'PORTS':<12} {pkcol}{'CWD':<28}")


def _scan(show_all: bool, list_all: bool = False,
          sudo: bool = False) -> tuple[list[dict], int, int]:
    """Rescan -> (visible entries, n_portless, n_shared_fd).
    Re-indexes the visible entries. Does not persist."""
    table = _ps_table()
    excl = _excluded_pids(table)
    ports = _listen_ports(sudo)
    seen: set[int] = set()
    n_no_port = 0
    entries = []
    for p in sorted(table, key=lambda p: p["pid"]):
        if p["pid"] in excl or p["pid"] in seen:
            continue
        plist = sorted(ports.get(p["pid"], []))
        kind = _detect_kind(p["cmd"], plist, loose=list_all)
        if kind is None:
            continue
        seen.add(p["pid"])
        if not plist and not show_all:
            n_no_port += 1
            continue
        entries.append({"idx": len(entries), "pid": p["pid"],
                        "ppid": p["ppid"], "start": p["start"],
                        "user": p["user"], "kind": kind,
                        "ports": plist,
                        "cwd": _cwd_of(p["pid"], sudo), "cmd": p["cmd"],
                        "killed": False, "shared": False})

    # Marks entries whose port is also held by a listed *ancestor*:
    # forked children that inherited the socket FD — not "the" server.
    by_pid = {p["pid"]: p for p in table}
    for e in entries:
        if not e["ports"]:
            continue
        ports, anc = set(e["ports"]), set()
        p = by_pid.get(e["pid"])
        while p and p["ppid"] in by_pid:
            p = by_pid[p["ppid"]]
            anc.add(p["pid"])
        e["shared"] = any(o["pid"] in anc and ports <= set(o["ports"])
                          for o in entries)

    # Docker containers: not in the process table, so appended here.
    for c in _docker_ps(sudo) or []:
        cports = sorted({int(m.group(1)) for m in
                         re.finditer(r":(\d+)->", c.get("Ports", ""))})
        if not cports and not show_all:
            n_no_port += 1
            continue
        entries.append({"idx": len(entries), "pid": 0, "ppid": 0,
                        "start": "", "user": "", "kind": "docker",
                        "docker": True, "cid": c.get("ID", ""),
                        "docker_host": c.get("docker_host"),
                        "docker_from": c.get("docker_from") or "",
                        "ports": cports,
                        "cwd": c.get("Image", ""),
                        "cmd": c.get("Command", ""),
                        "name": c.get("Names", ""),
                        "killed": False, "shared": False})

    # By default only the highest-ranking holder: children with an
    # inherited FD are hidden (the parent's tree-kill gets them anyway);
    # -P shows them marked with '*'.
    shown = [e for e in entries if show_all or not e["shared"]]
    n_shared = len(entries) - len(shown)
    for i, e in enumerate(shown):
        e["idx"] = i
    return shown, n_no_port, n_shared


def _persist(entries: list[dict], sudo: bool = False) -> None:
    _save_state({"listed_at": datetime.now().isoformat(timespec="seconds"),
                 "sudo": sudo or _is_root(),
                 "entries": entries})


def _pk_width(entries: list[dict], pk: dict[int, str] | None) -> int:
    """Column width for PKEEPER (0 = hide), capped like USER's 10."""
    if not pk or not entries:
        return 0
    return min(36, max(len("PKEEPER"),
                       max(len(_pk_label(e, pk)) for e in entries)))


def do_list(show_all: bool, print_cmd: bool, list_all: bool = False,
            sudo: bool = False, full_cwd: bool = False) -> int:
    entries, n_no_port, n_shared = _scan(show_all, list_all, sudo)
    _persist(entries, sudo)

    if not entries:
        print("No dev servers running.")
        return 0
    pk = _pkeeper_map()
    pk_w = _pk_width(entries, pk)
    print(_header(sudo, pk_w))
    for e in entries:
        _print_row(e, print_cmd, sudo, pk, pk_w, full_cwd)
    tail = f"\n{len(entries)} process(es). Kill with: devservers.py -k <#>"
    hidden = []
    if n_no_port:
        hidden.append(f"{n_no_port} portless")
    if n_shared:
        hidden.append(f"{n_shared} with shared FD")
    if hidden:
        tail += f"  (+{' + '.join(hidden)} hidden; -P to see them)"
    if any(e["shared"] for e in entries):
        tail += "  (* = child that inherited the socket FD)"
    if pk_w:
        tail += ("\nPKEEPER = registry.yaml group/env/role — hint only; "
                 "the process may hold a port it didn't register")
    print(tail)
    return 0


def _verify(entry: dict, sudo: bool = False) -> tuple[str, dict | None]:
    """('ok', proc) | ('gone'|'stale', None). Prints the reason if stale."""
    if entry.get("docker"):
        ok = _docker_running(entry["cid"], entry.get("docker_host"), sudo)
        return ("ok", entry) if ok else ("gone", None)
    cur = _proc(entry["pid"])
    if cur is None:
        return "gone", None
    if _norm_start(cur["start"]) != _norm_start(entry["start"]):
        typer.secho(f"[{entry['idx']}] PID {entry['pid']} was reused "
                    "(different start-time) — please re-list.",
                    fg=typer.colors.RED)
        return "stale", None
    if _detect_kind(cur["cmd"], entry["ports"], loose=True) != entry["kind"]:
        typer.secho(f"[{entry['idx']}] PID {entry['pid']} no longer looks "
                    f"like '{entry['kind']}' (now: {cur['cmd'][:60]}) — "
                    "please re-list.", fg=typer.colors.RED)
        return "stale", None
    return "ok", cur


def _load_state() -> tuple[dict, list[dict]]:
    state = _state_path()
    if not state.exists():
        typer.secho(f"No {STATE_FILE} in {_short(str(STATE_DIR))} — "
                    "list first with `devservers.py`.",
                    fg=typer.colors.RED)
        raise typer.Exit(1)
    data = json.loads(state.read_text())
    return data, data.get("entries", [])


def _select(entries: list[dict], indices: list[int]) -> list[dict]:
    """Entries by index (dedup, given order); errors on any invalid one."""
    by_idx = {e["idx"]: e for e in entries}
    sel, bad = [], []
    for i in dict.fromkeys(indices):
        e = by_idx.get(i)
        if e is None:
            bad.append(i)
        else:
            sel.append(e)
    if bad:
        valid = ", ".join(str(e["idx"]) for e in entries) or "(none)"
        typer.secho(f"Invalid index(es): {', '.join(map(str, bad))}. "
                    f"Last listing: {valid}", fg=typer.colors.RED)
        raise typer.Exit(1)
    return sel


def _print_row(e: dict, print_cmd: bool = False,
               show_user: bool = False, pk: dict[int, str] | None = None,
               pk_w: int = 0, full_cwd: bool = False) -> None:
    plist = (",".join(map(str, e["ports"])) or "-") + (
        "*" if e.get("shared") else "")
    ucol = f"{e.get('user', '?'):<10.10} " if show_user else ""
    pkcol = f"{_pk_label(e, pk):<{pk_w}.{pk_w}} " if pk_w else ""
    cwd = _tilde(e["cwd"]) if full_cwd else _shortcwd(e["cwd"])
    pid_s = e.get("cid", "")[:6] if e.get("docker") else str(e["pid"])
    if e.get("docker"):
        img = e["cwd"]  # image name stored in cwd; not a path
        cwd = f"{e['name']} ({img})" if e.get("name") else img
        if e.get("docker_from"):
            cwd += f" @{e['docker_from']}"
    print((f"{e['idx']:>2}  {e['kind']:<8} {ucol}{pid_s:>6}  {plist:<12} "
           f"{pkcol}{cwd:<28.28}").rstrip())
    if print_cmd:
        print(f"  {e['cmd']}")


def do_show(indices: list[int], show_all: bool, print_cmd: bool,
            list_all: bool = False, sudo: bool = False,
            full_cwd: bool = False) -> int:
    """Rescan + re-persist, showing only the requested indices."""
    entries, n_no_port, n_shared = _scan(show_all, list_all, sudo)
    _persist(entries, sudo)
    sel = _select(entries, indices)
    pk = _pkeeper_map()
    pk_w = _pk_width(entries, pk)
    print(_header(sudo, pk_w))
    for e in sel:
        _print_row(e, print_cmd, sudo, pk, pk_w, full_cwd)
    n_hidden = n_no_port + n_shared
    if n_hidden:
        typer.echo(f"(+{n_hidden} hidden processes; -P to see them)")
    return 0


def do_kill(indices: list[int], tree: bool, sigkill: bool,
            sudo: bool = False) -> int:
    data, entries = _load_state()
    use_sudo = sudo or bool(data.get("sudo"))
    docker_sudo = use_sudo and not _is_root()
    if indices:
        sel = _select(entries, indices)
    else:                                   # -k without indices: all live ones
        sel = [e for e in entries if not e.get("killed")]
        if not sel:
            typer.secho("Everything listed is already dead — please re-list.",
                        fg=typer.colors.YELLOW)
            return 2

    sig = signal.SIGKILL if sigkill else signal.SIGTERM
    rc, signaled, n_stopped = 0, [], 0
    for e in sel:
        status, _ = _verify(e, docker_sudo)
        if status == "gone":
            e["killed"] = True
            typer.secho(f"[{e['idx']}] PID {e['pid']} no longer exists.",
                        fg=typer.colors.YELLOW)
            continue
        if status == "stale":
            rc = 1
            continue
        if e.get("docker"):
            argv = _docker_cmd(e.get("docker_host"), docker_sudo)
            argv += ["kill" if sigkill else "stop", e["name"]]
            typer.echo(f"[{e['idx']}] docker {e['name']} ({e['cwd']})")
            typer.echo(f"   $ {' '.join(argv)}")
            r = subprocess.run(argv, capture_output=True, text=True)
            if r.returncode != 0:
                typer.secho(f"   failed: {r.stderr.strip()}",
                            fg=typer.colors.RED)
                rc = 1
            else:
                e["killed"] = True
                n_stopped += 1
            continue
        targets = (_descendants(e["pid"]) + [e["pid"]]) if tree else [e["pid"]]
        typer.echo(f"[{e['idx']}] {e['kind']} PID {e['pid']} — {sig.name}"
                   f"{' (sudo)' if use_sudo else ''} "
                   f"to {len(targets)} process(es): {targets}")
        eq = (["sudo"] if use_sudo else []) + [
            "kill", f"-{int(sig)}", *[str(t) for t in targets]]
        typer.echo(f"   $ {' '.join(eq)}")
        for t in reversed(targets):          # parent last
            if use_sudo:
                prc, _ = _run_rc(["sudo", "kill", f"-{int(sig)}", str(t)])
                if prc != 0 and _proc(t):
                    typer.secho(f"  sudo kill failed for PID {t}",
                                fg=typer.colors.RED)
                    rc = 1
                continue
            try:
                os.kill(t, sig)
            except ProcessLookupError:
                pass
            except PermissionError:
                typer.secho(f"  no permission for PID {t}",
                            fg=typer.colors.RED)
                rc = 1
        signaled += targets

    deadline = time.time() + KILL_WAIT_S
    alive = [t for t in signaled if _proc(t)]
    while alive and time.time() < deadline:
        time.sleep(0.15)
        alive = [t for t in signaled if _proc(t)]
    if alive:
        typer.secho(f"  still alive after {KILL_WAIT_S}s: {alive} "
                    "(try -9)", fg=typer.colors.YELLOW)

    sel_pids = {e["pid"] for e in sel}
    live = {p["pid"] for p in _ps_table()}
    n_collateral = 0
    for e in entries:
        if e.get("docker"):
            was_killed = e.get("killed")
            if not _docker_running(e["cid"], e.get("docker_host"),
                                   docker_sudo):
                if not was_killed and e not in sel:
                    n_collateral += 1
                e["killed"] = True
            continue
        if e["pid"] not in live:
            if not e.get("killed") and e["pid"] not in sel_pids:
                n_collateral += 1
            e["killed"] = True
    _save_state(data)

    if n_collateral:
        typer.echo(f"  {n_collateral} other listed entrie(s) also died "
                   "(children/dependents)")
    left = [e for e in entries if not e.get("killed")]
    if left:
        typer.echo("  still alive: " + ", ".join(
            f"#{e['idx']} "
            + (e["cid"][:6] if e.get("docker") else f"pid{e['pid']}")
            for e in left))
    return rc if (signaled or n_stopped or rc) else 2


def main(indices: Annotated[Optional[list[int]], typer.Argument(
             help="Indices from the last listing to show/kill.")] = None,
         install: Annotated[bool, typer.Option(
             "--install",
             help="Symlink this script to ~/.local/bin/devservers and exit.")] = False,
         kill: Annotated[bool, typer.Option(
             "-k", "--kill",
             help="Kill the given entries.")] = False,
         tree: Annotated[bool, typer.Option(
             "--tree/--no-tree",
             help="Kill the process tree (default) or only the PID.")] = True,
         sigkill: Annotated[bool, typer.Option(
             "-9", "--sigkill",
             help="SIGKILL instead of SIGTERM.")] = False,
         show_all: Annotated[bool, typer.Option(
             "-P", "--show-without-ports",
             help="Also show processes without a LISTEN port "
                  "(npm parents, wrappers).")] = False,
         print_cmd: Annotated[bool, typer.Option(
             "-c", "--cmd",
             help="Print the full command on the line below "
                  "each entry.")] = False,
         full_cwd: Annotated[bool, typer.Option(
             "--cwd",
             help="Show all working directory components, using ~user for /Users/user.")] = False,
         list_all: Annotated[bool, typer.Option(
             "-A", "--all",
             help="List any process holding a LISTEN port, ignoring "
                  "cmdline patterns.")] = False,
         sudo: Annotated[bool, typer.Option(
             "-S", "--sudo",
             help="Scan ports/cwds via sudo lsof and kill via sudo "
                  "kill — reaches processes owned by other users; also "
                  "scans their Docker endpoints. The flag is persisted "
                  "in the listing state.")] = False) -> None:
    """Lists dev servers (FastAPI/uvicorn, npm, vite) with their ports.

    With no args lists everything and persists; with indices it re-scans,
    re-persists and shows only those entries; with -k kills the given
    ones (or all of them)."""
    if install:
        source = Path(__file__).resolve()
        destination = Path.home() / ".local" / "bin" / "devservers"
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.is_symlink() and destination.resolve() == source:
                typer.echo(f"Already installed: {destination} -> {source}")
                return
            destination.symlink_to(source)
        except OSError as exc:
            typer.secho(f"Installation failed: {exc}", fg=typer.colors.RED)
            raise typer.Exit(1) from exc
        typer.echo(f"Installed: {destination} -> {source}")
        return
    if kill:
        raise typer.Exit(do_kill(indices or [], tree, sigkill, sudo))
    if indices:
        raise typer.Exit(do_show(indices, show_all, print_cmd,
                                 list_all, sudo, full_cwd))
    raise typer.Exit(do_list(show_all, print_cmd, list_all, sudo, full_cwd))


if __name__ == "__main__":
    typer.run(main)
