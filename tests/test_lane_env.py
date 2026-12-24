"""Unit tests for the release lane-state plumbing —
docker/lane-env.sh (preserve setup/operator-managed keys across
re-provisioning) and docker/release/{blue,blue.sh} — the
installer/manager's run argv + env surface and the thin curl|bash
entry's fetch-and-handoff.

The provision scripts themselves run only inside the container as
root; the shared writer they delegate to is exercised directly, and a
static check pins every provisioner to it so the clobber can't come
back through a plain `cat >`.

Run: .venv/bin/python -m unittest tests.test_lane_env -v
"""

import os
import pty
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LANE_ENV = ROOT / "docker" / "lane-env.sh"
BLUE = ROOT / "docker" / "release" / "blue"
BLUE_SH = ROOT / "docker" / "release" / "blue.sh"
SETUP = ROOT / "docker" / "release" / "setup.sh"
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
    (state/name/spec label/mount source) so `stack.sh up`/`update`
    lifecycle paths are reachable: inspect answers from it,
    run/start/stop/rm update it."""

    def __init__(self, home):
        self.home = home
        self.bin = home / "bin"
        self.bin.mkdir()
        self.log = home / "docker.log"
        docker = self.bin / "docker"
        docker.write_text("""#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
case "$1" in
  exec) case "$*" in
    # blue-setup execs (-it or -i) fail on demand — health execs stay 0
    *-it*|*blue-setup*) exit "${DOCKER_FAKE_EXEC_RC:-0}" ;;
    # `blue url`/`open`'s in-container resolver (exec -i … bash -s) —
    # print the canned tailnet URL
    *"bash -s"*) printf '%s' "${DOCKER_FAKE_TS_URL:-}" ;;
  esac ;;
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
        *.Mounts*)
          grep '^mount=' "$S" | cut -d= -f2- ;;
      esac ;;
    run)
      spec="" name="" mount="" prev=""
      for a in "$@"; do
        case "$prev" in
          --name)    name="$a" ;;
          -v)        case "$a" in *:/data) mount="${a%:/data}" ;; esac ;;
          -l|--label)
            case "$a" in blue.release.spec=*) spec="${a#blue.release.spec=}" ;; esac ;;
        esac
        prev="$a"
      done
      printf 'state=running\\nname=%s\\nspec=%s\\nmount=%s\\n' \\
        "$name" "$spec" "$mount" > "$S" ;;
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


