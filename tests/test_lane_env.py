"""Unit tests for the release lane-state plumbing —
docker/lane-env.sh (preserve setup/operator-managed keys across
re-provisioning) and docker/release/install{,-full}.sh — the minimal
auditable script's three commands and the bootstrap's EXTRA_ENV
passthrough.

The provision scripts themselves run only inside the container as
root; the shared writer they delegate to is exercised directly, and a
static check pins every provisioner to it so the clobber can't come
back through a plain `cat >`.

Run: .venv/bin/python -m unittest tests.test_lane_env -v
"""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LANE_ENV = ROOT / "docker" / "lane-env.sh"
INSTALL = ROOT / "docker" / "release" / "install.sh"
INSTALL_FULL = ROOT / "docker" / "release" / "install-full.sh"
STACK = ROOT / "docker" / "release" / "stack.sh"

RELEASE_MANAGED = ("RELEASE_ENV|RELEASE_MODE|RELEASE_HOME|RELEASE_GIT|"
                   "RELEASE_GIT_PORT|RELEASE_SVC_USER")


def run_lane_env(path, managed, block):
    return subprocess.run(
        ["bash", str(LANE_ENV), str(path), managed],
        input=block, capture_output=True, text=True, timeout=30)


class TestLaneEnv(unittest.TestCase):
    """lane-env.sh — rewrites the managed block, carries the rest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lane-env test ")
        self.addCleanup(self.tmp.cleanup)
        self.lane = Path(self.tmp.name) / "release.env"

    def test_first_write(self):
        r = run_lane_env(self.lane, RELEASE_MANAGED,
                         "# header\nRELEASE_ENV=prod\nRELEASE_MODE=single\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.lane.read_text(),
                         "# header\nRELEASE_ENV=prod\nRELEASE_MODE=single\n")

    def test_rewrite_preserves_unmanaged_keys(self):
        """A re-provision keeps setup-managed keys (RELEASE_TS_PORT)
        and any operator-appended var."""
        self.lane.write_text(
            "# release lane state\n"
            "RELEASE_ENV=prod\n"
            "RELEASE_MODE=single\n"
            "RELEASE_HOME=/old/home\n"
            "RELEASE_TS_PORT=443\n"
            "CUSTOM_PUBLISH=host.example.com\n")
        r = run_lane_env(self.lane, RELEASE_MANAGED,
                         "# new header\nRELEASE_ENV=prod\n"
                         "RELEASE_MODE=single\nRELEASE_HOME=/new/home\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.lane.read_text()
        # Managed keys updated, header regenerated …
        self.assertIn("RELEASE_HOME=/new/home\n", text)
        self.assertIn("# new header\n", text)
        self.assertNotIn("/old/home", text)
        # … unmanaged keys carried over.
        self.assertIn("RELEASE_TS_PORT=443\n", text)
        self.assertIn("CUSTOM_PUBLISH=host.example.com\n", text)

    def test_managed_key_dropped_when_unemitted(self):
        """A managed key the new block doesn't emit must not leak
        (lane-switch residue, e.g. DOCKER_SINGLE_SEC_USER on the
        single lane's rewrite)."""
        self.lane.write_text(
            "DOCKER_SINGLE_MODE=multi\n"
            "DOCKER_SINGLE_SEC_USER=agent1\n")
        managed = ("DOCKER_SINGLE_ENV|DOCKER_SINGLE_MODE|"
                   "DOCKER_SINGLE_HOME|DOCKER_SINGLE_SEC_USER|"
                   "DOCKER_SINGLE_GIT|DOCKER_SINGLE_GIT_HOST|"
                   "DOCKER_SINGLE_GIT_PORT")
        r = run_lane_env(self.lane, managed,
                         "DOCKER_SINGLE_MODE=single\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.lane.read_text()
        self.assertNotIn("SEC_USER", text)
        self.assertIn("DOCKER_SINGLE_MODE=single\n", text)

    def test_idempotent_rewrite(self):
        self.lane.write_text("RELEASE_ENV=prod\nRELEASE_TS_PORT=443\n")
        for _ in range(2):
            r = run_lane_env(self.lane, RELEASE_MANAGED,
                             "RELEASE_ENV=prod\n")
            self.assertEqual(r.returncode, 0, r.stderr)
        text = self.lane.read_text()
        self.assertEqual(text.count("RELEASE_TS_PORT=443"), 1)

    def test_requires_args(self):
        r = subprocess.run(["bash", str(LANE_ENV)],
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)


class TestProvisionWiring(unittest.TestCase):
    """Every lane-file write must route through lane-env.sh — a plain
    `cat >` regression reintroduces the clobber."""

    def test_all_writers_use_lane_env(self):
        for script, lane in (
            (ROOT / "docker" / "release" / "provision.sh", "release.env"),
            (ROOT / "docker" / "docker-single" / "provision.sh",
             "docker-single.env"),
            (ROOT / "docker" / "docker-single" / "provision-multi.sh",
             "docker-single.env"),
        ):
            text = script.read_text()
            self.assertIn(f'lane-env.sh" "$CONF/{lane}"', text,
                          f"{script.name} must write {lane} via lane-env.sh")
            self.assertNotIn(f'cat > "$CONF/{lane}"', text,
                             f"{script.name} rewrites {lane} directly")


class FakeDocker:
    """A `docker` on PATH that logs every argv and exits 0 — install
    scripts are exercised end-to-end without a daemon."""

    def __init__(self, home):
        self.home = home
        self.bin = home / "bin"
        self.bin.mkdir()
        self.log = home / "docker.log"
        docker = self.bin / "docker"
        docker.write_text("""#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
exit 0
""")
        docker.chmod(0o755)

    def env(self, **overrides):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "DOCKER_LOG": str(self.log),
        }
        env.update(overrides)
        return env

    def calls(self, prefix):
        return [line for line in self.log.read_text().splitlines()
                if line.startswith(f"docker {prefix}")]


class TestInstallSh(unittest.TestCase):
    """install.sh — the auditable three commands: mkdir, `docker run`
    with a single /data bind, `docker exec … blue-setup`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install test ")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))

    def run_install(self, **overrides):
        return subprocess.run(["bash", str(INSTALL)],
                              env=self.fake.env(**overrides),
                              capture_output=True, text=True, timeout=30)

    def test_three_commands(self):
        """mkdir → docker run (one /data bind, pinned public image) →
        docker exec blue-setup — nothing else."""
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = self.fake.calls("run ")
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertIn("run -d ", run)
        self.assertIn("--name blue-director ", run)
        self.assertIn("-p 8080:5177 ", run)
        # Exactly one mount: the data dir → /data, nothing else.
        self.assertEqual(run.count("-v "), 1)
        self.assertIn(f"-v {self.fake.home}/blue-director-data:/data ", run)
        self.assertTrue(run.rstrip().endswith(
            "ghcr.io/joaduo/blue-director:latest"))
        # …and straight into the interactive setup.
        execs = self.fake.calls("exec ")
        self.assertEqual(len(execs), 1)
        self.assertIn("exec -it blue-director blue-setup", execs[0])
        self.assertTrue(
            (self.fake.home / "blue-director-data").is_dir())

    def test_data_dir_override(self):
        data = self.fake.home / "custom-state"
        r = self.run_install(DATA_DIR=str(data), NAME="bd-test")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.fake.calls("run ")[0]
        self.assertIn(f"-v {data}:/data ", run)
        self.assertIn("--name bd-test ", run)
        self.assertTrue(data.is_dir())

    def test_script_stays_minimal(self):
        """The whole point is auditability — pin the small size."""
        lines = INSTALL.read_text().splitlines()
        self.assertLessEqual(len(lines), 15)


class TestInstallFullSh(unittest.TestCase):
    """install-full.sh — the guided bootstrap: docker check, one host
    dir bound at /data, EXTRA_ENV tokens each become `docker run -e`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install test ")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))

    def run_install(self, extra=None, **overrides):
        env = self.fake.env(**overrides)
        if extra is not None:
            env["EXTRA_ENV"] = extra
        return subprocess.run(
            ["bash", str(INSTALL_FULL), "test-image:tag"],
            env=env, capture_output=True, text=True, timeout=30)

    def run_call(self):
        calls = self.fake.calls("run ")
        return calls[0] if calls else ""

    def test_default_run_argv(self):
        """Detached container, web publish, one host dir at /data,
        image from the arg — then a health wait + blue-setup exec."""
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn("run -d --init ", run)
        self.assertIn("--name blue-director ", run)
        self.assertIn("-p 8080:5177 ", run)
        self.assertIn("-e BLUE_ENV=prod ", run)
        self.assertEqual(run.count("-v "), 1)
        self.assertIn(f"-v {self.fake.home}/blue-director-data:/data ", run)
        self.assertTrue(run.rstrip().endswith("test-image:tag"))
        self.assertTrue(
            (self.fake.home / "blue-director-data").is_dir())
        self.assertTrue(
            any("blue-setup" in c for c in self.fake.calls("exec ")))

    def test_data_dir_override(self):
        data = self.fake.home / "custom-state"
        r = self.run_install(DATA_DIR=str(data), NAME="bd-test")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn(f"-v {data}:/data ", run)
        self.assertIn("--name bd-test ", run)
        self.assertTrue(data.is_dir())

    def test_extra_env_forwarded(self):
        r = self.run_install(
            "BLUE_WEB_CLIENT_ALLOW_HOST=box.ts.net SECOND=1")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn("-e BLUE_WEB_CLIENT_ALLOW_HOST=box.ts.net", run)
        self.assertIn("-e SECOND=1", run)

    def test_bare_key_passthrough(self):
        r = self.run_install("BLUE_WEB_CLIENT_ALLOW_HOST")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-e BLUE_WEB_CLIENT_ALLOW_HOST ", self.run_call())

    def test_no_extra_env(self):
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn("-e BLUE_ENV=prod", run)
        self.assertNotIn("ALLOW_HOST", run)

    def test_dir_flag(self):
        """--dir DIR picks the same one host dir at /data."""
        data = self.fake.home / "picked-dir"
        r = subprocess.run(
            ["bash", str(INSTALL_FULL), "--dir", str(data)],
            env=self.fake.env(), capture_output=True, text=True,
            timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertEqual(run.count("-v "), 1)
        self.assertIn(f"-v {data}:/data ", run)
        self.assertTrue(data.is_dir())

    def test_dir_positional(self):
        """Second positional is the data dir (first stays the image)."""
        data = self.fake.home / "pos-dir"
        r = subprocess.run(
            ["bash", str(INSTALL_FULL), "test-image:tag", str(data)],
            env=self.fake.env(), capture_output=True, text=True,
            timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn(f"-v {data}:/data ", run)
        self.assertTrue(run.rstrip().endswith("test-image:tag"))


class TestStackShDir(unittest.TestCase):
    """stack.sh --dir — one host dir at /data, no split binds; refuses
    to combine with the mount plumbing flags."""

    def setUp(self):
        # No spaces in the prefix — the fake docker logs a flattened
        # argv, and the -v source must stay one token.
        self.tmp = tempfile.TemporaryDirectory(prefix="stack-sh-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.data = Path(self.tmp.name) / "data"

    def run_stack(self, *args, cwd=None):
        return subprocess.run(
            ["bash", str(STACK), *args], env=self.fake.env(),
            capture_output=True, text=True, timeout=60, cwd=cwd)

    def test_dir_single_bind(self):
        """--dir produces exactly `-v <dir>:/data` — no state/config
        binds — and creates a fresh dir."""
        r = self.run_stack("--dir", str(self.data), "up")
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = self.fake.calls("run ")
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run.count("-v "), 1)
        self.assertIn(f"-v {self.data}:/data ", run)
        self.assertTrue(self.data.is_dir())

    def test_dir_relative_pinned_absolute(self):
        """A relative --dir would become a named volume on `docker -v`
        — stack.sh pins it absolute."""
        r = self.run_stack("--dir", "rel-data", "up",
                           cwd=self.tmp.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.fake.calls("run ")[0]
        real = os.path.realpath(self.tmp.name)   # /tmp → /private/tmp
        self.assertIn(f"-v {real}/rel-data:/data ", run)

    def test_dir_conflicts(self):
        """--dir IS the mount decision — the split-mount flags are a
        clear error, not a silent override."""
        for extra in (["--state-dir", "/s"], ["--config-dir", "/c"],
                      ["--volume", "v"], ["--no-mounts"],
                      ["--no-volume"]):
            r = self.run_stack("--dir", str(self.data), *extra, "up")
            self.assertNotEqual(r.returncode, 0, extra)
            self.assertIn("--dir", r.stderr)

    def test_dir_needs_a_value(self):
        r = self.run_stack("--dir")
        self.assertNotEqual(r.returncode, 0)


class TestInstallFullSelfInstall(unittest.TestCase):
    """offer_blue_command — a TTY run offers `blue` on PATH; a piped
    (curl|bash) or non-TTY run only prints the recipe, and nothing
    about it can fail the install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install test ")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.blue = self.fake.home / ".local" / "bin" / "blue"

    def run_piped(self, **overrides):
        """The curl|bash shape: script text piped to a bare `bash`
        ($0 has no path; stdin is never a TTY)."""
        return subprocess.run(
            ["bash"], input=INSTALL_FULL.read_text(),
            env=self.fake.env(**overrides),
            capture_output=True, text=True, timeout=30)

    def run_tty(self, answer, **env):
        """A pty via script(1) — `[ -t 0 ]` is true; the answer is fed
        repeatedly so one always lands after `read` opens (early bytes
        can race the pty setup and get dropped)."""
        script_bin = shutil.which("script")
        if script_bin is None:
            self.skipTest("script(1) not available")
        if sys.platform == "darwin":
            argv = [script_bin, "-q", "/dev/null", "bash",
                    str(INSTALL_FULL)]
        else:
            argv = [script_bin, "-qec",
                    f"bash {shlex.quote(str(INSTALL_FULL))}", "/dev/null"]
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=self.fake.env(**env))
        for _ in range(20):
            if proc.poll() is not None:
                break
            try:
                proc.stdin.write(answer)
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                break
            time.sleep(0.25)
        out, _ = proc.communicate(timeout=30)
        return proc.returncode, out.decode(errors="replace")

    def test_tty_yes_installs_blue(self):
        """~/.local/bin not on PATH → file lands + the PATH hint."""
        rc, out = self.run_tty(b"y\n")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.blue.is_file())
        self.assertTrue(os.access(self.blue, os.X_OK))
        self.assertEqual(self.blue.read_text(),
                         INSTALL_FULL.read_text())
        self.assertIn("installed:", out)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', out)

    def test_tty_yes_already_on_path(self):
        bindir = self.fake.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        rc, out = self.run_tty(
            b"y\n", PATH=f"{self.fake.bin}:{bindir}:/usr/bin:/bin")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.blue.is_file())
        self.assertIn("installed: blue", out)
        self.assertNotIn("export PATH", out)

    def test_tty_no_skips(self):
        rc, out = self.run_tty(b"n\n")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.blue.exists())
        self.assertIn("skipped", out)

    def test_tty_collision_note(self):
        """A `blue` already on PATH shows up in the prompt."""
        (self.fake.bin / "blue").write_text("#!/bin/sh\n")
        rc, out = self.run_tty(b"y\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("already exists", out)
        self.assertTrue(self.blue.is_file())

    def test_piped_prints_recipe_only(self):
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("curl -fsSL", r.stdout)
        self.assertIn("install-full.sh", r.stdout)
        self.assertFalse(self.blue.exists())

    def test_piped_path_hint_only_when_needed(self):
        r = self.run_piped()
        self.assertIn("(then add", r.stdout)
        bindir = self.fake.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        r = self.run_piped(
            PATH=f"{self.fake.bin}:{bindir}:/usr/bin:/bin")
        self.assertNotIn("(then add", r.stdout)


if __name__ == "__main__":
    unittest.main()
