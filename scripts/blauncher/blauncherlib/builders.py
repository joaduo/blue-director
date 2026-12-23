"""builders.py — window_env + one builder per service. Boot and the
start op build identical commands. These are the strings the parity
harness diffs against bash — keep them verbatim.

Every env window command first records its own PGID (WINMARK) so a
later op can find the window — the shell survives a stopped server
and a start can relaunch in place.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .state import WINMARK


class BuildersMixin:
    # Shared prelude the builders interpolate — computed once per
    # invocation.
    def window_env(self):
        env = self.env or "dev"
        self.win_reload_flag = " --reload" if self.reload == 1 else ""
        self.win_backend_flag = " --echo" if self.echo == 1 else ""
        # PKEEPER_* lets tools spawned inside a window resolve ports via
        # Port Keeper without config plumbing. Deliberately absent from
        # the shared sidecar — it is env-agnostic and canonical-dev.
        self.win_pk_env = f"PKEEPER_GROUP=blue-director PKEEPER_ENV='{env}'"
        # BLUE_REPO_*: the checkout each window's code comes from.
        self.win_repo_env = self.repo_version_env(self.root)
        self.win_sidecar_repo_env = self.repo_version_env(self.sidecar_dir)
        # With the shared service running the voice window points at it
        # via BLUEBUTTON_STT_URL; without it the var stays unset.
        self.win_stt_env = (
            f"BLUEBUTTON_STT_URL='http://127.0.0.1:{self.stt_port}'"
            if self.run_stt == 1 else "")
        # Docker agent_users' sidecar URLs (JSON user→url), resolved by
        # bdirector via `bsec docker urls`.
        self.win_docker_sc_env = ""
        if self.environ.get("BLUEDIRECTOR_DOCKER_SIDECARS"):
            self.win_docker_sc_env = (
                f"BLUEDIRECTOR_DOCKER_SIDECARS="
                f"'{self.environ['BLUEDIRECTOR_DOCKER_SIDECARS']}'")

    def build_cmd_voice(self):
        env = self.env or "dev"
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('voice'))}'; "
            f"umask 002 && cd '{self.home_dir}' && {self.win_pk_env} "
            f"{self.pk_id_env('voice-server', env, self.ident_voice)}"
            f"{self.win_repo_env} BLUEDIRECTOR_ENV='{self.env}' "
            f"BLUEBUTTON_AGENT_URL='http://127.0.0.1:{self.agent_port}' "
            f"{self.win_stt_env} "
            f"VOICE_SERVER_ALLOW_ORIGIN='{self.tailnet_allow('VOICE_SERVER_ALLOW_ORIGIN')}' "
            f"BLUE_PARENT_PID=$$ PYTHONPATH='{self.root}' uv run --project '{self.root}' "
            f"python -m bluedirector voice serve --port "
            f"{self.voice_port}{self.win_reload_flag}")

    def build_cmd_agent(self):
        env = self.env or "dev"
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('agent'))}'; "
            f"umask 002 && cd '{self.home_dir}' && {self.win_pk_env} "
            f"{self.pk_id_env('blue-director', env, self.ident_agent)}"
            f"{self.win_repo_env} BLUEDIRECTOR_ENV='{self.env}' "
            f"BLUEBUTTON_RUNNER_URL='http://127.0.0.1:{self.sidecar_port}' "
            f"BLUEBUTTON_SECAGENT_URL='http://127.0.0.1:{self.secagent_port}' "
            f"{self.win_stt_env} {self.win_docker_sc_env} "
            f"BLUE_DIRECTOR_ALLOW_ORIGIN='{self.tailnet_allow('BLUE_DIRECTOR_ALLOW_ORIGIN')}' "
            f"BLUE_PARENT_PID=$$ PYTHONPATH='{self.root}' uv run --project '{self.root}' "
            f"python -m bluedirector serve --port "
            f"{self.agent_port}{self.win_backend_flag}{self.win_reload_flag}")

    def build_cmd_sidecar(self):
        env = self.env or "dev"
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('sidecar'))}'; "
            f"cd '{self.sidecar_dir}' && {self.win_pk_env} "
            f"{self.pk_id_env('blue-agent', self.sidecar_ident_env or env, self.ident_sidecar)}"
            f"{self.win_sidecar_repo_env} BLUE_PARENT_PID=$$ uv run --extra server "
            f"python -m blue_agent.cli serve --port {self.sidecar_port}")

    # Secretary sidecar — agent_users mode, one secretary-<env> user
    # per env; sessions spawn via `sudo -n -u` into the home clone.
    def build_cmd_secagent(self):
        env = self.env or "dev"
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('secagent'))}'; "
            f"cd '{self.sidecar_dir}' && {self.win_pk_env} "
            f"{self.pk_id_env('blue-agent-secretary', env, self.ident_secagent)}"
            f"{self.win_sidecar_repo_env} "
            f"BLUE_AGENT_STATE_DIR='{self.home_dir}/.blue_agent/state' "
            f"BLUE_PARENT_PID=$$ uv run --extra server python -m blue_agent.cli serve "
            f"--port {self.secagent_port} "
            f"--config '{self.home_dir}/temp/secagent-config.json'")

    # A Host/Origin allow-list var plus the tailnet name this env is
    # published under (--ts-port), resolved live from tailscaled —
    # vite's Host check (dev and preview alike) and the gated
    # services' Origin allow-lists then accept the remote Host/Origin
    # with no manual export, on Linux and inside the release container
    # too where bdocker's allow_env stays off. ts_client_host() falls
    # back to `status --json` Self.DNSName before mounts exist and
    # returns '' without --ts-port/login — non-tailnet builds are
    # unaffected.
    def tailnet_allow(self, var):
        hosts = [h.strip()
                 for h in self.environ.get(var, "").split(",") if h.strip()]
        ts_host = self.ts_client_host()
        if ts_host and ts_host not in hosts:
            hosts.append(ts_host)
        return ",".join(hosts)

    # The client's Host allow-list value — see tailnet_allow.
    def web_allow_hosts(self):
        return self.tailnet_allow("BLUE_WEB_CLIENT_ALLOW_HOST")

    def web_client_env(self):
        return (
            f"{self.win_pk_env} {self.win_repo_env} "
            f"BLUEBUTTON_ENV='{self.env}' "
            f"BLUEBUTTON_VOICE_PORT={self.voice_port} "
            f"BLUEBUTTON_AGENT_PORT={self.agent_port} "
            f"BLUE_WEB_CLIENT_PORT={self.client_port} "
            f"BLUE_WEB_CLIENT_ALLOW_HOST="
            f"'{self.web_allow_hosts()}'")

    def build_cmd_client(self):
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('client'))}'; "
            f"cd '{self.root}/blueclient' && {self.web_client_env()} "
            f"npm run dev -- --port {self.client_port} --strictPort")

    # Preview mode — the built bundle instead of `npm run dev`.
    def build_cmd_client_preview(self):
        e = self.web_client_env()
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('client'))}'; "
            f"cd '{self.root}/blueclient' && {e} npm run build && "
            f"{e} npm run preview -- --port {self.client_port} --strictPort")

    # Caddy mode — the release image's client window: one static binary
    # serving the baked dist/ + reverse-proxying /agent and /voice
    # (WebSocket included) to the inner ports. No Node process, no
    # rebuild — dist/ must exist (the image bakes it; the launcher's
    # -b web step covers elsewhere). Bind mirrors vite's
    # BLUE_WEB_CLIENT_BIND: loopback by default, 0.0.0.0 inside the
    # release container so the published port reaches it (an IP —
    # caddy's `bind` takes no hostnames).
    def build_cmd_client_caddy(self):
        bind = self.environ.get("BLUE_WEB_CLIENT_BIND", "127.0.0.1")
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('client'))}'; "
            f"cd '{self.root}/blueclient' && {self.web_client_env()} "
            f"BLUE_WEB_CLIENT_BIND='{bind}' "
            f"BLUE_WEB_CLIENT_DIST='{self.root}/blueclient/dist' "
            f"caddy run --config '{self.root}/docker/release/Caddyfile' "
            f"--adapter caddyfile")

    @staticmethod
    def build_cmd_docker_tail(name):
        return f"docker logs -f --tail 200 '{name}'"

    def build_cmd_shared_sidecar(self):
        return (
            f"cd '{self.sidecar_dir}' && "
            f"{self.pk_id_env('blue-agent', 'dev', self.ident_sidecar)}"
            f"{self.win_sidecar_repo_env} BLUE_PARENT_PID=$$ uv run --extra server "
            f"python -m blue_agent.cli serve --port {self.sidecar_port}")

    def build_cmd_shared_stt(self):
        return (
            f"cd '{self.home_dir}' && "
            f"{self.pk_id_env('stt-server', 'shared', self.ident_stt)}"
            f"{self.win_repo_env} BLUE_PARENT_PID=$$ PYTHONPATH='{self.root}' "
            f"uv run --project '{self.root}' python -m bluedirector "
            f"voice stt --port {self.stt_port}")

    # ------------------------------------------------------------------
    # The env's Telegram client — wiring resolves from Port Keeper at
    # launch (never config): the bot token lives on the env's
    # blue-telegram-client role; the director + shared-STT peer tokens
    # are read under that same identity (the grants seed_grants adds),
    # with a self-read fallback via the targets' own identities.
    # ------------------------------------------------------------------
    def resolve_telegram_env(self):
        if self.tg_resolved:
            return
        self.tg_resolved = "1"
        g = "blue-director"
        env = self.env or "dev"
        self.tg_config = f"{self.home}/.config/blue-director/{env}.telegram-client.yaml"
        if not self.pk_client(wait=0.3).available():
            return
        id_ = self.ident_telegram
        if not id_:
            id_ = self.pk_identity(env, "blue-telegram-client")
        if id_:
            self.tg_token = self.pk_credential(
                env, "blue-telegram-client", "TELEGRAM_BOT_TOKEN", key=id_)
            self.tg_dir_token = self.pk_credential(
                env, "blue-director", key=id_)
            self.tg_stt_token = self.pk_credential(
                "shared", "stt-server", key=id_)
        # Self-read fallbacks — they work even without the seeded grants.
        if not self.tg_dir_token and self.ident_agent:
            self.tg_dir_token = self.pk_credential(
                env, "blue-director", key=self.ident_agent)
        if not self.tg_stt_token and self.ident_stt:
            self.tg_stt_token = self.pk_credential(
                "shared", "stt-server", key=self.ident_stt)
        # Keeper-less escape hatch — the host env wins otherwise.
        if not self.tg_token:
            self.tg_token = self.environ.get("TELEGRAM_BOT_TOKEN", "")

    def telegram_configured(self):
        """Does this env have a bot token to run a client with?"""
        self.resolve_telegram_env()
        return bool(self.tg_token)

    def seed_telegram_config(self):
        Path(self.tg_config).parent.mkdir(parents=True, exist_ok=True)
        example = self.root / "blue-telegram" / "client" / "config.example.yaml"
        if not os.path.isfile(self.tg_config) and example.is_file():
            shutil.copyfile(example, self.tg_config)
            print(f"telegram: seeded {self.tg_config}")

    def build_cmd_telegram(self):
        env = self.env or "dev"
        self.resolve_telegram_env()
        if not self.tg_token:
            print(f"telegram: no TELEGRAM_BOT_TOKEN for env '{env}' — "
                  f"store it: port-keeper secret set "
                  f"blue-director/{env}/blue-telegram-client "
                  f"TELEGRAM_BOT_TOKEN; window skipped", file=sys.stderr)
            return ""
        self.seed_telegram_config()
        stt_env = ""
        if self.run_stt == 1:
            stt_env = (f"BLUE_TELEGRAM_STT_URL='http://127.0.0.1:{self.stt_port}' "
                       f"PKEEPER_TOKEN_STT_SERVER='{self.tg_stt_token}'")
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('telegram'))}'; "
            f"cd '{self.root}/blue-telegram/client' && {self.win_pk_env} "
            f"TELEGRAM_BOT_TOKEN='{self.tg_token}' "
            f"BLUE_TELEGRAM_DIRECTOR_URL='http://127.0.0.1:{self.agent_port}' "
            f"PKEEPER_TOKEN_BLUE_DIRECTOR='{self.tg_dir_token}' {stt_env} "
            f"PYTHONPATH='{self.root}' uv run --project '{self.root}' "
            f"python client.py --config '{self.tg_config}'")

    # ------------------------------------------------------------------
    # The env's SMS client — same dual-mode shape as the Telegram
    # client, but it DOES listen: the phone app connects to the env's
    # keeper port (--port records it in .hist so restarts can find the
    # listener). The URL + token ride env vars the client overlays on
    # its config's director: block.
    # ------------------------------------------------------------------
    def resolve_sms_env(self):
        if self.sms_resolved:
            return
        self.sms_resolved = "1"
        g = "blue-director"
        env = self.env or "dev"
        self.sms_config = f"{self.home}/.config/blue-director/{env}.sms-client.yaml"
        if not self.pk_client(wait=0.3).available():
            return
        id_ = self.ident_smsclient
        if not id_:
            id_ = self.pk_identity(env, "blue-sms-client")
        if id_:
            self.sms_dir_token = self.pk_credential(
                env, "blue-director", key=id_)
        # Self-read fallback — works even without the seeded grant.
        if not self.sms_dir_token and self.ident_agent:
            self.sms_dir_token = self.pk_credential(
                env, "blue-director", key=self.ident_agent)

    def sms_configured(self):
        """Is this env opted into an SMS client? The config file's
        existence is the gate — `bsec smsclient up --env` or an explicit
        -s sms seeds it."""
        self.resolve_sms_env()
        return bool(self.sms_config) and os.path.isfile(self.sms_config)

    def seed_sms_config(self):
        Path(self.sms_config).parent.mkdir(parents=True, exist_ok=True)
        # The retired shared config migrates onto the first env that
        # opts in.
        if not os.path.isfile(self.sms_config):
            for legacy in (f"{self.home}/.config/blue-director/sms-client.yaml",
                           f"{self.home}/.config/blue-director/sms-gateway.yaml"):
                if os.path.isfile(legacy):
                    shutil.copyfile(legacy, self.sms_config)
                    print(f"smsclient: migrated {os.path.basename(legacy)} "
                          f"-> {os.path.basename(self.sms_config)}")
                    break
        example = self.root / "blue-sms" / "client" / "config.example.yaml"
        if not os.path.isfile(self.sms_config) and example.is_file():
            shutil.copyfile(example, self.sms_config)
            print(f"smsclient: seeded {self.sms_config}")

    def build_cmd_smsclient(self):
        self.resolve_sms_env()
        self.seed_sms_config()
        return (
            f"{WINMARK}'{self.win_marker(self.session, self.ports_dir, self.svc_title('smsclient'))}'; "
            f"cd '{self.root}/blue-sms/client' && {self.win_pk_env} "
            f"{self.win_repo_env} "
            f"BLUE_SMS_DIRECTOR_URL='http://127.0.0.1:{self.agent_port}' "
            f"PKEEPER_TOKEN_BLUE_DIRECTOR='{self.sms_dir_token}' "
            f"PYTHONPATH='{self.root}' uv run --project '{self.root}' "
            f"python client.py --config '{self.sms_config}' "
            f"--port {self.sms_port} --bind 127.0.0.1")

    def build_cmd(self, key):
        """build_cmd KEY → the launch command ("" for table-driven
        specials)."""
        if key == "voice":
            return self.build_cmd_voice()
        if key == "agent":
            return self.build_cmd_agent()
        if key == "sidecar":
            return self.build_cmd_sidecar()
        if key == "secagent":
            return self.build_cmd_secagent()
        if key == "client":
            if self.client_web == "caddy":
                return self.build_cmd_client_caddy()
            if self.client_web == "preview":
                return self.build_cmd_client_preview()
            return self.build_cmd_client()
        if key == "smsclient":
            return self.build_cmd_smsclient()
        if key == "telegram":
            return self.build_cmd_telegram()
        return ""
