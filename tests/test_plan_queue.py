"""Plan dispatch queues — serial chained plans per (project, checkout).

Covers lane keying/isolation, enqueue auto-dispatch, reorder/remove/
clear, secretary-judged advance (sidecar commit + branch chaining),
failure/interruption stop semantics, persistence across restart and
the REST surface.

Run: uv run python -m unittest tests.test_plan_queue -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from tests.blue_fakes import make_echo_secretary, make_runner
from bluedirector.sidecar_client import BlueApiError
from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.plan_paths import resolve_plan_path
from bluedirector.plan_queue import PlanQueue, PlanQueueError, entry_phase
from bluedirector.server import api
from bluedirector.sessions import SessionStore

CAPS = {"capabilities": ["repo_admin", "repo_commit", "worktree"]}


def _make_queue(
    tmp: Path, *, store=None, projects=("proj",), bus=None, plans_dir=None
):
    """PlanQueue over a fake-sidecar runner; repo_commit canned.
    ``on_start`` is wired to ``note_started`` like the secretary's
    ``notify_started`` — every dispatch passes the chain-reset hook."""
    runner, client = make_runner(
        tmp, projects=projects, bus=bus, config_payload={}
    )
    client.push_result = dict(CAPS)
    client.repo_results["repo_commit"] = {
        "committed": True,
        "branch": "feat-one",
        "head": "sha1",
    }
    q = PlanQueue(runner, store=store, bus=bus, plans_dir=plans_dir)
    runner.on_start = q.note_started
    runner.on_resume = q.note_resumed
    return runner, client, q


_EXIT_STATE = {
    "turn_result": "idle",
    "error": "error",
    "interrupted": "interrupted",
}


def _finish(runner, client, dispatch_id, kind="turn_result"):
    """Mark a dispatch terminal — registry flag + sidecar state the
    busy guard reads."""
    d = runner.registry.get(dispatch_id)
    assert d is not None
    d.done = True
    d.exit_kind = kind
    client.sessions[d.blue_id]["state"] = _EXIT_STATE[kind]
    return d


def _git(d: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(d), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _seed_repo(d: Path) -> str:
    """A git repo on `main` with one commit — returns the base sha."""
    _git(d, "init", "-b", "main")
    _git(d, "config", "user.email", "agent@test")
    _git(d, "config", "user.name", "agent")
    _git(d, "commit", "--allow-empty", "-m", "base")
    return _git(d, "rev-parse", "HEAD")


class EnqueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_head_dispatches_right_away(self):
        runner, client, q = _make_queue(self.tmp)
        res = q.enqueue("/p/one.md", "proj")
        self.assertTrue(res["queued"])
        self.assertTrue(res["dispatched"])
        self.assertEqual(res["entry"]["status"], "dispatched")
        kw = client.created[0]
        self.assertTrue(kw["cwd"].endswith("/proj"))
        # First dispatch of a chain keeps its own branch options.
        self.assertIsNone(kw["branch_mode"])

    def test_next_entries_wait_in_order(self):
        runner, client, q = _make_queue(self.tmp)
        q.enqueue("/p/one.md", "proj")
        res = q.enqueue("/p/two.md", "proj")
        self.assertTrue(res["queued"])
        self.assertNotIn("dispatched", res)
        self.assertEqual(len(client.created), 1)
        lane = q.lanes()[0]
        self.assertEqual(lane["key"], "proj:main")
        self.assertEqual(
            [e["status"] for e in lane["entries"]],
            ["dispatched", "pending"],
        )

    def test_busy_checkout_keeps_head_pending(self):
        # A loose dispatch on the same checkout heads the lane — the
        # enqueue waits behind it instead of attempting a dispatch.
        runner, client, q = _make_queue(self.tmp)
        runner.start("/p/busy.md", project="proj")
        res = q.enqueue("/p/one.md", "proj")
        self.assertTrue(res["queued"])
        self.assertNotIn("dispatch", res)
        self.assertEqual(len(client.created), 1)
        lane = q.lanes()[0]
        self.assertEqual(
            [e["status"] for e in lane["entries"]],
            ["dispatched", "pending"],
        )

    def test_checkout_lanes_are_isolated(self):
        runner, client, q = _make_queue(self.tmp)
        a = q.enqueue("/p/a.md", "proj", checkout="main")
        b = q.enqueue("/p/b.md", "proj", checkout="proj-1")
        self.assertTrue(a["dispatched"])
        self.assertTrue(b["dispatched"])
        self.assertEqual(
            sorted(l["key"] for l in q.lanes()),
            ["proj:main", "proj:proj-1"],
        )
        # The worktree lane's dispatch pinned the sibling cwd.
        self.assertTrue(client.created[1]["cwd"].endswith("/proj-1"))

    def test_unknown_checkout_rejected(self):
        runner, client, q = _make_queue(self.tmp)
        with self.assertRaises(Exception):
            q.enqueue("/p/x.md", "proj", checkout="other-9")


class AdvanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)

    def _dispatched(self, plan="/p/one.md"):
        return self.q.enqueue(plan, "proj")["entry"]

    def test_advance_commits_then_chains(self):
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj", branch_mode="chain")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertTrue(out["advanced"])
        name, call = self.client.repo_calls[-1]
        self.assertEqual(name, "repo_commit")
        self.assertEqual(call["project"], "proj")
        self.assertEqual(call["checkout"], "main")
        nxt = out["dispatch"]
        self.assertTrue(nxt["dispatched"])
        self.assertEqual(nxt["chained_from"], "feat-one")
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "feat-one")
        self.assertEqual(kw["branch_fetch"], "false")

    def test_advance_records_branch_on_entry(self):
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.q.advance("proj:main")
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "done")
        self.assertEqual(lane["entries"][0]["branch"], "feat-one")

    def test_commit_failure_stops_chain(self):
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.client.repo_fail = BlueApiError(500, "commit exploded")
        before = len(self.client.created)
        with self.assertRaises(BlueApiError):
            self.q.advance("proj:main")
        # Head stays dispatched (retryable), nothing else dispatched.
        self.assertEqual(len(self.client.created), before)
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "dispatched")

    def test_advance_refuses_live_head(self):
        self._dispatched()
        with self.assertRaises(PlanQueueError):
            self.q.advance("proj:main")

    def test_error_finish_fails_entry_and_stops(self):
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(self.runner, self.client, e1["dispatch_id"], kind="error")
        lane = self.q.mark_finished(d)
        self.assertTrue(lane["stopped"])
        self.assertEqual(lane["pending"], 1)
        with self.assertRaises(PlanQueueError):
            self.q.advance("proj:main")
        self.assertEqual(len(self.client.created), 1)

    def test_interrupted_finish_stops(self):
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"], kind="interrupted")
        self.q.mark_finished(d)
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "failed")
        self.assertEqual(lane["entries"][0]["result"], "interrupted")

    def _resume(self, entry):
        """A follow-up message re-activates the terminal session."""
        d = self.runner.send(entry["dispatch_id"], "keep going")
        self.client.sessions[d.blue_id]["state"] = "running"
        return d

    def test_interrupt_resume_finish_revives_and_advances(self):
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj", branch_mode="chain")
        d = _finish(
            self.runner, self.client, e1["dispatch_id"], kind="interrupted"
        )
        lane = self.q.mark_finished(d)
        self.assertTrue(lane["stopped"])
        with self.assertRaises(PlanQueueError):
            self.q.advance("proj:main")
        # The resume flips the entry back to dispatched right away —
        # no lane reset, the pending plan stays queued.
        self._resume(e1)
        entries = self.q.lanes()[0]["entries"]
        self.assertEqual(entries[0]["status"], "dispatched")
        self.assertEqual(entries[0]["id"], e1["id"])
        self.assertEqual(entries[1]["status"], "pending")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        lane = self.q.mark_finished(d)
        self.assertFalse(lane["stopped"])
        entries = self.q.lanes()[0]["entries"]
        self.assertEqual(entries[0]["status"], "dispatched")
        self.assertIn("awaiting judgment", entries[0]["result"])
        out = self.q.advance("proj:main")
        self.assertEqual(self.client.repo_calls[-1][0], "repo_commit")
        self.assertTrue(out["dispatch"]["dispatched"])
        self.assertEqual(out["dispatch"]["chained_from"], "feat-one")
        entries = self.q.lanes()[0]["entries"]
        self.assertEqual(entries[0]["status"], "done")
        self.assertEqual(entries[1]["status"], "dispatched")

    def test_failed_entry_revives_on_turn_result_without_resume_hook(self):
        # Self-healing regardless of how the session was resumed: the
        # finish alone revives an entry failed by an `error` exit.
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(self.runner, self.client, e1["dispatch_id"], kind="error")
        self.q.mark_finished(d)
        self.runner.on_resume = None
        self._resume(e1)
        self.assertEqual(
            self.q.lanes()[0]["entries"][0]["status"], "failed"
        )
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        lane = self.q.mark_finished(d)
        self.assertFalse(lane["stopped"])
        entry = self.q.lanes()[0]["entries"][0]
        self.assertEqual(entry["status"], "dispatched")
        self.assertEqual(
            entry["result"], "resumed — turn ended, awaiting judgment"
        )
        self.assertTrue(self.q.advance("proj:main")["advanced"])

    def test_error_resume_keeps_failed_until_finish(self):
        # Only interrupt-fails revive at resume time.
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"], kind="error")
        self.q.mark_finished(d)
        self._resume(e1)
        self.assertEqual(
            self.q.lanes()[0]["entries"][0]["status"], "failed"
        )

    def test_interrupt_resume_then_error_stays_failed(self):
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(
            self.runner, self.client, e1["dispatch_id"], kind="interrupted"
        )
        self.q.mark_finished(d)
        self._resume(e1)
        d = _finish(self.runner, self.client, e1["dispatch_id"], kind="error")
        lane = self.q.mark_finished(d)
        self.assertTrue(lane["stopped"])
        entry = self.q.lanes()[0]["entries"][0]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["result"], "error")
        with self.assertRaises(PlanQueueError):
            self.q.advance("proj:main")
        self.assertEqual(len(self.client.created), 1)

    def test_fail_action_marks_and_stops(self):
        self._dispatched()
        out = self.q.fail("proj:main", "half done")
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "failed")
        self.assertEqual(lane["entries"][0]["result"], "half done")
        self.assertEqual(out["failed"], lane["entries"][0]["id"])

    def test_advance_on_empty_lane_is_noop(self):
        self._dispatched()
        d = _finish(self.runner, self.client, self.q.lanes()[0]["entries"][0]["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertTrue(out["drained"])

    def test_drained_lane_runs_checkout_cleanup(self):
        # Queue drained ⇒ the checkout STAYS on the worker's branch
        # (keep_branch — returning to the default is the merge
        # action's job); the done entries' branches are still the
        # delete candidates (LOCAL only — repo_branch cleanup).
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.client.repo_results["repo_branch"] = {
            "default": "main",
            "deleted": ["feat-one"],
            "skipped": [],
        }
        out = self.q.advance("proj:main")
        self.assertTrue(out["drained"])
        name, call = self.client.repo_calls[-1]
        self.assertEqual(name, "repo_branch")
        self.assertEqual(call["action"], "cleanup")
        self.assertEqual(call["checkout"], "main")
        self.assertEqual(call["branches"], ["feat-one"])
        self.assertTrue(call["keep_branch"])
        self.assertEqual(out["cleanup"]["deleted"], ["feat-one"])

    def test_advance_republishes_committed_head(self):
        # _finish_publish pushed the worker's declared branch BEFORE
        # the chain's branch-commit — the publisher hook re-pushes
        # the committed branch/head so the store ref doesn't lag.
        seen = []

        def pub(entry, committed):
            seen.append((dict(entry), dict(committed)))
            return {"note": "republished feat-one"}

        self.q.publisher = pub
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertEqual(len(seen), 1)
        entry, committed = seen[0]
        self.assertEqual(committed["branch"], "feat-one")
        self.assertEqual(committed["head"], "sha1")
        self.assertEqual(entry["branch"], "feat-one")
        self.assertEqual(out["publish"]["note"], "republished feat-one")

    def test_commit_publish_failure_does_not_break_advance(self):
        def boom(entry, committed):
            raise BlueApiError(400, "push exploded")

        self.q.publisher = boom
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertTrue(out["drained"])
        self.assertEqual(out["publish"]["error"], "BlueApiError")
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "done")

    def test_undrained_lane_skips_cleanup(self):
        e1 = self._dispatched()
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertNotIn("cleanup", out)
        self.assertNotIn(
            "repo_branch", [n for n, _ in self.client.repo_calls]
        )

    def test_cleanup_failure_does_not_break_advance(self):
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)

        def boom(*a, **kw):
            raise BlueApiError(409, {"code": "checkout_busy"})

        self.runner.repo_cleanup = boom
        out = self.q.advance("proj:main")
        self.assertTrue(out["drained"])
        self.assertEqual(out["cleanup"]["error"], "BlueApiError")

    def test_finish_record_carries_agent_and_model(self):
        # Enqueued without agent/model — mark_finished stamps them
        # from the dispatch so `list` shows who produced the branch.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.assertNotIn("agent", e1)
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        entry = self.q.lanes()[0]["entries"][0]
        self.assertEqual(entry.get("agent"), d.agent)
        self.assertEqual(entry.get("model"), d.model)

    def test_enqueue_on_drained_lane_continues_chain(self):
        # A lane whose entries all finished is idle — a new enqueue
        # auto-dispatches and still chains off the last branch
        # when it asks for branch_mode=chain (drain=never keeps the
        # done predecessor the link needs).
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.q.advance("proj:main")
        res = self.q.enqueue(
            "/p/two.md", "proj", branch_mode="chain", drain="never"
        )
        self.assertTrue(res["dispatched"])
        self.assertEqual(res["dispatch"]["chained_from"], "feat-one")
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "feat-one")


    def _done_then_enqueue(self, **kw):
        """Run one plan to `done` (branch feat-one), then enqueue the
        next with ``kw`` — it heads the idle lane and dispatches.
        ``drain="never"`` keeps the done predecessor on the record
        so chain/base assertions still see it."""
        e1 = self._dispatched()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.q.advance("proj:main")
        kw.setdefault("drain", "never")
        return self.q.enqueue("/p/two.md", "proj", **kw)

    def test_chain_mode_links_onto_prev_branch(self):
        res = self._done_then_enqueue(branch_mode="chain")
        self.assertEqual(res["dispatch"]["chained_from"], "feat-one")
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "feat-one")
        self.assertEqual(kw["branch_fetch"], "false")
        self.assertEqual(res["entry"]["chained_from"], "feat-one")
        self.assertEqual(res["entry"]["effective_branch_base"], "feat-one")
        self.assertNotIn("branch_base", res["entry"])

    def test_chain_mode_with_branch_base_rejected(self):
        before = len(self.client.created)
        with self.assertRaises(PlanQueueError):
            self.q.enqueue(
                "/p/one.md", "proj", branch_mode="chain", branch_base="main"
            )
        self.assertEqual(len(self.client.created), before)
        self.assertEqual(self.q.lanes(), [])

    def test_explicit_base_never_chains(self):
        res = self._done_then_enqueue(
            branch_mode="from", branch_base="main", branch_fetch="true"
        )
        self.assertIsNone(res["dispatch"]["chained_from"])
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "main")
        self.assertEqual(kw["branch_fetch"], "true")
        # The request record keeps the requested base.
        self.assertEqual(res["entry"]["branch_base"], "main")
        self.assertNotIn("chained_from", res["entry"])

    def test_no_options_dispatches_fresh(self):
        res = self._done_then_enqueue()
        self.assertIsNone(res["dispatch"]["chained_from"])
        kw = self.client.created[-1]
        self.assertIsNone(kw["branch_mode"])
        self.assertIsNone(kw["branch_base"])
        self.assertIsNone(kw["branch_fetch"])

    def test_chain_without_committed_prev_dispatches_fresh(self):
        res = self.q.enqueue("/p/one.md", "proj", branch_mode="chain")
        self.assertTrue(res["dispatched"])
        self.assertIsNone(res["dispatch"]["chained_from"])
        kw = self.client.created[-1]
        self.assertIsNone(kw["branch_mode"])
        self.assertIsNone(kw["branch_base"])


class ChainByDefaultTest(unittest.TestCase):
    """Entries that actually queue stamp ``branch_mode="chain"`` at
    enqueue — an unrelated branch belongs on another workstream;
    explicit options opt out, an idle-lane append stays fresh."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)

    def _finish_head(self, entry, kind="turn_result"):
        d = _finish(self.runner, self.client, entry["dispatch_id"], kind)
        self.q.mark_finished(d)
        return d

    def test_queued_entry_stamps_chain_and_links(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        res = self.q.enqueue("/p/two.md", "proj")
        # The persisted entry is self-describing — `list` shows the
        # effective mode.
        self.assertEqual(res["entry"]["branch_mode"], "chain")
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][1]["branch_mode"], "chain")
        self._finish_head(e1)
        out = self.q.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])
        self.assertEqual(out["dispatch"]["chained_from"], "feat-one")
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "feat-one")

    def test_explicit_options_opt_out(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        res = self.q.enqueue("/p/two.md", "proj", branch_mode="new")
        self.assertEqual(res["entry"]["branch_mode"], "new")
        res = self.q.enqueue(
            "/p/three.md", "proj", branch_mode="from", branch_base="main"
        )
        self.assertEqual(res["entry"]["branch_mode"], "from")
        self.assertEqual(res["entry"]["branch_base"], "main")
        self._finish_head(e1)
        out = self.q.advance("proj:main")
        self.assertIsNone(out["dispatch"]["chained_from"])
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "new")
        self.assertIsNone(kw["branch_base"])

    def test_branch_name_does_not_opt_out(self):
        # branch_name renames the link target — still a chain.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        res = self.q.enqueue("/p/two.md", "proj", branch_name="feat-two")
        self.assertEqual(res["entry"]["branch_mode"], "chain")
        self._finish_head(e1)
        out = self.q.advance("proj:main")
        self.assertEqual(out["dispatch"]["chained_from"], "feat-one")
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_name"], "feat-two")

    def test_idle_lane_enqueue_stays_fresh(self):
        # A lane whose entries are all terminal is a new chain start —
        # no implicit chain behind drained work.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self._finish_head(e1)
        self.q.advance("proj:main")
        res = self.q.enqueue("/p/two.md", "proj")
        self.assertTrue(res["dispatched"])
        self.assertNotIn("branch_mode", res["entry"])
        self.assertIsNone(self.client.created[-1]["branch_mode"])


