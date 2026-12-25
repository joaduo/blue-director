import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml
from bsec import users

ROOT = Path(__file__).resolve().parents[1]


class SingleUserConfigTest(unittest.TestCase):
    def test_init_single_user_has_no_isolated_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(users, "_config_dir", return_value=Path(tmp)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                users.cmd_init(env="dev", single_user=True)
            cfg = yaml.safe_load((Path(tmp) / "dev.agent_config.yaml").read_text())
            self.assertFalse(cfg["agent"]["runner"].get("agent_users"))
            self.assertNotIn("user", cfg["agent"]["secretary"])
            self.assertEqual(cfg["agent"]["secretary"]["backend"], "blue-agent")

    def test_single_user_init_preserves_existing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent_config.yaml"
            path.write_text("agent: {runner: {agent_users: {work: {}}}}\n")
            original = path.read_bytes()
            with (
                mock.patch.object(users, "_config_dir", return_value=Path(tmp)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                users.cmd_init(env="", single_user=True)
            self.assertEqual(path.read_bytes(), original)

    def test_single_user_export_rejects_isolated_config(self):
        for cfg in (
            {"agent": {"runner": {"agent_users": {"work": {}}}}},
            {"agent": {"secretary": {"user": {"name": "secretary"}}}},
        ):
            with (
                self.subTest(cfg=cfg),
                mock.patch.object(users, "_load_agent_config", return_value=cfg),
                self.assertRaises(users.BsecError),
            ):
                users.cmd_config_export(None, None, "secagent", "dev", single_user=True)

    def test_single_user_export_allows_self_uid(self):
        # The release image seeds `agent_users: {root: {...}}` — a
        # self-uid entry is not isolation, so --single-user export
        # accepts it (foreign names still refuse above).
        import pwd
        me = pwd.getpwuid(os.geteuid()).pw_name
        output = io.StringIO()
        with (
            mock.patch.object(
                users, "_load_agent_config",
                return_value={"agent": {"runner": {"agent_users": {me: {}}}}},
            ),
            contextlib.redirect_stdout(output),
        ):
            users.cmd_config_export(None, None, "secagent", "dev", single_user=True)
        self.assertEqual(json.loads(output.getvalue()), {"agent_users": {}})

    def test_single_user_export_empty_accounts(self):
        output = io.StringIO()
        with (
            mock.patch.object(users, "_load_agent_config", return_value={"agent": {}}),
            contextlib.redirect_stdout(output),
        ):
            users.cmd_config_export(None, None, "secagent", "dev", single_user=True)
        self.assertEqual(json.loads(output.getvalue()), {"agent_users": {}})


class LinuxScriptsTest(unittest.TestCase):
    def run_script(self, script, *args, env=None, timeout=10):
        return subprocess.run(
            ["bash", str(ROOT / script), *args], check=False, capture_output=True, text=True,
            env=env, timeout=timeout,
        )

    def test_blauncher_usage_is_literal_and_has_no_side_effects(self):
        with tempfile.TemporaryDirectory(prefix="blue launcher ") as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            launcher = ROOT / "scripts" / "blauncher" / "blauncher"
            calls = root / "calls"
            stub = '#!/bin/sh\nprintf "%s\\n" "$0 $*" >> "$CALLS"\n'
            for name in ("bsec", "npm", "preview"):
                tool = scripts / name
                tool.write_text(stub)
                tool.chmod(0o755)
            env = {"HOME": tmp, "PATH": f"{scripts}:/usr/bin:/bin", "CALLS": str(calls)}
            for args, rc in ((["--help"], 0), (["-h"], 0), (["--invalid"], 1),
                             (["-e", "audit", "--help"], 0)):
                with self.subTest(args=args):
                    result = subprocess.run(
                        [sys.executable, str(launcher), *args],
                        check=False, capture_output=True, text=True,
                        env=env, timeout=10)
                    self.assertEqual(result.returncode, rc, result.stderr)
                    output = result.stdout if rc == 0 else result.stderr
                    self.assertIn("Usage: blauncher", output)
                    if rc == 0:
                        self.assertIn("`bsec gitserver down`", output)
                        self.assertIn("`npm run dev`", output)
                        self.assertIn(str(ROOT / "secretary-home"), output)
                        self.assertEqual(result.stderr, "")
                    self.assertFalse(calls.exists(), calls.read_text() if calls.exists() else "")
                    self.assertFalse((root / ".cache").exists())

    def test_setup_help_has_no_side_effects(self):
        for script in ("scripts/setup/setup_linux_dev_env.sh", "blue-smart/scripts/setup_linux_dev_env.sh"):
            with self.subTest(script=script):
                result = self.run_script(script, "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Usage:", result.stdout)

    def test_setup_rejects_unknown_options(self):
        for script in ("scripts/setup/setup_linux_dev_env.sh", "blue-smart/scripts/setup_linux_dev_env.sh"):
            with self.subTest(script=script):
                result = self.run_script(script, "--invalid")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unknown option", result.stderr)

    def test_installer_help_does_not_need_uv(self):
        result = self.run_script("scripts/install", "--help", env={"PATH": "/usr/bin:/bin", "HOME": "/tmp"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_bin_install_is_standalone_and_repeatable(self):
        with tempfile.TemporaryDirectory(prefix="blue local bin ") as tmp:
            home = Path(tmp)
            bashrc = home / ".bashrc"
            bashrc.write_text("export EXISTING=kept\n")
            profile = home / ".bash_profile"
            profile.write_text("export PROFILE=kept\n")
            env = {"HOME": tmp, "PATH": "/usr/bin:/bin",
                   "ZDOTDIR": str(home / "zsh"), "XDG_CONFIG_HOME": str(home / "config")}
            files = [bashrc, profile, home / "zsh/.zshrc", home / "config/fish/conf.d/local-bin.fish"]
            first = self.run_script("scripts/install", "--install-local-bin", env=env)
            self.assertEqual(first.returncode, 0, first.stderr)
            contents = [file.read_text() for file in files]
            second = self.run_script("scripts/install", "--install-local-bin", env=env)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(contents, [file.read_text() for file in files])
            self.assertTrue(bashrc.read_text().startswith("export EXISTING=kept\n"))
            self.assertTrue(profile.read_text().startswith("export PROFILE=kept\n"))
            self.assertFalse((home / ".profile").exists())
            self.assertTrue((home / ".local/bin").is_dir())
            for flag in ("-ic", "-lic"):
                result = subprocess.run(
                    ["bash", flag, 'case ":$PATH:" in *":$HOME/.local/bin:"*) exit 0 ;; *) exit 1 ;; esac'],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_bin_check_checks_every_shell_without_writes(self):
        with tempfile.TemporaryDirectory(prefix="blue shell check ") as tmp:
            home = Path(tmp)
            bindir = home / "bin"
            bindir.mkdir()
            for shell in ("bash", "zsh", "fish"):
                fake = bindir / shell
                fake.write_text(f'#!/bin/sh\necho "{shell}:$PATH" >> "$HOME/calls"\nexit 0\n')
                fake.chmod(0o755)
            env = {"HOME": tmp, "PATH": f"{bindir}:/usr/bin:/bin"}
            result = subprocess.run(
                ["/bin/bash", str(ROOT / "scripts/install"), "--check-local-bin"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((home / "calls").read_text().splitlines(),
                             [f"{shell}:{env['PATH']}" for shell in ("bash", "zsh", "fish")])
            self.assertFalse((home / ".local").exists())
            (bindir / "zsh").write_text('#!/bin/sh\nexit 1\n')
            failed = subprocess.run(
                ["/bin/bash", str(ROOT / "scripts/install"), "--check-local-bin"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("FAIL zsh", failed.stderr)
            self.assertIn("ok   fish", failed.stdout)

    def test_local_bin_modes_reject_conflicting_options(self):
        for args in (("--check-local-bin", "--install-local-bin"),
                     ("--install-local-bin", "--setup-linux")):
            result = self.run_script("scripts/install", *args)
            self.assertNotEqual(result.returncode, 0)

    def test_restart_flags_reject_terminal_ops(self):
        # The --attach conflict guard fires inside validate_options —
        # the lib resolves off a stub so no screen stack is needed.
        launcher = ROOT / "scripts" / "blauncher" / "blauncher"
        for args in (
            ("-x", "-k", "env"),
            ("--attach", "-r", "dr"),
            ("-x", "-S"),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(launcher), *args],
                    check=False, capture_output=True, text=True,
                    timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("can't be combined", result.stderr)

    def test_linux_launcher_defaults(self):
        with tempfile.TemporaryDirectory(prefix="blue linux ") as tmp:
            home = Path(tmp)
            bindir = home / "bin"
            bindir.mkdir()
            (bindir / "uname").write_text("#!/bin/sh\necho Linux\n")
            (bindir / "uname").chmod(0o755)
            (bindir / "pkeeper").write_text(
                '#!/bin/sh\nif [ "$1" = register ]; then echo 8000; fi\n'
            )
            (bindir / "pkeeper").chmod(0o755)
            lib = home / ".local/lib"
            lib.mkdir(parents=True)
            (lib / "screen_stack.sh").write_text(
                "screen_stack_is_port() { return 0; }\n"
                "screen_stack_session_exists() { return 1; }\n"
                "screen_stack_resolve_backend() { SCREEN_STACK_BACKEND_RESOLVED=daemon; }\n"
                "screen_stack_session_kind() { :; }\n"
                "screen_stack_daemon_window_pid() { :; }\n"
            )
            workspace = home / ".local/share/blue-director/dev"
            workspace.mkdir(parents=True)
            env = {**os.environ, "HOME": tmp, "PATH": f"{bindir}:/usr/bin:/bin"}
            # A down port-keeper makes every status probe burn its
            # retry budget first — allow for that on headless hosts.
            result = self.run_script(
                "scripts/bdirector", "-dev", "-S", env=env, timeout=30
            )
            self.assertIn(f"folder {ROOT}", result.stdout)
            # The launcher realpaths --home (bdocker's resolve_home
            # resolves before delegating) — /tmp → /private/tmp on macOS.
            self.assertIn(f"home {workspace.resolve()}", result.stdout)
            self.assertNotIn("/Users/secretary", result.stdout + result.stderr)
            self.assertNotIn("Tailscale", result.stdout)


class PrerequisiteConsentTest(unittest.TestCase):
    def fake_linux_home(self, tmp, machine="x86_64"):
        home = Path(tmp)
        bindir = home / "bin"
        bindir.mkdir()
        release = home / "os-release"
        release.write_text("ID=ubuntu\nVERSION_ID=26.04\n")
        script = home / "setup.sh"
        script.write_text((ROOT / "scripts/setup/setup_linux_dev_env.sh").read_text().replace(
            ". /etc/os-release", f'. "{release}"'
        ))
        commands = {
            "uname": f'if [ "$1" = -s ]; then echo Linux; else echo {machine}; fi',
            "id": "echo 1000",
            "sudo": 'echo "sudo $*" >> "$HOME/calls"; '
                    'if [ "$1" = -v ]; then exit 0; fi; shift; exec "$@"',
            "apt-get": 'echo "apt-get $*" >> "$HOME/calls"',
            "apt-cache": 'echo "Candidate: 1.0"',
            "node": "exit 0", "uv": "exit 0", "pnpm": "exit 0",
            "usermod": "true",
        }
        for name, body in commands.items():
            path = bindir / name
            path.write_text(f"#!/bin/sh\n{body}\n")
            path.chmod(0o755)
        env = {**os.environ, "HOME": tmp, "PATH": f"{bindir}:/usr/bin:/bin"}
        return home, script, env

    def test_package_consent_and_sudo_order(self):
        for machine in ("x86_64", "aarch64"):
            with self.subTest(machine=machine), tempfile.TemporaryDirectory(prefix="blue prerequisites ") as tmp:
                home, script, env = self.fake_linux_home(tmp, machine)
                cancelled = subprocess.run(["bash", str(script)], input="n\n", env=env, check=False, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(cancelled.returncode, 0)
                self.assertFalse((home / "calls").exists())
                approved = subprocess.run(["bash", str(script), "--yes"], env=env, check=False, capture_output=True, text=True, timeout=10)
                self.assertEqual(approved.returncode, 0, approved.stderr)
                calls = (home / "calls").read_text().splitlines()
                self.assertEqual(calls[0], "sudo -v")
                self.assertIn("sudo -n apt-get update", calls)
                install = next(line for line in calls if line.startswith("apt-get install"))
                self.assertIn("nodejs npm", install)
                self.assertIn("uv pnpm", install)
                # The director's /transcribe intake decodes uploads
                # with it.
                self.assertIn("ffmpeg", install)
                self.assertNotIn("openjdk", install)

    def test_unsupported_architecture_rejected(self):
        with tempfile.TemporaryDirectory(prefix="blue prerequisites ") as tmp:
            home, script, env = self.fake_linux_home(tmp, "riscv64")
            result = subprocess.run(["bash", str(script), "--yes"], env=env, check=False, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("riscv64", result.stderr)
            self.assertFalse((home / "calls").exists())

    def test_android_rejected_on_aarch64_before_packages(self):
        with tempfile.TemporaryDirectory(prefix="blue prerequisites ") as tmp:
            home, script, env = self.fake_linux_home(tmp, "aarch64")
            result = subprocess.run(["bash", str(script), "--android", "--yes"], env=env, check=False, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("x86_64", result.stderr)
            self.assertFalse((home / "calls").exists())

    def test_android_accepted_on_x86_64(self):
        with tempfile.TemporaryDirectory(prefix="blue prerequisites ") as tmp:
            home, script, env = self.fake_linux_home(tmp, "x86_64")
            (Path(tmp) / "bin" / "bash").write_text("#!/bin/sh\nexit 0\n")
            (Path(tmp) / "bin" / "bash").chmod(0o755)
            result = subprocess.run(["/bin/bash", str(script), "--android", "--yes"], env=env, check=False, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            install = next(line for line in (home / "calls").read_text().splitlines() if line.startswith("apt-get install"))
            self.assertIn("openjdk-21-jdk-headless unzip", install)


class InstallerRepeatTest(unittest.TestCase):
    def test_install_twice_preserves_config_and_workspace(self):
        with tempfile.TemporaryDirectory(prefix="blue install ") as tmp:
            home = Path(tmp)
            repo = home / "checkout"
            for folder in ("scripts", "port-keeper/scripts", "blue-agent/scripts", "blue-utils/scripts", "blueclient", "home-skel"):
                (repo / folder).mkdir(parents=True)
            (repo / "scripts/install").write_text((ROOT / "scripts/install").read_text())
            (repo / "home-skel/AGENTS.md").write_text("Original persona\n")
            targets = ["port-keeper/scripts/pkeeper", "blue-agent/scripts/bagent", "scripts/bdirector", "scripts/bdev", "scripts/blue", "scripts/bdocker/bdocker", "scripts/blauncher/blauncher", "port-keeper/scripts/devservers.py", "blue-utils/scripts/git-example", "port-keeper/scripts/screen_stack.sh"]
            for target in targets:
                path = repo / target
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/sh\nexit 0\n")
                path.chmod(0o755)
            bsec = repo / "scripts/bsec"
            bsec.write_text(f'#!/bin/bash\nexport PYTHONPATH="{ROOT}"\nexec "{sys.executable}" -m bsec "$@"\n')
            bsec.chmod(0o755)
            bindir = home / "bin"
            bindir.mkdir()
            commands = {
                "uname": "echo Linux",
                "uv": 'mkdir -p "$PWD/.venv/bin" "$HOME/.local/bin"; '
                      f'ln -sf "{sys.executable}" "$PWD/.venv/bin/python"; '
                      'if [ "${PWD##*/}" = port-keeper ]; then '
                      'printf "#!/bin/sh\\nexit 0\\n" > "$PWD/.venv/bin/port-keeper"; '
                      'chmod +x "$PWD/.venv/bin/port-keeper"; fi; '
                      'for p in "$HOME/.local/bin/port-keeper" "$HOME/.local/bin/port-keeper-serve"; do '
                      'printf "#!/bin/sh\\nexit 0\\n" > "$p"; chmod +x "$p"; done',
                "npm": 'mkdir -p node_modules/.bin; printf "#!/bin/sh\\nexit 0\\n" > node_modules/.bin/vite; chmod +x node_modules/.bin/vite',
                "node": "exit 0", "lsof": "exit 0", "screen": "exit 0",
            }
            for name, body in commands.items():
                path = bindir / name
                path.write_text(f"#!/bin/sh\n{body}\n")
                path.chmod(0o755)
            env = {**os.environ, "HOME": tmp, "XDG_DATA_HOME": str(home / "data"), "PATH": f"{bindir}:/usr/bin:/bin"}
            for key in ("BLUEDIRECTOR_ENV", "BSEC_AGENT_CONFIG"):
                env.pop(key, None)
            def run(*args):
                return subprocess.run(["bash", str(repo / "scripts/install"), *args], env=env, cwd=repo, check=False, capture_output=True, text=True, timeout=15)
            first = run()
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            cfg = home / ".config/blue-director/dev.agent_config.yaml"
            cfg.write_text("agent: {runner: {projects_paths: [/custom]}}\n")
            persona = home / "data/blue-director/dev/AGENTS.md"
            persona.write_text("Customized persona\n")
            second = run()
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(cfg.read_text(), "agent: {runner: {projects_paths: [/custom]}}\n")
            self.assertEqual(persona.read_text(), "Customized persona\n")
            check = run("--check")
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)


class AndroidSetupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="blue android ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.project = self.home / "blue-smart"
        scripts = self.project / "scripts"
        scripts.mkdir(parents=True)
        self.script = scripts / "setup_linux_dev_env.sh"
        self.script.write_text((ROOT / "blue-smart/scripts/setup_linux_dev_env.sh").read_text())
        self.bin = self.home / "bin"
        self.bin.mkdir()
        for name, body in {
            "uname": 'if [ "$1" = -s ]; then echo Linux; else echo x86_64; fi',
            "id": "echo 1000",
            "java": "exit 0",
            "javac": "echo 'javac 21.0.1'",
            "curl": "exit 91",
            "unzip": "exit 92",
            "sha256sum": "exit 93",
        }.items():
            path = self.bin / name
            path.write_text(f"#!/bin/sh\n{body}\n")
            path.chmod(0o755)
        self.sdk = self.home / "Android SDK"
        manager = self.sdk / "cmdline-tools/latest/bin/sdkmanager"
        manager.parent.mkdir(parents=True)
        manager.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/sdk.log"\n'
            'case "$*" in *--licenses*) mkdir -p "$ANDROID_HOME/licenses"; '
            'touch "$ANDROID_HOME/licenses/android-sdk-license" ;; esac\n'
        )
        manager.chmod(0o755)
        self.env = {
            **os.environ, "HOME": str(self.home), "ANDROID_HOME": str(self.sdk),
            "JAVA_HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin",
        }

    def run_setup(self, *args):
        return subprocess.run(
            ["bash", str(self.script), *args], env=self.env, check=False, capture_output=True,
            text=True, timeout=10,
        )

    def test_existing_sdk_defers_licenses_and_preserves_properties(self):
        properties = self.project / "local.properties"
        properties.write_text("sdk.dir=/existing/sdk\ncustom=value\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--accept-licenses", result.stdout)
        self.assertFalse((self.home / "sdk.log").exists())
        self.assertEqual(properties.read_text(), "sdk.dir=/existing/sdk\ncustom=value\n")
        self.assertFalse((self.home / ".bashrc").exists())

    def test_explicit_license_flow_and_repeatable_shell_integration(self):
        rc = self.home / ".bashrc"
        rc.write_text("export EXISTING=kept\n")
        first = self.run_setup("--accept-licenses", "--write-bashrc")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_setup("--write-bashrc")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(rc.read_text().count("# >>> blue-smart linux android env >>>"), 1)
        self.assertTrue(rc.read_text().startswith("export EXISTING=kept\n"))
        calls = (self.home / "sdk.log").read_text()
        self.assertEqual(calls.count("--licenses"), 1)
        self.assertIn("platforms;android-35", calls)
        self.assertIn("build-tools;35.0.0", calls)
        self.assertIn("Android\\ SDK", (self.project / "local.properties").read_text())


if __name__ == "__main__":
    unittest.main()
