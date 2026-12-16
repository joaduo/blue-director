"""Checkout claims — the per-checkout agent-claim registry that gates
the projects drawer's merge/sync actions.

Covers claim writes at dispatch setup, final-state stamping at finish,
persistence across restarts (session-store index), independence from
agent-session deletion, the live-state gate, ``projects_overview`` and
the sync/merge REST actions.

Run: uv run python -m unittest tests.test_claims -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import queue
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from tests.blue_fakes import make_echo_secretary, make_runner
from tests.test_plan_queue import CAPS, _finish
from bluedirector.claims import CheckoutClaims
from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import Secretary
from bluedirector.plan_queue import lane_key
from bluedirector.server import api
from bluedirector.sessions import SessionStore


def _git(path: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r.stdout.strip()


def _git_init(path: Path) -> None:
    """Make ``path`` a provisioned checkout with one commit."""
    _git(path, "init", "-q")
    _git(path, "commit", "-q", "--allow-empty", "-m", "init")


def _head(path: Path) -> str:
    return _git(path, "rev-parse", "HEAD")


def _write_plan(tmp: Path, name: str = "two.md") -> str:
    """A real plan draft under the secretary's plans_dir — queue
    dispatches validate the stored path once plans_dir is wired."""
    p = tmp / "plans" / "conv-dead0f" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"# {name}\n")
    return str(p)


def _make_secretary(tmp: Path, *, store=None, bus=None):
    """Secretary over a fake-sidecar runner (claims + queue wired)."""
    store = store or SessionStore(
        tmp / "conversations", index_delay_s=0
    )
    bus = bus or EventBus()
    runner, client = make_runner(
        tmp, projects=("proj",), bus=bus, config_payload={}
    )
    client.push_result = dict(CAPS)
    sec, _ = make_echo_secretary(
        {"agent": {"plans_dir": "plans"}},
        bus,
        Conversation(),
        runner,
        tmp,
        store,
    )
    return sec, runner, client, store


class ClaimLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sec, self.runner, self.client, self.store = (
            _make_secretary(self.tmp)
        )
        _git_init(self.tmp / "projects" / "proj")

    def test_dispatch_writes_claim_at_setup(self):
        d = self.runner.start("/p/one.md", project="proj")
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertIsNotNone(claim)
        self.assertEqual(claim["blue_id"], d.blue_id)
        self.assertEqual(claim["project"], "proj")
        self.assertEqual(claim["checkout"], "main")
        self.assertTrue(claim["dispatched_at"])
        # Post-setup git state is probed live.
        self.assertEqual(
            claim["branch"],
            _git(self.tmp / "projects" / "proj",
                 "rev-parse", "--abbrev-ref", "HEAD"),
        )
        self.assertEqual(claim["head"], _head(self.tmp / "projects" / "proj"))
        self.assertIsNone(claim["finished_at"])

    def test_finish_stamps_final_state(self):
        d = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertTrue(claim["finished_at"])
        self.assertEqual(claim["exit_kind"], "turn_result")
        self.assertEqual(claim["head"], _head(self.tmp / "projects" / "proj"))

    def test_later_dispatch_replaces_claim(self):
        d1 = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d1.id)
        self.sec.notify_dispatch(d1)
        d2 = self.runner.start("/p/two.md", project="proj")
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertEqual(claim["blue_id"], d2.blue_id)
        # The new claim is unfinished — d1's actions no longer gate.
        self.assertIsNone(claim["finished_at"])

    def test_stale_finish_does_not_reattach(self):
        """A superseded dispatch's finish must not stamp the new
        owner's claim."""
        d1 = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d1.id)
        self.sec.notify_dispatch(d1)
        d2 = self.runner.start("/p/two.md", project="proj")
        # A late out-of-order finish for d1 (e.g. a duplicated
        # notify) must not reattach to the new claim.
        self.sec.claims.finish(lane_key("proj", "main"), d1)
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertEqual(claim["blue_id"], d2.blue_id)
        self.assertIsNone(claim["finished_at"])

    def test_claim_survives_session_delete(self):
        d = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        # Sessions can be deleted — the claim is store-indexed, not
        # session-indexed.
        self.client.sessions.pop(d.blue_id)
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertIsNotNone(claim)
        self.assertEqual(claim["blue_id"], d.blue_id)


class PersistenceTest(unittest.TestCase):
    def test_claims_restore_from_index(self):
        tmp = Path(tempfile.mkdtemp())
        store = SessionStore(tmp / "conversations", index_delay_s=0)
        sec, runner, client, _ = _make_secretary(tmp, store=store)
        _git_init(tmp / "projects" / "proj")
        d = runner.start("/p/one.md", project="proj")
        _finish(runner, client, d.id)
        sec.notify_dispatch(d)
        store.close()
        # A restarted process loads the same claims document.
        store2 = SessionStore(tmp / "conversations", index_delay_s=0)
        claims2 = CheckoutClaims(store=store2)
        claim = claims2.get(lane_key("proj", "main"))
        self.assertIsNotNone(claim)
        self.assertEqual(claim["blue_id"], d.blue_id)
        self.assertTrue(claim["finished_at"])
        self.assertEqual(claim["head"], _head(tmp / "projects" / "proj"))