class DivergenceGuardQueueTest(unittest.TestCase):
    """Queue interplay for the dispatch-side guard: a stamped/opted
    chain rides through, a fresh-off-default pending head refuses
    and stays pending; the consent flag lives on the entry."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)
        self.repo = self.tmp / "projects" / "proj"
        _seed_repo(self.repo)

    def _unmerged(self, name="feat-x") -> str:
        _git(self.repo, "checkout", "-b", name)
        _git(self.repo, "commit", "--allow-empty", "-m", "side work")
        head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "main")
        return head

    def test_head_dispatch_blocked_when_diverged(self):
        self._unmerged("feat-x")
        res = self.q.enqueue("/p/one.md", "proj")
        self.assertTrue(res["queued"])
        self.assertFalse(res["dispatched"])
        disp = res["dispatch"]
        self.assertIn("divergent_branches:", disp["error"])
        self.assertEqual(disp["branches"], ["feat-x"])
        # The entry stays pending — merge/chain/archive/diverge is a
        # user decision, never an auto-remedy.
        self.assertEqual(res["entry"]["status"], "pending")

    def test_consent_flag_dispatches_and_is_recorded(self):
        self._unmerged("feat-x")
        res = self.q.enqueue("/p/one.md", "proj", divergence="allow")
        self.assertTrue(res["dispatched"])
        self.assertEqual(res["entry"]["divergence"], "allow")

    def test_advance_guard_leaves_entry_pending(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        # Queued while the repo was clean; divergence lands before
        # the advance dispatches the opted-out fresh head.
        res = self.q.enqueue("/p/two.md", "proj", branch_mode="new")
        self._unmerged("feat-x")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        disp = out["dispatch"]
        self.assertFalse(disp["dispatched"])
        self.assertIn("divergent_branches:", disp["error"])
        self.assertIn("feat-x", disp["branches"])
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][1]["status"], "pending")

    def test_advance_consent_entry_dispatches(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        res = self.q.enqueue(
            "/p/two.md", "proj", branch_mode="new", divergence="allow"
        )
        self._unmerged("feat-x")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])

    def test_chain_default_survives_divergence(self):
        # The default-stamped chain dispatches from+base — exempt
        # from the guard even with unmerged work on the checkout.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        res = self.q.enqueue("/p/two.md", "proj")
        self.assertEqual(res["entry"]["branch_mode"], "chain")
        self._unmerged("feat-x")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])
        self.assertEqual(out["dispatch"]["chained_from"], "feat-one")


class MergedTest(unittest.TestCase):
    """Rebase-on-merge: a drained chain whose tip already reached
    main restarts the next enqueue off the repo's default branch
    instead of chaining, and `list` reports per-entry `merged`."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)
        self.repo = self.tmp / "projects" / "proj"
        _seed_repo(self.repo)

    def _commit_done(self, head: str, branch: str = "feat-one", **kw):
        """Run one plan to `done`, with repo_commit reporting the
        real sha/branch the merge tests compare. ``kw`` passes
        through to the enqueue (e.g. divergence="allow" — a fresh
        dispatch on a checkout that already holds unmerged work)."""
        self.client.repo_results["repo_commit"] = {
            "committed": True,
            "branch": branch,
            "head": head,
        }
        e1 = self.q.enqueue("/p/one.md", "proj", **kw)["entry"]
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.q.advance("proj:main")
        return e1

    def _feat_tip(self, merged: bool) -> str:
        """A branch with one extra commit — merged into main or
        left dangling, per `merged`."""
        _git(self.repo, "checkout", "-b", "feat-one")
        _git(self.repo, "commit", "--allow-empty", "-m", "feat")
        head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "main")
        if merged:
            _git(self.repo, "merge", "--ff-only", "feat-one")
        return head

    def test_merged_tip_rebases_next_enqueue(self):
        head = self._feat_tip(merged=True)
        self._commit_done(head)
        res = self.q.enqueue(
            "/p/two.md", "proj", branch_mode="chain", drain="never"
        )
        self.assertTrue(res["dispatched"])
        # No chaining — the dispatch reads like a fresh chain head
        # with the resolved default branch recorded as its base.
        self.assertIsNone(res["dispatch"]["chained_from"])
        self.assertEqual(res["dispatch"]["rebased"], "main")
        kw = self.client.created[-1]
        self.assertIsNone(kw["branch_mode"])
        self.assertEqual(kw["branch_base"], "main")
        # The request record stays untouched — the resolved base
        # lands under effective_branch_base.
        self.assertEqual(res["entry"]["branch_mode"], "chain")
        self.assertNotIn("branch_base", res["entry"])
        self.assertEqual(res["entry"]["effective_branch_base"], "main")

    def test_unmerged_tip_keeps_chaining(self):
        head = self._feat_tip(merged=False)
        # feat-one is unmerged at dispatch time — the guard consents
        # here because the test needs that exact shape.
        self._commit_done(head, divergence="allow")
        res = self.q.enqueue(
            "/p/two.md", "proj", branch_mode="chain", drain="never"
        )
        self.assertTrue(res["dispatched"])
        self.assertEqual(res["dispatch"]["chained_from"], "feat-one")
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "feat-one")

    def test_lane_entries_report_merged(self):
        head = self._feat_tip(merged=True)
        self._commit_done(head)
        self.q.enqueue("/p/two.md", "proj", drain="never")
        entries = self.q.lanes()[0]["entries"]
        self.assertTrue(entries[0]["merged"])
        # Entries without a committed head never report merged.
        self.assertFalse(entries[1]["merged"])

    def test_unmerged_entry_reports_false(self):
        head = self._feat_tip(merged=False)
        self._commit_done(head, divergence="allow")
        entries = self.q.lanes()[0]["entries"]
        self.assertFalse(entries[0]["merged"])


