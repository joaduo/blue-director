"""ACP protocol-version negotiation: initialize offers our max and
records whatever the agent answers — a v1 reply (or an outright
-32022 refusal retried at the floor) carries on as today."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devin_acp.acp import (
    ACP_MIN_PROTOCOL_VERSION,
    ACP_PROTOCOL_VERSION,
    AcpConnection,
    AcpError,
)


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def make_conn(*responses):
    """AcpConnection with `request` stubbed — each call shifts the next
    result (dict) or raises (AcpError). Returns (conn, sent frames)."""
    conn = AcpConnection("/opt/devin/bin/devin", "key")
    sent: list[tuple[str, dict]] = []
    queue = list(responses)

    async def fake_request(method, params=None):
        sent.append((method, params or {}))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    conn.request = fake_request
    return conn, sent


def test_initialize_offers_max_version():
    conn, sent = make_conn({"protocolVersion": 1})
    run(conn._initialize())
    method, params = sent[0]
    assert method == "initialize"
    assert params["protocolVersion"] == ACP_PROTOCOL_VERSION == 2
    assert params["clientCapabilities"] == {
        "_meta": {"cognition.ai/revert": True}
    }


def test_revert_capability_echo_is_recorded():
    conn, _ = make_conn(
        {"protocolVersion": 2,
         "agentCapabilities": {"_meta": {"cognition.ai/revert": True}}}
    )
    run(conn._initialize())
    assert conn.revert_supported is True


def test_revert_capability_defaults_off():
    conn, _ = make_conn({"protocolVersion": 2, "agentCapabilities": {}})
    run(conn._initialize())
    assert conn.revert_supported is False


def test_v1_reply_is_tolerated_and_recorded():
    conn, sent = make_conn({"protocolVersion": 1})
    run(conn._initialize())
    assert len(sent) == 1
    assert conn.protocol_version == 1


def test_v2_reply_is_recorded():
    conn, _ = make_conn({"protocolVersion": 2})
    run(conn._initialize())
    assert conn.protocol_version == 2


def test_unsupported_error_retries_at_floor():
    conn, sent = make_conn(
        AcpError(-32022, "unsupported protocol version"),
        {"protocolVersion": 1},
    )
    run(conn._initialize())
    assert [params["protocolVersion"] for _, params in sent] == [
        ACP_PROTOCOL_VERSION,
        ACP_MIN_PROTOCOL_VERSION,
    ]
    assert conn.protocol_version == 1


def test_other_initialize_errors_propagate():
    conn, _ = make_conn(AcpError(-32000, "boom"))
    with pytest.raises(AcpError) as ei:
        run(conn._initialize())
    assert ei.value.code == -32000
    assert conn.protocol_version is None


def test_missing_version_in_result_defaults_to_floor():
    conn, _ = make_conn({})
    run(conn._initialize())
    assert conn.protocol_version == ACP_MIN_PROTOCOL_VERSION
