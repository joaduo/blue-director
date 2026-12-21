"""Unit tests for the release lane-state plumbing —
docker/lane-env.sh (preserve setup/operator-managed keys across
re-provisioning) and docker/release/{install,blue}.sh — the minimal
auditable script's three commands and the bootstrap's EXTRA_ENV
passthrough.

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
BLUE_SH = ROOT / "docker" / "release" / "blue.sh"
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
    scripts are exercised end-to-end without a daemon. With
    DOCKER_FAKE_STATE set it also keeps a tiny container record
    (state/name/spec label) so `stack.sh up`/`update` lifecycle paths
    are reachable: inspect answers from it, run/start/stop/rm update
    it."""

    def __init__(self, home):
        self.home = home
        self.bin = home / "bin"
        self.bin.mkdir()
        self.log = home / "docker.log"
        docker = self.bin / "docker"
        docker.write_text("""#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
case "$1" in
  # `-it` execs (blue-setup) fail on demand — health execs stay 0
  exec) case "$*" in *-it*) exit "${DOCKER_FAKE_EXEC_RC:-0}" ;; esac ;;
esac
if [ -n "${DOCKER_FAKE_STATE:-}" ]; then
  S="$DOCKER_FAKE_STATE"
  [ -f "$S" ] || echo "state=absent" > "$S"
  case "$1" in
    inspect)
      case "$*" in
        *.State.Status*)
          st="$(grep '^state=' "$S" | cut -d= -f2)"
          [ "$st" = absent ] || echo "$st" ;;
        *release.spec*)
          grep '^spec=' "$S" | cut -d= -f2- ;;
      esac ;;
    run)
      spec="" name="" prev=""
      for a in "$@"; do
        case "$prev" in
          --name)    name="$a" ;;
          -l|--label)
            case "$a" in blue.release.spec=*) spec="${a#blue.release.spec=}" ;; esac ;;
        esac
        prev="$a"
      done
      printf 'state=running\\nname=%s\\nspec=%s\\n' \\
        "$name" "$spec" > "$S" ;;
    start|stop|rm)
      st=""; [ "$1" = start ] && st=running; [ "$1" = stop ] && st=exited
      if [ -n "$st" ]; then
        sed "s/^state=.*/state=$st/" "$S" > "$S.tmp" && mv "$S.tmp" "$S"
      else
        echo "state=absent" > "$S"
      fi ;;
  esac
fi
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


class TestBlueSh(unittest.TestCase):
    """blue.sh — the guided bootstrap: docker check, one host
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
            ["bash", str(BLUE_SH), "test-image:tag"],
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
            ["bash", str(BLUE_SH), "--dir", str(data)],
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
            ["bash", str(BLUE_SH), "test-image:tag", str(data)],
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
        # the blue.release.spec label echoes the mount args — count the
        # real `-v` flags only (everything before the label)
        argv = run.split(" -l blue.release.spec=", 1)[0]
        self.assertEqual(argv.count("-v "), 1)
        self.assertTrue(argv.endswith(f"-v {self.data}:/data"), argv)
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


class TestStackShUp(unittest.TestCase):
    """stack.sh up converge — a stopped container with the same
    recorded spec is `docker start`ed, a running one is a no-op, and
    any spec drift (flags moved, pre-label container) → rm + recreate
    on the same image."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stack-sh-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.state = Path(self.tmp.name) / "docker-state"

    def run_stack(self, *args):
        return subprocess.run(
            ["bash", str(STACK), *args],
            env=self.fake.env(DOCKER_FAKE_STATE=str(self.state)),
            capture_output=True, text=True, timeout=60)

    def mark_exited(self):
        self.state.write_text(
            self.state.read_text().replace("state=running",
                                           "state=exited"))

    def test_up_creates_then_restart_reuses(self):
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.fake.calls("run ")), 1)
        self.mark_exited()
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reusing stopped container", r.stdout)
        self.assertEqual(len(self.fake.calls("start ")), 1)
        self.assertEqual(len(self.fake.calls("run ")), 1)

    def test_up_running_same_spec_noop(self):
        """`up` on an already-running same-spec container is a no-op
        — never dies, never recreates."""
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already up", r.stdout)
        self.assertEqual(len(self.fake.calls("run ")), 1)
        self.assertFalse(self.fake.calls("rm "))
        self.assertFalse(self.fake.calls("start "))

    def test_up_stopped_changed_flags_recreates(self):
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.mark_exited()
        r = self.run_stack("--publish", "127.0.0.1:9090:5177", "up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("spec changed", r.stdout)
        self.assertTrue(self.fake.calls("rm "))
        self.assertEqual(len(self.fake.calls("run ")), 2)

    def test_up_running_changed_flags_recreates(self):
        """Spec drift on a RUNNING container recreates too — up
        converges to the requested spec, not to whatever is live."""
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_stack("--publish", "127.0.0.1:9090:5177", "up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("spec changed", r.stdout)
        self.assertTrue(self.fake.calls("rm "))
        self.assertEqual(len(self.fake.calls("run ")), 2)

    def test_up_unlabeled_stopped_recreates(self):
        """A container created before the label existed has no
        comparable spec — recreate, never silently start stale
        mounts."""
        self.state.write_text("state=exited\n")
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("spec changed", r.stdout)
        self.assertEqual(len(self.fake.calls("run ")), 1)

    def test_up_existing_image_untouched(self):
        """`up` never builds or pulls an image that resolves — the
        fake's `image inspect` answers 0, so no build may run."""
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.fake.calls("build "))
        self.assertFalse(self.fake.calls("pull "))

    def test_update_registry_image_pulls_and_recreates(self):
        r = self.run_stack("--image", "ghcr.io/acme/blue:latest", "up")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_stack("--image", "ghcr.io/acme/blue:latest",
                           "update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.fake.calls("pull "),
                         ["docker pull ghcr.io/acme/blue:latest"])
        self.assertTrue(self.fake.calls("rm "))
        self.assertEqual(len(self.fake.calls("run ")), 2)

    def test_update_local_image_builds_and_recreates(self):
        r = self.run_stack("up")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_stack("update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.fake.calls("build "))
        self.assertFalse(self.fake.calls("pull "))
        self.assertTrue(self.fake.calls("rm "))
        self.assertEqual(len(self.fake.calls("run ")), 2)

    def test_update_without_container_creates(self):
        r = self.run_stack("--image", "ghcr.io/acme/blue:latest",
                           "update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.fake.calls("pull "))
        self.assertEqual(len(self.fake.calls("run ")), 1)


class TestBlueShSelfInstall(unittest.TestCase):
    """self_install_blue — a file run copies itself into ~/.local/bin
    as `blue`; a piped (curl|bash) run has no file to copy so it
    re-downloads BLUE_RAW_URL (file:// in tests — never the network)
    instead. Either way an existing different `blue` is backed up and
    the install can never fail the script."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install test ")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.blue = self.fake.home / ".local" / "bin" / "blue"

    def run_file(self, **overrides):
        """`bash blue.sh` — file mode, non-interactive stdin
        (the install happens unconditionally either way)."""
        return subprocess.run(
            ["bash", str(BLUE_SH)], stdin=subprocess.DEVNULL,
            env=self.fake.env(**overrides),
            capture_output=True, text=True, timeout=30)

    def run_piped(self, **overrides):
        """The curl|bash shape: script text piped to a bare `bash`
        ($0 has no path; stdin is never a TTY). BLUE_RAW_URL points at
        the local file — the piped path fetches it over file://."""
        env = self.fake.env(**overrides)
        env.setdefault("BLUE_RAW_URL", f"file://{BLUE_SH}")
        return subprocess.run(
            ["bash"], input=BLUE_SH.read_text(), env=env,
            capture_output=True, text=True, timeout=30)

    def test_file_run_installs_blue(self):
        """~/.local/bin not on PATH → file lands + the PATH warning."""
        r = self.run_file()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.blue.is_file())
        self.assertTrue(os.access(self.blue, os.X_OK))
        self.assertEqual(self.blue.read_text(),
                         BLUE_SH.read_text())
        self.assertIn("installed: 'blue'", r.stdout)
        self.assertIn("not on PATH", r.stdout)
        bindir = self.fake.home / ".local" / "bin"
        self.assertIn(f'export PATH="{bindir}:$PATH"', r.stdout)

    def test_file_run_already_on_path(self):
        bindir = self.fake.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        r = self.run_file(
            PATH=f"{self.fake.bin}:{bindir}:/usr/bin:/bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.blue.is_file())
        self.assertIn("installed: 'blue'", r.stdout)
        self.assertNotIn("not on PATH", r.stdout)

    def test_different_existing_blue_backed_up(self):
        """An existing different `blue` at the target moves to
        blue.bak — the new one still lands."""
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text("#!/bin/sh\necho other-blue\n")
        r = self.run_file()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.blue.read_text(),
                         BLUE_SH.read_text())
        bak = self.blue.parent / "blue.bak"
        self.assertTrue(bak.is_file())
        self.assertIn("other-blue", bak.read_text())
        self.assertIn("backed up", r.stdout)

    def test_identical_reinstall_no_backup(self):
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text(BLUE_SH.read_text())
        r = self.run_file()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.blue.parent / "blue.bak").exists())

    def test_other_blue_on_path_only_noted(self):
        """A `blue` living elsewhere on PATH is reported, not touched."""
        other = self.fake.bin / "blue"
        other.write_text("#!/bin/sh\necho other\n")
        r = self.run_file()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.blue.is_file())
        self.assertIn("another 'blue' exists at", r.stdout)
        self.assertIn("other", other.read_text())

    def test_piped_downloads_and_installs(self):
        """A piped run can't copy itself — it downloads BLUE_RAW_URL
        and lands `blue` exactly like a file run does."""
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.blue.is_file())
        self.assertTrue(os.access(self.blue, os.X_OK))
        self.assertEqual(self.blue.read_text(), BLUE_SH.read_text())
        self.assertIn("installed: 'blue'", r.stdout)

    def test_piped_download_failure_prints_recipe(self):
        """A failed download falls back to the recipe — never fails
        the install, never leaves a half file."""
        r = self.run_piped(BLUE_RAW_URL="file:///nonexistent/blue.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("couldn't fetch", r.stdout)
        self.assertIn("curl -fsSL", r.stdout)
        self.assertIn("blue.sh", r.stdout)
        self.assertFalse(self.blue.exists())

    def test_piped_download_bad_content_prints_recipe(self):
        """A 200 that isn't the script (an error page) fails the
        marker grep — recipe, no install."""
        bogus = self.fake.home / "bogus.sh"
        bogus.write_text("<html>not found</html>\n")
        r = self.run_piped(BLUE_RAW_URL=f"file://{bogus}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("couldn't fetch", r.stdout)
        self.assertFalse(self.blue.exists())

    def test_piped_install_backs_up_different_blue(self):
        """The downloaded install keeps the same backup rules as the
        file-mode copy."""
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text("#!/bin/sh\necho other-blue\n")
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.blue.read_text(), BLUE_SH.read_text())
        bak = self.blue.parent / "blue.bak"
        self.assertIn("other-blue", bak.read_text())

    def test_setup_exec_attempted_piped(self):
        """Piped or not, blue-setup is exec'd — /dev/tty is attached
        for stdin when a terminal exists (invisible in argv, but the
        exec always happens)."""
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(
            any("blue-setup" in c for c in self.fake.calls("exec ")),
            r.stdout)
        self.assertNotIn("setup needs a terminal", r.stdout)

    def test_setup_hint_when_exec_fails(self):
        """docker exec -it genuinely failing (no tty anywhere) → the
        manual instruction prints."""
        env = self.fake.env(DOCKER_FAKE_EXEC_RC="1",
                            BLUE_RAW_URL=f"file://{BLUE_SH}")
        r = subprocess.run(["bash"], input=BLUE_SH.read_text(),
                           env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("setup needs a terminal", r.stdout)

    def test_piped_path_warning_only_when_needed(self):
        """Installed to a dir not on PATH → the export warning; on
        PATH → silent."""
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not on PATH", r.stdout)
        bindir = self.fake.home / ".local" / "bin"
        r = self.run_piped(
            PATH=f"{self.fake.bin}:{bindir}:/usr/bin:/bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("not on PATH", r.stdout)


if __name__ == "__main__":
    unittest.main()
