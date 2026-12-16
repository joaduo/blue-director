"""Origin gate (bluedirector.net_access) — matching rules and the ASGI
middleware on HTTP and WebSocket.

Run: uv run python -m unittest tests.test_net_access -v
"""

import os
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from bluedirector.net_access import (
    AuthGate,
    OriginGate,
    env_list,
    origin_allowed,
)

ENV = "TEST_ALLOW_ORIGIN"


def make_client() -> TestClient:
    app = FastAPI()
    app.add_middleware(OriginGate, env_var=ENV)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.websocket("/events")
    async def events(ws: WebSocket):
        await ws.accept()
        await ws.send_json({"hello": True})
        await ws.close()

    return TestClient(app)


class OriginRules(unittest.TestCase):
    def test_no_origin_passes(self):
        self.assertTrue(origin_allowed(None, []))

    def test_loopback_always_passes(self):
        for o in (
            "http://localhost:5177",
            "http://127.0.0.1:8022",
            "http://[::1]:8022",
        ):
            self.assertTrue(origin_allowed(o, []), o)

    def test_exact_suffix_and_wildcard(self):
        allowed = ["100.64.0.1", ".ts.net", "box.lan"]
        self.assertTrue(origin_allowed("http://100.64.0.1:8022", allowed))
        self.assertTrue(origin_allowed("https://s.example.ts.net", allowed))
        self.assertTrue(origin_allowed("https://S.Example.TS.net:8443", allowed))
        self.assertTrue(origin_allowed("http://box.lan", allowed))
        self.assertFalse(origin_allowed("http://sub.box.lan", allowed))
        self.assertFalse(origin_allowed("https://ts.net.evil.example", allowed))
        self.assertFalse(origin_allowed("https://evil.example", allowed))
        self.assertTrue(origin_allowed("https://evil.example", ["*"]))

    def test_opaque_and_garbage_refused(self):
        self.assertFalse(origin_allowed("null", ["*"]))
        self.assertFalse(origin_allowed("", ["*"]))
        self.assertFalse(origin_allowed("http://[bad", ["*"]))

    def test_env_list(self):
        with mock.patch.dict(os.environ, {ENV: " A.example , ,b "}):
            self.assertEqual(env_list(ENV), ["a.example", "b"])
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(env_list(ENV), [])


