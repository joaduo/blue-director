"""``/secrets`` broker routes — human-only writes into Port Keeper
under the ``agent.secrets`` config allowlist. Keeper calls are
mocked; the gate runs for real (client vs service principal)."""

import json
import os
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from bluedirector import keeper
from bluedirector.net_access import AuthGate
from bluedirector.routes import secrets as secrets_routes

G, ENV = "blue-secretary", "dev"
IDENT = f"{G}/{ENV}/blue-director"


def _verify(user: str, credential: str) -> bool:
    return user == "blue" and credential == "h1"


def make_client(**gate) -> TestClient:
    app = FastAPI()
    app.add_middleware(AuthGate, **gate)
    app.include_router(secrets_routes.router)
    return TestClient(app)


class SecretsRoutes(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = {
            "PKEEPER_IDENTITY": IDENT,
            "PKEEPER_IDENTITY_KEY": "ik-director",
            "BLUEDIRECTOR_HOME": self.home.name,
        }
        self._env = mock.patch.dict(os.environ, env, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        for var in ("PKEEPER_ACCESS_TOKEN",):
            os.environ.pop(var, None)
        # The config allowlist — name → target role shorthand.
        cfg = {"agent": {"secrets": [
            {"name": "GROQ_API_KEY", "target": "voice-server"},
            {"name": "DEVIN_API_KEY", "target": "blue-agent"},
            {"name": "OWN_KEY"},  # defaults to the director's role
        ]}}
        self._cfg = mock.patch.object(
            secrets_routes, "load_config", return_value=cfg
        )
        self._cfg.start()
        self.addCleanup(self._cfg.stop)
        self.client = make_client(verify=_verify, tokens=("svc",))

    def _audit_records(self):
        path = os.path.join(self.home.name, secrets_routes.AUDIT_FILE)
        try:
            with open(path) as fh:
                return [json.loads(l) for l in fh if l.strip()]
        except OSError:
            return []

    def test_list_secrets_names_and_status(self):
        names_of = {
            "voice-server": ["GROQ_API_KEY"],
            "blue-agent": [],
            "blue-director": ["OWN_KEY"],
        }
        with mock.patch.object(
            keeper, "secret_names",
            side_effect=lambda g, e, r: names_of[r],
        ) as names:
            r = self.client.get("/secrets", auth=("blue", "h1"))
        self.assertEqual(r.status_code, 200)
        by_name = {e["name"]: e for e in r.json()["secrets"]}
        self.assertEqual(by_name["GROQ_API_KEY"]["set"], True)
        self.assertEqual(
            by_name["GROQ_API_KEY"]["target"],
            f"{G}/{ENV}/voice-server",
        )
        self.assertEqual(by_name["DEVIN_API_KEY"]["set"], False)
        self.assertEqual(by_name["OWN_KEY"]["set"], True)
        # Bare shorthand resolves to the director's own role.
        self.assertEqual(
            by_name["OWN_KEY"]["target"], IDENT
        )
        self.assertTrue(names.called)

    def test_status_survives_keeper_failure(self):
        with mock.patch.object(
            keeper, "secret_names",
            side_effect=keeper.SecretWriteError(503, "down"),
        ):
            r = self.client.get("/secrets", auth=("blue", "h1"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(
            all(e["set"] is None for e in r.json()["secrets"])
        )

    def test_service_bearer_cannot_use_secrets_routes(self):
        """The write path is human-only — service tokens get 403."""
        for method in ("get", "put", "delete"):
            fn = getattr(self.client, method)
            args = ("/secrets",) if method == "get" else (
                "/secrets/K",
            )
            kwargs = {"headers": {"Authorization": "Bearer svc"}}
            if method == "put":
                kwargs["json"] = {"value": "v"}
            self.assertEqual(fn(*args, **kwargs).status_code, 403, method)

    def test_put_writes_through_allowlist(self):
        with mock.patch.object(
            keeper, "write_secret", return_value="created"
        ) as write:
            r = self.client.put(
                "/secrets/GROQ_API_KEY",
                json={"value": "gk-1"},
                auth=("blue", "h1"),
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["verb"], "created")
        write.assert_called_once_with(
            G, ENV, "voice-server", "GROQ_API_KEY", "gk-1", mode=None
        )
        # The audit records the human — never the value.
        (record,) = self._audit_records()
        self.assertEqual(record["user"], "blue")
        self.assertEqual(record["verb"], "created")
        self.assertEqual(record["name"], "GROQ_API_KEY")
        self.assertNotIn("gk-1", json.dumps(record))

    def test_put_rejects_names_outside_the_allowlist(self):
        r = self.client.put(
            "/secrets/ROOT_PASSWORD",
            json={"value": "x"},
            auth=("blue", "h1"),
        )
        self.assertEqual(r.status_code, 404)

    def test_put_maps_keeper_verdicts(self):
        with mock.patch.object(
            keeper, "write_secret",
            side_effect=keeper.SecretWriteError(409, "already exists"),
        ):
            r = self.client.put(
                "/secrets/GROQ_API_KEY",
                json={"value": "v", "mode": "create"},
                auth=("blue", "h1"),
            )
        self.assertEqual(r.status_code, 409)
        with mock.patch.object(
            keeper, "write_secret",
            side_effect=keeper.SecretWriteError(403, "denied"),
        ):
            r = self.client.put(
                "/secrets/GROQ_API_KEY",
                json={"value": "v"},
                auth=("blue", "h1"),
            )
        self.assertEqual(r.status_code, 403)
        with mock.patch.object(
            keeper, "write_secret",
            side_effect=keeper.SecretWriteError(503, "down"),
        ):
            r = self.client.put(
                "/secrets/GROQ_API_KEY",
                json={"value": "v"},
                auth=("blue", "h1"),
            )
        self.assertEqual(r.status_code, 502)

    def test_delete_secret(self):
        with mock.patch.object(keeper, "delete_secret") as delete:
            r = self.client.delete(
                "/secrets/GROQ_API_KEY", auth=("blue", "h1")
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["verb"], "deleted")
        delete.assert_called_once_with(
            G, ENV, "voice-server", "GROQ_API_KEY"
        )
        (record,) = self._audit_records()
        self.assertEqual(record["verb"], "deleted")

    def test_delete_missing_maps_404(self):
        with mock.patch.object(
            keeper, "delete_secret",
            side_effect=keeper.SecretWriteError(404, "not set"),
        ):
            r = self.client.delete(
                "/secrets/GROQ_API_KEY", auth=("blue", "h1")
            )
        self.assertEqual(r.status_code, 404)

    def test_own_role_write_refreshes_env(self):
        """A write targeting the director's own role refreshes its
        process env — file→env→keeper resolution sees it at once."""
        os.environ.pop("OWN_KEY", None)
        with mock.patch.object(
            keeper, "write_secret", return_value="created"
        ):
            r = self.client.put(
                "/secrets/OWN_KEY",
                json={"value": "fresh"},
                auth=("blue", "h1"),
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(os.environ.get("OWN_KEY"), "fresh")
        os.environ.pop("OWN_KEY", None)

    def test_open_mode_writes_as_anonymous(self):
        client = make_client(open=True)
        with mock.patch.object(
            keeper, "write_secret", return_value="created"
        ):
            r = client.put("/secrets/OWN_KEY", json={"value": "v"})
        self.assertEqual(r.status_code, 200)
        (record,) = self._audit_records()
        self.assertEqual(record["user"], "anonymous")


if __name__ == "__main__":
    unittest.main()
