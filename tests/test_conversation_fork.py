"""Conversation fork/quote — slice extraction, journal-anchor
pairing, full-fork step mapping, provenance and REST surface.

Run: uv run python -m unittest tests.test_conversation_fork -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from bluedirector.agent_chat import chat_blue_id
from bluedirector.secretary import ForkError
from bluedirector.server import api
from bluedirector.sessions import SessionStore
from tests.test_agent_chat import FakeBlueClient
from tests.test_conversation_agent_model import make_secretary


def _msg_records(records):
    return [
        r
        for r in records
        if r.get("kind") == "msg" and r.get("role") in ("user", "agent")
    ]


def _events(records, type_=None, frame_kind=None):
    out = []
    for r in records:
        if r.get("kind") != "event":
            continue
        if type_ is not None and r.get("type") != type_:
            continue
        if frame_kind is not None and (r.get("frame") or {}).get(
            "kind"
        ) != frame_kind:
            continue
        out.append(r)
    return out


class ForkTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = SessionStore(self.root / "conversations")
        self.fake = FakeBlueClient()
        self.sec = make_secretary(self.root, self.store, self.fake)

    def tearDown(self):
        self.sec.close()

    def _seed_conversation(self, title="src", turns=("uno", "dos")):
        ref = self.sec.new_session(title)["ref"]
        for t in turns:
            self.sec.respond(t)
        return ref


class QuoteForkTest(ForkTestBase):
    def test_fork_messages_pairs_bubbles_to_journal_events(self):
        ref = self._seed_conversation()
        records = self.store.records(ref)
        journal = [
            ((r.get("frame") or {}).get("kind"), r["id"])
            for r in _events(records, "journal")
        ]
        journal = [p for p in journal if p[0] in ("user_message", "message")]
        out = self.sec.fork_messages(ref)
        self.assertEqual(out["ref"], ref)
        msgs = out["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "agent"] * 2)
        self.assertEqual(
            [m["event_id"] for m in msgs], [jid for _, jid in journal]
        )

    def test_quote_fork_creates_seeded_conversation(self):
        ref = self._seed_conversation()
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        out = self.sec.fork_conversation(
            ref,
            mode="quote",
            anchor_event_id=anchor,
            before=1,
            after=1,
        )
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["messages"], 3)
        self.assertNotEqual(out["ref"], ref)
        # Switched to the new conversation.
        self.assertEqual(self.sec.session_info()["ref"], out["ref"])
        # The original is untouched.
        src = self.store.records(ref)
        self.assertEqual(len(_msg_records(src)), 4)
        # Seed: the quoted msg records + forked_from meta + notice.
        records = self.store.records(out["ref"])
        msgs = _msg_records(records)
        self.assertEqual([m["text"] for m in msgs], ["ok", "dos", "ok"])
        fork_meta = [
            r["forked_from"]
            for r in records
            if r.get("kind") == "meta" and r.get("forked_from")
        ]
        self.assertEqual(len(fork_meta), 1)
        self.assertEqual(fork_meta[0]["mode"], "quote")
        self.assertEqual(fork_meta[0]["ref"], ref)
        self.assertEqual(fork_meta[0]["title"], "src")
        # Synthetic journal frames render the same bubbles.
        frames = _events(records, "journal")
        self.assertEqual(
            [(f["frame"]["kind"], f["frame"]["data"]["text"]) for f in frames],
            [
                ("message", "ok"),
                ("user_message", "dos"),
                ("message", "ok"),
            ],
        )
        notes = _events(records, "notice")
        self.assertEqual(len(notes), 1)
        self.assertIn("Quoted 3 messages", notes[0]["text"])
        self.assertIn("src", notes[0]["text"])

    def test_quote_fork_clamps_ranges(self):
        ref = self._seed_conversation()
        anchor = self.sec.fork_messages(ref)["messages"][1]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="quote", anchor_event_id=anchor, before=99, after=99
        )
        self.assertEqual(out["messages"], 4)
        records = self.store.records(out["ref"])
        self.assertEqual(
            [m["text"] for m in _msg_records(records)],
            ["uno", "ok", "dos", "ok"],
        )

    def test_quote_fork_on_agent_bubble_anchor(self):
        ref = self._seed_conversation()
        anchor = self.sec.fork_messages(ref)["messages"][3]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="quote", anchor_event_id=anchor
        )
        records = self.store.records(out["ref"])
        self.assertEqual(
            [(m["role"], m["text"]) for m in _msg_records(records)],
            [("agent", "ok")],
        )

    def test_quote_fork_activate_false_does_not_switch(self):
        ref = self._seed_conversation()
        anchor = self.sec.fork_messages(ref)["messages"][0]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="quote", anchor_event_id=anchor, activate=False
        )
        self.assertEqual(self.sec.session_info()["ref"], ref)
        self.assertEqual(len(_msg_records(self.store.records(out["ref"]))), 1)

    def test_quote_fork_unknown_anchor_and_empty_history(self):
        ref = self._seed_conversation()
        with self.assertRaises(ForkError) as cm:
            self.sec.fork_conversation(
                ref, mode="quote", anchor_event_id=999999
            )
        self.assertEqual(cm.exception.detail["code"], "unknown_anchor")
        fresh = self.sec.new_session("empty")["ref"]
        with self.assertRaises(ForkError) as cm:
            self.sec.fork_conversation(
                fresh, mode="quote", anchor_event_id=1
            )
        self.assertEqual(cm.exception.detail["code"], "empty_history")

    def test_quote_fork_default_title_and_primer(self):
        ref = self._seed_conversation(title="deep dive")
        anchor = self.sec.fork_messages(ref)["messages"][0]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="quote", anchor_event_id=anchor
        )
        self.assertEqual(out["title"], "deep dive (quote)")
        # The first turn's primer names the forked source.
        primer = self.sec._agent_chat_primer()
        self.assertIn("forked from “deep dive”", primer)
        self.assertIn("extract of 1 message", primer)
        self.assertIn("user: uno", primer)


class FullForkTest(ForkTestBase):
    def _steps(self):
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "uno",
                "fork_target_node_id": 27,
            },
            {
                "step_id": "s-2",
                "kind": "prompt",
                "summary": "dos",
                "fork_target_node_id": 42,
            },
        ]

    def test_full_fork_binds_the_forked_session(self):
        ref = self._seed_conversation()
        self._steps()
        anchor = self.sec.fork_messages(ref)["messages"][0]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "full")
        # Anchored on "uno" -> the first prompt step.
        self.assertEqual(self.fake.fork_calls, [("devin-001", 27)])
        self.assertEqual(out["blue_id"], "devin-001-fork")
        # New conversation binds the fork, source keeps its session.
        self.assertEqual(self.sec._agent_chat.blue_id, "devin-001-fork")
        records = self.store.records(out["ref"])
        bound = chat_blue_id(records)
        self.assertEqual(bound, "devin-001-fork")
        self.assertEqual(chat_blue_id(self.store.records(ref)), "devin-001")
        # Records up to the anchor copied, meta regenerated.
        self.assertEqual(
            [(m["role"], m["text"]) for m in _msg_records(records)],
            [("user", "uno")],
        )
        self.assertIsNone(
            next(
                (
                    r
                    for r in records
                    if r.get("kind") == "meta" and r.get("title") == "src"
                ),
                None,
            )
        )
        meta = [
            r["forked_from"]
            for r in records
            if r.get("kind") == "meta" and r.get("forked_from")
        ][0]
        self.assertEqual(meta["mode"], "full")
        self.assertEqual(meta["from_blue_id"], "devin-001")
        self.assertEqual(meta["target"], 27)

    def test_full_fork_anchor_on_later_turn(self):
        ref = self._seed_conversation()
        self._steps()
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.assertEqual(self.fake.fork_calls, [("devin-001", 42)])
        self.assertEqual(out["messages"], 3)

    def test_full_fork_agent_bubble_snaps_to_its_turn(self):
        ref = self._seed_conversation()
        self._steps()
        # The second agent bubble belongs to the "dos" turn -> s-2.
        anchor = self.sec.fork_messages(ref)["messages"][3]["event_id"]
        self.sec.fork_conversation(ref, mode="full", anchor_event_id=anchor)
        self.assertEqual(self.fake.fork_calls, [("devin-001", 42)])

    def test_full_fork_no_steps_falls_back_to_quote(self):
        ref = self._seed_conversation()
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["fallback"], "quote")
        self.assertEqual(self.fake.fork_calls, [])
        records = self.store.records(out["ref"])
        self.assertEqual(len(_msg_records(records)), 3)

    def test_full_fork_unbound_session_falls_back_to_quote(self):
        ref = self.sec.new_session("no turns")["ref"]
        # A msg record with no journal pair: anchor on its stored
        # user_message echo instead.
        self.sec.conversation.add("user", "cli", "hola")
        self.sec.bus.emit("user_message", ref=ref, text="hola")
        anchor = _events(self.store.records(ref), "user_message")[0]["id"]
        out = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["fallback"], "quote")
        self.assertIn("no agent session", out["fallback_reason"])

    def test_full_fork_busy_source_refused(self):
        ref = self._seed_conversation()
        self._steps()
        anchor = self.sec.fork_messages(ref)["messages"][0]["event_id"]
        ctx = self.sec._contexts[ref]
        ctx.queue.append({"text": "x", "source": "cli"})
        try:
            with self.assertRaises(ForkError) as cm:
                self.sec.fork_conversation(
                    ref, mode="full", anchor_event_id=anchor
                )
            self.assertEqual(
                cm.exception.detail["code"], "conversation_busy"
            )
        finally:
            ctx.queue.clear()
        self.assertEqual(self.fake.fork_calls, [])


class NestedForkTest(ForkTestBase):
    """Fork/quote of conversations that are themselves seeded —
    every seeded bubble must anchor (journal pairing), a full fork
    counts only post-seed turns, and a degraded full fork keeps the
    requested ``(fork)`` title suffix."""

    def _quote(self, ref, anchor_i, before=0, after=0, **kw):
        anchor = self.sec.fork_messages(ref)["messages"][anchor_i][
            "event_id"
        ]
        return self.sec.fork_conversation(
            ref,
            mode="quote",
            anchor_event_id=anchor,
            before=before,
            after=after,
            **kw,
        )

    def test_quote_of_quote_pairs_every_bubble(self):
        ref = self._seed_conversation()
        quoted = self._quote(ref, 0, after=3)
        out = self.sec.fork_messages(quoted["ref"])
        self.assertEqual(
            [m["role"] for m in out["messages"]], ["user", "agent"] * 2
        )
        self.assertTrue(all(m["event_id"] for m in out["messages"]))
        # Quote the quote back — an agent bubble anchors fine.
        nested = self._quote(quoted["ref"], 1)
        self.assertEqual(
            [m["text"] for m in _msg_records(self.store.records(nested["ref"]))],
            ["ok"],
        )
        self.assertTrue(
            all(
                m["event_id"]
                for m in self.sec.fork_messages(nested["ref"])["messages"]
            )
        )

    def test_pre_fix_seed_layout_pairs_via_fallback(self):
        """A quote seeded before the interleaved-seed fix stored all
        msg records first and the journal frames after — the ordinal
        fallback still anchors its agent bubbles."""
        session = self.store.create("legacy seed")
        msgs = [
            ("user", "uno"),
            ("agent", "ok"),
            ("user", "dos"),
            ("agent", "ok"),
        ]
        for role, text in msgs:
            session.append(
                {
                    "kind": "msg",
                    "role": role,
                    "source": "fork",
                    "text": text,
                    "ts": "2026-01-01T00:00:00",
                }
            )
        session.append(
            {
                "kind": "meta",
                "forked_from": {"mode": "quote", "ref": "x", "messages": 4},
            }
        )
        for n, (role, text) in enumerate(msgs):
            session.append(
                {
                    "kind": "event",
                    "id": self.sec.bus.ids.next(),
                    "ref": session.ref,
                    "type": "journal",
                    "frame": {
                        "seq": n + 1,
                        "kind": "user_message"
                        if role == "user"
                        else "message",
                        "data": {"text": text},
                    },
                }
            )
        out = self.sec.fork_messages(session.ref)
        self.assertTrue(all(m["event_id"] for m in out["messages"]))
        quoted = self._quote(session.ref, 1)
        self.assertEqual(
            [m["text"] for m in _msg_records(self.store.records(quoted["ref"]))],
            ["ok"],
        )

    def test_full_fork_on_quote_seeded_counts_post_seed_turns(self):
        ref = self._seed_conversation()
        quoted = self._quote(ref, 0, after=3)
        # The first turn on the seed binds a fresh session whose
        # journal covers only that turn — the seeded prefix must not
        # enter the anchor mapping.
        self.sec.respond("tres")
        # A quote seed binds a FRESH session — its steps cover only
        # post-seed turns.
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "tres",
                "fork_target_node_id": 42,
            }
        ]
        anchor = self.sec.fork_messages(quoted["ref"])["messages"][5][
            "event_id"
        ]
        out = self.sec.fork_conversation(
            quoted["ref"], mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "full")
        bound = chat_blue_id(self.store.records(quoted["ref"]))
        self.assertEqual(self.fake.fork_calls, [(bound, 42)])
        self.assertEqual(out["title"], "src (quote) (fork)")

    def test_full_fork_anchor_inside_seed_degrades_to_quote(self):
        ref = self._seed_conversation()
        quoted = self._quote(ref, 0, after=3)
        self.sec.respond("tres")
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "tres",
                "fork_target_node_id": 42,
            }
        ]
        # Anchor on a seeded bubble — it was never a turn of the
        # bound session, so a full fork degrades to a quote titled
        # after the requested mode.
        anchor = self.sec.fork_messages(quoted["ref"])["messages"][0][
            "event_id"
        ]
        out = self.sec.fork_conversation(
            quoted["ref"], mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["fallback"], "quote")
        self.assertEqual(out["title"], "src (quote) (fork)")
        self.assertEqual(self.fake.fork_calls, [])

    def test_full_fork_on_full_forked_uses_post_seed_steps(self):
        ref = self._seed_conversation()
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "uno",
                "fork_target_node_id": 27,
            },
            {
                "step_id": "s-2",
                "kind": "prompt",
                "summary": "dos",
                "fork_target_node_id": 42,
            },
        ]
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        forked = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.assertEqual(forked["mode"], "full")
        bound = forked["blue_id"]
        # A post-seed turn lands on the fork's fresh journal.
        self.sec.respond("tres")
        # The forked session's steps still list the copied prefix up
        # to the seed target (42) plus the new turn's step.
        self.fake.step_list.append(
            {
                "step_id": "s-3",
                "kind": "prompt",
                "summary": "tres",
                "fork_target_node_id": 99,
            }
        )
        anchor = self.sec.fork_messages(forked["ref"])["messages"][3][
            "event_id"
        ]
        out = self.sec.fork_conversation(
            forked["ref"], mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "full")
        self.assertEqual(self.fake.fork_calls[-1], (bound, 99))

    def test_full_fork_on_full_forked_prefix_anchor_degrades(self):
        ref = self._seed_conversation()
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "uno",
                "fork_target_node_id": 27,
            },
            {
                "step_id": "s-2",
                "kind": "prompt",
                "summary": "dos",
                "fork_target_node_id": 42,
            },
        ]
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        forked = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        # Anchoring inside the copied prefix counts zero post-seed
        # turns — degrades to a quote.
        anchor = self.sec.fork_messages(forked["ref"])["messages"][0][
            "event_id"
        ]
        out = self.sec.fork_conversation(
            forked["ref"], mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["title"], "src (fork) (fork)")

    def test_full_fork_seed_boundary_step_missing_degrades(self):
        ref = self._seed_conversation()
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "uno",
                "fork_target_node_id": 27,
            },
            {
                "step_id": "s-2",
                "kind": "prompt",
                "summary": "dos",
                "fork_target_node_id": 42,
            },
        ]
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        forked = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.sec.respond("tres")
        # A rebound session whose steps don't reach the recorded
        # target can't align post-seed frames — degrade, don't guess.
        self.fake.step_list = [
            {
                "step_id": "s-9",
                "kind": "prompt",
                "summary": "tres",
                "fork_target_node_id": 99,
            }
        ]
        anchor = self.sec.fork_messages(forked["ref"])["messages"][3][
            "event_id"
        ]
        out = self.sec.fork_conversation(
            forked["ref"], mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["title"], "src (fork) (fork)")

    def test_degraded_full_fork_titles_after_requested_mode(self):
        ref = self._seed_conversation()
        anchor = self.sec.fork_messages(ref)["messages"][2]["event_id"]
        out = self.sec.fork_conversation(
            ref, mode="full", anchor_event_id=anchor
        )
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["fallback"], "quote")
        self.assertEqual(out["title"], "src (fork)")


class ConversationHistoryToolTest(ForkTestBase):
    def test_reads_other_conversations(self):
        a = self._seed_conversation(title="alpha", turns=("uno",))
        b = self.sec.new_session("beta")["ref"]
        out = self.sec._tool_conversation_history(a)
        self.assertEqual(out["ref"], a)
        self.assertEqual(out["title"], "alpha")
        self.assertEqual(
            [(m["role"], m["text"]) for m in out["messages"]],
            [("user", "uno"), ("agent", "ok")],
        )
        self.assertFalse(out["has_more"])
        # The other conversation is untouched.
        self.assertEqual(self.sec.session_info()["ref"], b)

    def test_paging_and_errors(self):
        a = self._seed_conversation(turns=("uno", "dos", "tres"))
        out = self.sec._tool_conversation_history(a, n="2")
        self.assertEqual(len(out["messages"]), 2)
        self.assertTrue(out["has_more"])
        older = self.sec._tool_conversation_history(
            a, n="10", before=str(out["messages"][0]["i"])
        )
        self.assertEqual(
            [m["text"] for m in older["messages"]],
            ["uno", "ok", "dos", "ok"],
        )
        bad = self.sec._tool_conversation_history("nope")
        self.assertIn("error", bad)


class ForkRestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.fake = FakeBlueClient()
        self.sec = make_secretary(root, client=self.fake)
        self.addCleanup(self.sec.close)
        api.state.secretary = self.sec
        self.http = TestClient(api)
        self.sec.new_session("src")
        self.sec.respond("uno")
        self.ref = self.sec.session_info()["ref"]

    def _anchor(self):
        r = self.http.get(
            f"/conversations/{quote(self.ref, safe='')}/fork/messages"
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["messages"][0]["event_id"]

    def test_fork_quote(self):
        r = self.http.post(
            f"/conversations/{quote(self.ref, safe='')}/fork",
            json={
                "mode": "quote",
                "anchor_event_id": self._anchor(),
                "before": 0,
                "after": 0,
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual(out["mode"], "quote")
        self.assertEqual(out["title"], "src (quote)")

    def test_fork_full(self):
        self.fake.step_list = [
            {
                "step_id": "s-1",
                "kind": "prompt",
                "summary": "uno",
                "fork_target_node_id": 27,
            }
        ]
        r = self.http.post(
            f"/conversations/{quote(self.ref, safe='')}/fork",
            json={"mode": "full", "anchor_event_id": self._anchor()},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["mode"], "full")
        self.assertEqual(r.json()["blue_id"], "devin-001-fork")

    def test_fork_errors(self):
        r = self.http.post(
            "/conversations/nope%23nope/fork",
            json={"mode": "quote", "anchor_event_id": 1},
        )
        self.assertEqual(r.status_code, 404)
        r = self.http.post(
            f"/conversations/{quote(self.ref, safe='')}/fork",
            json={"mode": "quote", "anchor_event_id": 424242},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["code"], "unknown_anchor")
        r = self.http.post(
            f"/conversations/{quote(self.ref, safe='')}/fork",
            json={"mode": "sideways", "anchor_event_id": self._anchor()},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["code"], "invalid_mode")


if __name__ == "__main__":
    unittest.main()