class TestBlueManager(unittest.TestCase):
    """docker/release/blue — the installer/manager: no command is the
    full install (self-install + config pin + converge `docker run` +
    health wait + blue-setup); flags and env pick the same knobs."""

    def setUp(self):
        # No spaces in the prefix — the fake docker logs a flattened
        # argv, and the -v source must stay one token.
        self.tmp = tempfile.TemporaryDirectory(prefix="blue-mgr-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.state = Path(self.tmp.name) / "docker-state"
        self.conf = (self.fake.home / ".config" / "blue-director"
                     / "blue.conf")

    def run_blue(self, *args, state=False, detached=False, **overrides):
        env = self.fake.env(**overrides)
        if state:
            env["DOCKER_FAKE_STATE"] = str(self.state)
        return subprocess.run(
            ["bash", str(BLUE), *args], env=env,
            stdin=subprocess.DEVNULL, start_new_session=detached,
            capture_output=True, text=True, timeout=60)

    def run_blue_tty(self, *args, state=False, **overrides):
        """Run `blue` with a real controlling terminal: the child
        leads a new session and acquires a pty as its ctty, so the
        tty lane of the install's setup exec (`docker exec -it <
        /dev/tty`) is exercised deterministically."""
        master, slave = pty.openpty()
        slave_name = os.ttyname(slave)

        def _ctty():
            os.setsid()
            # The first terminal a session leader opens becomes its
            # controlling terminal.
            os.close(os.open(slave_name, os.O_RDWR))

        env = self.fake.env(**overrides)
        if state:
            env["DOCKER_FAKE_STATE"] = str(self.state)
        try:
            return subprocess.run(
                ["bash", str(BLUE), *args], env=env,
                stdin=subprocess.DEVNULL, preexec_fn=_ctty,
                capture_output=True, text=True, timeout=60)
        finally:
            os.close(master)
            os.close(slave)

    def run_call(self):
        calls = self.fake.calls("run ")
        return calls[0] if calls else ""

    def test_install_full_flow(self):
        """Bare `blue` = install: self-install on PATH, config pin,
        one /data bind `docker run`, health wait, blue-setup exec."""
        r = self.run_blue_tty()
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn("run -d --init ", run)
        self.assertIn("--name blue-director ", run)
        self.assertIn("-p 8080:5177 ", run)
        self.assertIn("-e BLUE_ENV=prod ", run)
        # Exactly one mount: the data dir → /data, nothing else —
        # then the spec label, then the image ref last.
        argv = run.split(" -l blue.release.spec=", 1)
        self.assertEqual(argv[0].count("-v "), 1)
        self.assertIn(
            f"-v {self.fake.home}/blue-director-data:/data", argv[0])
        self.assertTrue(run.rstrip().endswith(
            "ghcr.io/joaduo/blue-director:latest"))
        self.assertTrue(
            (self.fake.home / "blue-director-data").is_dir())
        blue_bin = self.fake.home / ".local" / "bin" / "blue"
        self.assertEqual(blue_bin.read_text(), BLUE.read_text())
        conf = self.conf.read_text()
        self.assertIn(
            f"BLUE_DIR={self.fake.home}/blue-director-data\n", conf)
        self.assertIn("BLUE_IMAGE=ghcr.io/joaduo/blue-director:latest\n",
                      conf)
        self.assertTrue(
            any("blue-setup" in c for c in self.fake.calls("exec ")))

    def test_image_flag(self):
        r = self.run_blue("--image", "test-image:tag")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.run_call().rstrip().endswith(
            "test-image:tag"))

    def test_repo_slug_rewrites_image_default(self):
        """BLUE_REPO_SLUG=<owner>/<repo> retargets the default image
        ref at the other account's GHCR package — and is pinned in the
        config so `update installer` resolves the same base URL."""
        r = self.run_blue(BLUE_REPO_SLUG="acme/blue-fork")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.run_call().rstrip().endswith(
            "ghcr.io/acme/blue-fork:latest"))
        conf = self.conf.read_text()
        self.assertIn("BLUE_IMAGE=ghcr.io/acme/blue-fork:latest\n", conf)
        self.assertIn("BLUE_REPO_SLUG=acme/blue-fork\n", conf)

    def test_repo_slug_yields_to_explicit_image(self):
        """An explicit BLUE_IMAGE beats the slug — the slug only feeds
        built-in defaults (the image repo name may differ from the
        git repo name)."""
        r = self.run_blue(BLUE_REPO_SLUG="acme/blue-fork",
                          BLUE_IMAGE="ghcr.io/acme/other-img:tag")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.run_call().rstrip().endswith(
            "ghcr.io/acme/other-img:tag"))

    def test_config_repo_slug_rewrites_image_default(self):
        """A config-pinned slug drives later flag-less runs too —
        that's how an install on a scratch account keeps `up`/`update`
        converging on the same image."""
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text("BLUE_REPO_SLUG=acme/blue-fork\n")
        r = self.run_blue(state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.run_call().rstrip().endswith(
            "ghcr.io/acme/blue-fork:latest"))
        # … and explicit env still beats the config tier.
        r = self.run_blue(BLUE_IMAGE="custom:1", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = self.fake.calls("run ")
        self.assertTrue(runs[-1].rstrip().endswith("custom:1"))

    def test_dir_flag(self):
        """--dir DIR picks the one host dir at /data — and pins it in
        the config so a flag-less run converges on the same dir."""
        data = self.fake.home / "picked-dir"
        r = self.run_blue("--dir", str(data))
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn(f"-v {data}:/data ", run)
        self.assertTrue(data.is_dir())
        self.assertIn(f"BLUE_DIR={data}\n", self.conf.read_text())

    def test_data_dir_env(self):
        data = self.fake.home / "custom-state"
        r = self.run_blue(BLUE_DIR=str(data), BLUE_NAME="bd-test")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn(f"-v {data}:/data ", run)
        self.assertIn("--name bd-test ", run)
        self.assertTrue(data.is_dir())

    def test_env_flag(self):
        r = self.run_blue("--env", "beta")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-e BLUE_ENV=beta ", self.run_call())

    def test_git_publish_flag(self):
        r = self.run_blue("--git-publish", "2222:8011")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-p 2222:8011 ", self.run_call())

    def test_extra_env_forwarded(self):
        r = self.run_blue(
            EXTRA_ENV="BLUE_WEB_CLIENT_ALLOW_HOST=box.ts.net SECOND=1")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.run_call()
        self.assertIn("-e BLUE_WEB_CLIENT_ALLOW_HOST=box.ts.net", run)
        self.assertIn("-e SECOND=1", run)

    def test_bare_key_passthrough(self):
        r = self.run_blue(EXTRA_ENV="BLUE_WEB_CLIENT_ALLOW_HOST")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-e BLUE_WEB_CLIENT_ALLOW_HOST ", self.run_call())

    def test_docker_missing_guidance(self):
        """No docker on PATH → OS guidance, nothing installed."""
        env = {**os.environ, "HOME": str(self.fake.home),
               "PATH": "/usr/bin:/bin"}
        r = subprocess.run(["bash", str(BLUE)], env=env,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("docker CLI not found", r.stderr)
        self.assertFalse(
            (self.fake.home / ".local" / "bin" / "blue").exists())

    def test_daemon_unreachable_guidance(self):
        """docker present but the daemon is down → start-it guidance."""
        stub = self.fake.home / "stub"
        stub.mkdir()
        (stub / "docker").write_text("#!/bin/sh\nexit 1\n")
        (stub / "docker").chmod(0o755)
        env = {**os.environ, "HOME": str(self.fake.home),
               "PATH": f"{stub}:/usr/bin:/bin"}
        r = subprocess.run(["bash", str(BLUE)], env=env,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("daemon unreachable", r.stderr)

    def test_up_converge(self):
        """up is idempotent: same spec → no-op; drift → rm + recreate;
        stopped same-spec → docker start."""
        r = self.run_blue("up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.fake.calls("run ")), 1)
        r = self.run_blue("up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already up", r.stdout)
        self.assertEqual(len(self.fake.calls("run ")), 1)
        # Spec drift on a running container → rm + recreate.
        r = self.run_blue("--publish", "9090:5177", "up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("spec changed", r.stdout)
        self.assertTrue(self.fake.calls("rm "))
        self.assertEqual(len(self.fake.calls("run ")), 2)
        # stop → up reuses (docker start), no third run.
        r = self.run_blue("stop", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_blue("--publish", "9090:5177", "up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reusing stopped container", r.stdout)
        self.assertEqual(len(self.fake.calls("run ")), 2)
        self.assertTrue(self.fake.calls("start "))

    def test_update_registry_pulls(self):
        """Registry ref → update pulls, then converges (the fake's
        image inspect answers empty, so no recreate)."""
        ref = "ghcr.io/acme/blue:latest"
        r = self.run_blue("--image", ref, "up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_blue("--image", ref, "update", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.fake.calls("pull "),
                         [f"docker pull {ref}"])

    def test_update_local_ref_points_at_stack_sh(self):
        """A local ref can't be pulled — `blue` never builds; update
        dies pointing at stack.sh."""
        r = self.run_blue("--image", "blue-release-test:latest", "up",
                          state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_blue("--image", "blue-release-test:latest",
                          "update", state=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("stack.sh", r.stderr)

    def test_missing_local_ref_points_at_stack_sh(self):
        """ensure_image can't pull a local ref either — same
        boundary: a build is a checkout job."""
        env = self.fake.env()
        # The fake's `image inspect` exits 0 — force the missing-image
        # path with a docker whose inspect fails.
        (self.fake.bin / "docker").write_text("""#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
case "$1" in image|inspect) exit 1 ;; esac
exit 0
""")
        (self.fake.bin / "docker").chmod(0o755)
        r = subprocess.run(["bash", str(BLUE), "--image",
                            "blue-release-test:latest", "up"], env=env,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("stack.sh", r.stderr)

    def test_config_driven_up(self):
        """The install-pinned config drives a later flag-less `blue`:
        `down` then a bare `up` remounts the SAME state dir."""
        data = self.fake.home / "pinned-dir"
        r = self.run_blue("--dir", str(data), state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_blue("down", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_blue("up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = self.fake.calls("run ")
        self.assertEqual(len(runs), 2)
        self.assertIn(f"-v {data}:/data ", runs[1])

    def test_install_no_tty_skips_setup(self):
        """Terminal-less install (`curl | bash` with no ctty): the
        first-run setup is never auto-exec'd — an exhausted stdin
        inside blue-setup used to read as run-everything and hang on
        'tailscale up' (the real-install finding). The `blue setup`
        pointer prints instead."""
        r = self.run_blue(detached=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(
            any("blue-setup" in c for c in self.fake.calls("exec ")),
            self.fake.log.read_text())
        self.assertIn("blue setup", r.stdout)

    def test_down_reports_actual_mount(self):
        """`down` names the container's live /data mount — after a
        --dir recreate the pinned config dir is the stale one
        (the real install printed the default though both dirs were kept)."""
        alt = self.fake.home / "alt-data"
        r = self.run_blue("--dir", str(alt), "up", state=True,
                          detached=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Flag-less down: DATA_DIR falls back to the built-in default
        # while the container mounts `alt` — the message follows the
        # mount.
        r = self.run_blue("down", state=True, detached=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"state kept in {alt}", r.stdout)
        self.assertNotIn(
            f"state kept in {self.fake.home}/blue-director-data",
            r.stdout)

    def test_up_adopts_container_mount(self):
        """A flag-less `up` adopts the container's /data mount (the
        same inspect feed `down` reports from) — without it the spec
        drifts and a recreate would follow."""
        alt = self.fake.home / "alt-data"
        r = self.run_blue("--dir", str(alt), "up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_blue("up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already up", r.stdout)
        self.assertEqual(len(self.fake.calls("run ")), 1)


class TestBlueSetupGuard(unittest.TestCase):
    """docker/release/setup.sh — a non-tty stdin carrying no
    selection must abort with guidance, never auto-run the checklist
    (the real-install hang: an exhausted `curl | bash` pipe used to select
    every step and `tailscale up` blocked on auth). A pipe carrying a
    selection and `--dry-run` still work non-interactively."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="blue-setup-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def run_setup(self, *args, stdin=""):
        """Piped stdin — `input=""` EOFs immediately (the closed-pipe
        shape); the guard keys on `[ ! -t 0 ]` + an empty read."""
        return subprocess.run(
            ["bash", str(SETUP), *args], input=stdin,
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True, text=True, timeout=30)

    root_skip = unittest.skipIf(
        os.geteuid() == 0,
        "setup.sh re-execs under the service account as root")

    @root_skip
    def test_closed_stdin_aborts(self):
        r = self.run_setup()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not a terminal", r.stderr)
        self.assertIn("blue setup", r.stderr)

    @root_skip
    def test_piped_selection_still_runs(self):
        """Scripted installs keep working — a pipe carrying a
        selection drives exactly those steps."""
        r = self.run_setup(stdin="none\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing selected", r.stdout)

    @root_skip
    def test_dry_run_closed_stdin_walks_all_steps(self):
        """--dry-run stays the safe non-interactive lane — it prints
        every step's actions and writes nothing."""
        r = self.run_setup("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry-run:", r.stdout)


class TestBlueShEntry(unittest.TestCase):
    """docker/release/blue.sh — the thin curl|bash entry: fetch `blue`
    from BLUE_URL, verify the marker, hand the args off."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="blue-sh-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        (self.bin / "curl").write_text("""#!/bin/bash
out="" prev=""
for a in "$@"; do
  [ "$prev" = "-o" ] && out="$a"
  prev="$a"
done
if [ -n "$out" ]; then
  cp "$CURL_FIXTURE" "$out" 2>/dev/null || true
fi
exit "${CURL_RC:-0}"
""")
        (self.bin / "curl").chmod(0o755)
        self.fixture = self.home / "blue-served"
        self.fixture.write_text("""#!/usr/bin/env bash
echo "HANDOFF:args:$*"
echo "HANDOFF:base:$BLUE_BASE_URL"
# blue.release.spec
""")

    def run_entry(self, *args, fixture=None, rc="0"):
        env = {**os.environ, "HOME": str(self.home),
               "PATH": f"{self.bin}:/usr/bin:/bin",
               "CURL_FIXTURE": str(fixture or self.fixture),
               "CURL_RC": rc}
        return subprocess.run(["bash", str(BLUE_SH), *args], env=env,
                              capture_output=True, text=True,
                              timeout=30)

    def test_fetch_verify_handoff(self):
        """The entry downloads `blue`, runs it, passes every flag —
        and exports BLUE_BASE_URL for the child's own re-downloads."""
        r = self.run_entry("--dir", "/x", "--env", "beta")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HANDOFF:args:--dir /x --env beta", r.stdout)
        self.assertIn("HANDOFF:base:https://raw.githubusercontent.com/"
                      "joaduo/blue-director/main/docker/release",
                      r.stdout)

    def test_repo_slug_rewrites_base_default(self):
        """BLUE_REPO_SLUG retargets the fetch root at another account's
        repo — and is exported so the child's own re-downloads and its
        image default follow it."""
        env = {**os.environ, "HOME": str(self.home),
               "PATH": f"{self.bin}:/usr/bin:/bin",
               "CURL_FIXTURE": str(self.fixture),
               "BLUE_REPO_SLUG": "acme/blue-fork"}
        r = subprocess.run(["bash", str(BLUE_SH)], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HANDOFF:base:https://raw.githubusercontent.com/"
                      "acme/blue-fork/main/docker/release", r.stdout)

    def test_base_url_beats_repo_slug(self):
        """An explicit BLUE_BASE_URL still wins over the slug."""
        env = {**os.environ, "HOME": str(self.home),
               "PATH": f"{self.bin}:/usr/bin:/bin",
               "CURL_FIXTURE": str(self.fixture),
               "BLUE_REPO_SLUG": "acme/blue-fork",
               "BLUE_BASE_URL": "http://local/blue"}
        r = subprocess.run(["bash", str(BLUE_SH)], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HANDOFF:base:http://local/blue", r.stdout)

    def test_marker_reject(self):
        """A 200 that isn't the program (an error page) fails the
        marker grep — nothing runs."""
        bogus = self.home / "bogus"
        bogus.write_text("<html>not found</html>\n")
        r = self.run_entry(fixture=bogus)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("doesn't look like", r.stderr)
        self.assertNotIn("HANDOFF", r.stdout)

    def test_fetch_failure(self):
        r = self.run_entry(rc="22")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("couldn't fetch", r.stderr)

    def test_stays_minimal(self):
        """The whole point is auditability — pin the small size."""
        lines = BLUE_SH.read_text().splitlines()
        self.assertLessEqual(len(lines), 35)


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


class TestBlueSelfInstall(unittest.TestCase):
    """self_install — a file run of `blue` copies itself into
    ~/.local/bin; a piped (curl|bash) run has no file to copy so it
    re-downloads BLUE_URL (file:// in tests — never the network)
    instead. Either way an existing different `blue` is backed up and
    the self-install can never fail the install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install test ")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.blue = self.fake.home / ".local" / "bin" / "blue"

    def run_file(self, **overrides):
        """`bash docker/release/blue` — file mode, non-interactive
        stdin (the self-install happens unconditionally either way)."""
        return subprocess.run(
            ["bash", str(BLUE)], stdin=subprocess.DEVNULL,
            env=self.fake.env(**overrides),
            capture_output=True, text=True, timeout=30)

    def run_piped(self, **overrides):
        """The curl|bash shape: the manager's text piped to a bare
        `bash` ($0 has no path; stdin is never a TTY). BLUE_URL points
        at the local file — the piped path fetches it over file://."""
        env = self.fake.env(**overrides)
        env.setdefault("BLUE_URL", f"file://{BLUE}")
        return subprocess.run(
            ["bash"], input=BLUE.read_text(), env=env,
            capture_output=True, text=True, timeout=30)

    def run_piped_detached(self, **overrides):
        """Piped install with no controlling terminal at all (a fresh
        session) — the headless `curl | bash` shape."""
        env = self.fake.env(**overrides)
        env.setdefault("BLUE_URL", f"file://{BLUE}")
        return subprocess.run(
            ["bash"], input=BLUE.read_text(), env=env,
            start_new_session=True,
            capture_output=True, text=True, timeout=30)

    def run_piped_tty(self, **overrides):
        """Piped install WITH a controlling terminal — a pty the
        child session-leads onto, so /dev/tty opens and the -it lane
        of the setup exec runs deterministically."""
        master, slave = pty.openpty()
        slave_name = os.ttyname(slave)

        def _ctty():
            os.setsid()
            os.close(os.open(slave_name, os.O_RDWR))

        env = self.fake.env(**overrides)
        env.setdefault("BLUE_URL", f"file://{BLUE}")
        try:
            return subprocess.run(
                ["bash"], input=BLUE.read_text(), env=env,
                preexec_fn=_ctty,
                capture_output=True, text=True, timeout=30)
        finally:
            os.close(master)
            os.close(slave)

    def test_file_run_installs_blue(self):
        """~/.local/bin not on PATH → file lands + the PATH warning."""
        r = self.run_file()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.blue.is_file())
        self.assertTrue(os.access(self.blue, os.X_OK))
        self.assertEqual(self.blue.read_text(),
                         BLUE.read_text())
        self.assertIn("installed: 'blue'", r.stdout)
        self.assertIn("not on PATH", r.stdout)
        self.assertIn("next login", r.stdout)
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
                         BLUE.read_text())
        bak = self.blue.parent / "blue.bak"
        self.assertTrue(bak.is_file())
        self.assertIn("other-blue", bak.read_text())
        self.assertIn("backed up", r.stdout)

    def test_identical_reinstall_no_backup(self):
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text(BLUE.read_text())
        r = self.run_file()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already installed", r.stdout)
        self.assertFalse((self.blue.parent / "blue.bak").exists())

    def test_piped_downloads_and_installs(self):
        """A piped run can't copy itself — it downloads BLUE_URL
        and lands `blue` exactly like a file run does."""
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.blue.is_file())
        self.assertTrue(os.access(self.blue, os.X_OK))
        self.assertEqual(self.blue.read_text(), BLUE.read_text())
        self.assertIn("installed: 'blue'", r.stdout)

    def test_piped_download_failure_prints_recipe(self):
        """A failed download falls back to the recipe — never fails
        the install, never leaves a half file."""
        r = self.run_piped(BLUE_URL="file:///nonexistent/blue")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("couldn't fetch", r.stdout)
        self.assertIn("curl -fsSL", r.stdout)
        self.assertFalse(self.blue.exists())

    def test_piped_download_bad_content_prints_recipe(self):
        """A 200 that isn't the program (an error page) fails the
        marker grep — recipe, no install."""
        bogus = self.fake.home / "bogus"
        bogus.write_text("<html>not found</html>\n")
        r = self.run_piped(BLUE_URL=f"file://{bogus}")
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
        self.assertEqual(self.blue.read_text(), BLUE.read_text())
        bak = self.blue.parent / "blue.bak"
        self.assertIn("other-blue", bak.read_text())

    def test_setup_exec_piped_with_tty(self):
        """A piped install on a real terminal still runs the
        checklist — /dev/tty is attached for stdin, so the exec goes
        out with -it."""
        r = self.run_piped_tty()
        self.assertEqual(r.returncode, 0, r.stderr)
        execs = self.fake.calls("exec ")
        self.assertTrue(
            any("blue-setup" in c and "-it" in c for c in execs),
            f"{execs}\n{r.stdout}")
        self.assertNotIn("setup needs a terminal", r.stdout)

    def test_setup_skipped_piped_no_tty(self):
        """A piped install with NO controlling terminal never execs
        blue-setup — the pointer prints instead (the real-install hang:
        the exhausted stdin read as run-everything inside)."""
        r = self.run_piped_detached()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(
            any("blue-setup" in c for c in self.fake.calls("exec ")),
            self.fake.log.read_text())
        self.assertIn("blue setup", r.stdout)

    def test_setup_hint_when_exec_fails(self):
        """The blue-setup exec genuinely failing → the manual
        instruction prints (the install still succeeds)."""
        r = self.run_piped_tty(DOCKER_FAKE_EXEC_RC="1")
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


class TestBlueUpdateInstaller(unittest.TestCase):
    """`blue update installer` — refreshes the on-PATH `blue` itself:
    always re-downloads BLUE_URL (file:// in tests — never the
    network), marker-verifies, backs a differing existing target up
    to .bak, installs + chmods. Unlike self_install, failure IS the
    command's result — it dies. And it never touches docker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="update-inst-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.blue = self.fake.home / ".local" / "bin" / "blue"

    def run_update(self, *args, **overrides):
        overrides.setdefault("BLUE_URL", f"file://{BLUE}")
        return subprocess.run(
            ["bash", str(BLUE), "update", *args],
            env=self.fake.env(**overrides),
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30)

    def test_downloads_and_overwrites_installed(self):
        """The whole point — the installed copy predates the download,
        so src==target can't no-op: a differing `blue` moves to .bak
        and the fetched file lands +x."""
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text("#!/bin/sh\necho old-blue\n")
        r = self.run_update("installer")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.blue.read_text(), BLUE.read_text())
        self.assertTrue(os.access(self.blue, os.X_OK))
        self.assertIn("old-blue",
                      (self.blue.parent / "blue.bak").read_text())
        self.assertIn("installed: 'blue'", r.stdout)
        self.assertIn("backed up", r.stdout)

    def test_identical_download_is_a_noop(self):
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text(BLUE.read_text())
        r = self.run_update("installer")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already installed", r.stdout)
        self.assertFalse((self.blue.parent / "blue.bak").exists())

    def test_marker_reject_dies(self):
        """A 200 that isn't the program (an error page) fails the
        marker grep — nonzero exit, target untouched."""
        self.blue.parent.mkdir(parents=True)
        self.blue.write_text("#!/bin/sh\necho old-blue\n")
        bogus = self.fake.home / "bogus"
        bogus.write_text("<html>not found</html>\n")
        r = self.run_update("installer", BLUE_URL=f"file://{bogus}")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("doesn't look like", r.stderr)
        self.assertIn("old-blue", self.blue.read_text())

    def test_fetch_failure_dies(self):
        r = self.run_update("installer",
                            BLUE_URL="file:///nonexistent/blue")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("couldn't fetch", r.stderr)

    def test_unknown_update_target_dies(self):
        r = self.run_update("bogus")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown update target", r.stderr)

    def test_never_touches_docker(self):
        """Refreshing the manager script needs no daemon — no docker
        argv is logged on any installer path."""
        self.run_update("installer")
        self.assertFalse(self.fake.log.exists())
        self.blue.parent.mkdir(parents=True, exist_ok=True)
        self.run_update("installer")
        self.assertFalse(self.fake.log.exists())


class TestBlueUrlOpen(unittest.TestCase):
    """`blue url` / `blue open` — the localhost publish plus the
    tailnet URL resolved inside the container (the fake docker prints
    a canned URL for the `bash -s` resolver exec). `open` picks the
    lane and hands it to a stubbed `open`/`xdg-open`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="blue-url-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeDocker(Path(self.tmp.name))
        self.state = Path(self.tmp.name) / "docker-state"
        self.open_log = Path(self.tmp.name) / "open.log"

    def run_blue(self, *args, state=False, **overrides):
        env = self.fake.env(**overrides)
        if state:
            env["DOCKER_FAKE_STATE"] = str(self.state)
        return subprocess.run(
            ["bash", str(BLUE), *args], env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30)

    def boot(self):
        """A running container with the default 8080:5177 publish."""
        r = self.run_blue("up", state=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def add_opener(self):
        opener = self.fake.bin / "open"
        opener.write_text("""#!/bin/sh
echo "open $*" >> "$OPEN_LOG"
""")
        opener.chmod(0o755)

    def test_url_localhost_only_without_container(self):
        r = self.run_blue("url")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("local   : http://localhost:8080/", r.stdout)
        self.assertNotIn("tailnet", r.stdout)

    def test_url_tailnet_when_published(self):
        self.boot()
        r = self.run_blue("url", state=True,
                          DOCKER_FAKE_TS_URL="https://box.ts.net:8443")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("local   : http://localhost:8080/", r.stdout)
        self.assertIn("tailnet : https://box.ts.net:8443", r.stdout)

    def test_open_localhost_default(self):
        self.boot()
        self.add_opener()
        r = self.run_blue("open", state=True,
                          OPEN_LOG=str(self.open_log))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("open http://localhost:8080/",
                      self.open_log.read_text())

    def test_open_tailscale_picks_tailnet_lane(self):
        self.boot()
        self.add_opener()
        r = self.run_blue("open", "tailscale", state=True,
                          OPEN_LOG=str(self.open_log),
                          DOCKER_FAKE_TS_URL="https://box.ts.net:8443")
        self.assertEqual(r.returncode, 0, r.stderr)
        # Both URLs print first even though only the tailnet one opens.
        self.assertIn("local   : http://localhost:8080/", r.stdout)
        self.assertIn("tailnet : https://box.ts.net:8443", r.stdout)
        self.assertIn("open https://box.ts.net:8443",
                      self.open_log.read_text())

    def test_open_tailscale_flag_alias(self):
        self.boot()
        self.add_opener()
        r = self.run_blue("open", "--tailscale", state=True,
                          OPEN_LOG=str(self.open_log),
                          DOCKER_FAKE_TS_URL="https://box.ts.net:8443")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("open https://box.ts.net:8443",
                      self.open_log.read_text())

    def test_open_tailscale_unpublished_dies(self):
        self.boot()
        self.add_opener()
        r = self.run_blue("open", "tailscale", state=True,
                          OPEN_LOG=str(self.open_log))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no tailnet publish", r.stderr)
        self.assertFalse(self.open_log.exists())

    def test_open_no_opener_prints_message(self):
        self.boot()
        # A PATH with docker and passthroughs for the pipeline tools
        # `resolve_publish` invokes — but neither `open` nor
        # `xdg-open` (both live in /usr/bin on the dev host).
        stub = self.fake.home / "stub"
        stub.mkdir()
        for name in ("awk", "head"):
            (stub / name).write_text("#!/bin/sh\nexec cat\n")
            (stub / name).chmod(0o755)
        (stub / "docker").write_text(
            (self.fake.bin / "docker").read_text())
        (stub / "docker").chmod(0o755)
        r = self.run_blue("open", state=True,
                          PATH=f"{stub}:/bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no browser opener", r.stdout)


class TestContainerTsUrlInner(unittest.TestCase):
    """The in-container tailnet URL resolver `blue` pipes into
    `docker exec … bash -s`: lane-file TS_PORT + serve-status block
    match, Self.DNSName fallback, empty without a lane port."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ts-url-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        conf = self.home / ".config" / "blue-director"
        conf.mkdir(parents=True)
        self.lane = conf / "release.env"
        bindir = self.home / "bin"
        bindir.mkdir()
        (bindir / "tailscale").write_text("""#!/bin/sh
case "$1" in
  serve)
    [ "${2:-}" = status ] && printf '%s' "${TS_SERVE:-}" ;;
  status)
    [ "${2:-}" = "--json" ] && printf '%s' "${TS_JSON:-}" || exit 0 ;;
esac
exit 0
""")
        (bindir / "tailscale").chmod(0o755)
        # The resolver body — lifted out of the `docker exec bash -s`
        # heredoc so the test runs exactly what the manager pipes in.
        text = BLUE.read_text()
        body = text.index("\n", text.index("bash -s <<'EOS'")) + 1
        self.script = Path(self.tmp.name) / "resolve.sh"
        self.script.write_text(text[body:text.index("\nEOS", body)])

    def resolve(self, lane=None, serve="", json_out="", env_name="prod"):
        if lane is not None:
            self.lane.write_text(lane)
        return subprocess.run(
            ["bash", str(self.script)],
            env={"HOME": str(self.home),
                 "PATH": f"{self.home}/bin:/usr/bin:/bin",
                 "TS_SERVE": serve, "TS_JSON": json_out},
            capture_output=True, text=True, timeout=30)

    def test_serve_status_port_match(self):
        r = self.resolve(
            lane="RELEASE_TS_PORT=8443\n",
            serve="https://box.ts.net:8443 (tailnet only)\n"
                  "|-- / proxy http://127.0.0.1:5177\n")
        self.assertEqual(r.stdout, "https://box.ts.net:8443")

    def test_other_port_blocks_ignored(self):
        r = self.resolve(
            lane="RELEASE_TS_PORT=8443\n",
            serve="https://box.ts.net:443 (tailnet only)\n")
        # falls to the Self.DNSName + lane port derivation
        self.assertEqual(r.stdout, "")
        r = self.resolve(
            lane="RELEASE_TS_PORT=8443\n",
            serve="https://box.ts.net:443 (tailnet only)\n",
            json_out='{"Self": {"DNSName": "box.ts.net."}}')
        self.assertEqual(r.stdout, "https://box.ts.net:8443")

    def test_dnsname_fallback(self):
        r = self.resolve(
            lane="RELEASE_TS_PORT=443\n",
            json_out='{"Self": {"DNSName": "box.ts.net."}}')
        self.assertEqual(r.stdout, "https://box.ts.net:443")

    def test_no_lane_port_prints_nothing(self):
        r = self.resolve(lane="RELEASE_ENV=prod\n")
        self.assertEqual(r.stdout, "")

    def test_no_tailscale_prints_nothing(self):
        (self.home / "bin" / "tailscale").unlink()
        r = self.resolve(lane="RELEASE_TS_PORT=8443\n")
        self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