class ResetTest(unittest.TestCase):
    """A lane is the checkout's current chain, not a history — a
    dispatch that is not the queue's own advance resets it (the
    checkout claim changed hands). ``runner.on_start`` is wired to
    ``note_started`` in ``_make_queue`` like ``notify_started``."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)

    def test_loose_dispatch_resets_dead_chain(self):
        # A dispatched head awaiting judgment plus its pending tail
        # die when a loose dispatch takes the checkout — the lane
        # becomes the new dispatch alone.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        d1 = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d1)
        d = self.runner.start("/p/loose.md", project="proj")
        lane = self.q.lanes()[0]
        self.assertEqual(len(lane["entries"]), 1)
        e = lane["entries"][0]
        self.assertEqual(e["status"], "dispatched")
        self.assertEqual(e["blue_id"], d.blue_id)
        self.assertEqual(e["plan_path"], "/p/loose.md")
        self.assertEqual(e["source"], "dispatch")

    def test_failed_chain_resets(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(
            self.runner, self.client, e1["dispatch_id"], kind="error"
        )
        self.q.mark_finished(d)
        # Stopped lane [failed, pending] — a loose dispatch resets it.
        self.runner.start("/p/loose.md", project="proj")
        lane = self.q.lanes()[0]
        self.assertEqual(len(lane["entries"]), 1)
        self.assertEqual(
            lane["entries"][0]["plan_path"], "/p/loose.md"
        )

    def test_queue_own_dispatch_keeps_lane(self):
        # Head start + advance are the chain continuing — no reset,
        # no phantom entry.
        self.q.enqueue("/p/one.md", "proj")
        self.q.enqueue("/p/two.md", "proj")
        self.assertEqual(len(self.q.lanes()[0]["entries"]), 2)
        e1 = self.q.lanes()[0]["entries"][0]
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.q.advance("proj:main")
        lane = self.q.lanes()[0]
        self.assertEqual(
            [e["status"] for e in lane["entries"]],
            ["done", "dispatched"],
        )
        self.assertEqual(lane["entries"][1]["plan_path"], "/p/two.md")

    def test_loose_dispatch_heads_new_chain(self):
        # The loose dispatch's finish flows the usual judge →
        # advance → chain path; enqueues behind it chain off its
        # commit like a queued head's.
        d = self.runner.start("/p/loose.md", project="proj")
        self.q.enqueue("/p/two.md", "proj", branch_mode="chain")
        lane = self.q.lanes()[0]
        self.assertEqual(
            [e["status"] for e in lane["entries"]],
            ["dispatched", "pending"],
        )
        _finish(self.runner, self.client, d.id)
        note = self.q.mark_finished(d)
        self.assertIsNotNone(note)
        self.assertEqual(note["pending"], 1)
        out = self.q.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])
        self.assertEqual(out["dispatch"]["chained_from"], "feat-one")

    def test_adopted_refire_keeps_lane(self):
        # Boot adoption re-fires on_start for the lane's own
        # dispatched entry — a new dispatch id but the same blue_id
        # still matches, no reset.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        d = self.runner.registry.get(e1["dispatch_id"])
        adopted = replace(d, id="deadbeef")
        self.assertIsNone(self.q.note_started(adopted))
        self.assertEqual(len(self.q.lanes()[0]["entries"]), 2)

    def test_other_lane_untouched(self):
        # A loose dispatch resets only its own checkout's lane.
        self.q.enqueue("/p/a.md", "proj", checkout="proj-1")
        self.runner.start("/p/loose.md", project="proj")
        lanes = {l["key"]: l for l in self.q.lanes()}
        self.assertEqual(
            lanes["proj:proj-1"]["entries"][0]["plan_path"], "/p/a.md"
        )
        self.assertEqual(
            lanes["proj:main"]["entries"][0]["plan_path"], "/p/loose.md"
        )


class FindSessionEntryTest(unittest.TestCase):
    """``find_session_entry`` — the session's surviving lane record:
    matches blue_id/dispatch_id in any status, across lanes; unlike
    the claim it outlives a queued successor's supersede."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)

    def test_matches_blue_id_and_dispatch_id(self):
        e = self.q.enqueue("/p/one.md", "proj")["entry"]
        found = self.q.find_session_entry(e["blue_id"])
        self.assertEqual(found["id"], e["id"])
        self.assertEqual(
            self.q.find_session_entry(e["dispatch_id"])["id"], e["id"]
        )
        self.assertIsNone(self.q.find_session_entry("nobody"))
        self.assertIsNone(self.q.find_session_entry())

    def test_done_entry_survives_supersede(self):
        # The chain's own advance records the committed head on the
        # done entry — the merge-offer record after the next dispatch
        # takes the claim.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.q.advance("proj:main")
        found = self.q.find_session_entry(e1["blue_id"])
        self.assertEqual(found["status"], "done")
        self.assertEqual(found["head"], "sha1")
        self.assertEqual(found["branch"], "feat-one")

    def test_lane_reset_drops_the_record(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.runner.start("/p/loose.md", project="proj")
        self.assertIsNone(self.q.find_session_entry(e1["blue_id"]))


class CrudTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)
        self.q.enqueue("/p/one.md", "proj")
        self.q.enqueue("/p/two.md", "proj")
        self.q.enqueue("/p/three.md", "proj")
        self.lane = self.q.lanes()[0]

    def _pending(self):
        return [
            e for e in self.q.lanes()[0]["entries"]
            if e["status"] == "pending"
        ]

    def test_reorder_moves_within_pending(self):
        pending = self._pending()
        out = self.q.reorder(pending[1]["id"], 1)
        self.assertEqual(out["position"], 1)
        ids = [e["plan_path"] for e in self._pending()]
        self.assertEqual(ids, ["/p/three.md", "/p/two.md"])

    def test_reorder_rejects_non_pending(self):
        dispatched = self.q.lanes()[0]["entries"][0]
        with self.assertRaises(PlanQueueError):
            self.q.reorder(dispatched["id"], 1)

    def test_remove_pending(self):
        pending = self._pending()
        out = self.q.remove(pending[0]["id"])
        self.assertEqual(out["removed"], pending[0]["id"])
        self.assertEqual(len(self._pending()), 1)

    def test_remove_live_dispatched_refused(self):
        dispatched = self.q.lanes()[0]["entries"][0]
        with self.assertRaises(PlanQueueError):
            self.q.remove(dispatched["id"])

    def test_clear_drops_pending(self):
        out = self.q.clear("proj:main")
        self.assertEqual(out["dropped"], 2)
        self.assertEqual(self._pending(), [])


