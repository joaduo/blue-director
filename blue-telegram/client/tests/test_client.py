#!/usr/bin/env python3
"""Policy checks for the Blue Telegram Client.

No Telegram dependency: the PTB leg is an edge adapter, so tests
inject a FakeSender (outbound) and FakeBus (per-chat bus) and drive
`on_text`/`on_audio`/`on_command`/`on_bus_event` directly — the auth
gate, per-chat conversation tracking, the crossing policy
(verbosity/automation/quiet/IMPORTANT), commands and state
persistence.

Run: python -m unittest discover -s tests   (from blue-telegram/client/)
"""

import json
import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import client  # noqa: E402

CHAT = 123456789
OTHER = 555000111
REF = "2026-12-06#001"
REF2 = "2026-12-06#002"


def write_config(path: Path, *, allowed=(), verbosity=None, automation=None,
                 idle_timeout=None, state_file=""):
    lines = ["allowed_chats:"]
    lines += [f'  - "{p}"' for p in allowed] or ["  []"]
    if not allowed:
        lines = ["allowed_chats: []"]
    if verbosity or automation or idle_timeout is not None:
        lines.append("defaults:")
        if verbosity:
            lines.append(f"  verbosity: {verbosity}")
        if automation:
            lines.append(f"  automation: {automation}")
        if idle_timeout is not None:
            lines.append(f"  idle_timeout_s: {idle_timeout}")
    if state_file:
        lines.append(f'state_file: "{state_file}"')
    path.write_text("\n".join(lines) + "\n")


class FakeBus:
    """Replaces ChatBus in tests — `send` captures what the chat's
    socket would carry; events are fed via `svc.on_bus_event`."""

    instances = []

    def __init__(self, service, chat):
        self.chat = chat
        self.sent = []
        self.started = False
        self.kicks = 0
        self.stopped = False
        self.down = False          # send() queues (returns False)
        FakeBus.instances.append(self)

    @property
    def connected(self):
        return not self.down

    def send(self, obj):
        self.sent.append(obj)
        return not self.down

    def start(self):
        self.started = True

    def kick(self):
        self.kicks += 1

    def stop(self):
        self.stopped = True


class FakeSender:
    def __init__(self):
        self.sent = []             # [(chat_id, text)]
        self.fail = False

    def send(self, chat_id, text):
        if self.fail:
            return False
        self.sent.append((chat_id, text))
        return True

    def texts(self, chat_id=None):
        return [t for c, t in self.sent if chat_id is None or c == chat_id]