class GateTest(unittest.TestCase):
    """`CheckoutClaims.gate` — the actions' enable rule, pure."""

    LIVE = {"provisioned": True, "branch": "feat", "head": "abc123"}
    CLAIM = {
        "blue_id": "claude-x-0001",
        "branch": "feat",
        "head": "abc123",
        "finished_at": "2025-01-01T00:00:00",
    }

    def test_enabled_when_state_matches(self):
        ok, reason = CheckoutClaims.gate(dict(self.CLAIM), dict(self.LIVE), False)
        self.assertTrue(ok)
        self.assertIsNone(reason)

    def test_no_claim_disables(self):
        ok, reason = CheckoutClaims.gate(None, dict(self.LIVE), False)
        self.assertFalse(ok)
        self.assertIn("no agent", reason)

    def test_unprovisioned_disables(self):
        ok, _ = CheckoutClaims.gate(
            dict(self.CLAIM), {"provisioned": False}, False
        )
        self.assertFalse(ok)

    def test_busy_disables(self):
        ok, reason = CheckoutClaims.gate(
            dict(self.CLAIM), dict(self.LIVE), True
        )
        self.assertFalse(ok)
        self.assertIn("working", reason)

    def test_unfinished_claim_disables(self):
        c = dict(self.CLAIM)
        c["finished_at"] = None
        ok, reason = CheckoutClaims.gate(c, dict(self.LIVE), False)
        self.assertFalse(ok)
        self.assertIn("not finished", reason)

    def test_head_moved_disables(self):
        live = dict(self.LIVE)
        live["head"] = "def456"
        ok, reason = CheckoutClaims.gate(
            dict(self.CLAIM), live, False
        )
        self.assertFalse(ok)
        self.assertIn("HEAD", reason)

    def test_branch_moved_disables(self):
        live = dict(self.LIVE)
        live["branch"] = "other"
        ok, _ = CheckoutClaims.gate(dict(self.CLAIM), live, False)
        self.assertFalse(ok)

    def test_detached_live_vs_branch_claim_disables(self):
        live = dict(self.LIVE)
        live["branch"] = ""
        ok, _ = CheckoutClaims.gate(dict(self.CLAIM), live, False)
        self.assertFalse(ok)

    def test_dirty_disables(self):
        live = dict(self.LIVE)
        live["dirty"] = True
        live["files"] = 3
        ok, reason = CheckoutClaims.gate(
            dict(self.CLAIM), live, False
        )
        self.assertFalse(ok)
        self.assertIn("3 uncommitted file(s)", reason)


class OverviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sec, self.runner, self.client, self.store = (
            _make_secretary(self.tmp)
        )
        _git_init(self.tmp / "projects" / "proj")
        api.state.secretary = self.sec
        self.http = TestClient(api)

    def _overview_checkout(self, name="main"):
        ov = self.sec.projects_overview()
        proj = next(p for p in ov["projects"] if p["name"] == "proj")
        return next(c for c in proj["checkouts"] if c["name"] == name)

    def test_live_git_state_reported(self):
        c = self._overview_checkout()
        self.assertTrue(c["provisioned"])
        self.assertTrue(c["branch"])
        self.assertEqual(c["head"], _head(self.tmp / "projects" / "proj"))
        self.assertFalse(c["dirty"])
        self.assertFalse(c["actions"]["enabled"])

    def test_dirty_reported_even_when_disabled(self):
        (self.tmp / "projects" / "proj" / "scratch.txt").write_text("x")
        c = self._overview_checkout()
        self.assertTrue(c["dirty"])
        self.assertGreaterEqual(c["files"], 1)

    def test_finished_claim_enables_actions(self):
        d = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        c = self._overview_checkout()
        self.assertEqual(c["claim"]["blue_id"], d.blue_id)
        self.assertTrue(c["actions"]["enabled"], c["actions"]["reason"])

    def test_running_session_disables(self):
        d = self.runner.start("/p/one.md", project="proj")
        c = self._overview_checkout()
        self.assertTrue(c["busy"])
        self.assertFalse(c["actions"]["enabled"])

    def test_new_dispatch_invalidates_old_actions(self):
        d1 = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d1.id)
        self.sec.notify_dispatch(d1)
        self.assertTrue(self._overview_checkout()["actions"]["enabled"])
        self.runner.start("/p/two.md", project="proj")
        c = self._overview_checkout()
        self.assertFalse(c["actions"]["enabled"])
        self.assertTrue(c["actions"]["reason"])

    def test_head_drift_invalidates(self):
        d = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        _git(self.tmp / "projects" / "proj", "commit", "-q",
             "--allow-empty", "-m", "outside")
        c = self._overview_checkout()
        self.assertFalse(c["actions"]["enabled"])
        self.assertIn("HEAD", c["actions"]["reason"])

    def test_default_branch_reported(self):
        """No `repo:` source → the checkout's own main/master is the
        reported default; another checked-out branch doesn't move it."""
        proj_dir = self.tmp / "projects" / "proj"
        default = _git(proj_dir, "rev-parse", "--abbrev-ref", "HEAD")
        ov = self.sec.projects_overview()
        proj = next(p for p in ov["projects"] if p["name"] == "proj")
        self.assertEqual(proj["default_branch"], default)
        _git(proj_dir, "checkout", "-q", "-b", "feat")
        ov = self.sec.projects_overview()
        proj = next(p for p in ov["projects"] if p["name"] == "proj")
        self.assertEqual(proj["default_branch"], default)

    def test_default_branch_from_local_repo_source(self):
        """A local-path `repo:` source's own checked-out branch is the
        merge target — not the checkout's branch."""
        src = self.tmp / "src"
        src.mkdir()
        _git_init(src)
        _git(src, "checkout", "-q", "-b", "release")
        self.assertEqual(
            self.sec._project_default_branch(
                {"repo": str(src)}, self.tmp / "projects" / "proj"
            ),
            "release",
        )


