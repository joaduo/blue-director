#!/usr/bin/env python3
"""Wire-level and policy checks for the Blue SMS Client.

Two layers:

- Wire tests spin the real app socket on an ephemeral port with a
  throwaway config and drive it with a fake gateway-app TCP client:
  config push, inbound logging, echo gating (no director configured),
  ack/ping handling.
- Policy tests inject a FakeBus and feed `on_bus_event`/`on_sms_in`
  directly: last-non-quiet filtering, `v=all` verbosity, `__IMPORTANT__`
  notifications, `__hdr` parse/strip/apply, coupled/decoupled pinning,
  outbound queue drain.

Run: python -m unittest discover -s tests   (from blue-sms/client/)
"""

import base64
import json
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import client  # noqa: E402

SENDER = "+5491155551234"
OTHER = "+541155559999"
REF = "2026-12-06#001"


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def unb64(payload: str) -> str:
    return base64.b64decode(payload).decode("utf-8")


def send_msg(sock: socket.socket, obj: dict):
    sock.sendall((json.dumps(obj) + "\n").encode())


def read_msg(sock_file):
    line = sock_file.readline()
    assert line, "expected a JSON line, got EOF"
    return json.loads(line)


def wait_for(predicate, timeout=6.0, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def expect_quiet(sock: socket.socket, timeout=1.0):
    """Assert the client sends nothing on the wire for `timeout` seconds."""
    sock.settimeout(timeout)
    try:
        data = sock.recv(4096)
    except socket.timeout:
        return
    raise AssertionError(f"unexpected data on the wire: {data!r}")


def write_config(path: Path, *, inbound=("*",), outbound=(), routes=None,
                 director_url="", idle=None):
    lines = [
        "listen_port: 0",
        "inbound_senders:",
        *[f'  - "{p}"' for p in inbound],
    ]
    if outbound:
        lines.append("outbound_senders:")
        lines += [f'  - "{p}"' for p in outbound]
    else:
        lines.append("outbound_senders: []")
    if idle is not None:
        lines.append(f"session_idle_s: {idle}")
    if routes:
        lines.append("sim_routes:")
        lines += [f'  "{k}": "{v}"' for k, v in routes.items()]
    if director_url:
        lines.append("director:")
        lines.append(f'  url: "{director_url}"')
    lines.append("codec: {type: identity}")
    path.write_text("\n".join(lines) + "\n")
    # Bump mtime past the poll resolution so the watcher always reloads.
    time.sleep(0.02)


class FakeBus:
    """Drops the transport: `send` captures what the client would put
    on the director socket; events are fed via `svc.on_bus_event`."""

    def __init__(self):
        self.sent = []
        self.started = False
        self.kicks = 0

    @property
    def connected(self):
        return True

    def start(self):
        self.started = True

    def stop(self):
        pass

    def kick(self):
        self.kicks += 1

    def send(self, obj):
        self.sent.append(obj)
        return True

    # -- convenience for assertions
    def of_type(self, kind):
        return [m for m in self.sent if m.get("type") == kind]


class FakeApp:
    """App-side conn without a socket: captures outgoing frames."""

    def __init__(self):
        self.sent = []
        self.alive = True

    def send(self, obj):
        self.sent.append(obj)
        return True

    def close(self):
        self.alive = False

    def sms_payloads(self):
        return [
            unb64(m["payload_b64"])
            for m in self.sent if m.get("type") == "sms_out"
        ]


def sms_in(sender, text, sim=None, ts=1733000000000):
    msg = {
        "type": "sms_in", "from": sender,
        "payload_b64": b64(text), "ts": ts,
    }
    if sim is not None:
        msg["sim"] = sim
    return msg


# ================================================================ wire tests


class WireTest(unittest.TestCase):
    """The TCP app socket end to end — echo mode (no director.url)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        write_config(self.config_path, outbound=[SENDER])

        cfg = client.Config(str(self.config_path))
        self.bus = FakeBus()
        self.svc = client.SmsClient(cfg, bus=self.bus)
        self.port = self._free_port()
        self.thread = threading.Thread(
            target=self.svc.run, args=(self.port,), daemon=True
        )
        self.thread.start()
        self.assertTrue(self.svc.ready.wait(5), "listener did not come up")

        self.logs = []
        handler = logging.Handler()
        handler.emit = lambda record: self.logs.append(record.getMessage())
        logging.getLogger("blue-sms-client").addHandler(handler)
        logging.getLogger("blue-sms-client").setLevel(logging.INFO)
        self._handler = handler

    def tearDown(self):
        logging.getLogger("blue-sms-client").removeHandler(self._handler)
        self.tmp.cleanup()

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def rewrite(self, **kw):
        write_config(self.config_path, **kw)

    def connect(self):
        """Returns (sock, buffered reader); consumes nothing."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.settimeout(5)
        f = sock.makefile("r")
        return sock, f

    def test_config_pushed_on_connect(self):
        sock, f = self.connect()
        msg = read_msg(f)
        self.assertEqual(msg["type"], "config")
        # The pushed allowlist is the union: observe list + client list.
        self.assertEqual(msg["allowlist"], ["*", SENDER])
        sock.close()

    def http_probe(self, request_line: bytes) -> bytes:
        """One launcher-style HTTP probe against the app listener."""
        sock = socket.create_connection(("127.0.0.1", self.port),
                                        timeout=5)
        sock.settimeout(5)
        sock.sendall(request_line + b"\r\nHost: 127.0.0.1\r\n\r\n")
        data = sock.recv(4096)
        sock.close()
        return data

    def test_health_probe_answers_http(self):
        resp = self.http_probe(b"GET /health HTTP/1.1")
        self.assertTrue(resp.startswith(b"HTTP/1.1 200 OK"), resp)
        self.assertIn(b'{"status":"ok"}', resp)
        # The probe is never registered as an app connection (no
        # config push, no drain).
        self.assertEqual(self.svc._apps, [])
        # Probe traffic stays out of the INFO log.
        self.assertFalse(any("app connected" in m or "bad JSON" in m
                             for m in self.logs), self.logs)

    def test_bare_tcp_probe_is_silent(self):
        # A connect+close with no bytes (the launcher's port_open
        # check) never registers as an app and logs nothing.
        sock = socket.create_connection(("127.0.0.1", self.port),
                                        timeout=5)
        sock.close()
        time.sleep(0.5)  # let the serve thread see the EOF
        self.assertEqual(self.svc._apps, [])
        self.assertFalse(any("app connected" in m or "disconnected" in m
                             for m in self.logs), self.logs)

    def test_probe_404_and_405(self):
        self.assertTrue(self.http_probe(b"GET /nope HTTP/1.1")
                        .startswith(b"HTTP/1.1 404"))
        self.assertTrue(self.http_probe(b"POST /health HTTP/1.1")
                        .startswith(b"HTTP/1.1 405"))

    def test_app_protocol_intact_after_probes(self):
        # Probes and app frames coexist on the same listener.
        self.http_probe(b"GET /health HTTP/1.1")
        sock, f = self.connect()
        self.assertEqual(read_msg(f)["type"], "config")
        send_msg(sock, {"type": "hello", "app": "test"})
        send_msg(sock, {"type": "ping"})
        self.assertEqual(read_msg(f)["type"], "pong")
        sock.close()

    def test_sms_in_allowlisted_gets_echo(self):
        sock, f = self.connect()
        read_msg(f)  # config
        send_msg(sock, sms_in(SENDER, "hola"))
        echo = read_msg(f)
        self.assertEqual(echo["type"], "sms_out")
        self.assertEqual(echo["to"], SENDER)
        self.assertEqual(unb64(echo["payload_b64"]), "Echo: hola")
        wait_for(
            lambda: any("echoed sms_out" in m for m in self.logs),
            what="echo log line",
        )
        sock.close()

    def test_echo_sms_out_carries_an_id(self):
        # Echo-mode sends get a correlated outbound id like any other —
        # its terminal status resolves as a known delivery.
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(SENDER, "hola"))
        echo = read_msg(f)
        self.assertTrue(echo["id"].startswith("out"))
        send_msg(sock, {"type": "ack", "id": echo["id"], "to": SENDER,
                        "ok": True, "state": "sent", "attempt": 1,
                        "max_attempts": 4})
        wait_for(
            lambda: any("sent on attempt" in m for m in self.logs),
            what="sent status log line",
        )
        sock.close()

    def test_echo_strips_control_header(self):
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(SENDER, "__hdr v=all\nhola"))
        echo = read_msg(f)
        self.assertEqual(unb64(echo["payload_b64"]), "Echo: hola")
        sock.close()

    def test_sim_tag_logged_routed_and_echoed(self):
        self.rewrite(outbound=[SENDER], routes={2: "dev"})
        wait_for(
            lambda: self.svc.config.sim_routes == {"2": "dev"},
            what="config reload",
        )
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(SENDER, "dual", sim=2, ts=1))
        echo = read_msg(f)
        self.assertEqual(echo["type"], "sms_out")
        self.assertEqual(echo["sim"], 2)  # reply leaves by the same SIM
        wait_for(
            lambda: any("sim=2 route=dev" in m for m in self.logs),
            what="sim route log line",
        )
        sock.close()

    def test_sms_in_without_sim_logs_none(self):
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(OTHER, "plain", ts=1))
        wait_for(
            lambda: any("sim=None route=None" in m for m in self.logs),
            what="no-sim log line",
        )
        sock.close()

    def test_observed_only_sender_gets_no_echo(self):
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(OTHER, "spam", ts=1))
        # OTHER matches inbound_senders ("*") so it is logged for
        # visibility, but it is not a client — nothing comes back.
        wait_for(
            lambda: any("sms_in from='%s'" % OTHER in m for m in self.logs),
            what="inbound log line",
        )
        wait_for(
            lambda: any("observed only" in m for m in self.logs),
            what="observed-only log line",
        )
        expect_quiet(sock)
        sock.close()

    def test_default_empty_outbound_echoes_nobody(self):
        self.rewrite(outbound=[])
        wait_for(lambda: self.svc.config.outbound_senders == [],
                 what="config reload")
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(SENDER, "ping?", ts=1))
        wait_for(
            lambda: any("observed only" in m for m in self.logs),
            what="observed-only log line",
        )
        expect_quiet(sock)
        sock.close()

    def test_sender_in_neither_list_is_ignored(self):
        self.rewrite(inbound=[SENDER], outbound=[SENDER])
        wait_for(
            lambda: self.svc.config.inbound_senders == [SENDER],
            what="config reload",
        )
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, sms_in(OTHER, "ignored", ts=1))
        wait_for(
            lambda: any("in neither sender list" in m for m in self.logs),
            what="ignored log line",
        )
        expect_quiet(sock)
        sock.close()

    def test_config_change_repush(self):
        sock, f = self.connect()
        read_msg(f)
        self.rewrite(inbound=[SENDER], outbound=[SENDER])
        msg = read_msg(f)
        self.assertEqual(msg["type"], "config")
        self.assertEqual(msg["allowlist"], [SENDER])
        sock.close()

    def test_outbound_change_repush(self):
        sock, f = self.connect()
        read_msg(f)
        self.rewrite(inbound=[SENDER], outbound=[OTHER])
        msg = read_msg(f)
        self.assertEqual(msg["type"], "config")
        # Union again: the observe list plus the client list.
        self.assertEqual(msg["allowlist"], [SENDER, OTHER])
        sock.close()

    def test_ping_pong(self):
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, {"type": "ping"})
        self.assertEqual(read_msg(f)["type"], "pong")
        sock.close()

    def test_ack_logged(self):
        sock, f = self.connect()
        read_msg(f)
        send_msg(sock, {"type": "ack", "to": SENDER, "ok": True})
        wait_for(
            lambda: any("sms_out delivered" in m for m in self.logs),
            what="ack log line",
        )
        sock.close()


