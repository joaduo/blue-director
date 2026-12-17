"""keeper.py — the shared Port Keeper daemon + gitserver lifecycle,
identity minting and the cross-role grant seeding each launch applies.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

from bdockerlib.keeper import client_module as _pk_client_module

from .state import SHIM, die


def pk_client_module():
    """The checkout's vendored port_keeper/client.py — loaded through
    the canonical bdockerlib loader (the single Port Keeper client
    implementation: the running daemon over HTTP first, the `pkeeper`
    CLI fallback)."""
    return _pk_client_module()


class KeeperMixin:
    # Client installs — a `server_url:` in port_keeper.yaml means the
    # :3000 daemon owns the registry and this user's local registry.yaml
    # (if any) is not authoritative.
    def pk_client_mode(self):
        yaml = self.environ.get(
            "PORT_KEEPER_CONFIG",
            f"{self.home}/.config/port-keeper/port_keeper.yaml")
        try:
            text = Path(yaml).read_text()
        except OSError:
            return False
        return re.search(r"^server_url:[ \t]*[^\s#]", text, re.M) is not None

    def ensure_port_keeper(self):
        """Required stack service — runs as a shared 'port-keeper'
        session reused across envs; -k env never touches it."""
        if self.shared_service_healthy(
                f"http://127.0.0.1:{self.pkeeper_port}/healthz"):
            print(f"port-keeper answering on :{self.pkeeper_port} — reusing")
            return 0
        # A client install must never start a keeper of its own — it
        # would serve this user's (non-authoritative) registry.yaml.
        if self.pk_client_mode():
            print(f"port-keeper not answering on :{self.pkeeper_port} — "
                  f"client install; start the keeper as its owner",
                  file=sys.stderr)
            return 0
        if self.run([f"{self.pkeeper_dir}/scripts/run_port_keeper_server.sh",
                     "-p", str(self.pkeeper_port),
                     "-d", self.pkeeper_dir]).returncode != 0:
            return 1
        # The window is spawned but `serve` may still be booting —
        # identities mint and grants seed through the keeper, and
        # services launched before it answers come up auth-broken.
        return self.keeper_wait_up()

    def keeper_wait_up(self):
        """The launch gate — the keeper must answer /healthz before
        the launcher proceeds to mint_identities/seed_grants, or the
        env services boot without identities. Returns 1 (the callers
        _must it) when it never comes up within restart_wait."""
        url = f"http://127.0.0.1:{self.pkeeper_port}/healthz"
        deadline = time.time() + self.restart_wait
        while time.time() < deadline:
            if self.shared_service_healthy(url):
                print(f"pkeeper → up on :{self.pkeeper_port}")
                return 0
            time.sleep(0.5)
        print(f"pkeeper → :{self.pkeeper_port} not answering after "
              f"{self.restart_wait}s — aborting (check -S pk / the "
              f"port-keeper log)", file=sys.stderr)
        return 1

    def stop_pkeeper_session(self):
        script = f"{self.pkeeper_dir}/scripts/run_port_keeper_server.sh"
        if not os.access(script, os.X_OK):
            print(f"pkeeper launcher not found: {script}", file=sys.stderr)
            return 1
        print("pkeeper: stopping shared 'port-keeper' (affects every env)")
        return self.run([script, "-k", "-p", str(self.pkeeper_port),
                         "-d", self.pkeeper_dir]).returncode

    def restart_port_keeper(self):
        """Its own launcher owns the session (and its own screen-stack
        run dir), so restart = its -k + start; a stopped keeper just
        starts."""
        script = f"{self.pkeeper_dir}/scripts/run_port_keeper_server.sh"
        # The keeper's run dir is its lib default, not this stack's.
        kind = ""
        proc = self.run(["bash", str(SHIM), "session_kind", "port-keeper"],
                        capture=True,
                        env_extra={"SCREEN_STACK_RUN_DIR":
                                   f"{self.home}/.cache/screen-stack/run"})
        if proc.returncode == 0:
            kind = proc.stdout.strip()
        if not kind:
            if self.ss("port_open", self.pkeeper_port).returncode == 0:
                print(f"pkeeper: :{self.pkeeper_port} answers but there's "
                      f"no own 'port-keeper' session — another user's "
                      f"keeper; restart it as that user", file=sys.stderr)
                return 1
            if not os.access(script, os.X_OK):
                print(f"pkeeper: launcher not found: {script} "
                      f"(pass --pkeeper-dir)", file=sys.stderr)
                return 1
            print(f"pkeeper: not running — starting 'port-keeper' "
                  f"(:{self.pkeeper_port})")
            if self.run([script, "-p", str(self.pkeeper_port),
                         "-d", self.pkeeper_dir]).returncode != 0:
                return 1
            return self.restart_wait_up("pkeeper", self.pkeeper_port,
                                        "/healthz")
        if self.ss("port_owned", self.pkeeper_port).returncode != 0:
            print(f"pkeeper: session 'port-keeper' exists but nothing of "
                  f"ours listens on :{self.pkeeper_port} — not running; "
                  f"start it with {script}", file=sys.stderr)
            return 1
        if not os.access(script, os.X_OK):
            print(f"pkeeper: launcher not found: {script} "
                  f"(pass --pkeeper-dir)", file=sys.stderr)
            return 1
        print(f"pkeeper: restarting 'port-keeper' "
              f"({kind}, :{self.pkeeper_port})")
        if self.run([script, "-k", "-p", str(self.pkeeper_port),
                     "-d", self.pkeeper_dir]).returncode != 0:
            return 1
        if self.run([script, "-p", str(self.pkeeper_port),
                     "-d", self.pkeeper_dir,
                     "--supervisor", kind]).returncode != 0:
            return 1
        return self.restart_wait_up("pkeeper", self.pkeeper_port, "/healthz")

    def start_gitserver(self):
        print("gitserver: bringing shared 'blue-gitserver' up")
        return self.run([self.bsec, "gitserver", "up"]).returncode

    def stop_gitserver(self):
        print("gitserver: stopping shared 'blue-gitserver' "
              "(repos store kept)")
        self.run([self.bsec, "gitserver", "down"], capture=True)
        return 0

    def pkeeper_reinstall(self):
        """Reinstall the port-keeper package + ~/.local/bin shim from
        this env's checkout — beta stacks run their own pkeeper code."""
        pkbin = f"{self.home}/.local/bin/pkeeper"
        if os.path.exists(pkbin) and not os.path.islink(pkbin):
            die(f"refusing to replace a non-symlink: {pkbin}")
        if self.run(["uv", "tool", "install",
                     "--reinstall-package", "port-keeper",
                     self.pkeeper_dir]).returncode != 0:
            return 1
        Path(f"{self.home}/.local/bin").mkdir(parents=True, exist_ok=True)
        if os.path.lexists(pkbin):
            os.unlink(pkbin)
        os.symlink(f"{self.pkeeper_dir}/scripts/pkeeper", pkbin)
        print(f"pkeeper: package + shim reinstalled from {self.pkeeper_dir}")
        return 0

    # ------------------------------------------------------------------
    # Identities + grants
    # ------------------------------------------------------------------
    def pk_client(self, **kw):
        """The shared Port Keeper client bound to this process's env
        — the :3000 daemon over HTTP first, the `pkeeper` CLI as
        fallback."""
        kw.setdefault("env", self.environ)
        kw.setdefault("keeper_port", self.pkeeper_port)
        return pk_client_module().Keeper(**kw)

    def pk_credential(self, env_, role, name=None, key=None):
        """Keeper credential read → value or "" — never raises."""
        try:
            return self.pk_client().credential(
                "blue-secretary", env_, role, name, key=key) or ""
        except Exception:
            return ""

    def pk_identity(self, env_, role):
        """Keeper identity mint → key or "" — never raises."""
        try:
            return self.pk_client().identity(
                "blue-secretary", env_, role) or ""
        except Exception:
            return ""

    def mint_identities(self):
        """Per-service PortKeeper identities — minted through the
        launcher's mint key and injected into each service window as
        PKEEPER_IDENTITY + PKEEPER_IDENTITY_KEY. Empty vars → the
        service refuses to boot."""
        if self.environ.get("BLUEDIRECTOR_NO_AUTH") in ("1", "true", "yes"):
            self.environ["BLUE_AGENT_NO_AUTH"] = "1"
        pk = self.pk_client(wait=0.3)
        if not pk.available():
            return
        g = "blue-secretary"
        env = self.env or "dev"
        self.sidecar_ident_env = "dev" if self.sidecar_mode == "shared" else env

        def mint(env_, role):
            try:
                return pk.identity(g, env_, role) or ""
            except Exception:
                return ""

        self.ident_voice = mint(env, "voice-server")
        self.ident_agent = mint(env, "blue-director")
        self.ident_sidecar = mint(self.sidecar_ident_env, "blue-agent")
        self.ident_secagent = mint(env, "blue-agent-secretary")
        self.ident_stt = mint("shared", "stt-server")
        self.ident_telegram = mint(env, "blue-telegram-client")
        self.ident_smsclient = mint(env, "blue-sms-client")
        if not self.ident_agent:
            print("note: PortKeeper identity mint failed — services will "
                  "refuse to boot", file=sys.stderr)
        # The mint key is the launcher's alone — an exported
        # PKEEPER_MASTER_KEY must not leak into the service windows.
        self.environ.pop("PKEEPER_MASTER_KEY", None)

    def pk_id_env(self, role, env, key):
        """→ 'PKEEPER_IDENTITY=… PKEEPER_IDENTITY_KEY=…' prefix for a
        service window, or "" without a minted key."""
        if not key:
            return ""
        return (f"PKEEPER_IDENTITY='blue-secretary/{env}/{role}' "
                f"PKEEPER_IDENTITY_KEY='{key}' "
                f"PKEEPER_SERVER_URL='http://127.0.0.1:{self.pkeeper_port}' ")

    def seed_grants(self):
        """Cross-role reads the stack relies on (access tokens only).
        Idempotent; skipped silently when this user can't write the
        registry."""
        if self.seed_grants_flag != 1:
            return
        if self.pk_client_mode():
            return
        if not os.path.isdir(self.pkeeper_dir):
            return
        g = "blue-secretary"
        env = self.env or "dev"
        sc = self.sidecar_ident_env
        pairs = [
            f"{g}/{env}/voice-server {g}/{env}/blue-director",
            f"{g}/{env}/voice-server {g}/shared/stt-server",
            f"{g}/{env}/blue-director {g}/shared/stt-server",
            f"{g}/{env}/blue-director {g}/{sc}/blue-agent",
            f"{g}/{env}/blue-director {g}/{env}/blue-agent-secretary",
            f"{g}/{env}/blue-telegram-client {g}/{env}/blue-director",
            f"{g}/{env}/blue-telegram-client {g}/shared/stt-server",
            f"{g}/{env}/blue-sms-client {g}/{env}/blue-director",
            f"{g}/{env}/voice-server {g}/shared/voice-server:*",
            f"{g}/{env}/blue-director {g}/shared/blue-director:*",
            f"{g}/{sc}/blue-agent {g}/shared/blue-agent:*",
            f"{g}/{env}/blue-agent-secretary {g}/shared/blue-agent:*",
        ]
        for pair in pairs:
            self.run(["uv", "run", "--project", self.pkeeper_dir, "-q",
                      "port-keeper", "grant", *pair.split()],
                     capture=True)
        # The env's secrets UI brokers writes through the director —
        # on the env's own roles only, never the shared mirror.
        self.run(["uv", "run", "--project", self.pkeeper_dir, "-q",
                  "port-keeper", "grant",
                  f"{g}/{env}/blue-director", f"{g}/{env}/*:*",
                  "-a", "create", "-a", "update", "-a", "delete"],
                 capture=True)
