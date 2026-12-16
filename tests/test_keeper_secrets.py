"""Named-secret lookup — own role first, then the granted
``<group>/shared/<role>`` canonical copy.

The two vendored implementations (``bluedirector/keeper.py`` and
``blue-agent/blue_agent/netaccess.py``) must behave identically; every
case here runs against both through one fake keeper.

Run: .venv/bin/python -m unittest tests.test_keeper_secrets -v
"""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from blue_agent import netaccess as agent_netaccess
from bluedirector import keeper

G = "blue-secretary"

# key → identity; mirrors the keeper ACL: self-read + `:*` grants.
KEYS = {"k-dev": f"{G}/dev-abc/blue-agent",
        "k-sec": f"{G}/dev-abc/blue-agent-secretary",
        "k-nogrant": f"{G}/beta/blue-agent"}
GRANTS = {f"{G}/dev-abc/blue-agent": [f"{G}/shared/blue-agent:*"],
          f"{G}/dev-abc/blue-agent-secretary": [f"{G}/shared/blue-agent:*"]}
SECRETS = {
    f"{G}/shared/blue-agent": {"DEVIN_API_KEY": "shared-devin",
                               "ANTHROPIC_API_KEY": "shared-anthropic"},
    f"{G}/dev-abc/blue-agent": {"ANTHROPIC_API_KEY": "own-anthropic"},
    f"{G}/beta/blue-agent": {},
}


class FakeKeeper(BaseHTTPRequestHandler):
    calls: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        caller = KEYS.get(self.headers.get("Authorization", "")[7:])
        target = f"{body['group']}/{body['env']}/{body['role']}"
        name = body.get("name")
        FakeKeeper.calls.append((caller, target, name))
        listed = GRANTS.get(caller, [])
        ok = caller == target or f"{target}:{name}" in listed or (
            name and f"{target}:*" in listed)
        if not ok:
            return self._send(403, {"detail": "not granted"})
        value = SECRETS.get(target, {}).get(name)
        if value is None:
            return self._send(404, {"detail": "not found"})
        self._send(200, {"value": value})

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


NAMES = ("DEVIN_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


def run_bluedirector(env, shared_role=None):
    with mock.patch.dict(os.environ, env, clear=True):
        keeper.export_secrets(*NAMES, shared_role=shared_role)
        return {n: os.environ[n] for n in NAMES if n in os.environ}


def run_blue_agent(env, shared_role=None):
    env = dict(env)
    agent_netaccess.export_secrets(*NAMES, env=env, shared_role=shared_role)
    return {n: env[n] for n in NAMES if n in env}


IMPLS = {"bluedirector": run_bluedirector, "blue-agent": run_blue_agent}


class SharedSecretFallback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeKeeper)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def env(self, key, **extra):
        return {"PKEEPER_IDENTITY": KEYS[key], "PKEEPER_IDENTITY_KEY": key,
                "PKEEPER_SERVER_URL": self.url, **extra}

    def test_own_role_wins_shared_fills_gaps(self):
        for impl, run in IMPLS.items():
            with self.subTest(impl=impl):
                self.assertEqual(run(self.env("k-dev")), {
                    "DEVIN_API_KEY": "shared-devin",
                    "ANTHROPIC_API_KEY": "own-anthropic",
                })

    def test_inherited_env_still_wins(self):
        for impl, run in IMPLS.items():
            with self.subTest(impl=impl):
                got = run(self.env("k-dev", DEVIN_API_KEY="local"))
                self.assertEqual(got["DEVIN_API_KEY"], "local")

    def test_shared_role_override(self):
        for impl, run in IMPLS.items():
            with self.subTest(impl=impl):
                self.assertEqual(run(self.env("k-sec")), {})
                self.assertEqual(
                    run(self.env("k-sec"), shared_role="blue-agent"), {
                        "DEVIN_API_KEY": "shared-devin",
                        "ANTHROPIC_API_KEY": "shared-anthropic",
                    })

    def test_no_grant_reads_nothing(self):
        for impl, run in IMPLS.items():
            with self.subTest(impl=impl):
                self.assertEqual(run(self.env("k-nogrant")), {})

    def test_shared_identity_does_not_retry_itself(self):
        KEYS["k-shared"] = f"{G}/shared/blue-agent"
        try:
            for impl, run in IMPLS.items():
                with self.subTest(impl=impl):
                    FakeKeeper.calls.clear()
                    got = run(self.env("k-shared"))
                    self.assertEqual(got["DEVIN_API_KEY"], "shared-devin")
                    self.assertEqual(len(FakeKeeper.calls), len(NAMES))
        finally:
            del KEYS["k-shared"]


