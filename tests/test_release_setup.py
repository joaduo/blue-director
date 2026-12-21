"""docker/release/setup.sh (``blue-setup``) — the release image's
first-run operator entry point. These tests pin the github step's
destination-scoped prompt names (``GITHUB_TOKEN_DIRECTOR`` /
``GH_TOKEN_SECRETARY``) and their mapping onto the unchanged keeper
slots (``blue-director/<env>/blue-director GITHUB_TOKEN``,
``blue-director/<env>/blue-agent-secretary GH_TOKEN``) through a
stubbed ``port-keeper``.

Run: .venv/bin/python -m unittest tests.test_release_setup -v
"""

import os
import pty
import select
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "docker" / "release" / "setup.sh"

# The stub logs every keeper call to $CALLS. `secret get` exits
# $KEEPER_GET_RC (1 = unset, 0 = set); `secret set` records the piped
# value so tests can assert both slot and token.
KEEPER_STUB = """#!/bin/sh
case "$1 $2" in
  "secret get")
    printf 'secret get %s %s\\n' "$3" "$4" >> "$CALLS"
    exit "${KEEPER_GET_RC:-1}" ;;
  "secret set")
    v="$(cat)"
    printf 'secret set %s %s = %s\\n' "$3" "$4" "$v" >> "$CALLS" ;;
  "client list") echo "no clients" ;;
  *) printf 'call %s\\n' "$*" >> "$CALLS" ;;
esac
exit 0
"""


def make_home(path):
    """A service-account home shaped like the provisioned one: stub
    tools under .local/bin (setup.sh prepends it to PATH itself, so
    they always win) and the seeded <env>.agent_config.yaml."""
    home = Path(path)
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True)
    keeper = bindir / "port-keeper"
    keeper.write_text(KEEPER_STUB)
    keeper.chmod(0o755)
    launcher = bindir / "blue-launch"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    conf = home / ".config" / "blue-director"
    conf.mkdir(parents=True)
    (conf / "prod.agent_config.yaml").write_text(
        "agent:\n  secretary:\n    agent: echo\n"
    )
    return home


class ReleaseSetupGithubTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.home = make_home(Path(self.dir.name) / "home")
        self.calls = self.home / "calls"

    def env(self, keeper_get_rc=1, **extra):
        return {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "CALLS": str(self.calls),
            "KEEPER_GET_RC": str(keeper_get_rc),
            **extra,
        }

    def run_setup(self, *args, stdin=None, env=None):
        return subprocess.run(
            ["bash", str(SETUP), *args],
            stdin=subprocess.DEVNULL if stdin is None else None,
            input=stdin,
            env=self.env() if env is None else env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def calls_log(self):
        if not self.calls.exists():
            return []
        return self.calls.read_text().splitlines()

    def test_github_prompts_use_destination_names_and_write_old_slots(self):
        result = self.run_setup(
            "--only", "github", stdin="dir-pat\nsec-pat\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Operator-facing text shows only the destination-scoped names.
        self.assertIn("GITHUB_TOKEN_DIRECTOR", result.stdout)
        self.assertIn("GH_TOKEN_SECRETARY", result.stdout)
        # …while the writes land on the unchanged keeper slots.
        self.assertIn(
            "secret set blue-director/prod/blue-director "
            "GITHUB_TOKEN = dir-pat",
            self.calls_log(),
        )
        self.assertIn(
            "secret set blue-director/prod/blue-agent-secretary "
            "GH_TOKEN = sec-pat",
            self.calls_log(),
        )

    def test_github_reports_set_state_under_new_names(self):
        result = self.run_setup(
            "--only", "github", stdin="\n\n",
            env=self.env(keeper_get_rc=0),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GITHUB_TOKEN_DIRECTOR currently set", result.stdout)
        self.assertIn("GH_TOKEN_SECRETARY currently set", result.stdout)
        # Blank answers still keep the current value — no writes.
        self.assertFalse(
            any(line.startswith("secret set") for line in self.calls_log())
        )

    def test_check_rows_print_destination_names(self):
        # --check exits 1 here (the gitserver ssh probe cannot connect)
        # — only the rendered rows matter.
        result = self.run_setup("--check")
        self.assertIn(
            "env/blue-director: GROQ / GITHUB_TOKEN_DIRECTOR",
            result.stdout,
        )
        self.assertIn(
            "env/blue-agent-secretary: GH_TOKEN_SECRETARY",
            result.stdout,
        )

    def test_checklist_label_uses_destination_names(self):
        # A closed stdin with no --only prints the checklist on stderr
        # and runs every step (all prompts read empty → all skipped).
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "GitHub push tokens "
            "(GITHUB_TOKEN_DIRECTOR / GH_TOKEN_SECRETARY)",
            result.stderr,
        )
        self.assertNotIn("(GITHUB_TOKEN / GH_TOKEN)", result.stderr)


@unittest.skipUnless(hasattr(os, "fork"), "needs pty")
class ReleaseSetupGithubPromptTest(unittest.TestCase):
    """The hidden-echo prompt labels print only on a real TTY."""

    def test_prompt_labels_show_destination_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = make_home(Path(tmp) / "home")
            env = {
                "HOME": str(home),
                "PATH": "/usr/bin:/bin",
                "CALLS": os.devnull,
            }
            out = self._drive(env)
        self.assertIn(b"GITHUB_TOKEN_DIRECTOR (blank = skip)", out)
        self.assertIn(b"GH_TOKEN_SECRETARY (blank = skip)", out)
        self.assertNotIn(b"GITHUB_TOKEN (blank", out)
        self.assertNotIn(b"GH_TOKEN (blank", out)

    def _drive(self, env):
        pid, fd = pty.fork()
        if pid == 0:  # child
            os.execvpe(
                "bash", ["bash", str(SETUP), "--only", "github"], env
            )
            os._exit(127)

        out = b""
        answers = (b"pty-dir\n", b"pty-sec\n")
        fed = 0
        deadline = time.monotonic() + 20
        try:
            while True:
                prompts = out.count(b"(blank = skip): ")
                if fed < len(answers) and prompts > fed:
                    os.write(fd, answers[fed])
                    fed += 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _, _ = select.select(
                    [fd], [], [], min(0.5, remaining)
                )
                if not ready:
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
        finally:
            os.close(fd)
            os.waitpid(pid, 0)
        return out


if __name__ == "__main__":
    unittest.main()
