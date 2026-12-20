"""sessions.py — the screen_stack shim client and the process-level
helpers (pgid lookups, kill groups, restart waits) that launch/manage
windows under the screen|daemon session backends.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from .state import SCREEN_STACK_LIB, SHIM


class SessionsMixin:
    """Every screen_stack_* call goes through the shim: argv[1] is the
    function name minus prefix, the rest is verbatim argv. stdout of
    probes is captured; env vars never cross the boundary — window env
    is inlined into command strings by the builders, SCREEN_STACK_* /
    PORT_KEEPER_* ride the subprocess environment."""

    def ss(self, *args, capture=True):
        env = {
            "SCREEN_STACK_RUN_DIR": self.screen_stack_run_dir,
            "SCREEN_STACK_LOG_DIR": self.screen_stack_log_dir,
            # bash exports SCREEN_STACK_BACKEND from validate_options —
            # every shim call inherits the requested supervisor.
            "SCREEN_STACK_BACKEND": self.supervisor or "auto",
        }
        if self.backend_resolved:
            env["SCREEN_STACK_BACKEND_RESOLVED"] = self.backend_resolved
        return self.run(["bash", str(SHIM), *args],
                        capture=capture, env_extra=env)

    def ss_out(self, *args):
        proc = self.ss(*args)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def resolve_backend(self):
        """One-shot backend probe — caches into backend_resolved for the
        remaining shim calls. The bash resolves it in-process and reads
        the exported SCREEN_STACK_BACKEND_RESOLVED; across the shim
        boundary each call is its own process, so resolve + printenv
        share one bash -c invocation (identical effect: source the
        library, call the function, read the export)."""
        if not self.backend_resolved:
            proc = self.run(
                ["bash", "-c",
                 f'. "{SCREEN_STACK_LIB}" && screen_stack_resolve_backend'
                 " && printenv SCREEN_STACK_BACKEND_RESOLVED"],
                capture=True, env_extra={
                    "SCREEN_STACK_RUN_DIR": self.screen_stack_run_dir,
                    "SCREEN_STACK_LOG_DIR": self.screen_stack_log_dir,
                    "SCREEN_STACK_BACKEND": self.supervisor or "auto",
                })
            if proc.returncode != 0:
                sys.stderr.write(proc.stderr)
                return 1
            self.backend_resolved = proc.stdout.strip()
        return 0

    # Live pgid recorded in a .pgid marker (or from a live daemon
    # pidfile). Format: '<pgid> <start-time>' — a pgid that was reused
    # by a different process reads as dead.
    def win_live_pgid(self, marker):
        try:
            parts = Path(marker).read_text().split()
        except OSError:
            return ""
        if not parts:
            return ""
        pg = parts[0]
        if self.out(["pgrep", "-g", pg]) == "":
            return ""
        if len(parts) > 1:
            start = " ".join(parts[1:])
            cur = self.out(["ps", "-o", "lstart=", "-p", pg])
            if start and cur and cur != start:
                return ""
        return pg

    # Resolve a window's pgid: screen reads the live marker; daemon
    # reads the pidfile (the daemon leader IS the pgid).
    def win_session_pgid(self, session, marker, title):
        pg = self.win_live_pgid(marker)
        if pg:
            return pg
        if self.ss_out("session_kind", session) == "daemon":
            return self.ss_out("daemon_window_pid", session, title)
        return ""

    # Port recorded in a window's .hist launch line — the rightmost
    # --port value (uvicorn --reload forks a wrapper that would confuse
    # the lsof walk; the recorded port is what was actually launched).
    # The caddy client window has no --port flag — its port rides the
    # BLUE_WEB_CLIENT_PORT env var in the same line.
    @staticmethod
    def restart_cmd_port(recorded):
        import re
        m = re.findall(r"--port[ =]([0-9]+)", recorded)
        if m:
            return m[-1]
        m = re.search(r"BLUE_WEB_CLIENT_PORT=([0-9]+)", recorded)
        return m.group(1) if m else ""

    # After a bounce: wait until PORT answers PATH again; report either
    # way (never fatal — a slow uv sync / vite boot is still a
    # successful relaunch). A portless or healthless row ("" or the
    # bash table's "-") skips the probe.
    def restart_wait_up(self, svc, port, health):
        if not port or not health or health == "-":
            return 0
        import urllib.request
        url = f"http://127.0.0.1:{port}{health}"
        deadline = time.time() + self.restart_wait
        while time.time() < deadline:
            try:
                urllib.request.urlopen(url, timeout=2)
                print(f"{svc} → up on :{port}")
                return 0
            except Exception:
                time.sleep(0.5)
        print(f"{svc} → relaunched, :{port} not answering yet after "
              f"{self.restart_wait}s — check -S / the window",
              file=sys.stderr)
        return 0

    def pgrep_g(self, group):
        return self.out(["pgrep", "-g", str(group)]).split()

    def _kill(self, sig, pid):
        self.run(["kill", f"-{sig}", str(pid)], capture=True)

    # TERM → grace → KILL one window's process group (PGID), bounded by
    # its port — screen_stack_kill's escalation, scoped to a single
    # service. Strays (setsid escapes, `--port N` survivors) are swept
    # too. keep_leader spares the group leader (the window's interactive
    # shell) — it drops to a prompt a later start relaunches in.
    def restart_kill_group(self, pgid, port, keep_leader=""):
        self_pgid = self.out(["ps", "-o", "pgid=", "-p", str(os.getpid())])
        pids = f"{pgid} " + " ".join(self.ss_out("descendants", pgid).split())
        if keep_leader:
            for pid in self.pgrep_g(pgid):
                if pid != pgid:
                    self._kill("TERM", pid)
        else:
            self.run(["pkill", "-TERM", "-g", str(pgid)], capture=True)
        for pid in self.ss_out("port_listeners", port).split():
            self._kill("TERM", pid)
        grace = int(float(self.environ.get("SCREEN_STACK_KILL_GRACE", "3")) * 10)
        for _ in range(grace):
            if self.kill_group_dead(pgid, port, keep_leader):
                break
            time.sleep(0.1)
        stubborn = self.ss_out(
            "live_pids",
            *(self.pgrep_g(pgid)
              + self.ss_out("port_listeners", port).split())).split()
        if keep_leader:
            stubborn = [p for p in stubborn if p != pgid]
        if stubborn:
            for pid in set(stubborn):
                self._kill("KILL", pid)
            print(f"SIGKILL'd stubborn process(es): {' '.join(sorted(set(stubborn)))}")
        self.ss("sweep_strays", pids, self_pgid, str(port))

    # Group members besides an optional spared leader gone + no
    # listener on the port.
    def kill_group_dead(self, pgid, port, keep_leader=""):
        live = self.ss_out("live_pids", *self.pgrep_g(pgid)).split()
        if keep_leader:
            live = [p for p in live if p != pgid]
        if live:
            return False
        return not self.ss_out("port_listeners", port)

    # The 'PID.name' screen handle — bare names prefix-match in -S/-x.
    def _screen_ref(self, session):
        return self.ss_out("session_ref", session)

    # Send a literal Ctrl+C to a titled screen window — the same signal
    # a human Ctrl+A gives it: the server dies, the wrapper drops to a
    # shell.
    def win_ctrl_c(self, session, title):
        ref = self._screen_ref(session)
        if not ref:
            return 1
        return self.run(["screen", "-S", ref, "-p", title, "-X", "stuff",
                         "\003"], capture=True).returncode

    # Relaunch CMD inside the window's living shell (screen backend).
    def win_stuff_cmd(self, session, title, cmd):
        ref = self._screen_ref(session)
        if not ref:
            return 1
        return self.run(["screen", "-S", ref, "-p", title, "-X", "stuff",
                         cmd + "\r"], capture=True).returncode
