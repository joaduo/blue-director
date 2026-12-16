"""AuthGate fail-closed semantics — no token ⇒ deny, explicit open ⇒
allow, a token resolved late ⇒ allow from then on."""

import asyncio

import httpx
import pytest
from blue_agent.netaccess import AuthGate, no_auth_requested
from fastapi import FastAPI


def _app(**gate) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/sessions")
    def sessions():
        return []

    app.add_middleware(AuthGate, **gate)
    return app


def _get(app, path, token=None):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://t"
        ) as c:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            return (await c.get(path, headers=headers)).status_code

    return asyncio.run(go())


def test_no_token_denies():
    app = _app(tokens=lambda: ("",))
    assert _get(app, "/sessions") == 401
    assert _get(app, "/sessions", token="anything") == 401
    # Public paths stay reachable.
    assert _get(app, "/health") == 200


def test_static_empty_tokens_deny():
    assert _get(_app(), "/sessions") == 401


def test_explicit_open_allows():
    app = _app(tokens=lambda: ("",), open=True)
    assert _get(app, "/sessions") == 200


def test_late_token_allows():
    box = {"token": None}
    app = _app(tokens=lambda: (box["token"] or "",))
    assert _get(app, "/sessions", token="tok") == 401
    box["token"] = "tok"
    assert _get(app, "/sessions", token="tok") == 200
    assert _get(app, "/sessions", token="wrong") == 401
    assert _get(app, "/sessions") == 401


@pytest.mark.parametrize(
    "value,expected",
    [("1", True), ("true", True), ("yes", True), ("", False), ("0", False)],
)
def test_no_auth_env(value, expected):
    assert no_auth_requested({"BLUE_AGENT_NO_AUTH": value}) is expected


def test_create_app_closed_without_flag(monkeypatch):
    monkeypatch.delenv("BLUE_AGENT_NO_AUTH", raising=False)
    monkeypatch.delenv("PKEEPER_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("PKEEPER_IDENTITY_KEY", raising=False)
    monkeypatch.setenv("BLUE_CREDENTIALS_FILE", "/nonexistent/creds.json")
    from blue_agent.api import create_app
    from blue_agent.broker import BlueBroker

    app = create_app(BlueBroker())
    assert _get(app, "/sessions") == 401
