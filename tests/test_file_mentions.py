"""File mentions (docs/reference/event-bus.md): project file browsing
(``GET /projects/{p}/files`` + ``GET /projects/{p}/file`` — local fs or
the agent user's own sidecar worker exec), the ``mentions`` prompt
payload (normalize + expand into the ``[System note: file mentions]``
prompt add-on) and its echo on ``user_message``/``turn_queued`` events.

Run: uv run python -m unittest tests.test_file_mentions -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from bluedirector import mentions as mentions_mod
from bluedirector import project_files
from bluedirector.dispatcher import BlueRunner
from bluedirector.events import EventBus
from bluedirector.projects import AgentProjectsRegistry
from bluedirector.server import (
    _handle_client_msg,
    api,
    run_queued_turn,
)
from tests.blue_fakes import (
    FakeBlueClient,
    make_runner,
)
from tests.test_bus_assign import _client, _drain
from tests.test_midturn_switch import _Gate, _wait
from tests.test_session_sync import _bind_state, _make_secretary


class NormalizeTest(unittest.TestCase):
    def test_drops_unusable_entries(self):
        raw = [
            "not-a-dict",
            {"kind": "file", "project": "p"},  # no path
            {"kind": "file", "path": "a.py"},  # no project
            {"kind": "file", "project": "p", "path": "a.py"},
        ]
        out = mentions_mod.normalize_mentions(raw)
        self.assertEqual(
            out,
            [{"kind": "file", "project": "p", "path": "a.py"}],
        )
        self.assertEqual(mentions_mod.normalize_mentions("x"), [])
        self.assertEqual(mentions_mod.normalize_mentions(None), [])

    def test_plans_pseudo_project_infers_plan_kind(self):
        out = mentions_mod.normalize_mentions(
            [{"project": "#plans", "path": "d/p.md"}]
        )
        self.assertEqual(out[0]["kind"], "plan")

    def test_range_coerced_and_sorted(self):
        out = mentions_mod.normalize_mentions(
            [
                {
                    "kind": "file",
                    "project": "p",
                    "path": "a.py",
                    "line_start": "9",
                    "line_end": "3",
                }
            ]
        )
        self.assertEqual(out[0]["line_start"], 3)
        self.assertEqual(out[0]["line_end"], 9)

    def test_dir_path_keeps_one_trailing_slash(self):
        out = mentions_mod.normalize_mentions(
            [{"kind": "file", "project": "p", "path": "a/b//"}]
        )
        self.assertEqual(out[0]["path"], "a/b/")

    def test_label_formats(self):
        # Compressed: project + parent-dir basename + basename.
        self.assertEqual(
            mentions_mod.mention_label(
                {"kind": "file", "project": "p", "path": "a/b.py"}
            ),
            "p a b.py",
        )
        self.assertEqual(
            mentions_mod.mention_label(
                {
                    "kind": "file",
                    "project": "p",
                    "path": "a/b.py",
                    "line_start": 3,
                    "line_end": 9,
                }
            ),
            "p a b.py:3-9",
        )
        self.assertEqual(
            mentions_mod.mention_label(
                {
                    "kind": "file",
                    "project": "p",
                    "path": "a/b.py",
                    "line_start": 3,
                }
            ),
            "p a b.py:3",
        )
        self.assertEqual(
            mentions_mod.mention_label(
                {"kind": "file", "project": "p", "path": "top.py"}
            ),
            "p top.py",
        )
        # Directory mentions keep the trailing slash.
        self.assertEqual(
            mentions_mod.mention_label(
                {"kind": "file", "project": "p", "path": "a/b/"}
            ),
            "p b/",
        )
        self.assertEqual(
            mentions_mod.mention_label(
                {"kind": "plan", "project": "", "path": "d/p.md"}
            ),
            "#plans d p.md",
        )
        self.assertEqual(
            mentions_mod.mention_label(
                {
                    "kind": "file",
                    "project": "p",
                    "path": "a.py",
                    "label": "custom",
                }
            ),
            "custom",
        )


class ProjectFilesLocalTest(unittest.TestCase):
    """Local-fs path — ``projects_paths`` (host-single) projects."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner, self.client = make_runner(self.root)
        self.addCleanup(self.runner.close)
        self.proj = self.root / "projects" / "proj"
        (self.proj / "sub").mkdir()
        (self.proj / "a.py").write_text("one\ntwo\nthree\nfour\n")
        (self.proj / "sub" / "b.py").write_text("x\n")

    def test_list_walk(self):
        r = project_files.list_files(self.runner, "proj")
        self.assertEqual(r["files"], ["a.py", "sub/b.py"])
        self.assertFalse(r["truncated"])

    def test_list_prunes_noise(self):
        (self.proj / "node_modules").mkdir()
        (self.proj / "node_modules" / "dep.js").write_text("x")
        (self.proj / ".hidden").write_text("x")
        r = project_files.list_files(self.runner, "proj")
        self.assertEqual(r["files"], ["a.py", "sub/b.py"])

    def test_read_whole_and_range(self):
        r = project_files.read_file(self.runner, "proj", "a.py")
        self.assertEqual(r["lines"], ["one", "two", "three", "four"])
        self.assertEqual(r["total_lines"], 4)
        self.assertFalse(r["truncated"])
        r = project_files.read_file(
            self.runner, "proj", "a.py", start=2, end=3
        )
        self.assertEqual(r["lines"], ["two", "three"])
        self.assertEqual(r["start"], 2)
        self.assertEqual(r["end"], 3)

    def test_read_bad_paths(self):
        for bad in ("../x", "/abs", "sub/../a.py", "", "nope.py"):
            r = project_files.read_file(self.runner, "proj", bad)
            self.assertIn("error", r, bad)
        r = project_files.read_file(self.runner, "ghost", "a.py")
        self.assertEqual(r["error"], "unknown_project")

    def test_git_listing(self):
        import subprocess

        def git(*args):
            subprocess.run(
                ["git", "-C", str(self.proj), *args],
                check=True,
                capture_output=True,
            )

        git("init")
        git("add", "a.py")
        (self.proj / "untracked.py").write_text("u")
        (self.proj / ".gitignore").write_text("ignored.txt\n")
        (self.proj / "ignored.txt").write_text("i")
        git("commit", "-m", "x")
        r = project_files.list_files(self.runner, "proj")
        # tracked + untracked-non-ignored, .gitignore itself included
        self.assertEqual(
            r["files"],
            [".gitignore", "a.py", "sub/b.py", "untracked.py"],
        )