def _sse_events(text: str) -> list:
    """Parse an SSE body into ``[(event, data)]``."""
    import json

    out = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        ev, data = None, None
        for line in block.splitlines():
            if line.startswith("event: "):
                ev = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        out.append((ev, data))
    return out


class ProgressiveOverviewTest(unittest.TestCase):
    """``GET /projects/overview/stream`` — skeleton first, per-project
    detail as probes land, ``done`` last; the sync endpoint is the
    collected stream."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        store = SessionStore(self.tmp / "conversations", index_delay_s=0)
        bus = EventBus()
        self.runner, self.client = make_runner(
            self.tmp, projects=("proj", "other"), bus=bus,
            config_payload={},
        )
        self.client.push_result = dict(CAPS)
        self.sec, _ = make_echo_secretary(
            {"agent": {"plans_dir": "plans"}}, bus, Conversation(),
            self.runner, self.tmp, store,
        )
        for name in ("proj", "other"):
            _git_init(self.tmp / "projects" / name)
        d = self.runner.start("/p/one.md", project="proj")
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        self.blue_id = d.blue_id
        api.state.secretary = self.sec
        self.http = TestClient(api)

    def _stream(self):
        resp = self.http.get("/projects/overview/stream")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(
            resp.headers["content-type"].startswith("text/event-stream")
        )
        return _sse_events(resp.text)

    def test_skeleton_first_then_projects_then_done(self):
        events = self._stream()
        kinds = [e for e, _ in events]
        self.assertEqual(kinds[0], "skeleton")
        self.assertEqual(kinds[-1], "done")
        self.assertEqual(sorted(kinds[1:-1]), ["project", "project"])
        sk = {p["name"]: p for p in events[0][1]["projects"]}
        self.assertEqual(set(sk), {"proj", "other"})
        main = sk["proj"]["checkouts"][0]
        self.assertEqual(main["name"], "main")
        self.assertIs(main["probed"], False)
        self.assertIn("queue", main)
        self.assertEqual(main["claim"]["blue_id"], self.blue_id)
        for live in ("branch", "head", "dirty", "busy", "actions"):
            self.assertNotIn(live, main)
        details = {d["project"]["name"]: d["project"]
                   for e, d in events if e == "project"}
        c = details["proj"]["checkouts"][0]
        self.assertIs(details["proj"]["probed"], True)
        self.assertIs(c["probed"], True)
        self.assertEqual(c["head"], _head(self.tmp / "projects" / "proj"))
        self.assertTrue(c["actions"]["enabled"], c["actions"]["reason"])
        self.assertIn("default_branch", details["proj"])

    def test_failed_probe_keeps_stream_alive(self):
        orig = self.sec._overview_project_detail

        def flaky(p):
            if p["name"] == "other":
                raise RuntimeError("sidecar down")
            return orig(p)

        self.sec._overview_project_detail = flaky
        events = self._stream()
        self.assertEqual(events[-1][0], "done")
        details = {d["project"]["name"]: d["project"]
                   for e, d in events if e == "project"}
        self.assertEqual(details["other"]["probe_error"], "sidecar down")
        self.assertIs(details["other"]["probed"], False)
        self.assertNotIn("probe_error", details["proj"])
        # The sync endpoint collects the same stream.
        resp = self.http.get("/projects/overview")
        self.assertEqual(resp.status_code, 200, resp.text)
        names = [p["name"] for p in resp.json()["projects"]]
        self.assertEqual(sorted(names), ["other", "proj"])

    def test_sync_endpoint_returns_full_payload(self):
        resp = self.http.get("/projects/overview")
        self.assertEqual(resp.status_code, 200, resp.text)
        projects = resp.json()["projects"]
        # Registry order, every project fully probed.
        self.assertEqual(
            [p["name"] for p in projects],
            [p["name"] for p in self.runner.projects.list()],
        )
        for p in projects:
            self.assertTrue(p["probed"])
            c = p["checkouts"][0]
            for k in ("branch", "head", "dirty", "busy", "actions",
                      "sessions", "queue", "claim"):
                self.assertIn(k, c)

    def test_closing_stream_early_is_harmless(self):
        stream = self.sec.projects_overview_stream()
        event, _ = next(stream)
        self.assertEqual(event, "skeleton")
        stream.close()
        # Pool still serves the next request.
        self.assertEqual(
            len(self.sec.projects_overview()["projects"]), 2
        )


class RestActionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sec, self.runner, self.client, self.store = (
            _make_secretary(self.tmp)
        )
        _git_init(self.tmp / "projects" / "proj")
        self.client.repo_results["repo_status"] = {
            "comparison": {"source_ref": "main"},
            "source": {"branch": "main"},
        }
        self.client.repo_results["repo_sync"] = {"synced": True}
        api.state.secretary = self.sec
        self.http = TestClient(api)

    def _finished(self, plan="/p/one.md"):
        d = self.runner.start(plan, project="proj")
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        return d

    def test_overview_endpoint(self):
        resp = self.http.get("/projects/overview")
        self.assertEqual(resp.status_code, 200, resp.text)
        proj = resp.json()["projects"][0]
        self.assertEqual(proj["name"], "proj")
        self.assertEqual(proj["checkouts"][0]["name"], "main")

    def test_sync_refused_without_claim(self):
        resp = self.http.post("/projects/proj/checkouts/main/sync")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["error"],
                         "actions_disabled")
        self.assertEqual(self.client.repo_calls, [])

    def test_sync_routes_agent_to_source(self):
        d = self._finished()
        resp = self.http.post("/projects/proj/checkouts/main/sync")
        self.assertEqual(resp.status_code, 200, resp.text)
        name, call = self.client.repo_calls[-1]
        self.assertEqual(name, "repo_sync")
        self.assertEqual(call["project"], "proj")
        self.assertEqual(call["direction"], "agent_to_source")
        self.assertEqual(call["checkout"], "main")
        self.assertEqual(call["source_ref"],
                         _git(self.tmp / "projects" / "proj",
                              "rev-parse", "--abbrev-ref", "HEAD"))
        # The claim still names this session — d was the last agent.
        self.assertEqual(
            self.sec.claims.get(lane_key("proj", "main"))["blue_id"],
            d.blue_id,
        )

    def test_merge_routes_to_default_branch(self):
        self._finished()
        resp = self.http.post("/projects/proj/checkouts/main/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        names = [n for n, _ in self.client.repo_calls]
        self.assertEqual(names, ["repo_status", "repo_sync"])
        _, call = self.client.repo_calls[-1]
        self.assertEqual(call["target_ref"], "main")
        self.assertTrue(call["switch_to_target"])

    def test_merge_missing_target_ref(self):
        self._finished()
        self.client.repo_results["repo_status"] = {
            "comparison": {},
            "source": {},
        }
        resp = self.http.post("/projects/proj/checkouts/main/merge")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"]["error"],
                         "missing_target_ref")

    def test_finalize_publishes_then_merges(self):
        self._finished()
        self.client.repo_results["repo_sync"] = {
            "target": {"ref": "work/feat"},
        }
        resp = self.http.post(
            "/projects/proj/checkouts/main/finalize"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        names = [n for n, _ in self.client.repo_calls]
        self.assertEqual(
            names, ["repo_status", "repo_sync", "repo_sync"]
        )
        # Publish after the probe: namespaced default target
        # (no target_ref).
        pub = self.client.repo_calls[1][1]
        self.assertIsNone(pub.get("target_ref"))
        self.assertEqual(
            resp.json()["published_ref"], "work/feat"
        )
        # Then the merge onto the resolved default branch.
        merge = self.client.repo_calls[-1][1]
        self.assertEqual(merge["target_ref"], "main")
        self.assertTrue(merge["switch_to_target"])

    def test_dirty_blocks_gated_actions(self):
        self._finished()
        (self.tmp / "projects" / "proj" / "scratch.txt").write_text(
            "x"
        )
        resp = self.http.post("/projects/proj/checkouts/main/sync")
        self.assertEqual(resp.status_code, 409)
        self.assertIn(
            "uncommitted", resp.json()["detail"]["reason"]
        )
        self.assertEqual(self.client.repo_calls, [])

    def test_archive_dirty_needs_no_claim(self):
        # No dispatch at all — archiving is the dirty remedy, not
        # one of the claim-gated actions.
        (self.tmp / "projects" / "proj" / "scratch.txt").write_text(
            "x"
        )
        self.client.repo_results["repo_archive_dirty"] = {
            "archive_branch": "archive-dirty/main/1",
        }
        resp = self.http.post(
            "/projects/proj/checkouts/main/archive-dirty"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        name, call = self.client.repo_calls[-1]
        self.assertEqual(name, "repo_archive_dirty")
        self.assertEqual(call["project"], "proj")
        self.assertEqual(call["checkout"], "main")
        self.assertEqual(
            resp.json()["archive_branch"], "archive-dirty/main/1"
        )

    def test_archive_dirty_clean_checkout_409(self):
        resp = self.http.post(
            "/projects/proj/checkouts/main/archive-dirty"
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.json()["detail"]["error"], "not_dirty"
        )
        self.assertEqual(self.client.repo_calls, [])

    def test_archive_dirty_busy_checkout_409(self):
        self.runner.start("/p/one.md", project="proj")
        (self.tmp / "projects" / "proj" / "scratch.txt").write_text(
            "x"
        )
        resp = self.http.post(
            "/projects/proj/checkouts/main/archive-dirty"
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn(
            "working", resp.json()["detail"]["reason"]
        )
        self.assertEqual(self.client.repo_calls, [])

    def test_plan_queue_entry_detail(self):
        (self.tmp / "one.md").write_text("# plan one\nsteps")
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj"
        )
        entry = res["entry"]["id"]
        resp = self.http.get(f"/plan-queues/proj:main/{entry}")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["entry"]["id"], entry)
        self.assertEqual(body["plan"]["content"], "# plan one\nsteps")

    def test_plan_queue_entry_unknown_404(self):
        resp = self.http.get("/plan-queues/proj:main/nope")
        self.assertEqual(resp.status_code, 404)


class SessionMergeTest(unittest.TestCase):
    """``POST /agents/sessions/{ref}/merge`` — the session-scoped
    'merge to main': project + checkout name resolved server-side
    (claim first, checkout path after), same gate + result as the
    checkout merge. Successful finishes only."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sec, self.runner, self.client, self.store = (
            _make_secretary(self.tmp)
        )
        _git_init(self.tmp / "projects" / "proj")
        self.client.repo_results["repo_status"] = {
            "comparison": {"source_ref": "main"},
            "source": {"branch": "main"},
        }
        self.client.repo_results["repo_sync"] = {"synced": True}
        api.state.secretary = self.sec
        api.state.runner = self.runner
        self.http = TestClient(api)

    def _finished(self, plan="/p/one.md", kind="turn_result"):
        d = self.runner.start(plan, project="proj")
        _finish(self.runner, self.client, d.id, kind)
        self.sec.notify_dispatch(d)
        return d

    def test_merge_by_blue_id(self):
        d = self._finished()
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        names = [n for n, _ in self.client.repo_calls]
        self.assertEqual(names, ["repo_status", "repo_sync"])
        _, call = self.client.repo_calls[-1]
        # The claim named main — same routing as the checkout merge.
        self.assertEqual(call["checkout"], "main")
        self.assertEqual(call["target_ref"], "main")
        self.assertTrue(call["switch_to_target"])

    def test_merge_by_dispatch_id(self):
        d = self._finished()
        resp = self.http.post(f"/agents/sessions/{d.id}/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        _, call = self.client.repo_calls[-1]
        self.assertEqual(call["checkout"], "main")

    def test_worktree_session_resolves_name(self):
        """The claim names the session's ``<project>-N`` worktree —
        the merge attempt then reaches the checkout gate under that
        name (legacy ``projects_paths`` mode registers the sibling
        dir as its own project, so the gate refuses it as
        unverifiable; the sidecar-probed mode is where worktree
        merges complete)."""
        proj = self.tmp / "projects" / "proj"
        wt = self.tmp / "projects" / "proj-2"
        _git(proj, "worktree", "add", "-b", "wt", str(wt))
        self.assertEqual(
            self.sec._checkout_name_for("proj", str(wt)), "proj-2"
        )
        d = self.runner.start(
            "/p/two.md", project="proj", checkout="proj-2"
        )
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409)
        self.assertIn(
            "'proj-2'", resp.json()["detail"]["reason"]
        )

    def test_unknown_session_404(self):
        resp = self.http.post("/agents/sessions/nope-0000/merge")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json()["detail"]["error"], "unknown_session"
        )

    def test_running_session_409(self):
        d = self.runner.start("/p/one.md", project="proj")
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.json()["detail"]["error"], "session_busy"
        )
        self.assertEqual(self.client.repo_calls, [])

    def test_failed_session_409(self):
        d = self._finished(kind="error")
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.json()["detail"]["error"], "not_successful"
        )
        self.assertEqual(self.client.repo_calls, [])

    def test_interrupted_session_409(self):
        d = self._finished(kind="interrupted")
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.json()["detail"]["error"], "not_successful"
        )

    def test_superseded_session_refused(self):
        """A queued successor's dispatch overwrites the session's
        checkout claim — the session's own queue entry survives, so
        the merge refuses instead of falling through to a lane gate
        that now answers for the NEW owner."""
        d = self._finished()
        self.client.repo_results["repo_commit"] = {
            "committed": True, "branch": "feat", "head": "sha1",
        }
        self.sec.plan_queue.enqueue(_write_plan(self.tmp), "proj")
        out = self.sec.plan_queue.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertNotEqual(claim["blue_id"], d.blue_id)
        before = len(self.client.repo_calls)
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.json()["detail"]["error"], "checkout_superseded"
        )
        # Nothing reached the repo — no merge of the new owner's work.
        self.assertEqual(len(self.client.repo_calls), before)

    def test_gate_refusal_inherited(self):
        """A dirty checkout refuses through the same claim gate the
        checkout merge uses — actions_disabled, no repo call."""
        d = self._finished()
        (self.tmp / "projects" / "proj" / "scratch.txt").write_text(
            "x"
        )
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.json()["detail"]["error"], "actions_disabled"
        )
        self.assertEqual(self.client.repo_calls, [])

    def test_missing_target_ref_400(self):
        d = self._finished()
        self.client.repo_results["repo_status"] = {
            "comparison": {},
            "source": {},
        }
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json()["detail"]["error"], "missing_target_ref"
        )

    def test_session_detail_carries_checkout_name(self):
        d = self._finished()
        resp = self.http.get(f"/agents/sessions/{d.blue_id}")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["checkout"], str(
            (self.tmp / "projects" / "proj").resolve()
        ))
        self.assertEqual(resp.json()["checkout_name"], "main")