class BusWireTest(unittest.TestCase):
    """Real app socket + fake bus: the SMS → prompt → sms_out loop."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        write_config(self.config_path, outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        cfg = client.Config(str(self.config_path))
        self.bus = FakeBus()
        self.svc = client.SmsClient(cfg, bus=self.bus)
        self.svc.on_bus_hello({"type": "hello_ack", "ref": REF})
        self.port = WireTest._free_port()
        threading.Thread(
            target=self.svc.run, args=(self.port,), daemon=True
        ).start()
        self.assertTrue(self.svc.ready.wait(5), "listener did not come up")

    def tearDown(self):
        self.tmp.cleanup()

    def test_sms_in_becomes_bus_prompt(self):
        sock, f = self._connect()
        read_msg(f)
        send_msg(sock, sms_in(SENDER, "hola"))
        wait_for(lambda: self.bus.of_type("prompt"), what="bus prompt")
        prompt = self.bus.of_type("prompt")[0]
        self.assertEqual(prompt["text"], "hola")
        self.assertEqual(prompt["conversation"], REF)
        sock.close()

    def test_turn_reply_comes_back_as_sms(self):
        sock, f = self._connect()
        read_msg(f)
        send_msg(sock, sms_in(SENDER, "hola"))
        wait_for(lambda: self.bus.of_type("prompt"), what="bus prompt")
        tid = self.bus.of_type("prompt")[0]["turn_id"]
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": tid, "ref": REF,
            "source_kind": "user", "text": "respuesta", "n": 0,
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": tid, "ref": REF,
            "source_kind": "user", "interrupted": False,
        })
        out = read_msg(f)
        self.assertEqual(out["type"], "sms_out")
        self.assertEqual(out["to"], SENDER)
        self.assertEqual(unb64(out["payload_b64"]), "respuesta")
        sock.close()

    def _connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.settimeout(5)
        return sock, sock.makefile("r")


# ================================================================ policy tests


class PolicyTest(unittest.TestCase):
    """Fake bus + fake app — the crossing policy, no sockets."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        write_config(self.config_path, outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        cfg = client.Config(str(self.config_path))
        self.bus = FakeBus()
        self.svc = client.SmsClient(cfg, bus=self.bus)
        self.app = FakeApp()
        self.svc._apps.append(self.app)
        self.svc.on_bus_hello({"type": "hello_ack", "ref": REF})

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def prompt_in(self, text, sender=SENDER):
        self.svc.on_sms_in(self.app, sms_in(sender, text))
        prompts = self.bus.of_type("prompt")
        self.assertTrue(prompts, "expected a bus prompt")
        return prompts[-1]["turn_id"]

    def feed(self, turn_id, *events):
        for ev in events:
            ev.setdefault("type", "agent_message")
            ev.setdefault("turn_id", turn_id)
            ev.setdefault("ref", REF)
            ev.setdefault("source_kind", "user")
            self.svc.on_bus_event(ev)
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": turn_id, "ref": REF,
            "source_kind": "user", "interrupted": False,
        })

    # -- inbound -----------------------------------------------------------

    def test_sms_in_submits_prompt_on_tracked_ref(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        prompt = self.bus.of_type("prompt")[0]
        self.assertEqual(prompt["text"], "hola")
        self.assertEqual(prompt["conversation"], REF)
        self.assertTrue(prompt["turn_id"].startswith("sms"))

    def test_header_stripped_before_prompt(self):
        self.svc.on_sms_in(
            self.app, sms_in(SENDER, "__hdr v=all mode=dec\nque hora es"))
        prompt = self.bus.of_type("prompt")[0]
        self.assertEqual(prompt["text"], "que hora es")

    def test_header_only_message_submits_nothing(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "__hdr v=all"))
        self.assertEqual(self.bus.of_type("prompt"), [])

    def test_sender_in_neither_list_is_ignored(self):
        write_config(self.config_path, inbound=[OTHER], outbound=[OTHER],
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        self.svc.on_sms_in(self.app, sms_in(SENDER, "spam"))
        self.assertEqual(self.bus.sent, [])

    def test_observed_only_sender_submits_no_prompt(self):
        # OTHER matches inbound "*" — logged for visibility — but it is
        # not a client: no prompt, no session.
        self.svc.on_sms_in(self.app, sms_in(OTHER, "spam"))
        self.assertEqual(self.bus.of_type("prompt"), [])
        self.assertIsNone(self.svc._session)

    def test_non_client_header_fields_are_not_applied(self):
        # `__hdr` from an observed-only sender changes nothing.
        self.svc.on_sms_in(self.app, sms_in(OTHER, "__hdr mode=dec\nhola"))
        self.assertEqual(self.bus.sent, [])
        self.assertIsNone(self.svc.pinned_ref)
        self.assertIsNone(self.svc._session)

    def test_client_outside_inbound_list_is_served(self):
        # The app allowlist is the union, so a client that is not
        # inbound-listed still reaches us and is served.
        write_config(self.config_path, inbound=[OTHER], outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.assertTrue(self.bus.of_type("prompt"))
        self.assertEqual(self.svc._session["number"], SENDER)

    # -- outbound: turn filtering -------------------------------------------

    def test_last_nonquiet_message_only(self):
        tid = self.prompt_in("hola")
        self.feed(tid,
                  {"text": "primera", "n": 0},
                  {"text": "nota interna", "n": 1, "quiet": True},
                  {"text": "ultima", "n": 2})
        self.assertEqual(self.app.sms_payloads(), ["ultima"])

    def test_quiet_never_crosses(self):
        tid = self.prompt_in("hola")
        self.feed(tid, {"text": "nota interna", "n": 0, "quiet": True})
        self.assertEqual(self.app.sms_payloads(), [])

    def test_verbosity_all_sends_every_nonquiet(self):
        tid = self.prompt_in("__hdr v=all\nhola")
        self.feed(tid,
                  {"text": "uno", "n": 0},
                  {"text": "oculta", "n": 1, "quiet": True},
                  {"text": "dos", "n": 2})
        self.assertEqual(self.app.sms_payloads(), ["uno", "dos"])

    def test_turn_in_other_conversation_ignored(self):
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": "x1", "ref": "2026-12-05#009",
            "source_kind": "user", "text": "lejana", "n": 0,
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": "x1", "ref": "2026-12-05#009",
            "source_kind": "user",
        })
        self.assertEqual(self.app.sms_payloads(), [])

    def test_turn_end_error_reaches_phone(self):
        tid = self.prompt_in("hola")
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": tid, "ref": REF,
            "source_kind": "user", "interrupted": True,
            "error": "unknown_conversation",
        })
        self.assertEqual(self.app.sms_payloads(),
                         ["Error: unknown_conversation"])

    def test_sender_not_in_outbound_gets_no_reply(self):
        write_config(self.config_path, outbound=[OTHER],
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        # SENDER is observed (inbound "*") but not a client: the SMS
        # is logged, never served — nothing to reply to.
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.assertEqual(self.bus.of_type("prompt"), [])
        self.assertIsNone(self.svc._session)

    def test_reply_follows_the_prompting_sender(self):
        write_config(self.config_path, outbound=[SENDER, OTHER],
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        tid = self.prompt_in("hola", sender=OTHER)
        # OTHER prompted — the reply goes to OTHER, not to SENDER.
        self.feed(tid, {"text": "r", "n": 0})
        dests = [m["to"] for m in self.app.sent
                 if m.get("type") == "sms_out"]
        self.assertEqual(dests, [OTHER])

    def test_merged_turn_replies_to_original_sender(self):
        tid = self.prompt_in("hola")
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": tid, "ref": REF,
            "source_kind": "user", "merged": True, "merged_into": "batch1",
        })
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": "batch1", "ref": REF,
            "source_kind": "user", "text": "respuesta", "n": 0,
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": "batch1", "ref": REF,
            "source_kind": "user",
        })
        self.assertEqual(self.app.sms_payloads(), ["respuesta"])

    # -- notifications --------------------------------------------------------

    def test_automation_unmarked_does_not_cross(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))  # last_sender
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": "auto1", "ref": REF,
            "source_kind": "automation", "text": "chatter", "n": 0,
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": "auto1", "ref": REF,
            "source_kind": "automation",
        })
        self.assertEqual(self.app.sms_payloads(), [])

    def test_automation_important_crosses_stripped(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": "auto2", "ref": REF,
            "source_kind": "automation", "n": 0,
            "text": "__IMPORTANT__ your dispatch finished",
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": "auto2", "ref": REF,
            "source_kind": "automation",
        })
        self.assertEqual(self.app.sms_payloads(), ["your dispatch finished"])

    def test_important_token_stripped_on_user_turns_too(self):
        tid = self.prompt_in("hola")
        self.feed(tid, {"text": "__IMPORTANT__ mira esto", "n": 0})
        self.assertEqual(self.app.sms_payloads(), ["mira esto"])

    # -- coupled / decoupled ---------------------------------------------------

    def test_mode_dec_pins_and_stops_following(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "__hdr mode=dec\nhola"))
        focus = self.bus.of_type("focus")
        self.assertEqual(focus[-1]["conversation"], REF)
        self.svc.on_bus_event({
            "type": "conversation_changed", "ref": "2026-12-07#002",
        })
        self.assertEqual(self.svc.tracked_ref(), REF)

    def test_mode_cpl_releases_the_pin(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "__hdr mode=dec\nhola"))
        self.svc.on_sms_in(self.app, sms_in(SENDER, "__hdr mode=cpl\nhola"))
        focus = self.bus.of_type("focus")[-1]
        self.assertIsNone(focus["conversation"])
        self.svc.on_bus_event({
            "type": "conversation_changed", "ref": "2026-12-07#002",
        })
        self.assertEqual(self.svc.tracked_ref(), "2026-12-07#002")

    def test_ref_field_pins_named_conversation(self):
        self.svc.on_sms_in(
            self.app, sms_in(SENDER, "__hdr ref=2026-12-05#003\nhola"))
        focus = self.bus.of_type("focus")[-1]
        self.assertEqual(focus["conversation"], "2026-12-05#003")

    def test_focus_refused_reverts_to_coupled(self):
        self.svc.on_sms_in(
            self.app, sms_in(SENDER, "__hdr ref=nope#000\nhola"))
        self.svc.on_bus_event({
            "type": "focus_refused", "client_id": "sms-client",
            "conversation": "nope#000", "reason": "unknown_conversation",
        })
        self.assertIsNone(self.svc.pinned_ref)
        self.assertEqual(self.svc.tracked_ref(), REF)

    def test_prompt_follows_decoupled_ref(self):
        self.svc.on_sms_in(
            self.app, sms_in(SENDER, "__hdr ref=2026-12-05#003\nhola"))
        prompt = self.bus.of_type("prompt")[-1]
        self.assertEqual(prompt["conversation"], "2026-12-05#003")

    # -- music mode ----------------------------------------------------------

    def test_music_mode_sends_header_only_sms(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))  # last_sender
        self.svc.on_bus_event({"type": "music_mode", "action": "enter"})
        self.assertEqual(self.app.sms_payloads(), ["__hdr mus=on"])
        self.svc.on_bus_event({"type": "music_mode", "action": "interrupt"})
        self.assertEqual(self.app.sms_payloads()[-1], "__hdr mus=off")

    def test_music_mode_without_user_is_dropped(self):
        self.svc.on_bus_event({"type": "music_mode", "action": "enter"})
        self.assertEqual(self.app.sms_payloads(), [])

    # -- outbound queue --------------------------------------------------------

    def test_outbound_queues_while_no_app_and_drains(self):
        self.svc._apps.clear()
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        tid = self.bus.of_type("prompt")[0]["turn_id"]
        self.feed(tid, {"text": "respuesta", "n": 0})
        self.assertEqual(self.app.sms_payloads(), [])
        self.assertEqual(len(self.svc._pending_out), 1)
        self.svc._apps.append(self.app)
        self.svc._drain_pending(self.app)
        self.assertEqual(self.app.sms_payloads(), ["respuesta"])
        self.assertEqual(len(self.svc._pending_out), 0)

    def test_prompt_queues_in_bus_outbox_when_down(self):
        class DownBus(FakeBus):
            @property
            def connected(self):
                return False

            def send(self, obj):
                self.sent.append(obj)
                return False

        self.svc.bus = DownBus()
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.assertEqual(self.svc.bus.of_type("prompt")[0]["text"], "hola")


