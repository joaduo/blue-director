"""docker.py — container runtime detection (bsec docker probes),
bring-up, teardown, the `dk` service ops and the docker-* log-tail
windows."""
from __future__ import annotations

import re
import sys

from .state import die


class DockerMixin:
    def docker_detect(self):
        """agent_config.yaml decides which agent_users are dockerized
        (runtime: docker per user) and whether the secagent/director
        are. A dockerized secagent/director replaces the host window
        (RUN_*=0); any docker runtime also puts the env's telegram/sms
        clients in containers.

        Whole-env mode selection lives in bdockerlib.modes (bdocker's
        router — host-single/host-multi delegate here, docker-single
        never reaches this launcher); this is the launcher's per-window
        view of the docker-multi picture the router already chose."""
        self.docker_users = self.docker_secagent = ""
        self.docker_director = self.docker_telegram = self.docker_sms = ""
        self.denv = self.env or "dev"
        if not self.bsec:
            return
        # agent.env_mode: docker-single — the env's whole lifecycle is
        # bdocker's fat container; the host launcher must never start
        # host windows for it (bdocker's router stops it earlier, but a
        # direct `blauncher` invocation still lands here).
        env_mode = self.out([self.bsec, "env-mode",
                             "--env", self.denv]).strip()
        if env_mode == "docker-single":
            die(f"env '{self.denv}' declares agent.env_mode: docker-single — "
                f"the whole env is one container owned by bdocker "
                f"(bdocker -e {self.denv} up); the host launcher refuses it")
        # The configured dockerized secagent's user name — probed even
        # under --no-secagent so bring-up can skip it while a full
        # teardown still removes a stale container.
        for tok in self.out([self.bsec, "docker", "secagent",
                             "--env", self.denv]).splitlines():
            if re.fullmatch(r"[A-Za-z0-9_-]+", tok):
                self.docker_secagent = tok
                break
        if self.run([self.bsec, "docker", "secretary", "--env", self.denv],
                    capture=True).returncode == 0:
            self.docker_director = "1"
        users_args = [self.bsec, "docker", "users", "--env", self.denv]
        if self.no_secagent == 1:
            users_args.append("--no-secagent")
        self.docker_users = " ".join(
            t for t in self.out(users_args).split()
            if re.fullmatch(r"[A-Za-z0-9_-]+", t))
        if self.docker_secagent:
            self.run_secagent = 0
        if self.docker_director:
            self.run_agent = 0
        if self.docker_users or self.docker_secagent or self.docker_director:
            self.docker_telegram = "1"
            self.docker_sms = "1"
        if self.docker_secagent or self.docker_director:
            # `bsec docker home` resolves the same bind-mount path `up`
            # uses — align the host windows' cwd with it when --home
            # wasn't given explicitly.
            dhome = ""
            for tok in self.out([self.bsec, "docker", "home",
                                 "--env", self.denv]).splitlines():
                if tok.startswith("/"):
                    dhome = tok
                    break
            if dhome and not self.home_explicit:
                self.home_dir = dhome

    def docker_bringup(self):
        """Containers up, fail-fast — runs after ensure_port_keeper and
        before any window exists. Reconciles the envs' telegram/sms
        sidecar clients too (their own compose projects) so a manual
        `down` self-heals on the next bring-up."""
        if (self.docker_users and not self.docker_director
                and not self.environ.get("BLUEDIRECTOR_DOCKER_SIDECARS")):
            urls = self.out([self.bsec, "docker", "urls", "--env", self.denv])
            self.environ["BLUEDIRECTOR_DOCKER_SIDECARS"] = urls
            if not urls:
                print("warning: docker sidecar URL resolution failed — "
                      "docker users fall back to their config sidecar_url",
                      file=sys.stderr)
        if (self.docker_users or self.docker_director
                or (self.docker_secagent and self.no_secagent == 0)):
            up_args = [self.bsec, "docker", "up", "--env", self.denv]
            if ((self.docker_secagent and self.no_secagent == 0)
                    or self.docker_director) and self.home_dir:
                up_args += ["--home", self.home_dir]
            if self.no_secagent == 1:
                up_args.append("--no-secagent")
            if self.echo == 1:
                up_args.append("--echo")
            if self.docker_up_build == 1:
                up_args.append("--build")
            if self.environ.get("BLUEDIRECTOR_NO_AUTH"):
                up_args.append("--no-auth")
            if self.run(up_args).returncode != 0:
                print("docker agent containers failed to come up — "
                      "aborting before screens", file=sys.stderr)
                return 1
        # The envs' sidecar clients — only when the env already uses
        # docker; a docker-less env runs them as host windows instead
        # and doesn't want colima started just for a client.
        if self.docker_users or self.docker_director or self.docker_secagent:
            # SMS is opt-in: <env>.sms-client.yaml (or an env_services
            # member) is the opt-in marker.
            if self.sms_configured() or self.env_services_has("smsclient"):
                if self.run([self.bsec, "smsclient", "up", "--env",
                             self.denv]).returncode != 0:
                    print(f"warning: blue-sms-{self.denv} failed to come "
                          f"up — SMS path down", file=sys.stderr)
            # Telegram self-skips until the env's TELEGRAM_BOT_TOKEN
            # keeper secret exists.
            if self.run([self.bsec, "telegram", "up", "--env",
                         self.denv]).returncode != 0:
                print(f"warning: blue-telegram-{self.denv} failed to come "
                      f"up — Telegram path down", file=sys.stderr)
        return 0

    def docker_teardown(self):
        """Down BEFORE the port sweep — docker's published-port
        forwarders answer the env's ports and must not be TERM'd out
        from under live containers."""
        if self.docker_users or self.docker_secagent or self.docker_director:
            self.run([self.bsec, "docker", "down", "--env", self.denv],
                     capture=True)

    def docker_container_names(self):
        """Every docker-run service of the env (the `dk` service)."""
        names = [f"blue-agent-{self.denv}-{u}"
                 for u in self.docker_users.split()
                 if u != self.docker_secagent]
        if self.docker_secagent:
            names.append(f"blue-secagent-{self.denv}")
        if self.docker_director:
            names.append(f"blue-director-{self.denv}")
        if self.docker_telegram:
            names.append(f"blue-telegram-{self.denv}")
        if self.docker_sms:
            names.append(f"blue-sms-{self.denv}")
        return names

    def docker_container_exists(self, name):
        return self.run(["docker", "inspect", name],
                        capture=True).returncode == 0

    def docker_container_running(self, name):
        return self.out(["docker", "inspect", "-f",
                         "{{.State.Running}}", name]) == "true"

    def svc_docker_container(self, key):
        """Container standing in for a dockerized env service
        ("" when the service runs as a host window)."""
        if key == "secagent" and self.docker_secagent:
            return f"blue-secagent-{self.denv}"
        if key == "agent" and self.docker_director:
            return f"blue-director-{self.denv}"
        if key == "telegram" and self.docker_telegram:
            return f"blue-telegram-{self.denv}"
        if key == "smsclient" and self.docker_sms:
            return f"blue-sms-{self.denv}"
        return ""

    def docker_svc_op(self, op):
        """start|restart|stop|status the docker set. Missing containers
        fall back to `bsec docker up` (idempotent reconcile)."""
        names = self.docker_container_names()
        if not names:
            print(f"docker: no docker runtimes configured for env "
                  f"'{self.denv}'", file=sys.stderr)
            return 1
        rc = 0
        if op == "start":
            rc = self.docker_bringup()
        elif op == "stop":
            self.docker_teardown()
        elif op == "restart":
            any_ = False
            for c in names:
                if self.docker_container_exists(c):
                    any_ = True
                    print(f"docker: restarting container '{c}'")
                    if self.run(["docker", "restart", c],
                                capture=True).returncode != 0:
                        rc = 1
            # Nothing exists yet — a restart is also a start.
            if not any_:
                rc = self.docker_bringup()
        elif op == "status":
            self.run(["docker", "ps", "-a", "--filter", "name=blue-",
                      "--format", "  {{.Names}}\t{{.Status}}\t{{.Ports}}"],
                     capture=False)
        return rc

    def create_docker_windows(self):
        """Boot-time window creation — the docker log tails ride the
        same window plumbing (their "service" is the container)."""
        for du in self.docker_users.split():
            if du == self.docker_secagent:
                continue
            self.new_window(f"docker-{du}{':' + self.env if self.env else ''}",
                            self.build_cmd_docker_tail(
                                f"blue-agent-{self.denv}-{du}"))
            print(f"docker-{du} → container log tail "
                  f"(blue-agent-{self.denv}-{du})")
        if self.docker_secagent:
            self.new_window(
                f"docker-secagent{':' + self.env if self.env else ''}",
                self.build_cmd_docker_tail(f"blue-secagent-{self.denv}"))
            print(f"docker-secagent → container log tail "
                  f"(blue-secagent-{self.denv})")
        if self.docker_director:
            self.new_window(
                f"docker-director{':' + self.env if self.env else ''}",
                self.build_cmd_docker_tail(f"blue-director-{self.denv}"))
            print(f"docker-director → container log tail "
                  f"(blue-director-{self.denv})")