class _SidecarRunner:
    """Runner stand-in for the ``agent_users`` exec path — a real
    BlueRunner over an AgentProjectsRegistry, with the worker_exec
    capability pretended into its table."""

    @staticmethod
    def make(root: Path, proj_dir: Path):
        home = proj_dir.parent.parent
        rel = proj_dir.parent.relative_to(home)
        registry = AgentProjectsRegistry(
            {
                "worker": {
                    "path": str(rel),
                    "projects": {proj_dir.name: {}},
                }
            },
            home_lookup=lambda name: str(home),
        )
        client = FakeBlueClient()
        runner = BlueRunner(
            client, registry, bus=EventBus(), max_sessions=4, poll_s=0.05
        )
        return runner, client


class ProjectFilesSidecarTest(unittest.TestCase):
    """``agent_users`` projects list/read through their own sidecar's
    ``POST /exec`` (``worker_exec`` capability)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        proj = (
            Path(self.tmp.name) / "homes" / "worker" / "projects" / "proj"
        )
        proj.mkdir(parents=True)
        self.runner, self.client = _SidecarRunner.make(
            Path(self.tmp.name), proj
        )
        self.addCleanup(self.runner.close)
        self.runner._capabilities[id(self.runner.client)] = {
            "worker_exec"
        }

    def test_list_via_exec(self):
        self.client.repo_results["exec"] = {
            "stdout": "a.py\nsub/b.py\n",
            "exit_code": 0,
        }
        r = project_files.list_files(self.runner, "proj")
        self.assertEqual(r["files"], ["a.py", "sub/b.py"])
        name, kw = self.client.repo_calls[-1]
        self.assertEqual(name, "exec")
        self.assertIn("ls-files", kw["command"])

    def test_read_via_exec(self):
        self.client.repo_results["exec"] = {
            "stdout": "3 a.py\nl1\nl2\nl3\n",
            "exit_code": 0,
        }
        r = project_files.read_file(self.runner, "proj", "a.py")
        self.assertEqual(r["lines"], ["l1", "l2", "l3"])
        self.assertEqual(r["total_lines"], 3)

    def test_no_capability(self):
        del self.runner._capabilities[id(self.runner.client)]
        r = project_files.list_files(self.runner, "proj")
        self.assertEqual(r["error"], "capability_old_sidecar")


class FileEndpointsTest(unittest.TestCase):
    """HTTP surface — ``GET /projects/{p}/files`` + ``/file``."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner, self.client = make_runner(self.root)
        self.addCleanup(self.runner.close)
        proj = self.root / "projects" / "proj"
        (proj / "a.py").write_text("one\ntwo\nthree\n")
        api.state.runner = self.runner
        self.http = TestClient(api)

    def test_list(self):
        r = self.http.get("/projects/proj/files")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["files"], ["a.py"])

    def test_read_range(self):
        r = self.http.get(
            "/projects/proj/file", params={"path": "a.py", "start": 2}
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["lines"], ["two", "three"])
        self.assertEqual(body["total_lines"], 3)

    def test_errors(self):
        self.assertEqual(
            self.http.get("/projects/ghost/files").status_code, 404
        )
        self.assertEqual(
            self.http.get(
                "/projects/proj/file", params={"path": "nope"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.http.get(
                "/projects/proj/file", params={"path": "../x"}
            ).status_code,
            400,
        )


class MentionPromptTest(unittest.TestCase):
    """Prompt plumbing — mentions expand into the prompt the agent
    sees, stay off the stored text, and echo on the bus events."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sec, self.runner, self.client = _make_secretary(self.root)
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)
        _bind_state(self.sec)
        api.state.sessions = self.sec.store
        api.state.runner = self.runner
        self.sec.on_queued_turn = run_queued_turn
        self.gate = _Gate()
        self.client.echo_fn = self.gate
        self.bus = self.sec.bus
        self.q, self.meta = _client(self.bus, "webclient-a")
        proj = self.root / "projects" / "proj"
        (proj / "code.py").write_text("alpha\nbeta\ngamma\n")
        (proj / "pkg").mkdir()
        (proj / "pkg" / "mod.py").write_text("secret-body\n")

    def _prompt(self, text, turn_id, mentions=None):
        msg = {"type": "prompt", "text": text, "turn_id": turn_id}
        if mentions:
            msg["mentions"] = mentions
        _handle_client_msg(self.q, self.meta, msg)

    def _agent_prompts(self):
        """Every prompt the agent sidecar received (send calls and
        create_session prompts) — expanded text included."""
        return [t for _, t in self.client.sent] + [
            kw.get("prompt") or "" for kw in self.client.created
        ]

    def _last_agent_prompt(self):
        return next(t for t in reversed(self._agent_prompts()) if t)

    def test_expand_mentions(self):
        sec = self.sec
        block = mentions_mod.expand_mentions(
            sec,
            [
                {
                    "kind": "file",
                    "project": "proj",
                    "path": "code.py",
                    "line_start": 2,
                    "line_end": 3,
                },
                {"kind": "file", "project": "proj", "path": "gone.py"},
            ],
        )
        self.assertIn(mentions_mod.NOTE_HEADER, block)
        self.assertIn("@proj code.py:2-3", block)
        self.assertIn("@proj gone.py", block)
        self.assertIn("--- proj: code.py (lines 2-3)", block)
        self.assertIn("beta\ngamma", block)
        self.assertNotIn("alpha", block)
        self.assertIn("--- proj: gone.py", block)
        self.assertIn("(unavailable)", block)

    def test_expand_plan_mention(self):
        plans_dir = self.sec.plans_dir
        d = plans_dir / "some-conv-ab12"
        d.mkdir(parents=True)
        (d / "plan.md").write_text("step one\nstep two\n")
        block = mentions_mod.expand_mentions(
            self.sec,
            [
                {
                    "kind": "plan",
                    "project": "#plans",
                    "path": "some-conv-ab12/plan.md",
                }
            ],
        )
        self.assertIn("@#plans some-conv-ab12 plan.md", block)
        self.assertIn("step one", block)
        self.assertIn("step two", block)
        # Escape outside plans_dir resolves to nothing.
        block = mentions_mod.expand_mentions(
            self.sec,
            [{"kind": "plan", "project": "", "path": "../x.md"}],
        )
        self.assertIn("(unavailable)", block)

    def test_expand_dir_mention(self):
        # A `path` ending in `/` expands to a bounded path listing —
        # the agent sees the tree, not file bodies.
        block = mentions_mod.expand_mentions(
            self.sec,
            [{"kind": "file", "project": "proj", "path": "pkg/"}],
        )
        self.assertIn("@proj pkg/", block)
        self.assertIn("--- proj: pkg/", block)
        self.assertIn("pkg/mod.py", block)
        self.assertNotIn("secret-body", block)
        self.assertNotIn("code.py\n", block)

    def test_expand_plan_dir_mention(self):
        plans_dir = self.sec.plans_dir
        d = plans_dir / "some-conv-ab12"
        d.mkdir(parents=True)
        (d / "plan.md").write_text("step\n")
        (d / "notes.md").write_text("n\n")
        block = mentions_mod.expand_mentions(
            self.sec,
            [
                {
                    "kind": "plan",
                    "project": "#plans",
                    "path": "some-conv-ab12/",
                }
            ],
        )
        self.assertIn("@#plans some-conv-ab12/", block)
        self.assertIn("some-conv-ab12/plan.md", block)
        self.assertIn("some-conv-ab12/notes.md", block)
        self.assertNotIn("step\n", block)

    def test_expand_empty(self):
        self.assertEqual(mentions_mod.expand_mentions(self.sec, []), "")
        self.assertEqual(
            mentions_mod.expand_mentions(self.sec, [{"bad": 1}]), ""
        )

    def test_bus_prompt_mentions(self):
        self._prompt(
            "check this",
            "t1",
            mentions=[{"project": "proj", "path": "code.py"}],
        )
        self.assertTrue(_wait(lambda: "check this" in self.gate.started))
        self.gate.release("check this")
        self.assertTrue(_wait(lambda: not api.state.assignments))
        evs = _drain(self.q)
        um = [e for e in evs if e["type"] == "user_message"]
        self.assertEqual(len(um), 1)
        self.assertEqual(um[0]["text"], "check this")  # stored clean
        self.assertEqual(
            um[0]["mentions"],
            [{"kind": "file", "project": "proj", "path": "code.py"}],
        )
        prompt = self._last_agent_prompt()
        self.assertIn(mentions_mod.NOTE_HEADER, prompt)
        self.assertIn("alpha", prompt)

    def test_queued_mentions_merge(self):
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt(
            "dos",
            "t2",
            mentions=[
                {"project": "proj", "path": "code.py", "line_start": 1}
            ],
        )
        evs = _drain(self.q)
        tq = [e for e in evs if e["type"] == "turn_queued"]
        self.assertEqual(len(tq), 1)
        self.assertEqual(tq[0]["turn_id"], "t2")
        self.assertEqual(
            tq[0]["mentions"],
            [
                {
                    "kind": "file",
                    "project": "proj",
                    "path": "code.py",
                    "line_start": 1,
                }
            ],
        )
        self.gate.release("uno")
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: not api.state.assignments))
        evs = _drain(self.q)
        um = [e for e in evs if e["type"] == "user_message"]
        self.assertEqual(um[0]["mentions"], tq[0]["mentions"])
        dos = next(
            p
            for p in self._agent_prompts()
            if mentions_mod.NOTE_HEADER in p
        )
        self.assertIn("dos", dos)
        self.assertIn("alpha\nbeta\ngamma", dos)

    def test_chat_rest_mentions(self):
        http = TestClient(api)
        r = http.post(
            "/chat",
            json={
                "text": "rest hi",
                "mentions": [
                    {"project": "proj", "path": "code.py", "line_end": 1}
                ],
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reply"], "re: rest hi")
        evs = _drain(self.q)
        um = [e for e in evs if e["type"] == "user_message"]
        self.assertEqual(um[0]["mentions"][0]["line_end"], 1)
        self.assertIn(mentions_mod.NOTE_HEADER, self._last_agent_prompt())


if __name__ == "__main__":
    unittest.main()