class DrainTest(unittest.TestCase):
    """``drain`` prunes a lane's DONE entries — the finished-chain
    record; ``pending``/``dispatched``/``failed`` stay. ``enqueue``
    drains by default on a fully finished lane and ``drain=`` opts
    out or in."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.client, self.q = _make_queue(self.tmp)

    def _finish_and_advance(self, entry, kind="turn_result"):
        """Run the entry's dispatch to a terminal state, record it,
        then advance (commit + next dispatch)."""
        d = _finish(
            self.runner, self.client, entry["dispatch_id"], kind
        )
        self.q.mark_finished(d)
        return self.q.advance("proj:main")

    def _done_lane(self, *plans: str) -> None:
        """Land a fully-done lane — each plan dispatched, finished,
        advanced. ``drain="never"`` keeps the earlier ``done``
        entries: the default auto-drain would prune them at the
        next enqueue."""
        for plan in plans:
            e = self.q.enqueue(plan, "proj", drain="never")["entry"]
            self._finish_and_advance(e)

    def _active_lane(self) -> None:
        """[done, dispatched] — one plan committed, the next running."""
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        self._finish_and_advance(e1)

    def test_drain_prunes_done_keeps_rest(self):
        self._active_lane()
        out = self.q.drain("proj:main")
        self.assertEqual(out, {"drained": 1, "key": "proj:main"})
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["dispatched"])

    def test_drain_keeps_failed(self):
        # A failed entry is blocked work needing judgment — drain
        # only reaches the done record.
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self._finish_and_advance(e1)
        e2 = self.q.enqueue("/p/two.md", "proj", drain="never")["entry"]
        self._finish_and_advance(e2, kind="error")
        out = self.q.drain("proj:main")
        self.assertEqual(out["drained"], 1)
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["failed"])

    def test_drain_unknown_lane_errors(self):
        with self.assertRaises(PlanQueueError):
            self.q.drain("proj:nope")

    def test_drain_nothing_is_noop(self):
        self._active_lane()
        self.q.drain("proj:main")
        out = self.q.drain("proj:main")
        self.assertEqual(out["drained"], 0)

    def test_enqueue_auto_drains_finished_lane(self):
        self._done_lane("/p/one.md", "/p/two.md")
        res = self.q.enqueue("/p/three.md", "proj")
        self.assertEqual(res["drained"], 2)
        self.assertTrue(res["dispatched"])
        entries = self.q.lanes()[0]["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["plan_path"], "/p/three.md")
        self.assertEqual(entries[0]["status"], "dispatched")

    def test_enqueue_drain_never_keeps_record(self):
        self._done_lane("/p/one.md")
        res = self.q.enqueue("/p/two.md", "proj", drain="never")
        self.assertNotIn("drained", res)
        self.assertTrue(res["dispatched"])
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["done", "dispatched"])

    def test_enqueue_auto_no_drain_on_active_lane(self):
        self._active_lane()
        res = self.q.enqueue("/p/three.md", "proj")
        self.assertNotIn("drained", res)
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["done", "dispatched", "pending"])

    def test_enqueue_auto_keeps_record_on_resumable_fail(self):
        # [done, failed("interrupted")] — the interrupted session can
        # still revive, so auto drains nothing.
        self._done_lane("/p/one.md")
        e2 = self.q.enqueue("/p/two.md", "proj", drain="never")["entry"]
        d = _finish(
            self.runner,
            self.client,
            e2["dispatch_id"],
            kind="interrupted",
        )
        self.q.mark_finished(d)
        res = self.q.enqueue("/p/three.md", "proj")
        self.assertNotIn("drained", res)
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["done", "failed", "pending"])
        # The failed entry still stops the new head's dispatch.
        self.assertEqual(res["entry"]["status"], "pending")

    def test_enqueue_auto_drains_past_nonresumable_fail(self):
        # [done, failed("error")] — the fail already stopped the
        # lane; auto prunes the done record but keeps the blocker.
        self._done_lane("/p/one.md")
        e2 = self.q.enqueue("/p/two.md", "proj", drain="never")["entry"]
        d = _finish(
            self.runner, self.client, e2["dispatch_id"], kind="error"
        )
        self.q.mark_finished(d)
        res = self.q.enqueue("/p/three.md", "proj")
        self.assertEqual(res["drained"], 1)
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["failed", "pending"])
        self.assertFalse(res["dispatch"]["dispatched"])

    def test_enqueue_drain_always_on_active_lane(self):
        self._active_lane()
        res = self.q.enqueue("/p/three.md", "proj", drain="always")
        self.assertEqual(res["drained"], 1)
        statuses = [e["status"] for e in self.q.lanes()[0]["entries"]]
        self.assertEqual(statuses, ["dispatched", "pending"])

    def test_enqueue_drain_invalid_rejected(self):
        before = len(self.client.created)
        with self.assertRaises(PlanQueueError):
            self.q.enqueue("/p/one.md", "proj", drain="sometimes")
        self.assertEqual(len(self.client.created), before)
        self.assertEqual(self.q.lanes(), [])


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_roundtrip_survives_restart(self):
        store = SessionStore(self.tmp / "conversations", index_delay_s=0)
        runner, client, q = _make_queue(self.tmp, store=store)
        q.enqueue("/p/one.md", "proj")
        q.enqueue("/p/two.md", "proj")
        store.close()
        # Fresh store + queue read the same index.json.
        store2 = SessionStore(self.tmp / "conversations", index_delay_s=0)
        q2 = PlanQueue(runner, store=store2)
        lane = q2.lanes()[0]
        self.assertEqual(lane["key"], "proj:main")
        self.assertEqual(
            [e["plan_path"] for e in lane["entries"]],
            ["/p/one.md", "/p/two.md"],
        )
        # The adopted dispatch (still in this runner's registry) stays
        # dispatched; a restarted process would see it fail instead.
        q2.restore()
        lane = q2.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "dispatched")

    def test_restore_fails_non_adopted(self):
        store = SessionStore(self.tmp / "conversations", index_delay_s=0)
        runner, client, q = _make_queue(self.tmp, store=store)
        q.enqueue("/p/one.md", "proj")
        q.enqueue("/p/two.md", "proj")
        store.close()
        # A brand new runner has an empty registry — the dispatched
        # session is not re-adopted -> honest failure.
        runner2, _ = make_runner(self.tmp)
        store2 = SessionStore(self.tmp / "conversations", index_delay_s=0)
        q2 = PlanQueue(runner2, store=store2)
        out = q2.restore()
        self.assertEqual(out["stalled"], 1)
        lane = q2.lanes()[0]
        self.assertEqual(lane["entries"][0]["status"], "failed")
        self.assertEqual(
            lane["entries"][0]["result"], "restart: outcome unknown"
        )
        self.assertEqual(lane["entries"][1]["status"], "pending")


class StalePlanPathTest(unittest.TestCase):
    """A stored ``plan_path`` gone stale through a conversation
    rename resolves by its plans dir's ``-<id>`` suffix."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.plans = self.tmp / "plans"
        self.conv = self.plans / "monday-dec-7-n3-626cbf"
        self.conv.mkdir(parents=True)
        self.runner, self.client, self.q = _make_queue(
            self.tmp, plans_dir=self.plans
        )

    def _plan(self, name: str) -> Path:
        p = self.conv / name
        p.write_text(f"# {name}\n")
        return p

    def _rename_conv(self, new_slug: str = "renamed-conv") -> Path:
        new = self.plans / f"{new_slug}-626cbf"
        self.conv.rename(new)
        return new

    def test_stale_path_resolves_via_conversation_hash(self):
        self._plan("one.md")
        two = self._plan("two.md")
        e1 = self.q.enqueue(str(self.conv / "one.md"), "proj")["entry"]
        e2 = self.q.enqueue(str(two), "proj")["entry"]
        moved = self._rename_conv()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])
        expected = str((moved / "two.md").resolve())
        self.assertEqual(
            self.client.created[-1]["plan_path"], expected
        )
        # The entry self-healed — the stored path is the live one.
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][1]["plan_path"], expected)
        self.assertEqual(lane["entries"][1]["id"], e2["id"])

    def test_stale_head_enqueues_resolve_too(self):
        # The head's own dispatch resolves right away when its path
        # already went stale before enqueue reached the lane.
        p = self._plan("one.md")
        stored = str(p)
        moved = self._rename_conv()
        res = self.q.enqueue(stored, "proj")
        self.assertTrue(res["dispatched"])
        self.assertEqual(
            self.client.created[-1]["plan_path"],
            str((moved / "one.md").resolve()),
        )

    def test_missing_plan_fails_naming_the_search(self):
        self._plan("one.md")
        two = self._plan("two.md")
        e1 = self.q.enqueue(str(self.conv / "one.md"), "proj")["entry"]
        self.q.enqueue(str(two), "proj")
        two.unlink()
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertFalse(out["dispatch"]["dispatched"])
        err = out["dispatch"]["error"]
        self.assertIn("plan not found", err)
        self.assertIn("*-626cbf/two.md", err)
        # The entry stays pending — the lane is retryable.
        lane = self.q.lanes()[0]
        self.assertEqual(lane["entries"][1]["status"], "pending")

    def test_ambiguous_hash_match_fails(self):
        self._plan("one.md")
        two = self._plan("two.md")
        e1 = self.q.enqueue(str(self.conv / "one.md"), "proj")["entry"]
        self.q.enqueue(str(two), "proj")
        self._rename_conv()
        other = self.plans / "other-conv-626cbf"
        other.mkdir()
        (other / "two.md").write_text("# dup\n")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertFalse(out["dispatch"]["dispatched"])
        self.assertIn("ambiguous", out["dispatch"]["error"])
        self.assertEqual(
            self.q.lanes()[0]["entries"][1]["status"], "pending"
        )

    def test_missing_plan_outside_plans_dir_fails_plainly(self):
        one = self._plan("one.md")
        e1 = self.q.enqueue(str(one), "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        out = self.q.advance("proj:main")
        self.assertFalse(out["dispatch"]["dispatched"])
        self.assertEqual(
            out["dispatch"]["error"], "plan not found: /p/two.md"
        )

    def test_reorder_heals_the_stored_path(self):
        self._plan("one.md")
        two = self._plan("two.md")
        three = self._plan("three.md")
        self.q.enqueue(str(self.conv / "one.md"), "proj")
        self.q.enqueue(str(two), "proj")
        e3 = self.q.enqueue(str(three), "proj")["entry"]
        moved = self._rename_conv()
        out = self.q.reorder(e3["id"], 1)
        self.assertEqual(
            out["entry"]["plan_path"],
            str((moved / "three.md").resolve()),
        )


class ResolvePlanPathTest(unittest.TestCase):
    """Direct ``resolve_plan_path`` contract."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.plans = self.tmp / "plans"
        self.plans.mkdir()

    def test_literal_path_wins(self):
        p = self.plans / "conv-abc123" / "x.md"
        p.parent.mkdir()
        p.write_text("# x\n")
        self.assertEqual(
            resolve_plan_path(str(p), self.plans), p.resolve()
        )

    def test_no_plans_dir_passes_missing_path_through(self):
        resolved = resolve_plan_path("/p/gone.md", None)
        self.assertEqual(resolved, Path("/p/gone.md"))

    def test_missing_outside_plans_dir_raises(self):
        from bluedirector.dispatcher import RunnerError

        with self.assertRaises(RunnerError):
            resolve_plan_path(str(self.tmp / "elsewhere.md"), self.plans)


class ToolLevelTest(unittest.TestCase):
    """``plan_queue`` through the secretary tool surface + REST."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        cfg = {"agent": {"plans_dir": "plans"}}
        self.store = SessionStore(self.tmp / "conversations")
        self.bus = EventBus()
        self.runner, self.client = make_runner(
            self.tmp, config_payload={}
        )
        self.client.push_result = dict(CAPS)
        self.client.repo_results["repo_commit"] = {
            "committed": True,
            "branch": "feat-one",
            "head": "sha1",
        }
        self.sec, _ = make_echo_secretary(
            cfg,
            self.bus,
            Conversation(),
            self.runner,
            self.tmp,
            self.store,
        )
        (self.tmp / "one.md").write_text("plan one")
        (self.tmp / "two.md").write_text("plan two")
        api.state.secretary = self.sec
        self.http = TestClient(api)

    def test_enqueue_via_tool(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj"
        )
        self.assertTrue(res["queued"])
        self.assertTrue(res["dispatched"])
        lanes = self.sec._tool_plan_queue("list")["queues"]
        self.assertEqual(lanes[0]["key"], "proj:main")

    def test_notify_includes_queue_state(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj"
        )
        self.sec._tool_plan_queue(
            "enqueue", plan_path="two.md", project="proj",
            branch_mode="chain",
        )
        notes = []
        self.sec.on_automated_turn = lambda text, src: notes.append(text)
        d = _finish(self.runner, self.client, res["entry"]["dispatch_id"])
        self.sec.notify_dispatch(d)
        self.assertEqual(len(notes), 1)
        self.assertIn("plan queue", notes[0])
        self.assertIn("advance", notes[0])
        # The secretary's advance commits + chains the next plan.
        out = self.sec._tool_plan_queue("advance", project="proj")
        self.assertTrue(out["advanced"])
        self.assertTrue(out["dispatch"]["dispatched"])
        kw = self.client.created[-1]
        self.assertEqual(kw["branch_mode"], "from")
        self.assertEqual(kw["branch_base"], "feat-one")

    def _notify_head(self, **enqueue_kw):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj", **enqueue_kw
        )
        self.sec._tool_plan_queue(
            "enqueue", plan_path="two.md", project="proj"
        )
        notes = []
        self.sec.on_automated_turn = lambda text, src: notes.append(text)
        d = _finish(self.runner, self.client, res["entry"]["dispatch_id"])
        self.sec.notify_dispatch(d)
        self.assertEqual(len(notes), 1)
        return res, notes[0]

    def test_enqueue_note_stored_and_listed(self):
        res = self.sec._tool_plan_queue(
            "enqueue",
            plan_path="one.md",
            project="proj",
            note="check the tests pass",
        )
        self.assertEqual(res["entry"]["note"], "check the tests pass")
        lane = self.sec._tool_plan_queue("list")["queues"][0]
        self.assertEqual(
            lane["entries"][0]["note"], "check the tests pass"
        )

    def test_no_note_omits_key(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj", note="  "
        )
        self.assertNotIn("note", res["entry"])
        lane = self.sec._tool_plan_queue("list")["queues"][0]
        self.assertNotIn("note", lane["entries"][0])

    def test_mark_finished_returns_note(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj", note="tip"
        )
        d = _finish(self.runner, self.client, res["entry"]["dispatch_id"])
        lane = self.sec.plan_queue.mark_finished(d)
        self.assertEqual(lane["note"], "tip")
        self.assertFalse(lane["stopped"])

    def test_notify_includes_advance_note(self):
        _, text = self._notify_head(note="verify the migration ran")
        self.assertIn(
            ' — the enqueuer left a note for this advance: '
            '"verify the migration ran"; if the plan did NOT complete',
            text,
        )

    def test_notify_without_note_unchanged(self):
        _, text = self._notify_head()
        self.assertNotIn("enqueuer left a note", text)
        self.assertIn(
            "waiting plan(s); if the plan did NOT complete", text
        )

    def test_rest_enqueue_note(self):
        resp = self.http.post(
            "/plan-queues",
            json={"plan_path": "one.md", "project": "proj",
                  "note": "run e2e first"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["entry"]["note"], "run e2e first")
        lanes = self.http.get("/plan-queues").json()["queues"]
        self.assertEqual(lanes[0]["entries"][0]["note"], "run e2e first")

    def test_rest_roundtrip(self):
        resp = self.http.post(
            "/plan-queues",
            json={"plan_path": "one.md", "project": "proj"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["queued"])
        entry = body["entry"]["id"]
        resp = self.http.get("/plan-queues")
        self.assertEqual(resp.status_code, 200)
        lanes = resp.json()["queues"]
        self.assertEqual(lanes[0]["key"], "proj:main")
        # Enqueue a second entry, reorder it up.
        self.http.post(
            "/plan-queues",
            json={"plan_path": "two.md", "project": "proj"},
        )
        # Only one pending exists (head dispatched) — a third would
        # exercise reorder; remove works for either.
        resp = self.http.delete(f"/plan-queues/proj:main/{entry}")
        # Removing a live dispatched head refuses.
        self.assertEqual(resp.status_code, 400)

    def test_rest_enqueue_missing_plan_404s(self):
        resp = self.http.post(
            "/plan-queues",
            json={"plan_path": "nope.md", "project": "proj"},
        )
        self.assertEqual(resp.status_code, 400)

    def _finish_head_and_advance(self):
        """Finish the dispatched head's turn and advance — the head
        entry lands `done` on the lane."""
        e = self.sec._tool_plan_queue("list")["queues"][0]["entries"][0]
        d = _finish(self.runner, self.client, e["dispatch_id"])
        self.sec.plan_queue.mark_finished(d)
        return self.sec._tool_plan_queue("advance", project="proj")

    def test_drain_action_via_tool(self):
        self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj"
        )
        self.sec._tool_plan_queue(
            "enqueue", plan_path="two.md", project="proj"
        )
        self._finish_head_and_advance()
        out = self.sec._tool_plan_queue("drain", project="proj")
        self.assertEqual(out, {"drained": 1, "key": "proj:main"})
        lane = self.sec._tool_plan_queue("list")["queues"][0]
        self.assertEqual(
            [e["status"] for e in lane["entries"]], ["dispatched"]
        )

    def test_drain_requires_project(self):
        out = self.sec._tool_plan_queue("drain")
        self.assertEqual(out["error"], "project is required for drain")

    def test_drain_unknown_lane_errors(self):
        out = self.sec._tool_plan_queue("drain", project="proj")
        self.assertIn("unknown queue", out["error"])

    def test_rest_drain(self):
        self.http.post(
            "/plan-queues",
            json={"plan_path": "one.md", "project": "proj"},
        )
        self._finish_head_and_advance()
        resp = self.http.post("/plan-queues/proj:main/drain")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["drained"], 1)

    def test_rest_enqueue_drain_never_keeps_record(self):
        self.http.post(
            "/plan-queues",
            json={"plan_path": "one.md", "project": "proj"},
        )
        self._finish_head_and_advance()
        resp = self.http.post(
            "/plan-queues",
            json={
                "plan_path": "two.md",
                "project": "proj",
                "drain": "never",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        lane = self.http.get("/plan-queues").json()["queues"][0]
        self.assertEqual(
            [e["status"] for e in lane["entries"]],
            ["done", "dispatched"],
        )

    def _stale_conv_plan(self, conv_id: str, name: str) -> "tuple[str, Path]":
        """A plans dir that got renamed — returns (stale path, live dir)."""
        conv = self.tmp / "plans" / f"old-slug-{conv_id}"
        conv.mkdir(parents=True)
        (conv / name).write_text(f"# {name}\n")
        stale = str(conv / name)
        moved = self.tmp / "plans" / f"new-slug-{conv_id}"
        conv.rename(moved)
        return stale, moved

    def test_enqueue_stale_plan_path_resolves(self):
        stale, moved = self._stale_conv_plan("abc123", "draft.md")
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path=stale, project="proj"
        )
        self.assertTrue(res["queued"], res)
        self.assertTrue(res["dispatched"], res)
        expected = str((moved / "draft.md").resolve())
        self.assertEqual(res["entry"]["plan_path"], expected)
        self.assertEqual(self.client.created[-1]["plan_path"], expected)

    def test_dispatch_plan_stale_path_resolves(self):
        stale, moved = self._stale_conv_plan("def456", "draft.md")
        res = self.sec._tool_dispatch_plan(stale, project="proj")
        self.assertIn("dispatch_id", res)
        self.assertEqual(
            self.client.created[-1]["plan_path"],
            str((moved / "draft.md").resolve()),
        )

    def test_dispatch_plan_missing_errors_clearly(self):
        res = self.sec._tool_dispatch_plan(
            str(self.tmp / "plans" / "gone-999aaa" / "x.md"),
            project="proj",
        )
        self.assertIn("plan not found", res["error"])
        self.assertIn("*-999aaa/x.md", res["error"])

    def test_plan_queue_entry_heals_stale_path(self):
        conv = self.tmp / "plans" / "old-slug-888bbb"
        conv.mkdir(parents=True)
        (conv / "later.md").write_text("# later body\n")
        self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj"
        )
        res = self.sec._tool_plan_queue(
            "enqueue",
            plan_path=str(conv / "later.md"),
            project="proj",
        )
        moved = self.tmp / "plans" / "new-slug-888bbb"
        conv.rename(moved)
        out = self.sec.plan_queue_entry(res["entry"]["id"])
        self.assertEqual(out["plan"]["content"], "# later body\n")
        self.assertEqual(
            out["entry"]["plan_path"],
            str((moved / "later.md").resolve()),
        )