class GithubSecretWiring(unittest.TestCase):
    """GitHub PATs ride keeper named secrets: GITHUB_TOKEN on the
    director, GH_TOKEN on the secagent only — never in the worker
    tuple, never from the host env at seed time."""

    def setUp(self):
        from bsec import docker as bdocker

        self.d = bdocker

    def test_secrets_tuples(self):
        d = self.d
        self.assertIn("GITHUB_TOKEN", d.DIRECTOR_SECRETS)
        self.assertIn("GH_TOKEN", d.SECAGENT_SECRETS)
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            self.assertNotIn(name, d.AGENT_SECRETS)
            self.assertNotIn(name, d.PASSTHROUGH_ENV)
            self.assertNotIn(name, d.DIRECTOR_PASSTHROUGH_ENV)
        self.assertEqual(
            set(d.SECAGENT_SECRETS) - set(d.AGENT_SECRETS), {"GH_TOKEN"}
        )
        self.assertEqual(
            agent_netaccess.SECRETARY_ROLE, d.SECAGENT_ROLE
        )
        self.assertEqual(
            agent_netaccess.SECRETARY_SECRETS, d.SECAGENT_ONLY_SECRETS
        )

    def _seed(self, name, role, shared_role, store):
        def fake(group, env, r, n=None):
            return store.get((env, r, n))

        with mock.patch.object(
            self.d, "_pk_credential", side_effect=fake
        ), mock.patch.object(
            self.d, "_pk_identity", return_value=None
        ), mock.patch.object(
            self.d, "_pk_read_as", return_value=None
        ):
            return self.d._seed_secret(G, "dev", role, name, shared_role)

    def test_keeper_only_skips_host_env_and_foreign_mirror(self):
        store = {("shared", "blue-agent", "GH_TOKEN"): "worker-mirror"}
        with mock.patch.dict(os.environ, {"GH_TOKEN": "operator"}):
            self.assertIsNone(self._seed(
                "GH_TOKEN", "blue-agent-secretary", "blue-agent", store))
            store[("dev", "blue-agent-secretary", "GH_TOKEN")] = "sec-pat"
            self.assertEqual(self._seed(
                "GH_TOKEN", "blue-agent-secretary", "blue-agent", store),
                "sec-pat")

    def test_keeper_only_own_shared_copy(self):
        store = {("shared", "blue-director", "GITHUB_TOKEN"): "dir-pat"}
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "operator"}):
            self.assertEqual(self._seed(
                "GITHUB_TOKEN", "blue-director", "blue-director", store),
                "dir-pat")

    def test_other_secrets_keep_host_env_fallback(self):
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "host"}):
            self.assertEqual(self._seed(
                "GROQ_API_KEY", "blue-director", "blue-director", {}),
                "host")

    def test_own_role_identity_env_then_seed(self):
        self.assertEqual(agent_netaccess.own_role({
            "PKEEPER_IDENTITY": f"{G}/dev/blue-agent-secretary",
            "BLUE_CREDENTIALS_FILE": "/nonexistent",
        }), "blue-agent-secretary")
        self.assertIsNone(agent_netaccess.own_role(
            {"BLUE_CREDENTIALS_FILE": "/nonexistent"}))


