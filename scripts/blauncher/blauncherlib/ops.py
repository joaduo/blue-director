"""ops.py — the service ops engine: svc_start/stop/restart/build and
the ops dispatcher (kills → restarts → builds/starts, service-table
order inside each phase), plus the shared prerequisites the
start/restart/build paths run first.
"""
from __future__ import annotations

import glob
import os
import shutil
import sys
import time
from pathlib import Path

from .services import SVC_TABLE
from .state import die


class OpsMixin:
    # up | wedged | shell | down for an env-window service. 'up' = own
    # listener on the port; 'wedged' = the window's service process
    # lives but the port is unbound; 'shell' = only the window shell is
    # left (a stopped service); 'down' = no window at all.
    def svc_env_state(self, key):
        port = self.svc_port(key)
        title = self.svc_title(key)
        marker = self.win_marker(self.session, self.ports_dir, title)
        pg = self.win_live_pgid(marker)
        kind = self.ss_out("session_kind", self.session)
        if not port:
            # Portless service (telegram): the window's own process IS
            # the service — a live group means up, shell-only means
            # stopped.
            if pg:
                if kind == "daemon":
                    return "up"
                nonleader = [p for p in self.pgrep_g(pg) if p != pg]
                return "up" if nonleader else "shell"
            if kind == "daemon" and self.ss_out(
                    "daemon_window_pid", self.session, title):
                return "up"
            return "down"
        if self.ss_out("port_listeners", port):
            return "up"
        if pg:
            if kind == "daemon":
                # The daemon window IS the service — alive but unbound
                # = wedged.
                return "wedged"
            nonleader = [p for p in self.pgrep_g(pg) if p != pg]
            return "wedged" if nonleader else "shell"
        if kind == "daemon" and self.ss_out(
                "daemon_window_pid", self.session, title):
            return "wedged"
        return "down"

    # A port held by someone we can't see is never ours to touch.
    def svc_foreign_port(self, port):
        return (bool(port)
                and self.ss("port_open", port).returncode == 0
                and not self.ss_out("port_listeners", port))

    def svc_start(self, key, cmd_override=""):
        scope = self.svc_scope(key)
        port = self.svc_port(key)

        if key == "pkeeper":
            return self.ensure_port_keeper()
        if key == "gitserver":
            return self.start_gitserver()
        if key == "android":
            return self.run([self.bsec, "android", "up"]).returncode
        if key == "docker":
            return self.docker_svc_op("start")
        if key == "tail":
            return self.svc_tail_op("start")
        if key == "stt":
            return self.svc_start_shared_window(
                key, self.stt_session, "stt", self.stt_port, "/health",
                self.build_cmd_shared_stt(), self.stt_ports_file())
        if key == "sidecar" and scope == "shared":
            return self.svc_start_shared_window(
                key, self.shared_session, "serve", self.sidecar_port,
                "/docs", self.build_cmd_shared_sidecar(),
                self.shared_ports_file())

        container = self.svc_docker_container(key)
        if container:
            if self.docker_container_running(container):
                print(f"{key}: container '{container}' already running — "
                      f"nothing to do")
            elif self.docker_container_exists(container):
                print(f"{key}: starting container '{container}'")
                if self.run(["docker", "start", container],
                            capture=True).returncode != 0:
                    return 1
                self.restart_wait_up(key, port, self.svc_health(key))
            else:
                # The clients' own compose projects opt in per env —
                # `bsec smsclient up --env` seeds the config + creates
                # the container, where a generic docker_bringup would
                # skip an unconfigured env.
                if key == "smsclient":
                    print(f"{key}: no '{container}' container — "
                          f"bsec smsclient up --env {self.denv}")
                    if self.run([self.bsec, "smsclient", "up", "--env",
                                 self.denv]).returncode != 0:
                        return 1
                else:
                    print(f"{key}: no '{container}' container — "
                          f"bsec docker up")
                    if self.docker_bringup() != 0:
                        return 1
                self.restart_wait_up(key, port, self.svc_health(key))
            if port:
                self.ports_file_set(key, port)
            return 0

        state = self.svc_env_state(key)
        if state == "up":
            print(f"{key}: already running{f' on :{port}' if port else ''}")
            return 0
        if state == "wedged":
            print(f"{key}: process alive but :{port} unbound — use -r {key} "
                  f"to bounce it", file=sys.stderr)
            return 1
        # The env's SMS client is opt-in: a group-derived start (-s env,
        # launch top-up) skips an env that never opted in — an explicit
        # -s sms IS the opt-in (it seeds <env>.sms-client.yaml, which
        # then keeps the env configured). An env_services member counts
        # as explicit intent too.
        if (key == "smsclient" and not self.sms_configured()
                and "smsclient" not in (self.ops_start_keys
                                        + self.ops_restart_keys)
                and not self.env_services_has("smsclient")):
            return 0
        if self.svc_foreign_port(port):
            print(f"{key}: :{port} is held by another user's process — "
                  f"not ours to start over", file=sys.stderr)
            return 1

        title = self.svc_title(key)
        hist = self.win_hist(self.session, self.ports_dir, title)
        # Starts always build the command fresh from this invocation's
        # ports/env/flags — replaying a recorded .hist here would
        # relaunch stale parameters. The record stays authoritative
        # only for -r, where it matches what the running service is
        # actually running.
        cmd = cmd_override or self.build_cmd(key)
        if not cmd:
            # A portless service without a launch command is just not
            # configured — skip, don't fail.
            if not port:
                return 0
            print(f"{key}: no launch command available", file=sys.stderr)
            return 1

        Path(self.ports_dir).mkdir(parents=True, exist_ok=True)
        marker = self.win_marker(self.session, self.ports_dir, title)
        pg = self.win_session_pgid(self.session, marker, title)
        kind = self.ss_out("session_kind", self.session)
        if pg and kind == "screen":
            print(f"{key}: relaunching in its window"
                  f"{f' (:{port})' if port else ''}")
            # `stuff` crosses the same ~1KB screen -X limit as
            # new_window — record the fresh command and send the file;
            # the shell runs it.
            Path(hist).write_text(cmd + "\n")
            if self.win_stuff_cmd(self.session, title,
                                  f"bash '{hist}'") != 0:
                return 1
        else:
            # First window of a fresh screen session is the placeholder
            # shell — its map doubles as the session index. Daemon
            # backend has no shells, so no placeholder.
            if (self.ss("session_exists", self.session).returncode != 0
                    and self.backend_resolved == "screen"):
                self.create_shell_window()
            print(f"{key}: launching window{f' (:{port})' if port else ''}")
            self.ss("new_window", self.session, title, cmd, hist,
                    capture=False)
        if port:
            self.ports_file_set(key, port)
        return self.restart_wait_up(key, port, self.svc_health(key))

    # Shared single-window service (stt, shared sidecar): reuse when it
    # already answers, launch the session when the port is free, refuse
    # a foreign listener.
    def svc_start_shared_window(self, key, session, title, port, health,
                                cmd, ports_file):
        if self.ss("session_exists", session).returncode == 0:
            recorded = self.ports_file_read(ports_file).strip()
            if recorded and recorded != str(port):
                print(f"{key}: shared '{session}' runs on :{recorded} but "
                      f":{port} was requested — stop it first (-k {key}) "
                      f"or match the port", file=sys.stderr)
                return 1
            print(f"{key}: shared '{session}' already running — reusing")
            return 0
        if self.shared_service_healthy(f"http://127.0.0.1:{port}{health}"):
            print(f"{key}: answering on :{port} (not our session) — reusing")
            return 0
        if key == "stt" and self.stt_reuse_only == 1:
            print(f"warning: shared stt not answering on :{port} — not "
                  f"starting it (--stt-reuse-only); take transcription "
                  f"fails until it is up", file=sys.stderr)
            return 0
        if self.ss("port_in_use", port).returncode == 0:
            print(f"port {port} is already listening but no '{session}' "
                  f"session — pick another port or stop the other process",
                  file=sys.stderr)
            return 1
        Path(self.shared_ports_dir).mkdir(parents=True, exist_ok=True)
        Path(ports_file).write_text(f"{port}\n")
        self.ss("new_window", session, title, cmd,
                self.win_hist(session, self.shared_ports_dir, title),
                capture=False)
        print(f"{key} → session '{session}' (port={port})")
        return 0

    # Stop one env service: Ctrl+C-equivalent inside its window — the
    # server dies, the interactive shell stays (--kill-window takes the
    # shell too). A dead service with a live shell is already stopped;
    # the port record updates either way.
    def svc_stop(self, key):
        scope = self.svc_scope(key)
        port = self.svc_port(key)

        # Shared services warn — they serve every env.
        if scope == "shared":
            print(f"warning: {key} is shared across envs — stopping it "
                  f"affects every env using it"
                  f"{f' (-e {self.env} ignored)' if self.env else ''}",
                  file=sys.stderr)

        if key == "pkeeper":
            return self.stop_pkeeper_session()
        if key == "gitserver":
            return self.stop_gitserver()
        if key == "android":
            return self.run([self.bsec, "android", "down"]).returncode
        if key == "docker":
            return self.docker_svc_op("stop")
        if key == "tail":
            return self.svc_tail_op("stop")
        if key == "stt":
            return self.stop_stt_session()
        if key == "sidecar" and scope == "shared":
            return self.stop_sidecar_session()

        container = self.svc_docker_container(key)
        if container:
            if self.docker_container_running(container):
                print(f"{key}: stopping container '{container}'")
                if self.run(["docker", "stop", container],
                            capture=True).returncode != 0:
                    return 1
            else:
                print(f"{key}: container '{container}' not running")
            self.ports_file_del(key)
            return 0

        state = self.svc_env_state(key)
        session = self.session
        title = self.svc_title(key)
        marker = self.win_marker(session, self.ports_dir, title)
        pg = self.win_session_pgid(session, marker, title)
        kind = self.ss_out("session_kind", session)

        # Locate the window's group: marker first (covers a stopped
        # service with a live shell), then the port listener
        # (pre-marker services).
        if not pg and port:
            lpid = (self.ss_out("port_listeners", port).split() or [""])[0]
            if lpid:
                pg = self.out(["ps", "-o", "pgid=", "-p", lpid])
        # A portless daemon window's pidfile holds its leader (pid ==
        # pgid under setsid).
        if not pg and not port and kind == "daemon":
            pg = self.ss_out("daemon_window_pid", session, title)
        if not pg:
            print(f"{key}: not running"
                  f"{f' (state: {state})' if state else ''}")
            self.ports_file_del(key)
            return 0

        if kind == "daemon":
            # No shell to keep — the window IS the service process.
            print(f"{key}: stopping daemon window"
                  f"{f' (:{port})' if port else ''}")
            self.restart_kill_group(pg, port)
            for f in (self.ss_out("daemon_pidfile", session, title), marker):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        elif self.kill_window == 1:
            print(f"{key}: killing window + shell"
                  f"{f' (:{port})' if port else ''}")
            self.restart_kill_group(pg, port)
            try:
                os.unlink(marker)
            except OSError:
                pass
        else:
            # Ctrl+C into the window first — mirrors the hand-driven
            # path so INT-handling servers shut down cleanly; the
            # wrapper drops to a shell when its foreground command
            # exits.
            if state != "shell":
                print(f"{key}: stopping in place"
                      f"{f' (:{port})' if port else ''} — window shell stays")
                self.win_ctrl_c(session, title)
            # Escalate on whatever outlived the grace: everything in
            # the group except the leader (the shell).
            self.restart_kill_group(pg, port, "keep-leader")
        self.ports_file_del(key)
        return 0

    # Whole shared-session teardowns (single-window sessions owned by
    # this launcher).
    def stop_sidecar_session(self):
        ports = self.ports_file_read(self.shared_ports_file()).split()
        self.ss("kill", self.shared_session, *ports, capture=False)
        for f in ([self.shared_ports_file()]
                  + glob.glob(f"{self.shared_ports_dir}/{self.shared_session}-*.hist")
                  + glob.glob(f"{self.shared_ports_dir}/{self.shared_session}-*.pgid")):
            try:
                os.unlink(f)
            except OSError:
                pass
        return 0

    def stop_stt_session(self):
        ports = self.ports_file_read(self.stt_ports_file()).split()
        self.ss("kill", self.stt_session, *ports, capture=False)
        for f in ([self.stt_ports_file()]
                  + glob.glob(f"{self.shared_ports_dir}/{self.stt_session}-*.hist")
                  + glob.glob(f"{self.shared_ports_dir}/{self.stt_session}-*.pgid")):
            try:
                os.unlink(f)
            except OSError:
                pass
        return 0

    def svc_restart(self, key):
        scope = self.svc_scope(key)
        port = self.svc_port(key)

        if scope == "shared":
            print(f"warning: {key} is shared across envs — restarting it "
                  f"affects every env using it"
                  f"{f' (-e {self.env} ignored)' if self.env else ''}",
                  file=sys.stderr)

        if key == "pkeeper":
            return self.restart_port_keeper()
        if key == "gitserver":
            self.stop_gitserver()
            return self.start_gitserver()
        if key == "android":
            self.run([self.bsec, "android", "down"], capture=True)
            return self.run([self.bsec, "android", "up"]).returncode
        if key == "docker":
            return self.docker_svc_op("restart")
        if key == "tail":
            return self.svc_tail_op("restart")

        container = self.svc_docker_container(key)
        if container:
            if self.docker_container_exists(container):
                print(f"{key}: restarting container '{container}'")
                if self.run(["docker", "restart", container],
                            capture=True).returncode != 0:
                    return 1
                return self.restart_wait_up(key, port,
                                            self.svc_health(key))
            return self.svc_start(key)

        state = self.svc_env_state(key)
        if state == "wedged" or (not port and state != "down"):
            # Bounce the window's group first — a bare start refuses
            # wedged, and a portless service (telegram) has no listener
            # for restart_service to locate: killing non-leader members
            # drops it back to its shell and the start path relaunches
            # it there.
            title = self.svc_title(key)
            marker = self.win_marker(self.session, self.ports_dir, title)
            pg = self.win_session_pgid(self.session, marker, title)
            kind = self.ss_out("session_kind", self.session)
            if not pg and kind == "daemon":
                pg = self.ss_out("daemon_window_pid", self.session, title)
            if pg:
                if kind == "daemon":
                    self.restart_kill_group(pg, port)
                    for f in (self.ss_out("daemon_pidfile", self.session,
                                          title), marker):
                        try:
                            os.unlink(f)
                        except OSError:
                            pass
                else:
                    self.restart_kill_group(pg, port, "keep-leader")
        if self.svc_env_state(key) != "up":
            # A restart is also a start — stopped, shell-only or
            # missing all take the start path.
            return self.svc_start(key)
        return self.restart_service(key)

    # restart_service — the in-place restart for a RUNNING service:
    # TERM → grace → KILL the window's process group, then relaunch a
    # freshly built command (current ports/env/flags — stateless, like
    # -s). The recorded .hist only locates what's running: its port
    # names the listener to kill, never the command to relaunch.
    def restart_service(self, svc, cmd_override=""):
        scope = self.svc_scope(svc)
        health = self.svc_health(svc)
        shared = scope == "shared"
        session, title = "", ""
        if svc == "stt":
            session, title = self.stt_session, "stt"
        elif svc == "sidecar" and shared:
            session, title = self.shared_session, "serve"
        if shared:
            hist = self.win_hist(session, self.shared_ports_dir, title)
        else:
            session, title = self.session, self.svc_title(svc)
            hist = self.win_hist(session, self.ports_dir, title)

        recorded = ""
        if os.path.isfile(hist):
            recorded = Path(hist).read_text().strip()
        port = self.restart_cmd_port(recorded)
        kind = self.ss_out("session_kind", session)

        if not kind:
            # Another user's session keeps its .hist in their own $HOME
            # — probe the configured port instead.
            probe = port or self.svc_port(svc)
            if probe and self.ss("port_open", probe).returncode == 0:
                print(f"{svc}: :{probe} answers but there's no own "
                      f"'{session}' session — another user's service; "
                      f"restart it as that user", file=sys.stderr)
            else:
                print(f"{svc}: no '{session}' session — nothing to "
                      f"restart", file=sys.stderr)
            return 1
        if not port:
            print(f"{svc}: no launch record in {hist} — can't locate the "
                  f"running window (never launched, or under another "
                  f"--sidecar mode?)", file=sys.stderr)
            return 1

        # The window's process group, found through its listener and
        # checked against the session — never signal a group outside it.
        lpid = (self.ss_out("port_listeners", port).split() or [""])[0]
        if not lpid:
            if self.ss("port_open", port).returncode == 0:
                print(f"{svc}: :{port} is held by another user's process "
                      f"— not ours to restart", file=sys.stderr)
            else:
                print(f"{svc}: not running (:{port} free) — nothing to "
                      f"restart; Ctrl+A into the window or relaunch the "
                      f"stack", file=sys.stderr)
            return 1
        if kind == "daemon":
            # The setsid leader's PID is the window's PGID — still valid
            # when the leader died and left the server orphaned in its
            # group.
            allowed = self.ports_file_read(
                self.ss_out("daemon_pidfile", session, title)
            ).splitlines()[:1]
        else:
            self_pgid = self.out(["ps", "-o", "pgid=", "-p",
                                  str(os.getpid())])
            allowed = self.ss_out("session_pgroups", session,
                                  self_pgid).split()
        # The listener must descend from a window of the session —
        # walk the ancestor chain and kill the first group that is a
        # window of the session.
        pg = ""
        apid = lpid
        while apid and apid not in ("1", "0"):
            apg = self.out(["ps", "-o", "pgid=", "-p", apid])
            if apg in allowed:
                pg = apg
                break
            apid = self.out(["ps", "-o", "ppid=", "-p", apid])
        if not pg:
            print(f"{svc}: :{port} listener (pid {lpid}) doesn't descend "
                  f"from a window of '{session}' — refusing to kill it",
                  file=sys.stderr)
            return 1

        print(f"{svc}: restarting in '{session}' ({kind}, :{port})")
        self.restart_kill_group(pg, port)
        if kind == "daemon":
            try:
                os.unlink(self.ss_out("daemon_pidfile", session, title))
            except OSError:
                pass
        elif shared:
            # Single-window shared session: its last window just exited
            # — let screen finish tearing it down so new_window
            # recreates it (-dmS) instead of adding a window to a dying
            # session.
            for _ in range(30):
                if self.ss("screen_session_exists",
                           session).returncode != 0:
                    break
                time.sleep(0.1)

        # Relaunch a freshly built command on the backend that hosted
        # it. An explicit override (the -b web preview) wins over the
        # per-service builder.
        want = self.svc_port(svc) or port
        cmd = cmd_override
        if not cmd:
            if svc == "stt":
                cmd = self.build_cmd_shared_stt()
            elif svc == "sidecar":
                cmd = (self.build_cmd_shared_sidecar() if shared
                       else self.build_cmd(svc))
            else:
                cmd = self.build_cmd(svc)
        if not cmd:
            print(f"{svc}: no launch command available", file=sys.stderr)
            return 1
        self.backend_resolved = kind
        self.ss("new_window", session, title, cmd, hist, capture=False)
        return self.restart_wait_up(svc, want, health)

    def svc_build(self, key):
        if key == "client":
            print("client: npm install + bundle build")
            if self.client_install_deps() != 0:
                return 1
            if self.run(["npm", "run", "build"],
                        cwd=f"{self.root}/blueclient").returncode != 0:
                return 1
            # Preview mode is explicit in this invocation: the relaunch
            # carries the preview command as an override. A plain
            # -s/-r web without the flag returns to `npm run dev`.
            if self.svc_env_state("client") == "up":
                return self.restart_service(
                    "client", self.build_cmd_client_preview())
            return self.svc_start("client", self.build_cmd_client_preview())
        if key == "hud":
            print("hud: pnpm install")
            return self.hud_install_deps()
        if key == "docker":
            self.docker_up_build = 1
            return self.docker_svc_op("restart")
        print(f"{key}: nothing to build")
        return 0

    # ------------------------------------------------------------------
    # Ops dispatcher — kills → restarts → builds/starts, service-table
    # order inside each phase.
    # ------------------------------------------------------------------
    @staticmethod
    def op_list_has(key, lst):
        return key in lst

    # Does the service take part in this stack? Group-driven restarts
    # only touch participating services — a restart never boots an
    # optional service the stack never had (hud, an unconfigured docker
    # runtime).
    def svc_participates(self, key):
        if self.svc_scope(key) == "shared":
            return True
        if self.svc_docker_container(key):
            return True
        if self.svc_env_state(key) != "down":
            return True
        if self.ports_file_get(key):
            return True
        # env_services members are declared intent — `-r env`
        # reconciles to the configured set even when a window was
        # never launched.
        if self.env_services_has(key):
            return True
        if self.svc_field(key, "build"):
            return False
        # The standard boot set always participates; hud is opt-in
        # only. Telegram participates only while it can actually run —
        # a tokenless env's `-r env`/`-s env` must not boot a bot-less
        # window. Same for the SMS client — an env that never opted in
        # has no <env>.sms-client.yaml.
        if key == "hud":
            return False
        if key == "telegram":
            return self.telegram_configured()
        if key == "smsclient":
            return self.sms_configured()
        return True

    def run_kill_ops(self):
        rc = 0
        # Killing every env service IS the whole-session teardown —
        # same as -k env: tailscale off, containers down, all window
        # trees killed.
        env_group = self.svc_group("env")
        all_env = all(k in self.ops_kill for k in env_group)
        if all_env:
            if self.stop_stack() != 0:
                rc = 1
        for row in SVC_TABLE:
            if row.key not in self.ops_kill:
                continue
            if all_env and self.svc_scope(row.key) == "env":
                continue
            # env_services's shared members ride UP with the env —
            # `env` teardown stays shared-safe: they stop only when
            # named explicitly or reached through the shared/all
            # groups.
            if (self.svc_scope(row.key) == "shared"
                    and row.key not in self.ops_kill_keys
                    and "shared" not in self.ops_kill_groups
                    and "all" not in self.ops_kill_groups):
                continue
            if self.svc_stop(row.key) != 0:
                rc = 1
        return rc

    def run_restart_ops(self):
        rc = 0
        for row in SVC_TABLE:
            if row.key not in self.ops_restart:
                continue
            # env_services's shared members ride UP only — `-r env`
            # leaves them alone; `-r and`, `-r shared`, `-r all` still
            # bounce them.
            if (self.svc_scope(row.key) == "shared"
                    and "env" in self.ops_restart_groups
                    and row.key not in self.ops_restart_keys
                    and "shared" not in self.ops_restart_groups
                    and "all" not in self.ops_restart_groups):
                continue
            # Group-derived members only restart when already in the
            # stack — `-r env` never boots an opt-in service (hud) the
            # stack lacks.
            if row.key not in self.ops_restart_keys \
                    and not self.svc_participates(row.key):
                continue
            if self.svc_restart(row.key) != 0:
                rc = 1
        return rc

    def run_start_build_ops(self):
        rc = 0
        for row in SVC_TABLE:
            if row.key in self.ops_build and self.svc_build(row.key) != 0:
                rc = 1
            if row.key in self.ops_start and self.svc_start(row.key) != 0:
                rc = 1
        return rc

    # Prerequisites the start/restart/build paths share — the ops
    # counterpart of the boot block in launch_stack.
    def ops_prereqs(self, wants):
        # Kill-only ops need nothing — a teardown must never block on
        # the keeper, the secagent config or identity minting.
        if not wants:
            return
        needs_docker = needs_ident = False
        for svc in wants:
            if svc in ("docker", "secagent", "agent"):
                needs_docker = True
                if svc != "docker":
                    needs_ident = True
            elif svc in ("sidecar", "voice", "stt", "telegram",
                         "smsclient"):
                needs_ident = True
            # client|hud|pkeeper|gitserver|android need nothing
        # A dockerized host service only needs bring-up when its
        # container is the target (env/all tokens — unreachable on the
        # expanded list, kept for parity).
        if not needs_docker and ("env" in wants or "all" in wants):
            needs_docker = True
        if self.pk_reinstall == 1:
            self._must(self.pkeeper_reinstall())
        self._must(self.ensure_port_keeper())
        if needs_docker:
            self._must(self.docker_bringup())
        # Resolve the secagent's runner config from the env's
        # agent_config.yaml (agent.secretary.user → broker JSON).
        needs_config = ("secagent" in wants or "env" in wants
                        or "all" in wants or self.single_user == 1)
        if needs_config:
            Path(f"{self.home_dir}/temp").mkdir(parents=True, exist_ok=True)
            env_args = ["--env", self.env] if self.env else []
            if self.single_user != 0:
                env_args.append("--single-user")
            if self.run([f"{self.root}/scripts/bsec", "config",
                         "--for", "secagent", *env_args,
                         "-o", f"{self.home_dir}/temp/secagent-config.json"]
                        ).returncode != 0:
                print(f"secagent config generation failed — review "
                      f"~/.config/blue-secretary/"
                      f"{self.env + '.' if self.env else ''}"
                      f"agent_config.yaml", file=sys.stderr)
                print("Host-single mode (--single-user) requires a "
                      "config without isolated accounts; otherwise "
                      "declare agent.secretary.user.", file=sys.stderr)
                die("secagent config generation failed")
        if any(k in wants for k in
               ("voice", "agent", "sidecar", "secagent", "stt", "env",
                "all")):
            self.sync_home_tools()
            needs_ident = True
        if needs_ident:
            self.mint_identities()
            self.seed_grants()
        self.window_env()

    def run_ops(self):
        # Expand groups now that --sidecar is final.
        self.ops_kill = self.svc_expand(*self.ops_kill_keys,
                                        *self.ops_kill_groups)
        self.ops_restart = self.svc_expand(*self.ops_restart_keys,
                                           *self.ops_restart_groups)
        self.ops_start = self.svc_expand(*self.ops_start_keys,
                                         *self.ops_start_groups)
        self.ops_build = self.svc_expand(*self.ops_build_keys,
                                         *self.ops_build_groups)
        # A wanted set without secagent means the user doesn't want one
        # — a dockerized secagent's bring-up must not create the
        # container.
        rsw = self.ops_restart + self.ops_start + self.ops_build
        if "secagent" not in rsw:
            self.no_secagent = 1
        # A tail-only op is pure tailscaled control — no
        # keeper/docker/config prereqs apply.
        if "".join(self.ops_kill + self.ops_restart + self.ops_start
                   + self.ops_build) != "tail":
            self.require_commands(rsw)
            self.ops_prereqs(rsw)
        rc = 0
        if self.ops_kill:
            rc = self.run_kill_ops()
        if self.ops_restart and self.run_restart_ops() != 0:
            rc = 1
        if (self.ops_start or self.ops_build) \
                and self.run_start_build_ops() != 0:
            rc = 1
        return rc

    # Commands the upcoming work needs: curl lsof always, uv for the
    # python services, npm/pnpm for the web windows, docker for
    # container ops, screen when the resolved backend wants it.
    def require_commands(self, wants):
        needed = {"curl", "lsof"}
        for svc in wants:
            if svc in ("voice", "agent"):
                # ffmpeg: uploaded-take decode lives on the director
                # now; the voice satellite still decodes HUD/local
                # blobs through the same Transcriber path.
                needed |= {"uv", "ffmpeg"}
            elif svc in ("sidecar", "secagent", "stt", "pkeeper",
                         "telegram", "smsclient"):
                needed.add("uv")
            elif svc == "client":
                needed.add("npm")
            elif svc == "hud":
                needed.add("pnpm")
            elif svc == "docker":
                needed.add("docker")
            elif svc in ("env", "shared", "all"):
                needed |= {"uv", "npm", "docker"}
        for cmd in sorted(needed):
            if not shutil.which(cmd, path=self.environ.get("PATH", "")):
                die(f"Missing required command: {cmd}")
        # Supervisor: screen when forced or when the auto probe finds
        # it working, else the detached daemon backend.
        if self.resolve_backend() != 0:
            die("screen-stack backend resolution failed")
        if self.backend_resolved == "screen" and not shutil.which(
                "screen", path=self.environ.get("PATH", "")):
            die("Missing required command: screen "
                "(or run with --supervisor daemon)")
        print(f"supervisor: {self.backend_resolved}")

    # npm install for the client, then LIST pending install-script
    # approvals — npm 11+ silently skips lifecycle scripts not covered
    # by allowScripts; approving stays a deliberate user choice.
    def client_install_deps(self):
        if self.run(["npm", "install"],
                    cwd=f"{self.root}/blueclient").returncode != 0:
            return 1
        pending = self.out(["npm", "install-scripts", "ls"],
                           cwd=f"{self.root}/blueclient")
        if "not yet covered" in pending:
            print("warning: dependency install scripts skipped pending "
                  f"approval (in {self.root}/blueclient):",
                  file=sys.stderr)
            for line in pending.splitlines():
                print(f"  {line}", file=sys.stderr)
        return 0

    def hud_install_deps(self):
        return self.run(["pnpm", "install"],
                        cwd=f"{self.root}/blue-hud").returncode

    # First launch only: uv run self-syncs the python envs; the web
    # windows need node_modules once. -b covers the forced installs.
    def ensure_installed(self, wants):
        if any(k in wants for k in ("client", "env", "all")):
            if not os.path.isdir(f"{self.root}/blueclient/node_modules"):
                print("blueclient deps — npm install")
                self.client_install_deps()
        if "hud" in wants:
            if not os.path.isdir(f"{self.root}/blue-hud/node_modules"):
                print("blue-hud deps — pnpm install")
                self.hud_install_deps()