class EntryPhaseTest(unittest.TestCase):
    """The derived display phase (`entry_phase`) — status + result."""

    def _p(self, status, result=None):
        return entry_phase({"status": status, "result": result})

    def test_pending_done_failed_pass_through(self):
        self.assertEqual(self._p("pending"), "pending")
        self.assertEqual(self._p("done", "committed"), "done")
        self.assertEqual(self._p("failed", "error"), "failed")

    def test_dispatched_without_result_is_running(self):
        self.assertEqual(self._p("dispatched"), "running")
        self.assertEqual(self._p("dispatched", ""), "running")
        self.assertEqual(self._p("dispatched", "resumed"), "running")

    def test_awaiting_judgment_is_awaiting_commit(self):
        for r in (
            "turn ended — awaiting judgment",
            "resumed — turn ended, awaiting judgment",
        ):
            self.assertEqual(self._p("dispatched", r), "awaiting_commit")

    def test_dispatched_with_other_result_is_failed(self):
        for r in (
            "interrupted",
            "error",
            "marked failed",
            "restart: outcome unknown",
        ):
            self.assertEqual(self._p("dispatched", r), "failed")


class EntryPhaseLifecycleTest(unittest.TestCase):
    """`phase` rides on every lane view entry through the lifecycle."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runner, self.client, self.q = _make_queue(Path(self._tmp.name))

    def _phases(self):
        return [e["phase"] for e in self.q.lanes()[0]["entries"]]

    def test_phase_follows_lifecycle(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        self.q.enqueue("/p/two.md", "proj")
        self.assertEqual(self._phases(), ["running", "pending"])
        self.assertEqual(
            self.q.lanes(probe=False)[0]["entries"][0]["phase"], "running"
        )
        d = _finish(self.runner, self.client, e1["dispatch_id"])
        self.q.mark_finished(d)
        self.assertEqual(self._phases(), ["awaiting_commit", "pending"])

    def test_error_finish_is_failed(self):
        e1 = self.q.enqueue("/p/one.md", "proj")["entry"]
        d = _finish(self.runner, self.client, e1["dispatch_id"], kind="error")
        self.q.mark_finished(d)
        self.assertEqual(self._phases(), ["failed"])


if __name__ == "__main__":
    unittest.main()
