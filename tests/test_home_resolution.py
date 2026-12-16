"""Secretary-home resolution: --home > BLUEDIRECTOR_HOME > cwd, config
files under ~/.config/blue-secretary (env-prefixed variants are
strict), and home-relative state paths (recordings, plans, sessions)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bluedirector import config as base_config
from bluedirector.voice import config as voice_config


class HomeDirTest(unittest.TestCase):
    def test_env_var_wins(self):
        with mock.patch.dict(
            os.environ, {base_config.HOME_ENV_VAR: "/tmp/some-home"}
        ):
            self.assertEqual(
                base_config.home_dir(), Path("/tmp/some-home").resolve()
            )

    def test_cwd_fallback(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(base_config.home_dir(), Path.cwd())


class ConfigPathTest(unittest.TestCase):
    """Configs live in ~/.config/blue-secretary/ — mocked via $HOME."""

    def test_config_paths_under_xdg(self):
        with tempfile.TemporaryDirectory() as d:
            xdg = Path(d) / ".config" / "blue-secretary"
            env = {"HOME": d}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    base_config.config_path(), xdg / "config.yaml"
                )
                self.assertEqual(
                    base_config.agent_config_path(),
                    xdg / "agent_config.yaml",
                )
                self.assertEqual(
                    voice_config.config_file(), xdg / "config.yaml"
                )

    def test_env_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            xdg = Path(d) / ".config" / "blue-secretary"
            env = {"HOME": d, base_config.ENV_ENV_VAR: "dev"}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    base_config.config_path(), xdg / "dev.config.yaml"
                )
                self.assertEqual(
                    base_config.agent_config_path(),
                    xdg / "dev.agent_config.yaml",
                )

    def test_env_prefixed_missing_is_strict(self):
        """With an env selected, absent <env>. files fail loud."""
        with tempfile.TemporaryDirectory() as d:
            env = {"HOME": d, base_config.ENV_ENV_VAR: "dev"}
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(FileNotFoundError):
                    base_config.load_config()
                with self.assertRaises(FileNotFoundError):
                    voice_config.load_config()

    def test_env_prefixed_loads(self):
        with tempfile.TemporaryDirectory() as d:
            xdg = Path(d).resolve() / ".config" / "blue-secretary"
            xdg.mkdir(parents=True)
            (xdg / "dev.config.yaml").write_text("device: mic\n")
            (xdg / "dev.agent_config.yaml").write_text(
                "agent:\n  secretary:\n    model: m\n"
            )
            env = {"HOME": d, base_config.ENV_ENV_VAR: "dev"}
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = base_config.load_config()
            self.assertEqual(cfg["device"], "mic")
            self.assertEqual(cfg["agent"]["secretary"]["model"], "m")

    def test_no_env_missing_files_tolerated(self):
        """Unprefixed mode keeps the old tolerant {} semantics."""
        with tempfile.TemporaryDirectory() as d:
            env = {"HOME": d}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(base_config.load_config(), {})
                self.assertEqual(voice_config.load_config(), {})


class HomeRelativeStateTest(unittest.TestCase):
    def test_voice_paths_under_home(self):
        with tempfile.TemporaryDirectory() as d:
            env = {base_config.HOME_ENV_VAR: d}
            d = Path(d).resolve()
            with mock.patch.dict(os.environ, env):
                self.assertEqual(
                    voice_config.default_recordings_dir(),
                    Path(d) / "recordings",
                )
                self.assertEqual(
                    voice_config.resolve_audio("voices/x.wav"),
                    None,  # doesn't exist -> None
                )


if __name__ == "__main__":
    unittest.main()