class DeliveryTest(unittest.TestCase):
    """The id-correlated `ack` lifecycle: `retrying`/`sent` are log
    lines only, a final `failed` becomes one automated `system_note`
    — and a reply to that note can never loop a second report."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        write_config(self.config_path, outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        cfg = client.Config(str(self.config_path))
        self.bus = FakeBus()
        self.svc = client.SmsClient(cfg, bus=self.bus)
        self.app = FakeApp()
        self.svc._apps.append(self.app)
        self.svc.on_bus_hello({"type": "hello_ack", "ref": REF})
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))  # session
        self.bus.sent.clear()  # the prompt is not interesting here
        self.logs = []
        handler = logging.Handler()
        handler.emit = lambda record: self.logs.append(record.getMessage())
        logging.getLogger("blue-sms-client").addHandler(handler)
        logging.getLogger("blue-sms-client").setLevel(logging.INFO)
        self._handler = handler

    def tearDown(self):
        logging.getLogger("blue-sms-client").removeHandler(self._handler)
        self.tmp.cleanup()

    def last_out(self):
        return [
            m for m in self.app.sent if m.get("type") == "sms_out"
        ][-1]

    def ack(self, oid, **fields):
        self.svc.handle(self.app, {"type": "ack", "id": oid, **fields})

    # -- ids ---------------------------------------------------------------

    def test_every_sms_out_carries_a_unique_id(self):
        self.svc._send_sms(SENDER, "one")
        self.svc._send_sms(SENDER, "two")
        self.svc._notify(fields={"mus": "on"})  # header-only send too
        ids = [m["id"] for m in self.app.sent
               if m.get("type") == "sms_out"]
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)
        self.assertTrue(all(i.startswith("out") for i in ids))

    def test_queued_sms_out_carries_an_id(self):
        self.svc._apps.clear()
        self.svc._send_sms(SENDER, "queued")
        self.assertTrue(
            self.svc._pending_out[0]["id"].startswith("out"))

    # -- status handling -----------------------------------------------------

    def test_legacy_ack_without_id_is_harmless(self):
        self.svc.handle(self.app,
                        {"type": "ack", "to": SENDER, "ok": True})
        self.assertTrue(
            any("sms_out delivered" in m for m in self.logs))
        self.assertEqual(self.bus.of_type("system_note"), [])

    def test_retrying_is_logged_only(self):
        self.svc._send_sms(SENDER, "hola")
        oid = self.last_out()["id"]
        self.ack(oid, to=SENDER, ok=False, state="retrying", attempt=1,
                 max_attempts=4, retry_in_s=30, error="radio_off",
                 error_code=4)
        self.assertTrue(any("retrying in 30s" in m for m in self.logs),
                        self.logs)
        self.assertEqual(self.bus.of_type("system_note"), [])
        # The delivery stays pending for the terminal status.
        self.assertIn(oid, self.svc._pending_deliveries)

    def test_sent_after_retries_is_logged_only(self):
        self.svc._send_sms(SENDER, "hola")
        oid = self.last_out()["id"]
        self.ack(oid, to=SENDER, ok=False, state="retrying", attempt=1,
                 max_attempts=4, retry_in_s=30, error="radio_off")
        self.ack(oid, to=SENDER, ok=True, state="sent", attempt=2,
                 max_attempts=4)
        self.assertTrue(any("sent on attempt 2/4" in m
                            for m in self.logs), self.logs)
        self.assertEqual(self.bus.of_type("system_note"), [])
        self.assertNotIn(oid, self.svc._pending_deliveries)

    def test_final_failure_reports_one_system_note(self):
        self.svc._send_sms(SENDER, "hola", sim=2)
        oid = self.last_out()["id"]
        self.ack(oid, to=SENDER, ok=False, state="failed", attempt=4,
                 max_attempts=4, error="generic_failure", error_code=1)
        notes = self.bus.of_type("system_note")
        self.assertEqual(len(notes), 1)
        note = notes[0]
        self.assertIn(f"to={SENDER}", note["text"])
        self.assertIn("attempts=4", note["text"])
        self.assertIn("error=generic_failure", note["text"])
        self.assertIn("sim=2", note["text"])
        self.assertIn("hola", note["text"])  # the preview
        self.assertEqual(note["conversation"], REF)
        self.assertTrue(note["turn_id"].startswith("smsr"))
        self.assertNotIn(oid, self.svc._pending_deliveries)

    def test_long_message_report_carries_a_short_preview(self):
        self.svc._send_sms(SENDER, "x" * 500)
        oid = self.last_out()["id"]
        self.ack(oid, to=SENDER, ok=False, state="failed", attempt=1,
                 max_attempts=1, error="radio_off")
        note = self.bus.of_type("system_note")[0]["text"]
        self.assertIn("x" * 160, note)
        self.assertNotIn("x" * 161, note)

    def test_unknown_delivery_status_never_reports(self):
        self.ack("outzzzz", to=SENDER, ok=False, state="failed",
                 attempt=4, max_attempts=4, error="generic_failure")
        self.assertTrue(
            any("unknown/evicted delivery" in m for m in self.logs))
        self.assertEqual(self.bus.of_type("system_note"), [])

    # -- loop guard -----------------------------------------------------------

    def test_reply_to_a_failure_report_never_recurses(self):
        self.svc._send_sms(SENDER, "hello")
        oid = self.last_out()["id"]
        self.ack(oid, to=SENDER, ok=False, state="failed", attempt=4,
                 max_attempts=4, error="no_service")
        report_tid = self.bus.of_type("system_note")[0]["turn_id"]
        # The secretary answers on the report turn — an __IMPORTANT__
        # message that crosses the air like any automated reply.
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": report_tid, "ref": REF,
            "source_kind": "automation", "n": 0,
            "text": "__IMPORTANT__ retrying another way",
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": report_tid, "ref": REF,
            "source_kind": "automation",
        })
        reply = self.last_out()
        self.assertEqual(unb64(reply["payload_b64"]),
                         "retrying another way")
        # Its own final failure is logged — and reports nothing.
        self.ack(reply["id"], to=SENDER, ok=False, state="failed",
                 attempt=4, max_attempts=4, error="no_service")
        self.assertTrue(any("failed after 4 attempts" in m
                            for m in self.logs))
        self.assertEqual(len(self.bus.of_type("system_note")), 1)

    def test_echo_mode_failure_is_logged_only(self):
        write_config(self.config_path, outbound=[SENDER])
        self.svc.config.poll()
        self.svc._send_sms(SENDER, "hola")
        oid = self.last_out()["id"]
        self.ack(oid, to=SENDER, ok=False, state="failed", attempt=1,
                 max_attempts=1, error="radio_off")
        self.assertTrue(any("failed after 1 attempts" in m
                            for m in self.logs))
        self.assertEqual(self.bus.sent, [])


class LoggingTest(unittest.TestCase):
    """The outbound delivery trail: turn decision, send/queue/drain
    and every drop leave id-correlated log lines so a missing reply
    can be pinned to the hop that lost it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        write_config(self.config_path, outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        cfg = client.Config(str(self.config_path))
        self.bus = FakeBus()
        self.svc = client.SmsClient(cfg, bus=self.bus)
        self.app = FakeApp()
        self.svc._apps.append(self.app)
        self.svc.on_bus_hello({"type": "hello_ack", "ref": REF})
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))  # session
        self.prompt_tid = self.bus.of_type("prompt")[-1]["turn_id"]
        self.bus.sent.clear()
        self.logs = []
        handler = logging.Handler()
        handler.emit = lambda record: self.logs.append(record.getMessage())
        logging.getLogger("blue-sms-client").addHandler(handler)
        logging.getLogger("blue-sms-client").setLevel(logging.INFO)
        self._handler = handler

    def tearDown(self):
        logging.getLogger("blue-sms-client").removeHandler(self._handler)
        self.tmp.cleanup()

    def feed(self, turn_id, *events, **end):
        for ev in events:
            ev.setdefault("type", "agent_message")
            ev.setdefault("turn_id", turn_id)
            ev.setdefault("ref", REF)
            self.svc.on_bus_event(ev)
        end.setdefault("type", "turn_end")
        end.setdefault("turn_id", turn_id)
        end.setdefault("ref", REF)
        self.svc.on_bus_event(end)

    # -- client -> app -----------------------------------------------------

    def test_send_logs_id_dest_and_preview(self):
        self.svc._send_sms(SENDER, "hola")
        oid = [
            m for m in self.app.sent if m.get("type") == "sms_out"
        ][-1]["id"]
        self.assertTrue(
            any(f"sms_out {oid} to {SENDER!r}: 'hola'" in m
                for m in self.logs), self.logs)

    def test_queued_send_logs_id_and_preview(self):
        self.svc._apps.clear()
        self.svc._send_sms(SENDER, "queued body")
        oid = self.svc._pending_out[0]["id"]
        self.assertTrue(
            any(f"queued sms_out {oid} to {SENDER!r}" in m
                for m in self.logs), self.logs)
        self.assertTrue(
            any("'queued body'" in m for m in self.logs), self.logs)

    def test_queue_overflow_names_the_dropped_id(self):
        self.svc._apps.clear()
        self.svc._send_sms(SENDER, "first")
        first_id = self.svc._pending_out[0]["id"]
        for i in range(client.PENDING_OUT_MAX):
            self.svc._send_sms(SENDER, f"m{i}")
        self.assertEqual(len(self.svc._pending_out),
                         client.PENDING_OUT_MAX)
        self.assertTrue(
            any(f"dropped oldest sms_out {first_id} to {SENDER!r}" in m
                for m in self.logs), self.logs)

    def test_drain_logs_each_frame(self):
        self.svc._apps.clear()
        self.svc._send_sms(SENDER, "one")
        self.svc._send_sms(SENDER, "two")
        ids = [f["id"] for f in self.svc._pending_out]
        self.svc._apps.append(self.app)
        self.svc._drain_pending(self.app)
        self.assertTrue(
            any("draining 2 queued sms_out" in m for m in self.logs),
            self.logs)
        for oid in ids:
            self.assertTrue(
                any(f"drained sms_out {oid} to {SENDER!r}" in m
                    for m in self.logs), self.logs)

    def test_drain_aborted_by_dead_app_warns(self):
        self.svc._apps.clear()
        self.svc._send_sms(SENDER, "one")
        dead = FakeApp()
        dead.send = lambda obj: False
        self.svc._drain_pending(dead)
        self.assertEqual(len(self.svc._pending_out), 1)
        self.assertTrue(
            any("drain aborted" in m for m in self.logs), self.logs)

    def test_failed_app_send_queues_with_warning(self):
        self.app.send = lambda obj: False
        self.svc._send_sms(SENDER, "hola")
        self.assertEqual(len(self.svc._pending_out), 1)
        self.assertTrue(
            any("app send failed — queued" in m for m in self.logs),
            self.logs)

    def test_empty_body_drop_warns(self):
        self.assertFalse(self.svc._send_sms(SENDER, "  "))
        self.assertTrue(
            any("empty body" in m for m in self.logs), self.logs)

    # -- turn decision --------------------------------------------------------

    def test_flush_decision_log(self):
        self.feed("t1", {"text": "uno", "n": 0},
                  {"text": "dos", "n": 1}, source_kind="user")
        self.assertTrue(
            any(f"turn t1 flush: 2 buffered msg(s) -> 1 sms_out to "
                f"{SENDER!r}" in m and "v=last" in m
                for m in self.logs), self.logs)

    def test_all_quiet_turn_logs_reason(self):
        self.feed("t2", {"text": "nota interna", "n": 0, "quiet": True},
                  source_kind="user")
        self.assertTrue(
            any("turn t2 flush: nothing to send" in m
                and "all messages quiet" in m
                for m in self.logs), self.logs)

    def test_automation_without_important_logs_reason(self):
        self.feed("t3", {"text": "chatter", "n": 0,
                         "source_kind": "automation"})
        self.assertTrue(
            any("turn t3 flush: nothing to send" in m
                and "automation with no __IMPORTANT__" in m
                for m in self.logs), self.logs)

    def test_silent_turn_logs_reason(self):
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": self.prompt_tid, "ref": REF,
            "source_kind": "user",
        })
        self.assertTrue(
            any("nothing to send" in m and "no agent messages" in m
                for m in self.logs), self.logs)

    def test_no_destination_names_the_turn(self):
        self.svc._close_session("test")
        self.feed("t4", {"text": "hola?", "n": 0}, source_kind="user")
        self.assertTrue(
            any("turn t4 flush: no destination sender — dropped" in m
                for m in self.logs), self.logs)

    def test_merged_turn_logs_the_batch(self):
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": self.prompt_tid, "ref": REF,
            "source_kind": "user", "merged_into": "batch1",
        })
        self.assertTrue(
            any(f"turn {self.prompt_tid} merged into batch1" in m
                for m in self.logs), self.logs)

    def test_unqueued_turn_logs_the_drop(self):
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": self.prompt_tid, "ref": REF,
            "source_kind": "user", "unqueued": True,
        })
        self.assertTrue(
            any(f"turn {self.prompt_tid} unqueued" in m
                for m in self.logs), self.logs)

    def test_turn_end_on_a_moved_ref_logs_the_drop(self):
        # Register a turn on the tracked ref, then move tracking out
        # from under it before its turn_end arrives.
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": "t8", "ref": REF,
            "source_kind": "user", "text": "x", "n": 0,
        })
        self.svc.on_bus_event(
            {"type": "conversation_changed", "ref": "2026-12-07#002"})
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": "t8", "ref": REF,
            "source_kind": "user",
        })
        self.assertTrue(
            any("turn t8 ended on" in m and "while tracking" in m
                for m in self.logs), self.logs)

    def test_sms_session_end_without_session_logs(self):
        self.svc._close_session("test")
        self.logs.clear()
        self.svc.on_bus_event({"type": "sms_session", "action": "end"})
        self.assertTrue(
            any("sms_session end — no live SMS session" in m
                for m in self.logs), self.logs)

    # -- delivery tracking -----------------------------------------------------

    def test_delivery_eviction_warns(self):
        for i in range(client.PENDING_DELIVERY_MAX + 1):
            self.svc._send_sms(SENDER, f"m{i}")
        self.assertTrue(
            any("delivery tracking full — evicted sms_out" in m
                for m in self.logs), self.logs)

    def test_failed_ack_logs_error_code(self):
        self.svc._send_sms(SENDER, "hola")
        oid = [
            m for m in self.app.sent if m.get("type") == "sms_out"
        ][-1]["id"]
        self.svc.handle(self.app, {
            "type": "ack", "id": oid, "to": SENDER, "ok": False,
            "state": "failed", "attempt": 4, "max_attempts": 4,
            "error": "generic_failure", "error_code": 1,
        })
        self.assertTrue(
            any("failed after 4 attempts" in m and "code=1" in m
                for m in self.logs), self.logs)

    def test_nonreporting_failure_logs_no_note(self):
        self.svc._send_sms(SENDER, "hola", notify_on_failure=False)
        oid = [
            m for m in self.app.sent if m.get("type") == "sms_out"
        ][-1]["id"]
        self.svc.handle(self.app, {
            "type": "ack", "id": oid, "to": SENDER, "ok": False,
            "state": "failed", "attempt": 1, "max_attempts": 1,
            "error": "radio_off",
        })
        self.assertTrue(
            any("non-reporting send — no delivery-failure note" in m
                for m in self.logs), self.logs)
        self.assertEqual(self.bus.of_type("system_note"), [])


