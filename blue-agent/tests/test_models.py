"""Model selection + visibility: dispatch-time validation, effective
model on the journal header / status, the GET /models and
POST /sessions/{id}/model routes. Backend sessions are fakes and the
model list comes from the broker's ``model_lister`` seam."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from httpx import ASGITransport, AsyncClient

from blue_agent.api import create_app
from blue_agent.broker import (
    BlueBroker,
    InvalidModelError,
    SessionBusyError,
)
from blue_agent.journal import SessionIndex, journal_path

from test_broker import FakeSession

DEVIN_MODELS = {
    "models": [
        {"value": "swe-1", "name": "SWE 1"},
        {"value": "gpt-x", "name": "GPT X"},
    ],
    "default": "swe-1",
    "live_switch": True,
    "source": "acp",
}


class ModelFakeSession(FakeSession):
    """FakeSession that reports an effective model on its first send
    (like devin's session/new or claude's init) and switches models
    the way the real adapters do."""

    def __init__(self, *a, default_model="swe-1", live=True, **kw):
        super().__init__(*a, **kw)
        self.default_model = default_model
        self.live = live
        self.model_calls: list[str] = []

    async def send(self, text):
        row = self.store.get_session(self.sid) or {}
        self.store.set_effective_model(
            self.sid, row.get("model") or self.default_model
        )
        await super().send(text)

    async def set_model(self, model):
        if not self.live and self.status == "running":
            raise RuntimeError("session is busy")
        self.model_calls.append(model)
        self.store.set_model(self.sid, model)
        if self.live:
            self.store.set_effective_model(self.sid, model)
            return "live"
        return "reconnect"


def make_broker(tmp_path, *, lister=None, auto_finish=True):
    FakeSession.instances = []
    calls: list[tuple] = []

    async def default_lister(agent, agent_user, cwd):
        calls.append((agent, agent_user, cwd))
        if agent == "claude":
            return {
                "models": [{"value": "opus", "name": "Opus"},
                           {"value": "sonnet", "name": "Sonnet"}],
                "default": None,
                "live_switch": False,
                "accepts_prefix": "claude-",
            }
        return DEVIN_MODELS

    factories = {
        "devin": lambda blue_id, store, **kw: ModelFakeSession(
            blue_id, store, auto_finish=auto_finish,
            adapter=kw.get("event_adapter"),
        ),
        "claude": lambda blue_id, store, **kw: ModelFakeSession(
            blue_id, store, auto_finish=auto_finish,
            adapter=kw.get("event_adapter"),
            default_model="claude-opus-x", live=False,
        ),
    }
    broker = BlueBroker(
        index=SessionIndex(tmp_path / "state" / "index.json"),
        session_factories=factories,
        model_lister=lister or default_lister,
    )
    return broker, calls


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def header(tmp_path, agent, blue_id):
    path = journal_path(tmp_path, agent, blue_id)
    return json.loads(path.read_text().splitlines()[0])


def test_dispatch_without_model_records_resolved_default(tmp_path):
    broker, calls = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="go")
    )
    h = header(tmp_path, "devin", blue_id)
    # Nothing requested -> nothing pinned; the backend's default is
    # recorded as the effective model.
    assert h["model"] is None
    assert h["effective_model"] == "swe-1"
    # No model -> no validation probe.
    assert calls == []
    st = run(broker.status(blue_id))
    assert st["model"] == "swe-1"
    assert st["requested_model"] is None


def test_dispatch_with_valid_model_records_it(tmp_path):
    broker, calls = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="go", model="gpt-x"
        )
    )
    h = header(tmp_path, "devin", blue_id)
    assert h["model"] == "gpt-x"
    assert h["effective_model"] == "gpt-x"
    assert calls and calls[0][0] == "devin"
    assert run(broker.status(blue_id))["model"] == "gpt-x"
    # list_sessions headers carry it too (agent_sessions source).
    (row,) = run(broker.list_sessions(str(tmp_path)))
    assert row["effective_model"] == "gpt-x"


def test_dispatch_with_invalid_model_fails_listing_valid(tmp_path):
    broker, _ = make_broker(tmp_path)
    with pytest.raises(InvalidModelError) as ei:
        run(
            broker.create_session(
                cwd=str(tmp_path), agent="devin", prompt="go",
                model="nope",
            )
        )
    d = ei.value.details
    assert d["code"] == "invalid_model"
    assert d["valid"] == ["swe-1", "gpt-x"]
    assert "swe-1" in d["message"]
    # Nothing was created.
    assert FakeSession.instances == []
    assert not (tmp_path / ".blue_agent").exists()


def test_claude_accepts_full_model_ids(tmp_path):
    broker, _ = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="claude", prompt="go",
            model="claude-sonnet-9",
        )
    )
    assert header(tmp_path, "claude", blue_id)["model"] == "claude-sonnet-9"
    with pytest.raises(InvalidModelError):
        run(
            broker.create_session(
                cwd=str(tmp_path), agent="claude", prompt="go",
                model="gpt-x",
            )
        )


def test_unavailable_model_list_does_not_block(tmp_path):
    async def broken(agent, agent_user, cwd):
        raise RuntimeError("devin acp down")

    broker, _ = make_broker(tmp_path, lister=broken)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="go", model="any"
        )
    )
    assert header(tmp_path, "devin", blue_id)["model"] == "any"


def test_static_claude_models_without_seam(tmp_path):
    broker = BlueBroker(index=SessionIndex(tmp_path / "i.json"))
    rep = run(broker.models("claude"))
    values = [m["value"] for m in rep["models"]]
    assert values == ["opus", "sonnet", "haiku"]
    assert rep["live_switch"] is False
    assert rep["accepts_prefix"] == "claude-"


def test_set_model_live_and_reconnect(tmp_path):
    broker, _ = make_broker(tmp_path)
    devin = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="go")
    )
    out = run(broker.set_model(devin, "gpt-x"))
    assert out == {
        "blue_id": devin,
        "model": "gpt-x",
        "requested_model": "gpt-x",
        "applied": "live",
    }
    assert header(tmp_path, "devin", devin)["model"] == "gpt-x"

    claude = run(
        broker.create_session(cwd=str(tmp_path), agent="claude", prompt="go")
    )
    out = run(broker.set_model(claude, "sonnet"))
    assert out["applied"] == "reconnect"
    h = header(tmp_path, "claude", claude)
    # The old effective model is no longer true — cleared until the
    # backend reports again; status falls back to the request.
    assert h["model"] == "sonnet" and h["effective_model"] is None
    assert run(broker.status(claude))["model"] == "sonnet"

    with pytest.raises(InvalidModelError):
        run(broker.set_model(devin, "nope"))


def test_set_model_claude_busy(tmp_path):
    broker, _ = make_broker(tmp_path, auto_finish=False)
    claude = run(
        broker.create_session(cwd=str(tmp_path), agent="claude", prompt="go")
    )
    with pytest.raises(SessionBusyError):
        run(broker.set_model(claude, "sonnet"))


def test_api_models_and_set_model_routes(tmp_path):
    broker, _ = make_broker(tmp_path)
    app = create_app(broker)

    async def go():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.get("/models", params={"agent": "devin"})
            assert r.status_code == 200
            assert r.json()["default"] == "swe-1"

            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin",
                      "prompt": "go", "model": "bad"},
            )
            assert r.status_code == 400
            detail = r.json()["detail"]
            assert detail["code"] == "invalid_model"
            assert detail["valid"] == ["swe-1", "gpt-x"]

            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin",
                      "prompt": "go", "model": "gpt-x"},
            )
            assert r.status_code == 201, r.text
            blue_id = r.json()["blue_id"]
            r = await client.get(f"/sessions/{blue_id}")
            assert r.json()["model"] == "gpt-x"

            r = await client.post(
                f"/sessions/{blue_id}/model", json={"model": "swe-1"}
            )
            assert r.status_code == 200
            assert r.json()["applied"] == "live"
            r = await client.post(
                f"/sessions/{blue_id}/model", json={"model": "bad"}
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "invalid_model"

    run(go())
    run(broker.shutdown())