class SeededFileResolution(unittest.TestCase):
    """The docker credentials layer — file → env → keeper on both
    vendored modules. A seeded credentials.json answers every lookup
    without an identity env, a reachable keeper, or network calls."""

    def setUp(self):
        import tempfile

        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.creds_path = os.path.join(
            self.dir.name, "credentials.json"
        )
        with open(self.creds_path, "w") as fh:
            json.dump(
                {
                    "identity": f"{G}/dev/blue-director",
                    "own_access_token": "seeded-own",
                    "peer_tokens": {
                        "blue-agent": "seeded-peer",
                        "blue-agent-secretary": "seeded-secpeer",
                    },
                    "secrets": {
                        "GITHUB_TOKEN": "seeded-token",
                        "DEVIN_API_KEY": "seeded-devin",
                    },
                },
                fh,
            )

    def env(self, **extra):
        return {
            "BLUE_CREDENTIALS_FILE": self.creds_path,
            # Deliberately NO identity envs — the file answers alone.
            "PKEEPER_SERVER_URL": "http://127.0.0.1:1",
            **extra,
        }

    def test_own_token_file_first(self):
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertEqual(keeper.own_token(), "seeded-own")
        self.assertEqual(
            agent_netaccess.own_token(self.env()), "seeded-own"
        )

    def test_own_token_env_fallback(self):
        with mock.patch.dict(
            os.environ, self.env(PKEEPER_ACCESS_TOKEN="env-own"),
            clear=True,
        ):
            self.assertEqual(keeper.own_token(), "seeded-own")
        self.assertEqual(
            agent_netaccess.own_token(
                self.env(PKEEPER_ACCESS_TOKEN="env-own")
            ),
            "seeded-own",
        )

    def test_peer_token_seeded(self):
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertEqual(
                keeper.peer_token("dev", "blue-agent"), "seeded-peer"
            )

    def test_peer_token_env_fallback(self):
        # A role the file doesn't carry falls through to
        # PKEEPER_TOKEN_<ROLE> (dashes → underscores, uppercased).
        with mock.patch.dict(
            os.environ,
            self.env(PKEEPER_TOKEN_BLUE_GITSERVER="env-git"),
            clear=True,
        ):
            self.assertEqual(
                keeper.peer_token("dev", "blue-gitserver"), "env-git"
            )

    def test_named_secret_file_first(self):
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertEqual(
                keeper.credential(
                    G, "dev", "blue-director", "GITHUB_TOKEN"
                ),
                "seeded-token",
            )
        self.assertEqual(
            agent_netaccess._credential(
                G, "dev", "blue-agent", "DEVIN_API_KEY", self.env()
            ),
            "seeded-devin",
        )

    def test_named_secret_env_second(self):
        with mock.patch.dict(
            os.environ,
            self.env(GROQ_API_KEY="env-groq"),
            clear=True,
        ):
            self.assertEqual(
                keeper.credential(
                    G, "dev", "blue-director", "GROQ_API_KEY"
                ),
                "env-groq",
            )

    def test_github_token_seeded_both_impls(self):
        # The director's frozen GITHUB_TOKEN exports identically from
        # both vendored modules (the shared seeded layer).
        with open(self.creds_path) as fh:
            doc = json.load(fh)
        doc["secrets"]["GITHUB_TOKEN"] = "seeded-gh"
        with open(self.creds_path, "w") as fh:
            json.dump(doc, fh)
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertEqual(
                keeper.export_secrets("GITHUB_TOKEN"),
                {"GITHUB_TOKEN": "seeded-gh"},
            )
        env = self.env()
        agent_netaccess.export_secrets("GITHUB_TOKEN", env=env)
        self.assertEqual(env["GITHUB_TOKEN"], "seeded-gh")

    def test_export_secrets_without_identity(self):
        # No PKEEPER_IDENTITY at all — the file still answers.
        with mock.patch.dict(os.environ, self.env(), clear=True):
            got = keeper.export_secrets("GITHUB_TOKEN")
            self.assertEqual(got["GITHUB_TOKEN"], "seeded-token")
            self.assertEqual(
                os.environ["GITHUB_TOKEN"], "seeded-token"
            )
        env = self.env()
        agent_netaccess.export_secrets(
            "DEVIN_API_KEY", env=env, shared_role="blue-agent"
        )
        self.assertEqual(env["DEVIN_API_KEY"], "seeded-devin")

    def test_verify_client_needs_identity(self):
        # No seeded identity_key and no env identity → None (the
        # caller falls back to local auth); human client logins are
        # never answered from the file.
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertIsNone(keeper.verify_client("myuser", "x"))

    def test_seed_helpers(self):
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertEqual(
                keeper.seeded_identity(),
                (G, "dev", "blue-director"),
            )

    def test_missing_file_is_empty(self):
        env = self.env(BLUE_CREDENTIALS_FILE="/nonexistent/seed.json")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(keeper.own_token())
            self.assertIsNone(keeper.seeded_identity())
        self.assertIsNone(agent_netaccess.own_token(env))