class MergeOfferTest(unittest.TestCase):
    """The stored ``merge_offer`` record + ``GET
    /agents/sessions/{ref}/merge-status`` — a successful finish emits
    the offer into the dispatch's own conversation; the status is
    derived on read (pending/merged/gone/error/expired), never
    stored."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sec, self.runner, self.client, self.store = (
            _make_secretary(self.tmp)
        )
        _git_init(self.tmp / "projects" / "proj")
        self.client.repo_results["repo_status"] = {
            "comparison": {"source_ref": "main"},
            "source": {"branch": "main"},
        }
        api.state.secretary = self.sec
        api.state.runner = self.runner
        self.http = TestClient(api)
        self.ref = self.sec.new_session()["ref"]

    def _finished(self, plan="/p/one.md", kind="turn_result", mid=None):
        q = self.sec.bus.subscribe()
        d = self.runner.start(
            plan, project="proj", conversation=self.ref
        )
        if mid is not None:
            mid()
        _finish(self.runner, self.client, d.id, kind)
        self.sec.notify_dispatch(d)
        return d, q

    def _emitted(self, q, kind):
        out = []
        while True:
            try:
                ev = q.get(timeout=0.2)
            except queue.Empty:
                return out
            if ev.type == kind:
                out.append(ev.to_dict())

    def _status(self, ref, **params):
        resp = self.http.get(
            f"/agents/sessions/{ref}/merge-status", params=params
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _feat_commit(self):
        """Session work on a feat branch — its head is not yet on
        main, so the offer reads pending (not merged)."""
        proj = self.tmp / "projects" / "proj"
        _git(proj, "checkout", "-q", "-b", "feat")
        _git(proj, "commit", "-q", "--allow-empty", "-m", "work")

    def test_successful_finish_emits_merge_offer(self):
        d, q = self._finished()
        offers = self._emitted(q, "merge_offer")
        self.assertEqual(len(offers), 1)
        ev = offers[0]
        self.assertEqual(ev["ref"], self.ref)
        self.assertEqual(ev["blue_id"], d.blue_id)
        self.assertEqual(ev["dispatch_id"], d.id)
        self.assertEqual(ev["project"], "proj")
        self.assertEqual(ev["checkout_name"], "main")
        # Stored: the record is part of the conversation's history.
        stored = self.sec.events(self.ref)["events"]
        offer = [e for e in stored if e["type"] == "merge_offer"]
        self.assertEqual([e["id"] for e in offer], [ev["id"]])

    def test_unsuccessful_finishes_emit_nothing(self):
        for kind in ("error", "interrupted"):
            _, q = self._finished(kind=kind)
            self.assertEqual(self._emitted(q, "merge_offer"), [])

    def test_status_pending_then_merged(self):
        # The branch work happens after dispatch (the divergence
        # guard refuses a pre-existing unmerged branch) — the claim's
        # finish probe stamps the feat tip as head.
        d, _ = self._finished(mid=self._feat_commit)
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "pending")
        # Landing the branch on main flips the offer without any
        # stored state — the head probe is the truth.
        proj = self.tmp / "projects" / "proj"
        _git(proj, "checkout", "-q", "main")
        _git(proj, "merge", "-q", "feat")
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "merged")

    def test_status_gone_unknown_session(self):
        d, _ = self._finished()
        del self.client.sessions[d.blue_id]
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "gone")
        self.assertIn("unknown session", status["detail"])

    def test_status_error_busy_and_gate(self):
        d = self.runner.start(
            "/p/one.md", project="proj", conversation=self.ref
        )
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "error")
        self.assertIn("still working", status["detail"])
        # Finished on an unmerged branch with a dirty checkout: the
        # claim gate's refusal reason lands as the error detail.
        self._feat_commit()
        _finish(self.runner, self.client, d.id)
        self.sec.notify_dispatch(d)
        (self.tmp / "projects" / "proj" / "scratch.txt").write_text(
            "x"
        )
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "error")
        self.assertTrue(status["detail"])

    def test_status_expired_by_offer_id(self):
        d, _ = self._finished()
        from bluedirector.events import now_ms

        old = (now_ms() - 8 * 24 * 3600 * 1000) * 1000
        status = self._status(d.blue_id, offer_id=old)
        self.assertEqual(status["status"], "expired")
        # A live offer id stays whatever the state is.
        status = self._status(d.blue_id, offer_id=now_ms() * 1000)
        self.assertEqual(status["status"], "merged")

    def _supersede(self, d, *, head, branch="feat"):
        """Supersede ``d``'s checkout claim via the lane's own chain:
        the advance records ``head``/``branch`` on d's queue entry,
        then the queued successor's dispatch overwrites the claim.
        The entry — unlike the claim — keeps answering for d."""
        self.client.repo_results["repo_commit"] = {
            "committed": True, "branch": branch, "head": head,
        }
        res = self.sec.plan_queue.enqueue(_write_plan(self.tmp), "proj")
        self.assertTrue(res["queued"])
        out = self.sec.plan_queue.advance("proj:main")
        self.assertTrue(out["dispatch"]["dispatched"])
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertIsNotNone(claim)
        self.assertNotEqual(claim["blue_id"], d.blue_id)
        return out

    def test_status_merged_after_claim_superseded(self):
        """Regression: a later dispatch superseding the claim must not
        hide an already-merged offer — the surviving queue entry's
        recorded head answers the merged probe."""
        proj = self.tmp / "projects" / "proj"
        default = _git(proj, "rev-parse", "--abbrev-ref", "HEAD")
        d, _ = self._finished(mid=self._feat_commit)
        head = _head(proj)
        self._supersede(d, head=head)
        # Sanity: for_session finds no claim for d anymore.
        self.assertIsNone(
            self.sec.claims.for_session(d.blue_id, d.id)
        )
        _git(proj, "checkout", "-q", default)
        _git(proj, "merge", "-q", "feat")
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "merged")

    def test_status_gone_after_claim_superseded_unmerged(self):
        """Superseded and NOT merged: the lane gate answers for the
        new owner, so its reason must not land on this offer —
        ``gone`` with the honest superseded detail."""
        proj = self.tmp / "projects" / "proj"
        d, _ = self._finished(mid=self._feat_commit)
        self._supersede(d, head=_head(proj))
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "gone")
        self.assertIn("claimed by newer work", status["detail"])

    def test_status_gone_no_checkout_record(self):
        """No claim AND no queue entry (a foreign dispatch reset the
        lane): nothing records the session's checkout state —
        ``gone``, never the new owner's lane-gate reason."""
        d, _ = self._finished()
        d2 = self.runner.start("/p/two.md", project="proj")
        claim = self.sec.claims.get(lane_key("proj", "main"))
        self.assertEqual(claim["blue_id"], d2.blue_id)
        self.assertIsNone(
            self.sec.plan_queue.find_session_entry(d.blue_id, d.id)
        )
        status = self._status(d.blue_id)
        self.assertEqual(status["status"], "gone")
        self.assertIn("no record", status["detail"])


