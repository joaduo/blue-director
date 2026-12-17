"""scripts/migrate-to-blue-director — dry-run/apply behavior on a fake HOME."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "migrate-to-blue-director"


class MigrateToBlueDirectorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="blue migrate test ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        conf = self.home / ".config" / "blue-secretary"
        conf.mkdir(parents=True)
        (conf / "agent_config.yaml").write_text(
            "# ~/.config/blue-secretary\nagent:\n  secretary:\n    agent: echo\n"
        )
        (conf / "local.env").write_text("BLUE_SECRETARY_DEV_HOME=/x/dev\n")
        (conf / "e2e-auth.json").write_text(
            '{"user":"e2e","h1":"deadbeef","password":"pw"}\n')
        (self.home / ".local/share/blue-secretary/dev").mkdir(parents=True)
        pk = self.home / ".config" / "port-keeper"
        pk.mkdir(parents=True)
        (pk / "registry.yaml").write_text(
            "identities:\n"
            "  blue-secretary/dev/voice-server: k1\n"
            "groups:\n"
            "  blue-secretary:\n"
            "    dev:\n"
            "      folder: /Users/me/projects/blue-secretary\n"
            "grants:\n"
            "  blue-secretary/dev/voice-server:\n"
            "    - blue-secretary/shared/stt-server\n"
        )
        self.env = {**os.environ, "HOME": str(self.home)}

    def run_script(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], env=self.env,
            check=False, capture_output=True, text=True, timeout=60,
        )

    def test_dry_run_changes_nothing(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would move", result.stdout)
        self.assertIn("DRY-RUN", result.stdout)
        self.assertIn("re-run with --yes", result.stdout)
        # Nothing applied.
        self.assertTrue(
            (self.home / ".config/blue-secretary").is_dir())
        self.assertIn(
            "blue-secretary",
            (self.home / ".config/blue-secretary/agent_config.yaml")
            .read_text(),
        )
        # Path-valued keys are reported, not rewritten.
        self.assertIn("review", result.stdout)
        self.assertIn("folder: /Users/me/projects/blue-secretary",
                      result.stdout)
        # Minted credentials get the realm warning.
        self.assertIn("warn", result.stdout)
        self.assertIn("blue-secretary:1", result.stdout)

    def test_apply_moves_and_rewrites_then_idempotent(self):
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("APPLY", result.stdout)

        new_conf = self.home / ".config/blue-director"
        self.assertFalse(
            (self.home / ".config/blue-secretary").exists())
        self.assertTrue(new_conf.is_dir())
        self.assertTrue(
            (self.home / ".local/share/blue-director/dev").is_dir())
        self.assertIn(
            "blue-director",
            (new_conf / "agent_config.yaml").read_text())
        self.assertIn(
            "BLUE_DIRECTOR_DEV_HOME",
            (new_conf / "local.env").read_text())

        registry = (self.home / ".config/port-keeper/registry.yaml") \
            .read_text()
        self.assertIn("blue-director/dev/voice-server", registry)
        # The checkout path stays for manual review.
        self.assertIn("folder: /Users/me/projects/blue-secretary",
                      registry)
        # A backup was written for each rewritten file.
        self.assertTrue(
            (self.home / ".config/port-keeper/registry.yaml"
             ".pre-blue-director.bak").is_file() or
            (self.home / ".config/port-keeper/"
             "registry.yaml.pre-blue-director.bak").is_file())

        # Second run is a no-op.
        again = self.run_script("--yes")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("0 dir move(s)", again.stdout)


if __name__ == "__main__":
    unittest.main()