class LiveKeeper(BaseHTTPRequestHandler):
    """Records ``/clients/verify`` + ``/credentials`` calls; only the
    seeded identity key authenticates."""

    calls: list = []
    KEY = "k-seeded"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        bearer = self.headers.get("Authorization", "")[7:]
        LiveKeeper.calls.append((self.path, bearer, body))
        if bearer != self.KEY:
            return self._send(401, {"detail": "bad key"})
        if self.path == "/clients/verify":
            return self._send(
                200, {"ok": body.get("credential") == "live-h1"}
            )
        if body.get("name") == "GROQ_API_KEY":
            return self._send(200, {"value": "live-groq"})
        if body.get("name") is None:
            return self._send(200, {"value": "live-own"})
        self._send(404, {"detail": "not found"})

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class SeededIdentityKey(unittest.TestCase):
    """Docker injects no identity envs: the seeded ``identity`` +
    ``identity_key`` authenticate the live keeper fallback for entries
    the file doesn't cover."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), LiveKeeper)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        import tempfile

        LiveKeeper.calls = []
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "credentials.json")

    def env(self, doc, **extra):
        with open(self.path, "w") as fh:
            json.dump(doc, fh)
        return {"BLUE_CREDENTIALS_FILE": self.path,
                "PKEEPER_SERVER_URL": self.url, **extra}

    DOC = {"identity": f"{G}/dev/blue-director",
           "identity_key": "k-seeded"}

    def test_verify_client_live_with_seeded_key(self):
        with mock.patch.dict(os.environ, self.env(self.DOC), clear=True):
            self.assertIs(keeper.verify_client("e2e", "live-h1"), True)
            self.assertIs(keeper.verify_client("e2e", "wrong"), False)
        path, bearer, body = LiveKeeper.calls[0]
        self.assertEqual(path, "/clients/verify")
        self.assertEqual(bearer, "k-seeded")
        self.assertEqual(
            (body["group"], body["env"], body["role"], body["user"]),
            (G, "dev", "blue-director", "e2e"),
        )

    def test_seeded_key_wins_over_env_key(self):
        env = self.env(self.DOC, PKEEPER_IDENTITY_KEY="k-env")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(keeper.identity_key(), "k-seeded")
            self.assertIs(keeper.verify_client("e2e", "live-h1"), True)
        self.assertEqual(agent_netaccess.identity_key(env), "k-seeded")

    def test_env_key_without_seed(self):
        env = {"BLUE_CREDENTIALS_FILE": "/nonexistent",
               "PKEEPER_IDENTITY": f"{G}/dev/blue-director",
               "PKEEPER_IDENTITY_KEY": "k-seeded",
               "PKEEPER_SERVER_URL": self.url}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIs(keeper.verify_client("e2e", "live-h1"), True)

    def test_no_key_no_live_call(self):
        doc = {"identity": f"{G}/dev/blue-director"}
        with mock.patch.dict(os.environ, self.env(doc), clear=True):
            self.assertIsNone(keeper.verify_client("e2e", "live-h1"))
            self.assertIsNone(keeper.live_identity())
        self.assertEqual(LiveKeeper.calls, [])

    def test_credential_paths_use_seeded_key(self):
        with mock.patch.dict(os.environ, self.env(self.DOC), clear=True):
            self.assertEqual(keeper.own_token(), "live-own")
            self.assertEqual(
                keeper.export_secrets("GROQ_API_KEY"),
                {"GROQ_API_KEY": "live-groq"},
            )
        self.assertTrue(
            all(c[1] == "k-seeded" for c in LiveKeeper.calls)
        )

    def test_netaccess_secret_fetch_uses_seeded_key(self):
        doc = {"identity": f"{G}/dev/blue-agent-secretary",
               "identity_key": "k-seeded"}
        env = self.env(doc)
        agent_netaccess.export_secrets("GROQ_API_KEY", env=env)
        self.assertEqual(env["GROQ_API_KEY"], "live-groq")
        self.assertEqual(agent_netaccess.own_token(env), "live-own")
        path, bearer, body = LiveKeeper.calls[0]
        self.assertEqual((path, bearer), ("/credentials", "k-seeded"))
        self.assertEqual(body["role"], "blue-agent-secretary")


class BootAuthCheck(unittest.TestCase):
    """Loud startup warning when a service has no usable identity
    key."""

    def setUp(self):
        import tempfile

        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "credentials.json")

    def env(self, doc, **extra):
        with open(self.path, "w") as fh:
            json.dump(doc, fh)
        return {"BLUE_CREDENTIALS_FILE": self.path,
                "PKEEPER_SERVER_URL": "http://127.0.0.1:1", **extra}

    def _gate(self, doc, **extra):
        from bluedirector import auth

        with mock.patch.dict(os.environ, self.env(doc, **extra), clear=True):
            with self.assertLogs("bluedirector.auth", "INFO") as logs:
                kwargs = auth.gate_kwargs(env=os.environ)
                auth.log.info("sentinel")
        return kwargs, "\n".join(logs.output)

    def test_token_only_warns_loudly(self):
        kwargs, out = self._gate({"identity": f"{G}/dev/blue-director",
                                  "own_access_token": "svc"})
        self.assertIsNone(kwargs["verify"])
        self.assertIn("CLIENT AUTH UNAVAILABLE", out)

    def test_seeded_key_enables_verify_quietly(self):
        kwargs, out = self._gate({"identity": f"{G}/dev/blue-director",
                                  "own_access_token": "svc",
                                  "identity_key": "k"})
        self.assertIs(kwargs["verify"], keeper.verify_client)
        self.assertNotIn("UNAVAILABLE", out)

    def test_stray_client_verify_seed_enables_nothing(self):
        # A leftover client_verify key in an old seed is inert — only
        # the identity key enables verify.
        kwargs, out = self._gate({"identity": f"{G}/dev/blue-director",
                                  "own_access_token": "svc",
                                  "client_verify": {"u": "h2"}})
        self.assertIsNone(kwargs["verify"])
        self.assertIn("UNAVAILABLE", out)

    def test_no_auth_skips_check(self):
        kwargs, out = self._gate({}, BLUEDIRECTOR_NO_AUTH="1")
        self.assertIsNone(kwargs["verify"])
        self.assertNotIn("UNAVAILABLE", out)

    def test_sidecar_closed_gate_warns_in_docker(self):
        warn = agent_netaccess.boot_auth_warning
        self.assertIn("refused", warn(self.env(
            {"identity": f"{G}/dev/blue-agent-secretary"},
            BLUE_AGENT_DOCKER="1")))
        self.assertIsNone(warn(self.env(
            {"identity": f"{G}/dev/blue-agent-secretary",
             "identity_key": "k"}, BLUE_AGENT_DOCKER="1")))
        self.assertIsNone(warn(self.env(
            {"own_access_token": "t"}, BLUE_AGENT_DOCKER="1")))
        # Explicit open mode silences the check too.
        self.assertIsNone(warn(self.env(
            {"identity": f"{G}/dev/blue-agent-secretary"},
            BLUE_AGENT_DOCKER="1", BLUE_AGENT_NO_AUTH="1")))
        # Outside docker an open gate is the documented dev mode.
        self.assertIsNone(warn(self.env({})))


class WriteCredentialsIdentityKey(unittest.TestCase):
    """``bsec docker up`` seeds ``identity_key`` for director/secagent
    only, and omits it cleanly when the keeper doesn't answer."""

    def setUp(self):
        import tempfile

        from bsec import docker as bdocker

        self.d = bdocker
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def _write(self, ident_answer, **kw):
        from pathlib import Path

        d = self.d
        with mock.patch.object(d, "_keeper_available", return_value=True), \
                mock.patch.object(d, "_pk_credential", return_value="tok"), \
                mock.patch.object(d, "_pk_identity",
                                  return_value=ident_answer) as ident, \
                mock.patch.object(d, "warn") as warn:
            path = d._write_credentials(
                Path(self.dir.name), identity=f"{G}/dev/blue-director", **kw)
        with open(path) as fh:
            return json.load(fh), ident, warn

    def test_identity_key_seeded(self):
        doc, ident, _ = self._write("k-ident", identity_key=True)
        self.assertEqual(doc["identity_key"], "k-ident")
        ident.assert_called_once_with(G, "dev", "blue-director")
        self.assertEqual(os.stat(
            os.path.join(self.dir.name, "credentials.json")).st_mode & 0o777,
            0o600)

    def test_identity_key_unavailable_omitted_with_warning(self):
        doc, _, warn = self._write(None, identity_key=True)
        self.assertNotIn("identity_key", doc)
        self.assertTrue(warn.called)

    def test_workers_never_get_identity_key(self):
        doc, ident, _ = self._write("k-ident")
        self.assertNotIn("identity_key", doc)
        ident.assert_not_called()

    def test_director_seed_requests_it(self):
        from pathlib import Path

        key = Path(self.dir.name) / "key"
        key.write_text("k")
        with mock.patch.object(self.d, "_docker_dir",
                               return_value=Path(self.dir.name)), \
                mock.patch.object(self.d, "_write_credentials") as wc:
            self.d._director_seed("dev", key, {})
        self.assertIs(wc.call_args.kwargs["identity_key"], True)

    def test_secagent_seed_requests_it(self):
        import inspect

        # Full secagent seeding needs a managed-users config; the
        # compose tests mock it — pin the flag at the call site.
        self.assertIn(
            "identity_key=True", inspect.getsource(self.d._secagent_seed))

if __name__ == "__main__":
    unittest.main()
