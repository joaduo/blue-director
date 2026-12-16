"""GET /version — which checkout the running code came from: the
BLUE_REPO_* env the launcher freezes at boot, or a live git lookup
against the repo that ships bluedirector when the server was started
by hand.

Run: uv run python -m unittest tests.test_version -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import re
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from bluedirector import version as version_mod
from bluedirector.secretary import Secretary
from bluedirector.server import api

ENV = {
    "BLUE_REPO_SHA": "0" * 40,
    "BLUE_REPO_BRANCH": "report-running-version",
    "BLUE_REPO_DATE": "2026-11-19T10:00:00-03:00",
    "BLUE_REPO_DIRTY": "1",
}


def patched_env(**vars):
    """patch.dict over a BLUE_REPO_*-free baseline — the real env
    could carry them in (a test run inside a launcher window)."""
    env = {
        k: v for k, v in os.environ.items() if not k.startswith("BLUE_REPO_")
    }
    env.update(vars)
    return mock.patch.dict(os.environ, env, clear=True)


def clear_memo():
    if getattr(api.state, "version", None) is not None:
        del api.state.version


class VersionTest(unittest.TestCase):
    def setUp(self):
        clear_memo()
        self.addCleanup(clear_memo)
        self.client = TestClient(api)

    def test_env_contract_wins(self):
        with patched_env(**ENV):
            resp = self.client.get("/version")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {
                "sha": ENV["BLUE_REPO_SHA"],
                "branch": "report-running-version",
                "date": ENV["BLUE_REPO_DATE"],
                "dirty": True,
            },
        )

    def test_dirty_is_optional(self):
        env = {k: v for k, v in ENV.items() if k != "BLUE_REPO_DIRTY"}
        with patched_env(**env):
            body = self.client.get("/version").json()
        self.assertNotIn("dirty", body)

    def test_git_fallback(self):
        """No launcher env (server started by hand): the repo that
        ships bluedirector answers — the test suite runs inside it."""
        with patched_env():
            resp = self.client.get("/version")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertRegex(body["sha"], re.compile(r"^[0-9a-f]{40}$"))
        self.assertTrue(body["branch"])
        self.assertIn("T", body["date"])
        self.assertIsInstance(body["dirty"], bool)

    def test_no_git_is_unknown_not_error(self):
        with patched_env(), mock.patch.object(
            version_mod, "_git", return_value=None
        ):
            resp = self.client.get("/version")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"sha": "unknown", "branch": "unknown", "date": "unknown"},
        )

    def test_frozen_after_first_call(self):
        """The first answer is memoized — a later env change (the
        launcher contract is boot-frozen anyway) can't rewrite it."""
        with patched_env(**ENV):
            first = self.client.get("/version").json()
        second = self.client.get("/version").json()
        self.assertEqual(first, second)


class VersionToolTest(unittest.TestCase):
    """``version`` secretary tool — same payload as GET /version,
    dispatched through the ``_tool_*`` surface (``secretary-tools
    version`` and the agent backend)."""

    def _tool_version(self):
        # The tool reads no Secretary state — a bare object stands in.
        return Secretary._tool_version(object())

    def test_tool_returns_env_contract(self):
        with patched_env(**ENV):
            out = self._tool_version()
        self.assertEqual(
            out,
            {
                "sha": ENV["BLUE_REPO_SHA"],
                "branch": "report-running-version",
                "date": ENV["BLUE_REPO_DATE"],
                "dirty": True,
            },
        )

    def test_tool_git_fallback(self):
        with patched_env():
            out = self._tool_version()
        self.assertRegex(out["sha"], re.compile(r"^[0-9a-f]{40}$"))
        self.assertTrue(out["branch"])

    def test_tool_exposed(self):
        # GET /tools lists every ``_tool_*`` method.
        self.assertTrue(callable(getattr(Secretary, "_tool_version", None)))


if __name__ == "__main__":
    unittest.main()