class SessionTest(unittest.TestCase):
    """The mono-session: implicit open, phone handoff, bus-event and
    `ses=off` close, idle sweep — and who receives what while it lives."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        write_config(self.config_path, outbound=[SENDER, OTHER],
                     director_url="ws://127.0.0.1:1")
        cfg = client.Config(str(self.config_path))
        self.bus = FakeBus()
        self.svc = client.SmsClient(cfg, bus=self.bus)
        self.app = FakeApp()
        self.svc._apps.append(self.app)
        self.svc.on_bus_hello({"type": "hello_ack", "ref": REF})

    def tearDown(self):
        self.tmp.cleanup()

    def sms_to(self, number):
        return [
            m for m in self.app.sent
            if m.get("type") == "sms_out" and m["to"] == number
        ]

    def close_turn(self, turn_id, text="respuesta"):
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": turn_id, "ref": REF,
            "source_kind": "user", "text": text, "n": 0,
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": turn_id, "ref": REF,
            "source_kind": "user", "interrupted": False,
        })

    # -- open / handoff ---------------------------------------------------

    def test_first_outbound_sms_opens_the_session(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.assertEqual(self.svc._session["number"], SENDER)

    def test_observed_only_sender_holds_no_session(self):
        write_config(self.config_path, outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        self.svc.on_sms_in(self.app, sms_in(OTHER, "hola"))
        self.assertIsNone(self.svc._session)
        # Observed-only senders never reach the agent either.
        self.assertEqual(self.bus.of_type("prompt"), [])

    def test_handoff_moves_the_session_and_notifications(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc.on_sms_in(self.app, sms_in(OTHER, "yo"))
        self.assertEqual(self.svc._session["number"], OTHER)
        self.svc.on_bus_event({"type": "music_mode", "action": "enter"})
        self.assertEqual(len(self.sms_to(OTHER)), 1)
        self.assertEqual(self.sms_to(SENDER), [])

    def test_pending_reply_moves_to_the_new_holder(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        tid = self.bus.of_type("prompt")[-1]["turn_id"]
        self.svc.on_sms_in(self.app, sms_in(OTHER, "yo"))  # handoff
        self.close_turn(tid)
        self.assertEqual(len(self.sms_to(OTHER)), 1)
        self.assertEqual(unb64(self.sms_to(OTHER)[0]["payload_b64"]),
                         "respuesta")
        self.assertEqual(self.sms_to(SENDER), [])

    def test_handoff_keeps_the_pin(self):
        self.svc.on_sms_in(
            self.app, sms_in(SENDER, "__hdr mode=dec\nhola"))
        pin = self.svc.pinned_ref
        self.svc.on_sms_in(self.app, sms_in(OTHER, "yo"))
        self.assertEqual(self.svc._session["number"], OTHER)
        self.assertEqual(self.svc.pinned_ref, pin)

    # -- close ---------------------------------------------------------------

    def test_sms_session_event_closes_silently(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        tid = self.bus.of_type("prompt")[-1]["turn_id"]
        self.svc.on_bus_event({"type": "sms_session", "action": "end"})
        self.assertIsNone(self.svc._session)
        # The pending reply and later notifications never cross.
        self.close_turn(tid)
        self.svc.on_bus_event({"type": "music_mode", "action": "enter"})
        self.assertEqual(self.app.sms_payloads(), [])

    def test_sms_session_event_with_no_session_is_a_noop(self):
        self.svc.on_bus_event({"type": "sms_session", "action": "end"})
        self.assertIsNone(self.svc._session)

    def test_close_releases_the_pin(self):
        self.svc.on_sms_in(
            self.app, sms_in(SENDER, "__hdr mode=dec\nhola"))
        self.assertIsNotNone(self.svc.pinned_ref)
        self.svc.on_bus_event({"type": "sms_session", "action": "end"})
        self.assertIsNone(self.svc.pinned_ref)
        self.assertIsNone(self.bus.of_type("focus")[-1]["conversation"])

    def test_ses_off_header_closes_the_session(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "__hdr ses=off"))
        self.assertIsNone(self.svc._session)

    def test_ses_off_from_a_stranger_is_ignored(self):
        write_config(self.config_path, outbound=[SENDER],
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc.on_sms_in(self.app, sms_in(OTHER, "__hdr ses=off"))
        self.assertEqual(self.svc._session["number"], SENDER)

    def test_new_sms_reopens_a_closed_session(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc.on_bus_event({"type": "sms_session", "action": "end"})
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola de nuevo"))
        self.assertEqual(self.svc._session["number"], SENDER)

    def test_no_session_no_automation_leak(self):
        self.svc.on_bus_event({
            "type": "agent_message", "turn_id": "auto1", "ref": REF,
            "source_kind": "automation", "n": 0,
            "text": "__IMPORTANT__ dispatch done",
        })
        self.svc.on_bus_event({
            "type": "turn_end", "turn_id": "auto1", "ref": REF,
            "source_kind": "automation",
        })
        self.assertEqual(self.app.sms_payloads(), [])

    # -- idle timeout --------------------------------------------------------

    def test_idle_sweep_closes_the_session(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc._session["last_activity"] -= client.SESSION_IDLE_DEFAULT_S + 1
        self.svc._sweep_sessions()
        self.assertIsNone(self.svc._session)

    def test_inbound_resets_the_idle_clock(self):
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc._session["last_activity"] -= 100
        self.svc.on_sms_in(self.app, sms_in(SENDER, "sigues?"))
        idle = time.monotonic() - self.svc._session["last_activity"]
        self.assertLess(idle, 100)
        self.svc._sweep_sessions()
        self.assertIsNotNone(self.svc._session)

    def test_idle_zero_disables_the_timeout(self):
        write_config(self.config_path, outbound=[SENDER], idle=0,
                     director_url="ws://127.0.0.1:1")
        self.svc.config.poll()
        self.svc.on_sms_in(self.app, sms_in(SENDER, "hola"))
        self.svc._session["last_activity"] -= 10 * client.SESSION_IDLE_DEFAULT_S
        self.svc._sweep_sessions()
        self.assertIsNotNone(self.svc._session)


# ================================================================ unit tests


class HeaderTest(unittest.TestCase):
    def test_no_header(self):
        self.assertEqual(client.parse_header("hola"), ({}, "hola"))

    def test_fields_and_body(self):
        fields, body = client.parse_header("__hdr v=all mode=dec\nhola")
        self.assertEqual(fields, {"v": "all", "mode": "dec"})
        self.assertEqual(body, "hola")

    def test_header_only(self):
        self.assertEqual(client.parse_header("__hdr v=all"), ({"v": "all"}, ""))

    def test_prefix_inside_word_is_not_a_header(self):
        self.assertEqual(client.parse_header("__hdrr v=all\nx")[0], {})

    def test_format_roundtrip(self):
        fields = {"v": "all", "mus": "off"}
        line = client.format_header(fields)
        self.assertEqual(line, "__hdr v=all mus=off")
        parsed, body = client.parse_header(line + "\nbody")
        self.assertEqual((parsed, body), (fields, "body"))

    def test_split_important(self):
        self.assertEqual(client.split_important("__IMPORTANT__ hey"),
                         ("hey", True))
        self.assertEqual(client.split_important("__IMPORTANT__"), ("", True))
        self.assertEqual(client.split_important("say __IMPORTANT__"),
                         ("say __IMPORTANT__", False))
        self.assertEqual(client.split_important("__IMPORTANT__x"),
                         ("__IMPORTANT__x", False))


class CodecTest(unittest.TestCase):
    def test_identity_roundtrip(self):
        codec = client.build_codec({"type": "identity"})
        blob = b"\x00binary\xff payload"
        self.assertEqual(codec.decode(codec.encode(blob)), blob)

    def test_default_codec_is_identity(self):
        self.assertIsInstance(client.build_codec({}), client.IdentityCodec)
        self.assertIsInstance(client.build_codec(None), client.IdentityCodec)

    def test_unknown_codec_rejected(self):
        with self.assertRaises(ValueError):
            client.build_codec({"type": "rot13"})


class GlobTest(unittest.TestCase):
    def test_globs(self):
        self.assertTrue(client.glob_match(["+54911*"], "+5491155551234"))
        self.assertTrue(client.glob_match(["*"], "anything"))
        self.assertFalse(client.glob_match(["+54911*"], "+541155559999"))
        self.assertFalse(client.glob_match([], "+5491155551234"))


class BusFramingTest(unittest.TestCase):
    def test_ws_url_and_headers(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.yaml"
        self.config_path.write_text(
            "director:\n"
            "  url: http://127.0.0.1:8766\n"
            "  token: abc\n"
        )
        cfg = client.Config(str(self.config_path))
        bus = client.BusClient(client.SmsClient(cfg, bus=FakeBus()))
        self.assertEqual(bus._ws_url(), "ws://127.0.0.1:8766/events")
        self.assertEqual(bus._ws_headers(), ["Authorization: Bearer abc"])
        self.tmp.cleanup()


class EnvWiringTest(unittest.TestCase):
    """The launcher's env vars overlay the file's `director:` block;
    `--port` wins over `listen_port` and a leading flag is never read
    as the config path."""

    def _cfg(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name) / "config.yaml"
        p.write_text(text)
        return client.Config(str(p))

    def test_env_vars_overlay_director_block(self):
        cfg = self._cfg(
            "director:\n  url: http://file:1\n  token: filetok\n"
        )
        env = {
            client.DIRECTOR_URL_ENV: "http://env:2",
            client.DIRECTOR_TOKEN_ENV: "envtok",
        }
        with mock.patch.dict(os.environ, env):
            d = cfg.director
        self.assertEqual(d["url"], "http://env:2")
        self.assertEqual(d["token"], "envtok")

    def test_unset_env_keeps_file_values(self):
        cfg = self._cfg("director:\n  url: http://file:1\n")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(client.DIRECTOR_URL_ENV, None)
            os.environ.pop(client.DIRECTOR_TOKEN_ENV, None)
            self.assertEqual(cfg.director["url"], "http://file:1")

    def test_port_flag_overrides_listen_port(self):
        with mock.patch.object(client, "Config"), \
                mock.patch.object(client, "SmsClient") as svc:
            client.main(["--config", "x.yaml", "--port", "8021"])
        svc.return_value.run.assert_called_once_with(8021, bind="0.0.0.0")

    def test_bind_flag_narrows_the_listen_address(self):
        """The bdirector host window passes --bind 127.0.0.1 so the
        port stays off the LAN; the container keeps the 0.0.0.0
        default (docker-proxy forwards to the container IP)."""
        with mock.patch.object(client, "Config"), \
                mock.patch.object(client, "SmsClient") as svc:
            client.main(["--port", "8021", "--bind", "127.0.0.1"])
        svc.return_value.run.assert_called_once_with(
            8021, bind="127.0.0.1"
        )

    def test_leading_flag_is_not_the_config_path(self):
        with mock.patch.object(client, "Config") as cfg_cls, \
                mock.patch.object(client, "SmsClient"):
            client.main(["--port", "8021"])
        cfg_cls.assert_called_once_with(client.DEFAULT_CONFIG_PATH)


if __name__ == "__main__":
    unittest.main()