class _MergeRefused(Exception):
    """The bsec/git_workspace MergeRefused shape — a verb code carried on
    the exception, no HTTP machinery."""

    def __init__(self, code: str, message: str = "refused"):
        self.code = code
        super().__init__(message)


class StoreMergeTest(unittest.TestCase):
    """ssh:// gitserver-backed ``repo:`` — merges run ON the store
    via ``blue-gitserver-merge``, never in a worktree. The busy /
    dirty / running-session worktree gates do not apply; only the
    "which checkout, which branch" resolution stays. Local-path
    projects are unaffected (the existing suites cover them)."""

    REPO = "ssh://git@gitserver/proj.git"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        store = SessionStore(
            self.tmp / "conversations", index_delay_s=0
        )
        bus = EventBus()
        self.runner, self.client = make_runner(
            self.tmp, projects=("proj",), bus=bus, config_payload={}
        )
        # Re-point the runner at an agent_users registry so the
        # project carries a `repo:` + `agent_user` — what marks it
        # store-backed.
        from bluedirector.projects import AgentProjectsRegistry

        self.runner.projects = AgentProjectsRegistry(
            {
                "w1": {
                    "path": str(self.tmp / "projects"),
                    "projects": {"proj": {"repo": self.REPO}},
                }
            },
            home_lookup=lambda _n: str(self.tmp),
        )
        self.client.push_result = dict(CAPS)
        self.sec, _ = make_echo_secretary(
            {"agent": {"plans_dir": "plans"}},
            bus,
            Conversation(),
            self.runner,
            self.tmp,
            store,
        )
        api.state.secretary = self.sec
        api.state.runner = self.runner
        self.http = TestClient(api)
        # A real repo so the plan-queue merged probe has a live
        # object graph; the sidecar probe itself is canned below.
        proj = self.tmp / "projects" / "proj"
        _git_init(proj)
        self.head = _head(proj)
        # The claim's recorded state == what the delegated probe
        # reports — feat holds one commit past main so the queue's
        # merged probe answers "not merged yet".
        _git(proj, "checkout", "-q", "-b", "feat")
        (proj / "w.txt").write_text("work\n")
        _git(proj, "add", "w.txt")
        _git(proj, "commit", "-q", "-m", "work")
        self.head = _head(proj)
        self.client.repo_results["repo_status"] = {
            "checkouts": [
                {
                    "name": "main",
                    "path": str(proj),
                    "branch": "feat",
                    "head": self.head,
                    "provisioned": True,
                    "dirty": False,
                    "files": 0,
                }
            ],
        }
        self.merge_calls = []
        patcher = mock.patch.object(Secretary, "_gitserver_fn")
        self.gs = patcher.start()
        self.addCleanup(patcher.stop)
        self.gs.return_value = self._merge_branch

    def _merge_branch(self, repo, branch, target=None):
        self.merge_calls.append((repo, branch, target))
        return {"state": "merged", "sha": "b" * 40}

    def _finished(self, plan="/p/one.md", kind="turn_result"):
        d = self.runner.start(
            plan, project="proj", divergence="allow"
        )
        _finish(self.runner, self.client, d.id, kind)
        self.sec.notify_dispatch(d)
        return d

    def test_merge_uses_the_namespaced_store_ref(self):
        self._finished()
        resp = self.http.post("/projects/proj/checkouts/main/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            self.merge_calls, [(self.REPO, "w1/feat", None)]
        )
        body = resp.json()
        self.assertEqual(body["state"], "merged")
        # No worktree merge ever reached the sidecar — only the
        # repo_status probes plus the post-merge cleanup ran.
        names = [n for n, _ in self.client.repo_calls]
        self.assertNotIn("repo_sync", names)
        self.assertIn("repo_branch", names)
        self.assertEqual(body["post_merge"], {"ok": True})

    def test_merge_runs_while_a_session_is_still_working(self):
        """The store merge reads published refs — a live worker's
        busy gate does not refuse it (it merges the last pushed
        head), and no return-to-main cleanup is attempted."""
        d = self.runner.start(
            "/p/one.md", project="proj", divergence="allow"
        )
        resp = self.http.post("/projects/proj/checkouts/main/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            self.merge_calls, [(self.REPO, "w1/feat", None)]
        )
        # Busy checkout → no post-merge worktree housekeeping.
        names = [n for n, _ in self.client.repo_calls]
        self.assertNotIn("repo_branch", names)
        self.assertNotIn("post_merge", resp.json())

    def test_merge_runs_on_a_dirty_checkout(self):
        self._finished()
        info = self.client.repo_results["repo_status"]["checkouts"][0]
        info["dirty"] = True
        info["files"] = 2
        resp = self.http.post("/projects/proj/checkouts/main/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            self.merge_calls, [(self.REPO, "w1/feat", None)]
        )

    def test_merge_refusal_surfaces_the_verb_code(self):
        self._finished()

        def refuse(repo, branch, target=None):
            raise _MergeRefused(
                "non_fast_forward",
                "w1/feat does not descend from main",
            )

        self.gs.return_value = refuse
        resp = self.http.post("/projects/proj/checkouts/main/merge")
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(
            resp.json()["detail"]["error"], "non_fast_forward"
        )

    def test_finalize_merges_the_published_ref(self):
        """Finalize on a store repo: publish first (the namespaced
        ref is what lands on the store), then the verb merges THAT
        ref — no target arg, the verb resolves the default."""
        self._finished()
        self.client.repo_results["repo_sync"] = {
            "target": {"ref": "w1/feat"},
        }
        resp = self.http.post(
            "/projects/proj/checkouts/main/finalize"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["published_ref"], "w1/feat")
        self.assertEqual(
            self.merge_calls, [(self.REPO, "w1/feat", None)]
        )
        # Publish ran through the sidecar; the merge itself did not.
        names = [n for n, _ in self.client.repo_calls]
        self.assertEqual(names.count("repo_sync"), 1)
        _, call = next(
            c for c in self.client.repo_calls if c[0] == "repo_sync"
        )
        self.assertEqual(call["direction"], "agent_to_source")
        self.assertNotIn("target_ref", call)

    def test_session_merge_on_a_running_session(self):
        """``POST /agents/sessions/{ref}/merge`` — a still-working
        session on a store repo merges its last pushed head instead
        of refusing session_busy."""
        d = self.runner.start(
            "/p/one.md", project="proj", divergence="allow"
        )
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            self.merge_calls, [(self.REPO, "w1/feat", None)]
        )

    def test_session_merge_still_refuses_a_failed_finish(self):
        d = self._finished(kind="error")
        resp = self.http.post(f"/agents/sessions/{d.blue_id}/merge")
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(
            resp.json()["detail"]["error"], "not_successful"
        )
        self.assertEqual(self.merge_calls, [])

    def test_merge_status_pending_on_a_busy_lane(self):
        """The merge offer stays pending where a worktree merge would
        report the gate refusal — the store merge ignores busy."""
        d = self.runner.start(
            "/p/one.md", project="proj", divergence="allow"
        )
        resp = self.http.get(
            f"/agents/sessions/{d.blue_id}/merge-status"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["status"], "pending")


if __name__ == "__main__":
    unittest.main()
