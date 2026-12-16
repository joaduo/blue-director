"""services.py — the launcher's service view, derived from the
canonical service metadata (``bdockerlib.services.SERVICES``).

The canonical table owns key/alias/keeper-role/scope/health; this
module keeps the launcher-internal columns (``port_attr`` — the
LauncherState field holding the port; ``build`` — the -b dispatch
column), the launcher key spellings (``agent``/``docker`` where
canonical says ``director``/``workers``) and the launcher row order
(ops walk the table top-to-bottom).
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from bdockerlib.services import SERVICES as _CANONICAL

from .state import die


@dataclass(frozen=True)
class Service:
    """One row of the service table — key, alias, keeper role, scope,
    health endpoint, port-attr name, build column."""
    key: str
    alias: str
    role: str
    scope: str          # env | shared | sidecar (dynamic)
    health: str         # "" for '-'
    port_attr: str      # LauncherState field name, "" for '-'
    build: str          # build column, "" for '-'


# Launcher key spellings vs. the canonical keys.
_KEY = {"director": "agent", "workers": "docker"}

# The sidecar's scope is dynamic (env | shared by --sidecar) — the
# canonical table marks it "env".
_SCOPE = {"sidecar": "sidecar"}

# LauncherState field that holds the service's port.
_PORT_ATTR = {
    "pkeeper": "pkeeper_port", "stt": "stt_port", "sidecar": "sidecar_port",
    "secagent": "secagent_port", "director": "agent_port",
    "voice": "voice_port", "client": "client_port", "hud": "hud_port",
    "smsclient": "sms_port",
}

# -b dispatch column.
_BUILD = {"client": "web", "hud": "hud", "workers": "docker"}

# The host-window sms listener answers GET /health (the dockerized
# client is compose-managed, no probe — the canonical row stays bare).
# `docker` is portless — the canonical /docs belongs to its per-user
# containers, not this row.
_HEALTH = {"smsclient": "/health", "workers": ""}

# The launcher's row order — ops lists walk the table top-to-bottom.
_ORDER = ("pkeeper", "stt", "sidecar", "secagent", "director", "voice",
          "client", "hud", "workers", "tail", "gitserver", "android",
          "smsclient", "telegram")

_by_key = {s.key: s for s in _CANONICAL}

SVC_TABLE = [
    Service(_KEY.get(s.key, s.key), s.alias, s.role,
            _SCOPE.get(s.key, s.scope), _HEALTH.get(s.key, s.health),
            _PORT_ATTR.get(s.key, ""), _BUILD.get(s.key, ""))
    for s in (_by_key[k] for k in _ORDER)
]

# The bdocker-canonical spellings fall through to these after the
# table lookup — both launchers share the service vocabulary. The
# `docker-agents` token was the docker row's keeper-role spelling.
SVC_ALIASES = {"director": "agent", "workers": "docker",
               "docker-agents": "docker"}

# Env-scope services able to own a ports-file line — the legacy
# bare-port map walks this list (portless rows can't appear).
ENV_SVCS = ["secagent", "agent", "voice", "client", "hud", "docker",
            "smsclient"]

# Group tokens usable wherever a service list is taken.
GROUPS = ("env", "shared", "all")


class ServicesMixin:
    """Service table lookups + group expansion (env_services aware)."""

    @staticmethod
    def svc_row(key):
        for row in SVC_TABLE:
            if row.key == key:
                return row
        return None

    @staticmethod
    def svc_lookup(tok):
        """Token → service key matching a key, alias or keeper role
        ("" when unknown)."""
        for row in SVC_TABLE:
            if tok in (row.key, row.alias, row.role):
                return row.key
        return SVC_ALIASES.get(tok, "")

    def svc_field(self, key, col):
        """Raw column value of KEY's row ("" for '-' cells)."""
        row = self.svc_row(key)
        if row is None:
            return ""
        return {"scope": row.scope, "health": row.health,
                "port": row.port_attr, "build": row.build}[col]

    def svc_port(self, key):
        """The service's configured port — the port var's value."""
        attr = self.svc_field(key, "port")
        return str(getattr(self, attr)) if attr else ""

    def svc_scope(self, key):
        s = self.svc_field(key, "scope")
        if s == "sidecar":
            s = "shared" if self.sidecar_mode == "shared" else "env"
        return s

    def svc_health(self, key):
        return self.svc_field(key, "health")

    @staticmethod
    def svc_known_list():
        return ",".join(r.key for r in SVC_TABLE)

    def svc_scope_group(self, scope):
        """Raw scope walk — keys in table order; never consults
        env_services (the resolver itself uses it for shared/all so an
        `all` token can't recurse into `env`). `tail` joins the env
        group only while this env is tailnet-bound."""
        return [row.key for row in SVC_TABLE
                if not (row.key == "tail" and not self.ts_port)
                and self.svc_scope(row.key) == scope]

    def svc_group(self, scope):
        """Service group → keys. `env` is the env's env_services list
        when agent_config.yaml declares it; otherwise the table's
        env-scope rows."""
        if scope == "env":
            self.env_services_resolve()
            if self.env_services_resolved:
                return list(self.env_services_resolved)
        return self.svc_scope_group(scope)

    def svc_expand(self, *tokens):
        """Expand service tokens (keys, aliases, roles, groups) into
        keys — env = env-scope services, shared = shared-scope services
        (sidecar follows --sidecar), all = both."""
        keys = []
        for tok in tokens:
            if tok in ("env", "shared"):
                keys += self.svc_group(tok)
                continue
            if tok == "all":
                keys += self.svc_group("env") + self.svc_group("shared")
                continue
            key = self.svc_lookup(tok)
            if not key:
                die(f"unknown service '{tok}' "
                    f"(known: {self.svc_known_list()}, env, shared, all)")
            keys.append(key)
        seen = set()
        return [k for k in keys if not (k in seen or seen.add(k))]

    # ------------------------------------------------------------------
    # env_services — per-env `env` group redefinition
    # ------------------------------------------------------------------
    def env_services_resolve(self):
        """Resolve env_services for this env: tokens → canonical keys.
        Runs `bsec env-services` once; missing/empty config leaves the
        built-in set applying. Members may name shared-scope rows
        (stt/git/and): they ride UP with the env, but env teardown
        stays shared-safe."""
        if self.env_services_done == 1:
            return
        self.env_services_done = 1
        if not (os.path.isfile(self.bsec) and os.access(self.bsec, os.X_OK)):
            return
        out = []
        for tok in self.out([self.bsec, "env-services", "--env",
                             self.env or "dev"]).split():
            if tok == "env":
                die("env_services: 'env' is self-referential — list the "
                    "env's services explicitly")
            if tok in ("shared", "all"):
                out += self.svc_scope_group(tok)
                if tok == "all":
                    out += self.svc_scope_group("env")
                continue
            key = self.svc_lookup(tok)
            if not key:
                die(f"env_services: unknown service '{tok}' "
                    f"(known: {self.svc_known_list()}, shared, all)")
            out.append(key)
        seen = set()
        self.env_services_resolved = [
            k for k in out if not (k in seen or seen.add(k))]

    def env_services_has(self, key):
        """True when KEY is declared in the env's env_services set."""
        self.env_services_resolve()
        return bool(self.env_services_resolved) \
            and key in self.env_services_resolved
