"""launch.py — the full env launch (boot or top-up), the placeholder
shell window + live service map, attach/teardown, browser open, and
the launcher entry point (Launcher.main)."""
from __future__ import annotations

import glob
import os
import platform
import sys
import time
import urllib.request
from pathlib import Path

from .state import (SCREEN_STACK_LIB, SHIM, WINMARK, LaunchError, die)


class LaunchMixin:
    def _exec_follow(self, argv):
        """Exec the follow command in place — never returns on success;
        a spawn failure raises into main's OSError handler."""
        # exec replaces the image — drop buffered prints first.
        sys.stdout.flush()
        os.execvpe(argv[0], argv, dict(self.environ))

    def attach_session(self):
        """-x (multi-display) attaches even when the session is attached
        elsewhere; execs `screen -x` so the launcher doesn't linger."""
        ref = self._screen_ref(self.session)
        if ref:
            # PID-qualified — a bare name prefix-matches sibling env
            # sessions.
            os.execvpe("screen", ["screen", "-x", ref],
                       dict(self.environ))
        if self.ss("daemon_session_exists", self.session).returncode == 0:
            # No screen to attach — follow the whole session's logs
            # (the daemon-backend "screen").
            logs = sorted(glob.glob(
                f"{self.screen_stack_log_dir}/{self.session}-*.log"))
            if logs:
                print(f"tailing {self.screen_stack_log_dir}/"
                      f"{self.session}-*.log (Ctrl-C exits)")
                self._exec_follow(["tail", "-f", *logs])
                return 0
            hint = self.ss("print_logs_hint", self.session,
                           capture=True).stdout
            if hint:
                sys.stderr.write(hint)
            return 1
        print(f"no '{self.session}' session — start it first",
              file=sys.stderr)
        return 1

    # `-x SVC` — a windowed service attaches to its screen window
    # (preselected via -p); a service without one gets its log
    # followed: `docker logs -f` for containers, `tail -f` for file
    # logs and daemon-backend window logs. Ctrl-C exits the tail.
    def attach_service(self, key):
        # Containers have no window on any backend — their logs are
        # the attach target. gitserver's shared container mirrors
        # bsec/docker.py GITSERVER.
        container = self.svc_docker_container(key)
        if key == "gitserver":
            container = "blue-gitserver"
        if container:
            if not self.docker_container_exists(container):
                print(f"{key}: no '{container}' container — "
                      f"start it first (-s {key})", file=sys.stderr)
                return 1
            print(f"docker logs -f {container} (Ctrl-C exits)")
            self._exec_follow(["docker", "logs", "-f", container])
            return 0

        # Detached bsec supervisors log to a file — no session window.
        # android's path mirrors bsec/android.py LOG_NAME under
        # bsec/users.py _config_dir() (~/.config/blue-secretary).
        log = {
            "android": f"{self.home}/.config/blue-secretary/"
                       "android-reverse.log",
        }.get(key, "")
        if log:
            if not os.path.isfile(log):
                print(f"{key}: no log at {log} — start it first "
                      f"(-s {key})", file=sys.stderr)
                return 1
            print(f"tailing {log} (Ctrl-C exits)")
            self._exec_follow(["tail", "-f", log])
            return 0

        if key == "pkeeper":
            # The keeper's own launcher owns the 'port-keeper' session
            # and uses the screen-stack lib's default run/log dirs —
            # not this stack's (~/.cache/blue-secretary).
            ref = self.out(["bash", str(SHIM), "session_ref",
                            "port-keeper"],
                           env_extra={"SCREEN_STACK_RUN_DIR":
                                      f"{self.home}/.cache/"
                                      "screen-stack/run"})
            if ref:
                os.execvpe("screen",
                           ["screen", "-x", ref, "-p", "serve"],
                           dict(self.environ))
            log = (f"{self.home}/.cache/screen-stack/logs/"
                   "port-keeper-serve.log")
            if os.path.isfile(log):
                print(f"tailing {log} (Ctrl-C exits)")
                self._exec_follow(["tail", "-f", log])
                return 0
            print("pkeeper: no 'port-keeper' session or log — "
                  "start it first (-s pk)", file=sys.stderr)
            return 1

        session, title = "", ""
        if key == "stt":
            session, title = self.stt_session, "stt"
        elif key == "sidecar" and self.sidecar_mode == "shared":
            session, title = self.shared_session, "serve"
        elif key in ("voice", "agent", "sidecar", "secagent", "client",
                     "hud", "telegram", "smsclient"):
            session, title = self.session, self.svc_title(key)
        else:
            # tail, docker — no single follow target.
            print(f"{key}: no window or log to attach — "
                  f"-S {key} reports its state", file=sys.stderr)
            return 1

        if self.ss_out("session_kind", session) == "daemon":
            # A daemon "window" is a detached process logging to
            # <logdir>/<session>-<stem>.log — its stem is computed by
            # the lib (the ':env' label drops out, unlike _stem).
            log = self.ss_out("daemon_logfile", session, title)
            if log and os.path.isfile(log):
                print(f"tailing {log} (Ctrl-C exits)")
                self._exec_follow(["tail", "-f", log])
                return 0
            print(f"{key}: no log at {log or '…'} — window '{title}' "
                  f"not running in '{session}'", file=sys.stderr)
            return 1
        ref = self._screen_ref(session)
        if ref:
            # -p preselects the service's window on the attach.
            os.execvpe("screen", ["screen", "-x", ref, "-p", title],
                       dict(self.environ))
        print(f"{key}: no '{session}' session — start it first",
              file=sys.stderr)
        return 1

    # Full env teardown — the -k env / -k all path: tailscale mounts
    # off, docker containers down, then TERM → grace → KILL every
    # window's process group and sweep strays by the recorded ports.
    def stop_stack(self):
        self.ts_serve_remove()  # a failed unpublish must not abort teardown
        self.docker_teardown()
        self.ss("kill", self.session, *self.ports_file_ports(),
                capture=False)
        for f in ([self.env_ports_file()]
                  + glob.glob(f"{self.ports_dir}/{self.session}-*.hist")
                  + glob.glob(f"{self.ports_dir}/{self.session}-*.pgid")
                  + glob.glob(f"{self.ports_dir}/{self.session}@*.pid")):
            try:
                os.unlink(f)
            except OSError:
                pass
        return 0

    # The placeholder shell window's map text — kept fresh by
    # refresh_shell_map when ops change the running set.
    def shell_map_text(self):
        parts = ["0=shell"]
        for svc in ("voice", "agent", "sidecar", "secagent", "client",
                    "hud", "smsclient"):
            p = self.ports_file_get(svc)
            if p:
                parts.append(f"{svc}:{p}")
        for du in self.docker_users.split():
            if du == self.docker_secagent:
                continue
            parts.append(f"docker-{du}")
        # Portless env windows (telegram) list by their live marker.
        if self.win_live_pgid(self.win_marker(
                self.session, self.ports_dir, self.svc_title("telegram"))):
            parts.append("telegram")
        return " ".join(parts)

    # Window 0 lists the live service map so Ctrl+A <n> navigation
    # survives partial stacks — restuffed after start/stop ops.
    def refresh_shell_map(self):
        if self.ss_out("session_kind", self.session) != "screen":
            return 0
        title = f"shell:{self.env}" if self.env else "shell"
        marker = self.win_marker(self.session, self.ports_dir, title)
        pg = self.win_session_pgid(self.session, marker, title)
        if not pg:
            return 0
        self.win_stuff_cmd(
            self.session, title,
            f"clear; echo '{self.session} — windows: {self.shell_map_text()}'")
        return 0

    def create_shell_window(self):
        title = f"shell:{self.env}" if self.env else "shell"
        marker = self.win_marker(self.session, self.ports_dir, title)
        self.new_window(
            title,
            f"{WINMARK}'{marker}'; echo '{self.session} — windows: "
            f"{self.shell_map_text()}'; exec bash")

    def new_window(self, title, cmd):
        # screen_stack_new_window shields the window's shell from the
        # Ctrl+C that kills its server, then execs an interactive bash
        # — a dead server never takes the window (or the session)
        # down. Each window gets a dedicated HISTFILE seeded with its
        # launch command: Ctrl+C the server, then ↑ + Enter restarts
        # it.
        hist = self.win_hist(self.session, self.ports_dir, title)
        return self.ss("new_window", self.session, title, cmd, hist,
                       capture=False).returncode

    # Bare-launch wiring for env_services: the configured set — not the
    # built-in defaults — decides which windows the stack boots.
    def apply_env_services_launch(self):
        self.env_services_resolve()
        if not self.env_services_resolved:
            return
        self.run_voice = self.run_agent = self.run_sidecar = 0
        self.run_secagent = self.run_client = self.run_hud = self.run_stt = 0
        for key in self.env_services_resolved:
            if key == "voice":
                self.run_voice = 1
            elif key == "agent":
                self.run_agent = 1
            elif key == "sidecar":
                self.run_sidecar = 1
            elif key == "secagent":
                self.run_secagent = 1
            elif key == "client":
                self.run_client = 1
            elif key == "hud":
                self.run_hud = 1
            elif key == "stt":
                self.run_stt = 1
            elif key == "gitserver":
                self.run_git = 1
            elif key == "android":
                self.run_android = 1
        # Containerized services keep their containers — a dockerized
        # director/secagent is not a host window even when listed.
        if self.docker_director:
            self.run_agent = 0
        if self.docker_secagent:
            self.run_secagent = 0
        # A configured set without secagent skips the dockerized one
        # too.
        if not self.env_services_has("secagent"):
            self.no_secagent = 1
        # Hard prerequisite — a declared `docker` service needs a
        # configured docker runtime; it is never silently dropped.
        if self.env_services_has("docker") \
                and not self.docker_container_names():
            die("env_services: 'docker' selected but the env has no "
                "docker runtimes — set runtime: docker on "
                "agent_users/agent.secretary in "
                f"{self.env + '.' if self.env else ''}agent_config.yaml")
        print(f"env_services: launching "
              f"{' '.join(self.env_services_resolved)}")

    # ------------------------------------------------------------------
    # Full launch — boot or top-up.
    # ------------------------------------------------------------------
    def launch_stack(self):
        # Ports of the services this run actually starts — recorded for
        # -k env and checked for duplicates/foreign listeners. In
        # shared mode the sidecar port joins the dup check (it isn't
        # recorded in this session's file — the shared file owns it).
        enabled = []  # (svc, port)
        if self.run_voice == 1:
            enabled.append(("voice", self.voice_port))
        if self.run_agent == 1:
            enabled.append(("agent", self.agent_port))
        if self.run_sidecar == 1 and self.sidecar_mode == "private":
            enabled.append(("sidecar", self.sidecar_port))
        if self.run_secagent == 1:
            enabled.append(("secagent", self.secagent_port))
        if self.run_client == 1:
            enabled.append(("client", self.client_port))
        if self.run_hud == 1:
            enabled.append(("hud", self.hud_port))
        check_ports = [str(p) for _, p in enabled]
        if self.run_sidecar == 1 and self.sidecar_mode == "shared":
            check_ports.append(str(self.sidecar_port))

        # Keeper first: containers' published ports are
        # keeper-registered, so `bsec docker up` needs it answering.
        # Then docker bring-up — fail-fast before a single window
        # exists.
        if self.pk_reinstall == 1:
            self._must(self.pkeeper_reinstall())
        self._must(self.ensure_port_keeper())
        self._must(self.docker_bringup())

        session_existed = False
        if self.ss("session_exists", self.session).returncode == 0:
            session_existed = True
            # A live session is reused when its recorded ports match
            # this run's — a stale record (other -p values) would keep
            # proxying to the wrong ports. Services absent from the
            # record (stopped or never launched) are topped up instead
            # of erroring.
            to_start = []
            for svc, port in enabled:
                recorded = self.ports_file_get(svc)
                if not recorded:
                    # Legacy bare-port file: the svc counts as recorded
                    # when its port is listed.
                    if str(port) in self.ports_file_ports():
                        recorded = str(port)
                if recorded:
                    if recorded != str(port):
                        die(f"session '{self.session}' holds {svc} on "
                            f":{recorded} but this run wants :{port} — "
                            f"kill it first: {sys.argv[0]} -k env"
                            f"{f' -e {self.env}' if self.env else ''}")
                else:
                    to_start.append(svc)
            if not to_start:
                print(f"session '{self.session}' already running "
                      f"({self.ss_out('session_kind', self.session)}) — "
                      f"attach: {sys.argv[0]} -x"
                      f"{f' -e {self.env}' if self.env else ''}")
                self.ts_serve_apply()
                if self.ts_warn:
                    print(f"WARNING: {self.ts_warn}", file=sys.stderr)
                return
            print(f"session '{self.session}' is up — topping up: "
                  f"{' '.join(to_start)}")
        else:
            to_start = [svc for svc, _ in enabled]

        dups = sorted({p for p in check_ports
                       if check_ports.count(p) > 1}, key=int)
        if dups:
            die(f"duplicate port(s) requested: {' '.join(dups)} — each "
                f"service needs its own port")

        # A port we're about to claim that's already listening belongs
        # to a foreign server — abort rather than silently reuse it.
        for svc, port in enabled:
            if svc not in to_start:
                continue
            if self.ss("port_in_use", port).returncode == 0:
                die(f"port {port} is already listening — pick another "
                    f"port or stop the other process")

        # Resolve the secagent's runner config from the env's
        # agent_config.yaml (agent.secretary.user → broker JSON).
        if self.run_secagent == 1 or self.single_user == 1:
            Path(f"{self.home_dir}/temp").mkdir(parents=True,
                                                exist_ok=True)
            env_args = ["--env", self.env] if self.env else []
            if self.single_user != 0:
                env_args.append("--single-user")
            if self.run([f"{self.root}/scripts/bsec", "config",
                         "--for", "secagent", *env_args,
                         "-o",
                         f"{self.home_dir}/temp/secagent-config.json"]
                        ).returncode != 0:
                print(f"secagent config generation failed — review "
                      f"~/.config/blue-secretary/"
                      f"{self.env + '.' if self.env else ''}"
                      f"agent_config.yaml", file=sys.stderr)
                print("Host-single mode (--single-user) requires a "
                      "config without isolated accounts; otherwise "
                      "declare agent.secretary.user.", file=sys.stderr)
                raise LaunchError("secagent config generation failed")

        # Home tools: the home keeps a *copy* of home-skel/scripts.
        # Refresh on every launch — a stale copy is a silent
        # auth/protocol drift.
        self.sync_home_tools()

        # The keeper must answer before identities mint; the shared
        # sidecar/STT windows then launch with their own key injected.
        self.mint_identities()
        self.seed_grants()
        if self.run_sidecar == 1 and self.sidecar_mode == "shared":
            self._must(self.svc_start("sidecar"))
        if self.run_stt == 1:
            self._must(self.svc_start("stt"))
        # env_services-declared shared plumbing rides up with the env —
        # shared-safe: env teardown still never stops it. Failures
        # abort: a declared service never drops silently.
        if self.run_git == 1:
            self._must(self.svc_start("gitserver"))
        if self.run_android == 1:
            self._must(self.svc_start("android"))

        Path(self.ports_dir).mkdir(parents=True, exist_ok=True)
        self.window_env()

        # Window 0 is a placeholder shell; its text lists the real map
        # so Ctrl+A <n> navigation survives partial stacks. Daemon
        # backend: no windows to navigate, so no placeholder.
        for svc, port in enabled:
            self.ports_file_set(svc, port)
        if not session_existed:
            if (self.backend_resolved == "screen"
                    or self.ss("screen_session_exists",
                               self.session).returncode == 0):
                self.create_shell_window()
        else:
            self.refresh_shell_map()

        for svc in to_start:
            self._must(self.svc_start(svc))
        # The env's Telegram client — a host window on bare-metal envs
        # (the blue-telegram-<env> container rode docker_bringup when
        # the env dockerizes). Joins quietly only when a bot token
        # exists.
        if not self.svc_docker_container("telegram") \
                and self.telegram_configured():
            if self.svc_start("telegram") != 0:
                print("warning: telegram window failed to launch",
                      file=sys.stderr)
        # The env's SMS client — same dual-mode shape, but it joins
        # only for an opted-in env (config file or env_services
        # member).
        if not self.svc_docker_container("smsclient") and (
                self.sms_configured()
                or self.env_services_has("smsclient")):
            if self.svc_start("smsclient") != 0:
                print("warning: smsclient window failed to launch",
                      file=sys.stderr)
        if not session_existed:
            self.create_docker_windows()
        self.ts_serve_apply()
        if self.ss_out("session_kind", self.session) == "daemon":
            print(f"session up (daemon) — logs: tail -f "
                  f"{self.screen_stack_log_dir}/{self.session}-*.log · "
                  f"stop: ./scripts/run_blue_director.sh -k env"
                  f"{f' -e {self.env}' if self.env else ''}")
        else:
            print(f"session up — attach: screen -r {self.session} · "
                  f"stop: ./scripts/run_blue_director.sh -k env"
                  f"{f' -e {self.env}' if self.env else ''}")
        if self.ts_warn:
            print(f"WARNING: {self.ts_warn}", file=sys.stderr)

    def open_browser(self):
        """The client discovers voice/agent through the vite proxy env,
        so the opened URL stays clean."""
        url = f"http://localhost:{self.client_port}"
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                urllib.request.urlopen(url, timeout=0.5)
                break
            except Exception:
                time.sleep(0.5)
        if platform.system() == "Darwin":
            if self.run(["open", "-a", "Google Chrome", url],
                        capture=True).returncode != 0:
                self.run(["open", url], capture=True)
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            import shutil
            if shutil.which("xdg-open"):
                if self.run(["xdg-open", url],
                            capture=True).returncode != 0:
                    print(f"Open {url} in your browser.")
            else:
                print(f"Open {url} in your browser "
                      f"(no desktop browser detected).")
        else:
            print(f"Open {url} in your browser "
                  f"(no desktop browser detected).")

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def main(self):
        if not SHIM.is_file() or not SCREEN_STACK_LIB.is_file():
            die("missing port-keeper/scripts/screen_stack_shim.sh or "
                "screen_stack.sh — the session library must be present "
                "in the checkout")
        self.validate_options()
        self.load_local_env()
        self.docker_detect()

        if self.attach is not None:
            if not self.attach:
                return self.attach_session()
            return self.attach_service(self.attach)
        if self.ops_any() or self.ops_status \
                or self.status_implicit_all == 1:
            rc = 0
            if self.ops_any():
                # Dirs/installs follow the start-ish wants — a pure
                # teardown needs neither.
                wants = self.svc_expand(
                    *self.ops_restart_keys, *self.ops_restart_groups,
                    *self.ops_start_keys, *self.ops_start_groups,
                    *self.ops_build_keys, *self.ops_build_groups)
                self.validate_dirs(wants)
                self.ensure_installed(wants)
                if self.run_ops() != 0:
                    rc = 1
                self.refresh_shell_map()
            if self.ops_status or self.status_implicit_all == 1:
                if self.run_status() != 0:
                    rc = 1
            if self.open_browser_flag == 1:
                self.open_browser()
            return rc

        # env_services (agent_config.yaml root key) replaces the
        # built-in boot set — applied after docker_detect so
        # containerized services still land in docker, not windows.
        self.apply_env_services_launch()
        bootwants = self.env_services_resolved or ["env"]
        self.validate_dirs(bootwants)
        self.ensure_installed(bootwants)
        self.require_commands(bootwants)
        self.launch_stack()
        if self.open_browser_flag == 1 and self.run_client == 1:
            self.open_browser()
        return 0
