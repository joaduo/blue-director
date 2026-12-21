"""Unit tests for the release lane-state plumbing —
docker/lane-env.sh (preserve setup/operator-managed keys across
re-provisioning) and docker/release/install.sh's single-dir docker run
argv + EXTRA_ENV passthrough.

The provision scripts themselves run only inside the container as
root; the shared writer they delegate to is exercised directly, and a
static check pins every provisioner to it so the clobber can't come
back through a plain `cat >`.

Run: .venv/bin/python -m unittest tests.test_lane_env -v
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LANE_ENV = ROOT / "docker" / "lane-env.sh"
INSTALL = ROOT / "docker" / "release" / "install.sh"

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


class TestInstallSh(unittest.TestCase):
    """install.sh — one host dir bound at /data; EXTRA_ENV tokens each
    become a `docker run -e`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install test ")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.docker_log = self.home / "docker.log"
        docker = self.bin / "docker"
        docker.write_text("""#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
exit 0
""")
        docker.chmod(0o755)

    def run_install(self, extra=None, **overrides):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "DOCKER_LOG": str(self.docker_log),
        }
        env.update(overrides)
        if extra is not None:
            env["EXTRA_ENV"] = extra
        return subprocess.run(
            ["bash", str(INSTALL), "test-image:tag"],
            env=env, capture_output=True, text=True, timeout=30)

    def run_call(self):
        for line in self.docker_log.read_text().splitlines():
            if line.startswith("docker run "):
                return line
        return ""

    def test_default_run_argv(self):
        """The default run is the documented two commands: detached
        container, web publish, one host dir at /data."""
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn("run -d --init ", run)
        self.assertIn("--name blue-director ", run)
        self.assertIn("-p 8080:5177 ", run)
        self.assertIn("-e BLUE_ENV=prod ", run)
        # Exactly one mount: the data dir → /data, nothing else.
        self.assertEqual(run.count("-v "), 1)
        self.assertIn(f"-v {self.home}/blue-director-data:/data ", run)
        self.assertTrue(run.rstrip().endswith("test-image:tag"))
        self.assertTrue((self.home / "blue-director-data").is_dir())

    def test_data_dir_override(self):
        data = self.home / "custom-state"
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


if __name__ == "__main__":
    unittest.main()