class FakeHttp:
    """Stubs `svc._http` — director REST calls (/conversations…)."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []            # [(method, path, body, headers)]

    def __call__(self, method, path, body=None, timeout=15,
                 headers=None):
        self.calls.append((method, path, body, headers))
        key = (method, path)
        if key in self.routes:
            value = self.routes[key]
            if isinstance(value, Exception):
                raise value
            return value
        raise AssertionError(f"unexpected http call: {key}")


def make_service(tmp: Path, *, allowed=(str(CHAT),), director_url="http://d",
                 stt_url="", http=None, **cfg):
    cfg_path = tmp / "config.yaml"
    write_config(cfg_path, allowed=list(allowed), **cfg)
    logging.disable(logging.CRITICAL)
    svc = client.TelegramClient(
        client.Config(str(cfg_path)),
        sender=FakeSender(),
        http=http,
        wiring=client.Wiring(director_url=director_url, stt_url=stt_url),
    )
    return svc


def hello(svc, chat_id, ref=REF):
    chat = svc.chat_for(chat_id)
    svc.on_bus_hello(chat, {"type": "hello_ack", "ref": ref})
    return chat


def turn(svc, chat, ref, kind="user", *texts, turn_id="t1"):
    """Feed a full turn: assign, one agent_message per text, end."""
    svc.on_bus_event(chat, {
        "type": "speech_assign", "turn_id": turn_id, "ref": ref,
        "source_kind": kind})
    for n, t in enumerate(texts):
        quiet = t.startswith("__q__")
        svc.on_bus_event(chat, {
            "type": "agent_message", "turn_id": turn_id, "ref": ref,
            "n": n, "text": t[5:] if quiet else t, "quiet": quiet,
            "source_kind": kind})
    svc.on_bus_event(chat, {"type": "turn_end", "turn_id": turn_id,
                            "ref": ref})


class ClientTest(unittest.TestCase):
    def setUp(self):
        self._orig_bus = client.ChatBus
        client.ChatBus = FakeBus
        FakeBus.instances = []
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        client.ChatBus = self._orig_bus
        logging.disable(logging.NOTSET)

    # -- auth --------------------------------------------------------------

    def test_denied_chat_gets_one_reply(self):
        svc = make_service(self.tmp)
        r1 = svc.on_text(999, "hello")
        self.assertIn("not authorized", r1)
        self.assertIsNone(svc.known_chat(999))
        self.assertIsNone(svc.on_text(999, "again"))  # cooldown: silent

    def test_glob_patterns_match_str_chat_id(self):
        svc = make_service(self.tmp, allowed=("123*",))
        self.assertTrue(svc.allowed(123999))
        self.assertFalse(svc.allowed(999))
        svc2 = make_service(self.tmp, allowed=("-100*",))
        self.assertTrue(svc2.allowed(-100123))   # group id
        self.assertFalse(svc2.allowed(123))

    # -- inbound ----------------------------------------------------------

    def test_text_becomes_prompt_on_tracked_ref(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertIsNone(svc.on_text(CHAT, "hola"))
        bus = chat.bus
        self.assertTrue(bus.started)
        prompt = next(m for m in bus.sent if m["type"] == "prompt")
        self.assertEqual(prompt["text"], "hola")
        self.assertEqual(prompt["conversation"], REF)
        self.assertTrue(prompt["turn_id"].startswith("tg"))

    def test_prompt_queued_notice_when_bus_down(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        chat.bus.down = True
        reply = svc.on_text(CHAT, "hola")
        self.assertIn("queued", reply)

    def test_echo_mode_without_director(self):
        svc = make_service(self.tmp, director_url="")
        self.assertIsNone(svc.on_text(CHAT, "ping"))
        self.assertEqual(svc.sender.texts(CHAT), ["Echo: ping"])

    def test_audio_transcribes_then_prompts(self):
        svc = make_service(self.tmp, stt_url="http://stt")
        svc._transcribe = lambda data, mime: "que hora es"
        chat = hello(svc, CHAT)
        reply = svc.on_audio(CHAT, b"OGG", "audio/ogg")
        self.assertEqual(reply, "Heard: que hora es")
        prompt = next(m for m in chat.bus.sent if m["type"] == "prompt")
        self.assertEqual(prompt["text"], "que hora es")

    def test_audio_no_speech_and_no_stt(self):
        svc = make_service(self.tmp, stt_url="http://stt")
        svc._transcribe = lambda data, mime: ""
        self.assertIn("couldn't make out", svc.on_audio(CHAT, b"OGG", "audio/ogg"))
        svc2 = make_service(self.tmp)
        self.assertIn("STT service", svc2.on_audio(CHAT, b"OGG", "audio/ogg"))

    # -- outbound policy ----------------------------------------------------

    def test_verbosity_all_sends_each_message_live(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        turn(svc, chat, REF, "user", "first", "second")
        self.assertEqual(svc.sender.texts(CHAT), ["first", "second"])

    def test_verbosity_last_sends_only_last(self):
        svc = make_service(self.tmp, verbosity="last")
        chat = hello(svc, CHAT)
        turn(svc, chat, REF, "user", "first", "second")
        self.assertEqual(svc.sender.texts(CHAT), ["second"])

    def test_quiet_never_crosses(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        turn(svc, chat, REF, "user", "reply", "__q__hidden")
        self.assertEqual(svc.sender.texts(CHAT), ["reply"])

    def test_turn_error_reaches_chat(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_bus_event(chat, {"type": "speech_assign", "turn_id": "t1",
                                "ref": REF, "source_kind": "user"})
        svc.on_bus_event(chat, {"type": "turn_end", "turn_id": "t1",
                                "ref": REF, "error": "boom"})
        self.assertEqual(svc.sender.texts(CHAT), ["Error: boom"])

    def test_other_conversation_turns_do_not_cross(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        turn(svc, chat, REF2, "user", "not for you")
        self.assertEqual(svc.sender.texts(CHAT), [])

    # -- automation ---------------------------------------------------------

    def test_automation_important_only_by_default(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        turn(svc, chat, REF, "automation", "routine note")
        turn(svc, chat, REF, "automation", "__IMPORTANT__ wake up",
             turn_id="t2")
        self.assertEqual(svc.sender.texts(CHAT), ["wake up"])

    def test_automation_all_and_none(self):
        svc = make_service(self.tmp, automation="all")
        chat = hello(svc, CHAT)
        turn(svc, chat, REF, "automation", "note one", "note two")
        self.assertEqual(svc.sender.texts(CHAT), ["note one", "note two"])
        svc.sender.sent.clear()
        chat.automation = "none"
        turn(svc, chat, REF, "automation", "note three", turn_id="t2")
        self.assertEqual(svc.sender.texts(CHAT), [])

    # -- per-chat tracking ----------------------------------------------------

    def test_two_chats_track_independently(self):
        svc = make_service(self.tmp, allowed=(str(CHAT), str(OTHER)))
        a = hello(svc, CHAT, REF)
        b = hello(svc, OTHER, REF2)
        turn(svc, a, REF, "user", "for A")
        turn(svc, b, REF2, "user", "for B", turn_id="t2")
        self.assertEqual(svc.sender.texts(CHAT), ["for A"])
        self.assertEqual(svc.sender.texts(OTHER), ["for B"])

    def test_own_reply_survives_a_repin(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_text(CHAT, "work")               # prompt in REF
        tid = next(m for m in chat.bus.sent
                   if m["type"] == "prompt")["turn_id"]
        svc.on_command(CHAT, "use", REF2)       # re-pin mid-turn
        turn(svc, chat, REF, "user", "done", turn_id=tid)
        self.assertEqual(svc.sender.texts(CHAT), ["done"])

    def test_merged_prompt_forwards_the_reply(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_text(CHAT, "one")
        tid = next(m for m in chat.bus.sent
                   if m["type"] == "prompt")["turn_id"]
        svc.on_bus_event(chat, {"type": "turn_end", "turn_id": tid,
                                "merged": True, "merged_into": "win"})
        turn(svc, chat, REF, "user", "batch answer", turn_id="win")
        self.assertEqual(svc.sender.texts(CHAT), ["batch answer"])

    def test_unqueued_prompt_drops_silently(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_text(CHAT, "one")
        tid = next(m for m in chat.bus.sent
                   if m["type"] == "prompt")["turn_id"]
        svc.on_bus_event(chat, {"type": "turn_end", "turn_id": tid,
                                "unqueued": True})
        self.assertEqual(svc.sender.texts(CHAT), [])

    def test_turn_queued_and_notice_reach_the_chat(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_text(CHAT, "one")
        tid = next(m for m in chat.bus.sent
                   if m["type"] == "prompt")["turn_id"]
        svc.on_bus_event(chat, {"type": "turn_queued", "turn_id": tid,
                                "ref": REF, "position": 2})
        svc.on_bus_event(chat, {"type": "notice", "turn_id": tid,
                                "text": "could not hear you"})
        self.assertIn("Queued (position 2)", svc.sender.texts(CHAT)[0])
        self.assertIn("could not hear you", svc.sender.texts(CHAT)[-1])

    # -- notification lifecycle --------------------------------------------------

    def test_lifecycle_commands_registered(self):
        for name in ("on", "off", "timeout"):
            self.assertEqual(client.TelegramClient.COMMANDS[name], name)
        names = {n for n, _d in client.TelegramClient.COMMAND_SPECS}
        for name in ("on", "off", "timeout"):
            self.assertIn(name, names)

    def test_first_contact_receiving_on(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertTrue(chat.receiving)
        self.assertEqual(
            chat.idle_timeout_s, client.IDLE_TIMEOUT_DEFAULT_S)
        self.assertTrue(chat.bus.started)

    def test_config_idle_timeout_zero_disables(self):
        svc = make_service(self.tmp, idle_timeout=0)
        chat = svc.chat_for(CHAT)
        self.assertEqual(chat.idle_timeout_s, 0)

    def test_off_disconnects_and_blocks_bus_traffic(self):
        state = self.tmp / "state.json"
        svc = make_service(self.tmp, state_file=str(state))
        chat = hello(svc, CHAT)
        bus = chat.bus
        reply = svc.on_command(CHAT, "off", "")
        self.assertIn("off", reply.lower())
        self.assertFalse(chat.receiving)
        self.assertTrue(bus.stopped)
        # Commands still answer (Telegram-local); bus-sourced traffic
        # from a turn already open must not cross.
        svc.on_bus_event(chat, {"type": "speech_assign", "turn_id": "t1",
                                "ref": REF, "source_kind": "user"})
        turn(svc, chat, REF, "user", "late reply")
        self.assertEqual(svc.sender.texts(CHAT), [])
        data = json.loads(state.read_text())
        self.assertFalse(data["chats"][str(CHAT)]["receiving"])

    def test_on_reconnects_restores_pin_and_resumes(self):
        state = self.tmp / "state.json"
        svc = make_service(self.tmp, state_file=str(state))
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "use", REF2)
        old = chat.bus
        svc.on_command(CHAT, "off", "")
        reply = svc.on_command(CHAT, "on", "")
        self.assertIn("on", reply.lower())
        self.assertTrue(chat.receiving)
        self.assertTrue(old.stopped)
        self.assertIsNot(chat.bus, old)
        self.assertTrue(chat.bus.started)
        self.assertEqual(chat.pin, REF2)
        turn(svc, chat, REF2, "user", "hello again")
        self.assertEqual(svc.sender.texts(CHAT), ["hello again"])
        data = json.loads(state.read_text())
        rec = data["chats"][str(CHAT)]
        self.assertTrue(rec["receiving"])
        self.assertEqual(rec["pin"], REF2)

    def test_text_after_off_implicitly_reopens(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "off", "")
        old = chat.bus
        self.assertFalse(chat.receiving)
        svc.on_text(CHAT, "ping")
        self.assertTrue(chat.receiving)
        self.assertIsNot(chat.bus, old)
        self.assertTrue(chat.bus.started)
        prompt = next(m for m in chat.bus.sent if m["type"] == "prompt")
        self.assertEqual(prompt["text"], "ping")

    def test_audio_after_off_implicitly_reopens(self):
        svc = make_service(self.tmp, stt_url="http://stt")
        svc._transcribe = lambda data, mime: "hola"
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "off", "")
        reply = svc.on_audio(CHAT, b"OGG", "audio/ogg")
        self.assertTrue(chat.receiving)
        self.assertEqual(reply, "Heard: hola")
        prompt = next(m for m in chat.bus.sent if m["type"] == "prompt")
        self.assertEqual(prompt["text"], "hola")

    def test_other_commands_while_off_do_not_reopen(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "off", "")
        bus = chat.bus
        self.assertIn("receiving: off", svc.on_command(CHAT, "status", ""))
        svc.on_command(CHAT, "verbosity", "last")
        svc.on_command(CHAT, "follow", "")
        self.assertFalse(chat.receiving)
        self.assertIs(chat.bus, bus)

    def test_timeout_command_parses_durations(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertIn("2h", svc.on_command(CHAT, "timeout", ""))
        svc.on_command(CHAT, "timeout", "30m")
        self.assertEqual(chat.idle_timeout_s, 1800)
        svc.on_command(CHAT, "timeout", "2h")
        self.assertEqual(chat.idle_timeout_s, 7200)
        svc.on_command(CHAT, "timeout", "45")
        self.assertEqual(chat.idle_timeout_s, 45)
        self.assertIn("off", svc.on_command(CHAT, "timeout", "off"))
        self.assertEqual(chat.idle_timeout_s, 0)
        svc.on_command(CHAT, "timeout", "0")
        self.assertEqual(chat.idle_timeout_s, 0)
        self.assertIn("Usage:", svc.on_command(CHAT, "timeout", "bogus"))
        self.assertEqual(chat.idle_timeout_s, 0)

    def test_lifecycle_per_chat_independent(self):
        svc = make_service(self.tmp, allowed=(str(CHAT), str(OTHER)))
        a = hello(svc, CHAT, REF)
        b = hello(svc, OTHER, REF2)
        svc.on_command(CHAT, "off", "")
        turn(svc, a, REF, "user", "for A")
        turn(svc, b, REF2, "user", "for B", turn_id="t2")
        self.assertEqual(svc.sender.texts(CHAT), [])
        self.assertEqual(svc.sender.texts(OTHER), ["for B"])
        self.assertTrue(b.receiving)

    def test_idle_sweep_disconnects_silently(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        chat.idle_timeout_s = 60
        chat.last_activity = time.monotonic() - 120
        svc._sweep_idle()
        self.assertFalse(chat.receiving)
        self.assertTrue(chat.bus.stopped)
        self.assertEqual(svc.sender.texts(CHAT), [])   # silent close

    def test_idle_sweep_never_closes_timeout_zero(self):
        svc = make_service(self.tmp, idle_timeout=0)
        chat = hello(svc, CHAT)
        self.assertEqual(chat.idle_timeout_s, 0)
        chat.last_activity = time.monotonic() - 10 ** 9
        svc._sweep_idle()
        self.assertTrue(chat.receiving)

    def test_inbound_activity_resets_idle_clock(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        chat.idle_timeout_s = 60
        chat.last_activity = time.monotonic() - 120
        svc.on_text(CHAT, "still here")
        self.assertLess(time.monotonic() - chat.last_activity, 60)
        svc._sweep_idle()
        self.assertTrue(chat.receiving)

    def test_state_roundtrip_preserves_lifecycle(self):
        state = self.tmp / "state.json"
        svc = make_service(self.tmp, state_file=str(state))
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "timeout", "30m")
        svc.on_command(CHAT, "off", "")
        data = json.loads(state.read_text())
        rec = data["chats"][str(CHAT)]
        self.assertFalse(rec["receiving"])
        self.assertEqual(rec["idle_timeout_s"], 1800)
        self.assertIn("activity_at", rec)
        # Restart: the chat restores off and its bus leg stays down —
        # a plain command doesn't reconnect it.
        svc2 = make_service(self.tmp, state_file=str(state))
        chat2 = svc2.chat_for(CHAT)
        self.assertFalse(chat2.receiving)
        self.assertEqual(chat2.idle_timeout_s, 1800)
        self.assertFalse(chat2.bus.started)

    def test_open_turn_does_not_flush_after_off(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_text(CHAT, "work")
        tid = next(m for m in chat.bus.sent
                   if m["type"] == "prompt")["turn_id"]
        svc.on_bus_event(chat, {"type": "speech_assign", "turn_id": tid,
                                "ref": REF, "source_kind": "user"})
        svc.on_command(CHAT, "off", "")
        # The turn's messages and close racing the off must not leak.
        svc.on_bus_event(chat, {"type": "agent_message", "turn_id": tid,
                                "ref": REF, "n": 0, "text": "late reply",
                                "source_kind": "user"})
        svc.on_bus_event(chat, {"type": "turn_end", "turn_id": tid,
                                "ref": REF})
        self.assertEqual(svc.sender.texts(CHAT), [])

    # -- focus events ----------------------------------------------------------

    def test_focus_directive_repins(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_bus_event(chat, {"type": "focus_directive",
                                "client_id": chat.client_id, "ref": REF2,
                                "title": "New place"})
        self.assertEqual(chat.pin, REF2)
        self.assertIn({"type": "focus", "conversation": REF2}, chat.bus.sent)
        self.assertIn("New place", svc.sender.texts(CHAT)[-1])

    def test_focus_refused_couples_back(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "use", "2026-01-01#009")
        self.assertEqual(chat.pin, "2026-01-01#009")
        svc.on_bus_event(chat, {"type": "focus_refused",
                                "client_id": chat.client_id,
                                "conversation": "2026-01-01#009",
                                "reason": "unknown_conversation"})
        self.assertIsNone(chat.pin)

    def test_conversation_deleted_repins(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "use", REF2)
        svc.on_bus_event(chat, {"type": "conversation_deleted",
                                "ref": REF2, "current": REF})
        self.assertEqual(chat.pin, REF)
        self.assertIn("deleted", svc.sender.texts(CHAT)[-1])

    # -- commands ---------------------------------------------------------------

    def test_use_and_follow(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertIn("Pinned to", svc.on_command(CHAT, "use", REF2))
        self.assertEqual(chat.pin, REF2)
        self.assertIn("Following", svc.on_command(CHAT, "follow", ""))
        self.assertIsNone(chat.pin)
        self.assertIn({"type": "focus", "conversation": None,
                       "current": REF2}, chat.bus.sent)

    def test_new_creates_and_pins(self):
        http = FakeHttp({
            ("POST", "/conversations/new"):
                {"ref": REF2, "title": "Side chat"},
        })
        svc = make_service(self.tmp, http=http)
        chat = hello(svc, CHAT)
        reply = svc.on_command(CHAT, "new", "Side chat")
        self.assertIn(REF2, reply)
        self.assertEqual(chat.pin, REF2)
        m, p, body, _ = http.calls[0]
        self.assertEqual((m, p), ("POST", "/conversations/new"))
        self.assertEqual(body, {"activate": False, "title": "Side chat"})

    def test_list_marks_tracked_and_current(self):
        http = FakeHttp({
            ("GET", "/conversations?recent=true"): {
                "current_ref": REF,
                "conversations": [
                    {"ref": REF, "title": "Planning", "busy": True},
                    {"ref": REF2, "title": "Trips"},
                ],
            },
        })
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "list", "")
        self.assertIn(f"→ {REF} — Planning (server-current) [busy]", out)
        self.assertIn(f"· {REF2} — Trips", out)

    def test_settings_commands(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertIn("verbosity: all", svc.on_command(CHAT, "verbosity", ""))
        svc.on_command(CHAT, "verbosity", "last")
        self.assertEqual(chat.verbosity, "last")
        svc.on_command(CHAT, "auto", "none")
        self.assertEqual(chat.automation, "none")
        self.assertIn("Usage:", svc.on_command(CHAT, "auto", "bogus"))

    def test_interrupt_status_help_unknown(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertIn("Interrupt sent", svc.on_command(CHAT, "interrupt", ""))
        self.assertIn({"type": "interrupt", "conversation": REF},
                      chat.bus.sent)
        self.assertIn("tracking: " + REF, svc.on_command(CHAT, "status", ""))
        self.assertIn("/list", svc.on_command(CHAT, "help", ""))
        self.assertIn("Unknown command", svc.on_command(CHAT, "frobnicate", ""))

    def test_i_alias_interrupts(self):
        svc = make_service(self.tmp)
        chat = hello(svc, CHAT)
        self.assertIn("Interrupt sent", svc.on_command(CHAT, "i", ""))
        self.assertIn({"type": "interrupt", "conversation": REF},
                      chat.bus.sent)

    # -- tools-backed commands ------------------------------------------------

    def test_command_specs_match_commands(self):
        """The "/" menu advertises canonical names only — every spec
        resolves through COMMANDS and fits Telegram's limits; aliases
        stay out of the menu."""
        names = set()
        for name, desc in client.TelegramClient.COMMAND_SPECS:
            names.add(name)
            self.assertRegex(name, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(0 < len(desc) <= 256)
            self.assertIn(name, client.TelegramClient.COMMANDS)
        for alias in ("start", "ls", "conversations", "switch",
                      "couple", "stop", "i", "v", "automation"):
            self.assertNotIn(alias, names)

    def test_projects_lists_one_line_each(self):
        http = FakeHttp({("POST", "/tools/list_projects"): {
            "projects": [
                {"name": "web", "agent_user": "alice",
                 "repo": "git@h:org/web"},
                {"name": "ops", "path": "/srv/ops"},
            ]}})
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "projects", "")
        self.assertIn("web — alice — git@h:org/web", out)
        self.assertIn("ops — /srv/ops", out)

    def test_plans_renders_drafts_and_empty_state(self):
        http = FakeHttp({("POST", "/tools/list_plans"): {
            "plans": [
                {"name": "w-01/do-x.md",
                 "path": "docs/plans/w-01/do-x.md",
                 "dispatch": None},
                {"name": "w-01/do-y.md",
                 "path": "docs/plans/w-01/do-y.md",
                 "dispatch": {"state": "running", "agent": "devin"}},
            ]}})
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "plans", "")
        self.assertIn("w-01/do-x.md", out)
        self.assertIn("w-01/do-y.md — running (devin)", out)
        http.routes[("POST", "/tools/list_plans")] = {"plans": []}
        self.assertIn("No plan drafts",
                      svc.on_command(CHAT, "plans", ""))

    def test_queue_lists_lanes_and_forwards_project(self):
        http = FakeHttp({("POST", "/tools/plan_queue"): {
            "queues": [{
                "key": "web:main", "project": "web", "checkout": "main",
                "pending": 1,
                "entries": [
                    {"status": "dispatched", "phase": "running",
                     "plan_path": "/p/a.md", "agent": "devin"},
                    {"status": "pending", "phase": "pending",
                     "plan_path": "/p/b.md"},
                    {"status": "done", "phase": "done",
                     "plan_path": "/p/c.md", "merged": True},
                ],
            }]}})
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "queue", "")
        self.assertIn("web:main", out)
        self.assertIn("running — a.md (devin)", out)
        self.assertIn("pending — b.md", out)
        self.assertIn("done — c.md (merged)", out)
        _m, _p, body, _h = http.calls[-1]
        self.assertEqual(body["action"], "list")
        svc.on_command(CHAT, "queue", "web")
        self.assertEqual(http.calls[-1][2]["project"], "web")

    def test_sessions_render_live_first(self):
        http = FakeHttp({("POST", "/tools/agent_sessions"): {
            "sessions": [
                {"project": "web", "plan_path": "/p/old.md",
                 "state": "exited", "done": True},
                {"project": "web", "plan_path": "/p/live.md",
                 "state": "running", "agent": "devin", "done": False},
            ]}})
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "sessions", "web")
        self.assertIn("web — live — running (devin)", out)
        self.assertLess(out.index("live"), out.index("old"))
        self.assertEqual(http.calls[-1][2]["project"], "web")

    def test_tool_calls_send_the_tracked_conversation(self):
        """`X-Blue-Conversation` scopes /tools to the chat's tracked
        ref — the pin when decoupled, server-current when coupled."""
        http = FakeHttp({("POST", "/tools/list_plans"): {"plans": []}})
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)                       # coupled: REF
        svc.on_command(CHAT, "plans", "")
        self.assertEqual(
            http.calls[-1][3]["X-Blue-Conversation"], REF)
        svc.on_command(CHAT, "use", REF2)      # decoupled: pin REF2
        svc.on_command(CHAT, "plans", "")
        self.assertEqual(
            http.calls[-1][3]["X-Blue-Conversation"], REF2)

    def test_tool_error_surfaces_verbatim(self):
        http = FakeHttp({("POST", "/tools/agent_sessions"): {
            "error": "runner exploded", "message": "stack tail"}})
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "sessions", "")
        self.assertIn("runner exploded", out)
        self.assertIn("stack tail", out)

    def test_dispatch_resolves_plan_and_renders(self):
        http = FakeHttp({
            ("POST", "/tools/list_plans"): {"plans": [
                {"name": "w-01/foo.md",
                 "path": "docs/plans/w-01/foo.md",
                 "dispatch": None},
            ]},
            ("POST", "/tools/dispatch_plan"): {
                "dispatch_id": "d1", "blue_id": "b-7",
                "agent": "devin", "project": "web",
                "checkout": "main"},
        })
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "dispatch", "foo.md web")
        m, p, body, _h = http.calls[-1]
        self.assertEqual((m, p), ("POST", "/tools/dispatch_plan"))
        self.assertEqual(body["plan_path"], "docs/plans/w-01/foo.md")
        self.assertEqual(body["project"], "web")
        self.assertIn("Dispatched", out)
        self.assertIn("web", out)
        self.assertIn("b-7", out)

    def test_dispatch_usage_and_missing_plan(self):
        http = FakeHttp({
            ("POST", "/tools/list_plans"): {"plans": []},
            ("POST", "/tools/dispatch_plan"):
                {"error": "plan not found: x.md"},
        })
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        self.assertIn("Usage:",
                      svc.on_command(CHAT, "dispatch", "only-one"))
        out = svc.on_command(CHAT, "dispatch", "x.md proj")
        self.assertIn("plan not found", out)
        self.assertIn("/plans", out)

    def test_dispatch_dirty_checkout_offers_pre_setup(self):
        routes = {
            ("POST", "/tools/list_plans"): {"plans": []},
            ("POST", "/tools/dispatch_plan"): {
                "error": "project_dirty", "status": 409,
                "code": "dirty_checkout",
                "options": ["wipe", "preserve"],
                "message": "2 dirty file(s) on the checkout"},
        }
        http = FakeHttp(routes)
        svc = make_service(self.tmp, http=http)
        hello(svc, CHAT)
        out = svc.on_command(CHAT, "dispatch", "p.md web")
        self.assertIn("dirty", out)
        self.assertIn("pre_setup=wipe", out)
        self.assertIn("pre_setup=preserve", out)
        # The documented retry forwards pre_setup as a tool arg.
        routes[("POST", "/tools/dispatch_plan")] = {
            "dispatch_id": "d2", "blue_id": "b-8",
            "agent": "devin", "project": "web", "checkout": "main"}
        out = svc.on_command(CHAT, "dispatch",
                             "p.md web pre_setup=wipe")
        self.assertEqual(http.calls[-1][2]["pre_setup"], "wipe")
        self.assertIn("Dispatched", out)

    def test_split_kv_args(self):
        pos, opts = client.split_kv_args(
            "foo.md proj devin pre_setup=wipe --branch-mode from "
            "--model=x")
        self.assertEqual(pos, ["foo.md", "proj", "devin"])
        self.assertEqual(opts, {"pre_setup": "wipe",
                                "branch_mode": "from", "model": "x"})

    # -- misc -------------------------------------------------------------------

    def test_split_tg_respects_the_limit(self):
        text = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
        chunks = client.split_tg(text)
        self.assertTrue(all(len(c) <= client.TG_MAX_LEN for c in chunks))
        self.assertTrue(len(chunks) > 1)
        joined = "\n".join(chunks)
        for i in range(200):
            self.assertIn(f"line {i} ", joined)

    def test_state_file_roundtrip(self):
        state = self.tmp / "state.json"
        svc = make_service(self.tmp, state_file=str(state))
        chat = hello(svc, CHAT)
        svc.on_command(CHAT, "use", REF2)
        svc.on_command(CHAT, "verbosity", "last")
        data = json.loads(state.read_text())
        rec = data["chats"][str(CHAT)]
        self.assertEqual(rec["pin"], REF2)
        self.assertEqual(rec["verbosity"], "last")
        self.assertEqual(rec["automation"], "important")
        self.assertTrue(rec["receiving"])
        self.assertEqual(
            rec["idle_timeout_s"], client.IDLE_TIMEOUT_DEFAULT_S)
        self.assertIsInstance(rec["activity_at"], float)
        svc2 = make_service(self.tmp, state_file=str(state))
        chat2 = svc2.chat_for(CHAT)
        self.assertEqual(chat2.pin, REF2)
        self.assertEqual(chat2.verbosity, "last")


if __name__ == "__main__":
    unittest.main()
