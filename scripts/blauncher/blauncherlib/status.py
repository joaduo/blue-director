"""status.py — per-service status lines (-S): the aligned report,
wedged/foreign-port detection, the implicit full-stack list, and the
tailscale + docker summaries that ride along.
"""
from __future__ import annotations

import sys
import urllib.request


class StatusMixin:
    # PID listening on a TCP port, if any — ours only (unprivileged
    # lsof can't see other users' processes).
    def svc_pid(self, port):
        return (self.out(["lsof", "-tiTCP:" + str(port), "-sTCP:LISTEN"])
                .split() or [""])[0]

    # Health probe for a shared service that may run under another user.
    @staticmethod
    def shared_service_healthy(url):
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except Exception:
            return False

    # One aligned line per service. State is 'up' only when the port is
    # listening AND the health URL answers — a live process that never
    # bound its port (wedged) or a listener that stopped responding
    # both count as not-up. Returns 1 for that case, but only when the
    # service was expected to run.
    def service_status(self, name, port, url, pattern, expected, win=""):
        proc = ""
        dpid = ""
        # Daemon backend: the window's own process, from its pidfile.
        if win:
            session, _, title = win.partition(" ")
            dpid = self.ss_out("daemon_window_pid", session, title)
            if dpid:
                proc = f" · proc {dpid}"
        pid = self.svc_pid(port)
        # Listening but not ours (another user's process) — lsof can't
        # see it; the connect probe can.
        if not pid and self.ss("port_open", port).returncode == 0:
            pid = "? (other user)"
        rc = 0
        if pid:
            if self.shared_service_healthy(url):
                print(f"  {name:<10} :{port:<5} up      pid {pid} · ok{proc}")
            else:
                print(f"  {name:<10} :{port:<5} up      pid {pid} · "
                      f"health FAIL{proc}")
                rc = 1
        else:
            wpid = (self.out(["pgrep", "-f", pattern]).split()
                    or [""])[0] or dpid
            if wpid:
                print(f"  {name:<10} :{port:<5} wedged?  pid {wpid} · "
                      f"alive, :{port} not listening")
            else:
                print(f"  {name:<10} :{port:<5} down")
            rc = 1
        if expected != 1:
            rc = 0
        return rc

    def svc_status(self, key, expected=1):
        port = self.svc_port(key)
        sidecar_win = f"{self.session} {self.svc_title('sidecar')}"
        if self.sidecar_mode == "shared":
            sidecar_win = f"{self.shared_session} serve"
        container = self.svc_docker_container(key)
        if container:
            if self.docker_container_running(container):
                print(f"  {key:<10} :{port:<5} up      container {container}")
                return 0
            print(f"  {key:<10} :{port:<5} down     container {container}")
            return 1 if expected == 1 else 0
        pat, url, win = "", "", ""
        if key == "voice":
            pat = f"bluedirector voice serve --port {port}"
            url = f"http://127.0.0.1:{port}/health"
            win = f"{self.session} {self.svc_title('voice')}"
        elif key == "agent":
            pat = f"bluedirector serve --port {port}"
            url = f"http://127.0.0.1:{port}/health"
            win = f"{self.session} {self.svc_title('agent')}"
        elif key == "sidecar":
            pat = f"blue_agent.cli serve --port {port}"
            url = f"http://127.0.0.1:{port}/docs"
            win = sidecar_win
        elif key == "secagent":
            pat = f"blue_agent.cli serve --port {port}"
            url = f"http://127.0.0.1:{port}/docs"
            win = f"{self.session} {self.svc_title('secagent')}"
        elif key in ("client", "hud"):
            pat = f"vite.*--port {port}"
            url = f"http://127.0.0.1:{port}/"
            win = f"{self.session} {self.svc_title(key)}"
        elif key == "stt":
            pat = f"bluedirector voice stt --port {port}"
            url = f"http://127.0.0.1:{port}/health"
            win = f"{self.stt_session} stt"
        elif key == "pkeeper":
            pat = f"port-keeper serve --port {port}"
            url = f"http://127.0.0.1:{port}/healthz"
        elif key == "gitserver":
            # bsec owns the report — echo its stdout, drop stderr and
            # the exit code (bash's `|| true`): it always reads
            # report-only here.
            proc = self.run([self.bsec, "gitserver", "status"],
                            capture=True)
            sys.stdout.write(proc.stdout)
            return 0
        elif key == "android":
            proc = self.run([self.bsec, "android", "status"],
                            capture=True)
            sys.stdout.write(proc.stdout)
            return 0
        elif key == "smsclient":
            # The app listener answers GET /health — the same
            # readiness probe restart_wait_up uses.
            if port and self.shared_service_healthy(
                    f"http://127.0.0.1:{port}/health"):
                spid = self.svc_pid(port) or "? (other user)"
                print(f"  {key:<10} :{port:<5} up      pid {spid} · ok")
                return 0
            st = self.svc_env_state(key)
            if st == "shell":
                print(f"  {key:<10} :{port:<5} down     window "
                      f"{self.svc_title(key)} idle — start: -s {key}")
            elif st == "wedged":
                print(f"  {key:<10} :{port:<5} wedged?  alive, :{port} "
                      f"not listening")
            else:
                print(f"  {key:<10} :{port:<5} down")
            return 1 if expected == 1 else 0
        elif key == "docker":
            return self.docker_svc_op("status")
        elif key == "tail":
            return self.svc_tail_op("status")
        if not port:
            # Portless window service (telegram): report the window's
            # state — there is no listener to probe.
            st = self.svc_env_state(key)
            if st == "up":
                print(f"  {key:<10} {'-':<5} up      window "
                      f"{self.svc_title(key)}")
                return 0
            if st == "shell":
                print(f"  {key:<10} {'-':<5} down     window "
                      f"{self.svc_title(key)} idle — start: -s {key}")
            else:
                print(f"  {key:<10} {'-':<5} down")
            return 1 if expected == 1 else 0
        return self.service_status(key, port, url, pat, expected, win)

    def status_services(self, svc_list, implicit_all):
        rc = 0
        print(f"{self.session} — status")
        print(f"  folder {self.root}  home {self.home_dir}")

        sessions = [self.session]
        if self.sidecar_mode == "shared":
            sessions.append(self.shared_session)
        if self.run_stt == 1:
            sessions.append(self.stt_session)
        parts = []
        for s in sessions:
            kind = self.ss_out("session_kind", s)
            if kind:
                parts.append(f"{s}=up({kind})")
            elif s == self.shared_session and self.ss(
                    "port_open", self.sidecar_port).returncode == 0:
                parts.append(f"{s}=external")
            elif s == self.stt_session and self.ss(
                    "port_open", self.stt_port).returncode == 0:
                parts.append(f"{s}=external")
            else:
                parts.append(f"{s}=down")
        print(f"  sessions: {' '.join(parts)}")
        print()

        for svc in svc_list:
            expected = 1
            # Voice is an optional satellite — a bare -S reports it as
            # down without failing the stack; `-S voice` still marks it
            # expected.
            if (svc == "voice" and implicit_all == 1
                    and self.run_voice != 1):
                expected = 0
            # Same for the env's Telegram client: report it, but a
            # tokenless env's `-S` doesn't fail on a bot that was never
            # configured.
            if (svc == "telegram" and implicit_all == 1
                    and not self.telegram_configured()):
                expected = 0
            # And the opt-in SMS client — report it, but an env that
            # never seeded <env>.sms-client.yaml doesn't fail on it.
            if (svc == "smsclient" and implicit_all == 1
                    and not self.sms_configured()):
                expected = 0
            # Shared infra the host may not even have (no docker, no
            # adb) — report-only in the whole-stack report.
            if svc in ("gitserver", "android") and implicit_all == 1:
                expected = 0
            if self.svc_status(svc, expected) != 0:
                rc = 1

        # `-S tail` already printed the detailed mount report — don't
        # repeat the one-line summary under it.
        if "tail" not in svc_list:
            if self.ts_serve_status() != 0:
                rc = 1

        if implicit_all == 1 and (self.docker_users or self.docker_secagent):
            print()
            self.docker_svc_op("status")

        if self.sidecar_mode == "shared":
            print("  (sidecar: shared 'blue-agent' session)")
        if self.run_stt == 1:
            print("  (stt: shared 'blue-stt' session)")
        return rc

    def run_status(self):
        if self.status_implicit_all == 1:
            # The old full report: the env's enabled set + the shared
            # probes.
            svc_list = ["voice", "agent", "sidecar", "secagent", "client",
                        "telegram", "smsclient"]
            if self.run_hud == 1:
                svc_list.append("hud")
            svc_list += ["pkeeper", "stt", "gitserver", "android"]
            # env_services: the configured set IS the env — report it
            # plus the standard shared probes.
            self.env_services_resolve()
            if self.env_services_resolved:
                seen = set()
                svc_list = [k for k in (self.env_services_resolved
                                        + ["telegram", "smsclient",
                                           "pkeeper", "stt", "gitserver",
                                           "android"])
                            if not (k in seen or seen.add(k))]
            if "hud" in self.ports_file_svcs() and "hud" not in svc_list:
                svc_list.append("hud")
            return self.status_services(svc_list, 1)
        self.ops_status = self.svc_expand(*self.ops_status)
        return self.status_services(self.ops_status, 0)