class Gate(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {ENV: "s.example.ts.net"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = make_client()

    def test_http(self):
        get = self.client.get
        self.assertEqual(get("/health").status_code, 200)
        ok = {"Origin": "https://s.example.ts.net:8443"}
        self.assertEqual(get("/health", headers=ok).status_code, 200)
        bad = get("/health", headers={"Origin": "https://evil.example"})
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(bad.json(), {"detail": "origin not allowed"})

    def test_websocket(self):
        with self.client.websocket_connect("/events") as ws:
            self.assertEqual(ws.receive_json(), {"hello": True})
        ok = {"Origin": "https://s.example.ts.net"}
        with self.client.websocket_connect("/events", headers=ok) as ws:
            self.assertEqual(ws.receive_json(), {"hello": True})
        with self.assertRaises(WebSocketDisconnect):
            bad = {"Origin": "https://evil.example"}
            with self.client.websocket_connect("/events", headers=bad):
                pass


def make_auth_client(**kwargs) -> TestClient:
    app = FastAPI()
    app.add_middleware(AuthGate, **kwargs)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/protected")
    def protected():
        return {"ok": True}

    @app.websocket("/events")
    async def events(ws: WebSocket):
        await ws.accept()
        await ws.send_json({"hello": True})
        await ws.close()

    return TestClient(app)


def _verify(user: str, credential: str) -> bool:
    """Fake keeper verify — 'blue' with the H1 'h1' passes."""
    return user == "blue" and credential == "h1"


class Auth(unittest.TestCase):
    """AuthGate — Bearer for services, Basic/query for clients."""

    def test_closed_when_unconfigured(self):
        """No token, no verify, no explicit open ⇒ deny (fail closed);
        public paths still answer."""
        c = make_auth_client()
        self.assertEqual(c.get("/protected").status_code, 401)
        self.assertEqual(
            c.get(
                "/protected", headers={"Authorization": "Bearer x"}
            ).status_code,
            401,
        )
        self.assertEqual(c.get("/health").status_code, 200)
        with self.assertRaises(WebSocketDisconnect):
            with c.websocket_connect("/events"):
                pass

    def test_explicit_open(self):
        c = make_auth_client(open=True)
        self.assertEqual(c.get("/protected").status_code, 200)
        with c.websocket_connect("/events") as ws:
            self.assertEqual(ws.receive_json(), {"hello": True})

    def test_no_auth_env_builds_open_gate(self):
        from bluedirector import auth

        kwargs = auth.gate_kwargs(env={"BLUEDIRECTOR_NO_AUTH": "1"})
        self.assertTrue(kwargs["open"])
        c = make_auth_client(**kwargs)
        self.assertEqual(c.get("/protected").status_code, 200)

    def test_bearer(self):
        c = make_auth_client(tokens=("svc-token",))
        self.assertEqual(c.get("/protected").status_code, 401)
        self.assertEqual(
            c.get(
                "/protected",
                headers={"Authorization": "Bearer svc-token"},
            ).status_code,
            200,
        )
        # Health stays public.
        self.assertEqual(c.get("/health").status_code, 200)

    def test_basic(self):
        c = make_auth_client(verify=_verify)
        self.assertEqual(c.get("/protected").status_code, 401)
        ok = c.get("/protected", auth=("blue", "h1"))
        self.assertEqual(ok.status_code, 200)
        bad = c.get("/protected", auth=("blue", "nope"))
        self.assertEqual(bad.status_code, 401)

    def test_query_params(self):
        c = make_auth_client(verify=_verify)
        self.assertEqual(
            c.get("/protected?user=blue&password=h1").status_code, 200
        )
        self.assertEqual(
            c.get("/protected?user=blue&password=no").status_code, 401
        )

    def test_query_token(self):
        """``?token=<service-token>`` — the Bearer credential as a
        query param, for clients that can't set headers (browser
        WebSocket). It grants exactly what Bearer would — and only
        against configured tokens, never the client verify path."""
        c = make_auth_client(tokens=("svc",))
        self.assertEqual(
            c.get("/protected?token=svc").status_code, 200
        )
        self.assertEqual(
            c.get("/protected?token=wrong").status_code, 401
        )
        # No tokens configured → ?token= alone never authorizes.
        c2 = make_auth_client(verify=_verify)
        self.assertEqual(
            c2.get("/protected?token=svc").status_code, 401
        )

    def test_query_token_websocket(self):
        """The case it exists for: a browser ``new WebSocket(url)``
        that cannot send an Authorization header."""
        c = make_auth_client(tokens=("svc",))
        with c.websocket_connect("/events?token=svc") as ws:
            self.assertEqual(ws.receive_json(), {"hello": True})
        with self.assertRaises(WebSocketDisconnect):
            with c.websocket_connect("/events?token=wrong"):
                pass

    def test_no_verify_denies_clients(self):
        """Tokens without a verify path: clients simply can't get in —
        no implicit credential exists."""
        c = make_auth_client(tokens=("svc",))
        self.assertEqual(
            c.get("/protected?user=blue&password=h1").status_code, 401
        )

    def test_www_authenticate_only_on_navigation(self):
        c = make_auth_client(verify=_verify)
        # XHR-style request: 401 without WWW-Authenticate so browsers
        # don't pop their native Basic dialog (the web client shows
        # its own modal).
        xhr = c.get("/protected")
        self.assertEqual(xhr.status_code, 401)
        self.assertNotIn("www-authenticate", xhr.headers)
        # Document navigations keep the challenge.
        nav = c.get("/protected", headers={"Accept": "text/html"})
        self.assertEqual(nav.headers.get("www-authenticate"), 'Basic realm="blue"')
        nav2 = c.get(
            "/protected", headers={"Sec-Fetch-Mode": "navigate"}
        )
        self.assertEqual(
            nav2.headers.get("www-authenticate"), 'Basic realm="blue"'
        )

    def test_websocket_bearer_and_query(self):
        c = make_auth_client(tokens=("svc",), verify=_verify)
        with self.assertRaises(WebSocketDisconnect):
            with c.websocket_connect("/events"):
                pass
        ok = {"Authorization": "Bearer svc"}
        with c.websocket_connect("/events", headers=ok) as ws:
            self.assertEqual(ws.receive_json(), {"hello": True})
        with c.websocket_connect(
            "/events?user=blue&password=h1"
        ) as ws:
            self.assertEqual(ws.receive_json(), {"hello": True})

    def test_wrong_bearer_no_query_fallback(self):
        c = make_auth_client(tokens=("svc",), verify=_verify)
        self.assertEqual(
            c.get(
                "/protected?user=blue&password=h1",
                headers={"Authorization": "Bearer wrong"},
            ).status_code,
            401,
        )


class _VerifyKeeper(BaseHTTPRequestHandler):
    """Answers ``POST /clients/verify`` for Bearer ``k-seeded`` —
    'blue' with the H1 'h1' passes."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        import json

        body = json.loads(
            self.rfile.read(int(self.headers["Content-Length"]))
        )
        ok = (
            self.path == "/clients/verify"
            and self.headers.get("Authorization") == "Bearer k-seeded"
            and body.get("user") == "blue"
            and body.get("credential") == "h1"
        )
        data = json.dumps({"ok": ok}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class GateKwargsSeeded(unittest.TestCase):
    """`auth.gate_kwargs` — the seeded identity + identity_key enable
    the live ``/clients/verify`` path (docker containers)."""

    @classmethod
    def setUpClass(cls):
        import threading

        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), _VerifyKeeper
        )
        threading.Thread(
            target=cls.server.serve_forever, daemon=True
        ).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _env(self, creds: dict, **extra):
        import json
        import tempfile

        fh, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fh, "w") as f:
            json.dump(creds, f)
        self.addCleanup(os.unlink, path)
        return {
            "BLUE_CREDENTIALS_FILE": path,
            "PKEEPER_SERVER_URL": self.url,
            **extra,
        }

    def test_seeded_identity_key_enables_live_verify(self):
        from bluedirector import auth, keeper

        env = self._env(
            {
                "identity": "blue-secretary/dev/blue-director",
                "identity_key": "k-seeded",
                "own_access_token": "svc-seeded",
            }
        )
        with mock.patch.dict(os.environ, env, clear=True):
            kwargs = auth.gate_kwargs(env=os.environ)
            self.assertEqual(kwargs["tokens"], ("svc-seeded",))
            self.assertIs(kwargs["verify"], keeper.verify_client)
            # Bearer still enforced end-to-end.
            c = make_auth_client(**kwargs)
            self.assertEqual(c.get("/protected").status_code, 401)
            self.assertEqual(
                c.get(
                    "/protected",
                    headers={"Authorization": "Bearer svc-seeded"},
                ).status_code,
                200,
            )
            # The live keeper admits the client cred — the client
            # presents its H1 as the Basic password.
            self.assertEqual(
                c.get("/protected", auth=("blue", "h1")).status_code, 200
            )
            self.assertEqual(
                c.get("/protected", auth=("blue", "no")).status_code,
                401,
            )

    def test_seeded_map_alone_enables_nothing(self):
        # A leftover client_verify key in an old seed is inert.
        from bluedirector import auth

        env = self._env(
            {
                "own_access_token": "svc-seeded",
                "client_verify": {"blue": "h2"},
            }
        )
        with mock.patch.dict(os.environ, env, clear=True):
            kwargs = auth.gate_kwargs(env=os.environ)
            self.assertEqual(kwargs["tokens"], ("svc-seeded",))
            self.assertIsNone(kwargs["verify"])

    def test_no_seeds_no_identity_still_refuses(self):
        from bluedirector import auth

        env = self._env({})
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError):
                auth.gate_kwargs(env=os.environ)


if __name__ == "__main__":
    unittest.main()
