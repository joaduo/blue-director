"""Tests for scripts/blue — the unified shim over every boot mode.

Covers the selection-flag parsing, the per-mode delegation argv
(bdocker / release stack.sh / e2e lanes), the release lane file and the
validation errors — all without touching real services: the shim's own
`-n/--dry-run` prints the delegation, and every assertion runs on the
translated argv.

Run: .venv/bin/python -m unittest tests.test_blue -v
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BLUE = ROOT / "scripts" / "blue"


def load_blue():
    """scripts/blue has no .py suffix — load it as a module."""
    loader = importlib.machinery.SourceFileLoader("blue_shim", str(BLUE))
    spec = importlib.util.spec_from_loader("blue_shim", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


blue = load_blue()
BDOCKER = str(blue.BDOCKER)
BSEC = str(blue.BSEC)
STACK = str(blue.RELEASE_STACK)
E2E = blue.E2E_DIR


def quiet():
    return redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())


def sel(**kw):
    base = {"mode": "", "users": "", "env": "", "name": "", "image": "",
            "state_dir": "", "config_dir": "", "e2e": "", "dev": False,
            "dry_run": False, "help": False}
    base.update(kw)
    return base


class ParseTest(unittest.TestCase):
    def test_command_and_forwarding_order(self):
        s, cmd, fwd = blue.parse(["-e", "dev", "logs", "vo", "--tail", "50"])
        self.assertEqual(s["env"], "dev")
        self.assertEqual(cmd, "logs")
        self.assertEqual(fwd, ["vo", "--tail", "50"])

    def test_flags_before_command(self):
        s, cmd, fwd = blue.parse(["--mode", "host-single", "--users", "single", "up"])
        self.assertEqual((cmd, fwd), ("up", []))
        self.assertEqual((s["mode"], s["users"]), ("host-single", "single"))

    def test_long_flag_equals_form(self):
        s, cmd, _ = blue.parse(["--mode=release", "--name=box", "status"])
        self.assertEqual((s["mode"], s["name"]), ("release", "box"))

    def test_double_dash_tail_forwards(self):
        s, cmd, fwd = blue.parse(["exec", "-e", "leg", "--", "blue-launch", "-r", "env"])
        self.assertEqual(fwd, ["blue-launch", "-r", "env"])

    def test_unknown_dash_flags_forward(self):
        _, cmd, fwd = blue.parse(["up", "--echo", "-br"])
        self.assertEqual((cmd, fwd), ("up", ["--echo", "-br"]))


class BdockerRouteTest(unittest.TestCase):
    def argv(self, s, command, fwd):
        return blue.bdocker_argv(s, command, fwd)

    def test_no_mode_is_config_decided(self):
        a = self.argv(sel(env="dev"), "up", ["--echo"])
        self.assertEqual(a, [BDOCKER, "-e", "dev", "up", "--echo"])

    def test_mode_overrides(self):
        a = self.argv(sel(env="b", mode="host-single"), "up", [])
        self.assertIn("--single-user", a)
        a = self.argv(sel(env="b", mode="host-multi"), "up", [])
        self.assertIn("--multi-user", a)
        a = self.argv(sel(env="b", mode="docker-multi"), "up", [])
        self.assertNotIn("--single-user", a)
        self.assertNotIn("--multi-user", a)

    def test_users_mapping(self):
        a = self.argv(sel(mode="host-multi", users="multi"), "up", [])
        self.assertEqual(a, [BDOCKER, "--multi-user", "up"])
        a = self.argv(sel(mode="docker-single", users="multi"), "up", [])
        self.assertIn("--multi", a)
        self.assertNotIn("--multi-user", a)
        a = self.argv(sel(mode="docker-single", users="single"), "up", [])
        self.assertNotIn("--multi", a)

    def test_users_rejected_for_docker_multi(self):
        with self.assertRaises(blue.BlueError):
            self.argv(sel(mode="docker-multi", users="single"), "up", [])

    def test_restart_defaults_to_env(self):
        a = self.argv(sel(env="dev"), "restart", [])
        self.assertEqual(a, [BDOCKER, "-e", "dev", "-r", "env"])
        a = self.argv(sel(env="dev"), "restart", ["vo", "web", "-f"])
        self.assertEqual(a, [BDOCKER, "-e", "dev", "-r", "vo,web", "-f"])

    def test_build_maps_to_dash_b_with_list(self):
        a = self.argv(sel(), "build", ["dr", "web"])
        self.assertEqual(a, [BDOCKER, "-b", "dr,web"])
        a = self.argv(sel(), "build", [])
        self.assertEqual(a, [BDOCKER, "build"])   # docker-single image build

    def test_env_subcommand(self):
        a = self.argv(sel(), "env", ["up", "--ttl", "24h"])
        self.assertEqual(a, [BDOCKER, "env", "up", "--ttl", "24h"])

    def test_init_docker_single(self):
        a = self.argv(sel(env="leg", mode="docker-single"), "init", [])
        self.assertEqual(a, [BDOCKER, "-e", "leg", "init", "--docker-single"])

    def test_setup_and_sync_rejected(self):
        # bdocker_argv still guards its own surface; main() routes
        # unrecognized commands to bsec before ever reaching it.
        for c in ("setup", "sync", "frobnicate"):
            with self.assertRaises(blue.BlueError):
                self.argv(sel(), c, [])


class BsecRouteTest(unittest.TestCase):
    def argv(self, s, command, fwd):
        return blue.bsec_argv(s, command, fwd)

    def test_passthrough_verbatim(self):
        a, env = self.argv(sel(), "user", ["add", "work"])
        self.assertEqual(a, [BSEC, "user", "add", "work"])
        self.assertEqual(env, {})

    def test_env_maps_to_bluedirector_env(self):
        a, env = self.argv(sel(env="dev"), "docker", ["status"])
        self.assertEqual(a, [BSEC, "docker", "status"])
        self.assertEqual(env, {"BLUEDIRECTOR_ENV": "dev"})

    def test_bsec_hatch_strips_the_noun(self):
        a, _ = self.argv(sel(), "bsec", ["init", "--single-user"])
        self.assertEqual(a, [BSEC, "init", "--single-user"])

    def test_help_forwards(self):
        a, _ = self.argv(sel(help=True), "gitserver", [])
        self.assertEqual(a, [BSEC, "gitserver", "--help"])

    def test_selection_flags_rejected(self):
        for s in (sel(mode="release"), sel(users="multi"), sel(dev=True),
                  sel(name="box"), sel(e2e="fast")):
            with self.assertRaises(blue.BlueError):
                self.argv(s, "user", ["list"])


class ReleaseRouteTest(unittest.TestCase):
    def argv(self, s, command, fwd=None, lane=None):
        return blue.release_argv(s, command, fwd or [], lane or {})

    def test_up_and_dev(self):
        a = self.argv(sel(mode="release"), "up")
        self.assertEqual(a, ["bash", STACK, "--name", "blue-director", "up"])
        a = self.argv(sel(mode="release", dev=True), "up")
        self.assertEqual(a[-1], "dev")

    def test_selection_flags(self):
        s = sel(mode="release", name="box", image="img:1", env="prod2",
                users="multi", state_dir="/s", config_dir="/c")
        a = self.argv(s, "up")
        self.assertEqual(a, ["bash", STACK, "--name", "box",
                             "--image", "img:1", "--state-dir", "/s",
                             "--config-dir", "/c", "--env", "prod2",
                             "--inner-users", "multi", "up"])

    def test_lane_file_defaults(self):
        lane = {"name": "box", "env": "prod9", "state_dir": "/st",
                "config_dir": "/cf", "lane": "dev"}
        a = self.argv(sel(mode="release"), "status", lane=lane)
        self.assertEqual(a, ["bash", STACK, "--name", "box",
                             "--state-dir", "/st", "--config-dir", "/cf",
                             "--env", "prod9", "status"])

    def test_restart_maps_to_reload(self):
        a = self.argv(sel(mode="release"), "restart")
        self.assertEqual(a[-1], "reload")

    def test_update_routes_to_stack(self):
        a = self.argv(sel(mode="release", image="ghcr.io/x/blue:1"),
                      "update")
        self.assertEqual(a[-1], "update")
        with self.assertRaises(blue.BlueError):
            blue.bdocker_argv(sel(), "update", [])

    def test_sync_needs_dev_lane(self):
        a = self.argv(sel(mode="release"), "sync", ["web"], lane={"lane": "dev"})
        self.assertEqual(a[-2:], ["dev-sync", "web"])
        with self.assertRaises(blue.BlueError):
            self.argv(sel(mode="release", name="b"), "sync", ["web"],
                      lane={"lane": "prod"})

    def test_host_only_commands_rejected(self):
        for c in ("doctor", "init", "env", "smoke-multi", "reset"):
            with self.assertRaises(blue.BlueError):
                self.argv(sel(mode="release"), c)

    def test_passthrough_flags(self):
        a = self.argv(sel(mode="release"), "up",
                      ["--publish", "9090:5177", "--no-mounts"])
        self.assertEqual(a[-4:], ["up", "--publish", "9090:5177", "--no-mounts"])


class LaneFileTest(unittest.TestCase):
    def test_save_load_drop(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                rec = {"name": "box", "lane": "dev", "env": "prod"}
                blue.save_lane(rec)
                self.assertTrue(blue.lane_path("box").is_file())
                self.assertEqual(blue.load_lane(sel()), rec)
                self.assertEqual(blue.load_lane(sel(name="box")), rec)
                blue.drop_lane("box")
                self.assertFalse(blue.lane_path("box").exists())

    def test_ambiguous_lanes_need_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                blue.save_lane({"name": "a", "lane": "dev"})
                blue.save_lane({"name": "b", "lane": "prod"})
                self.assertEqual(blue.load_lane(sel()), {})
                self.assertEqual(blue.load_lane(sel(name="b"))["lane"], "prod")


class TestLaneTest(unittest.TestCase):
    def steps(self, s, fwd):
        return blue.test_steps(s, fwd)

    def test_fast_host(self):
        st, td = self.steps(sel(), ["fast"])
        self.assertEqual(st, [[str(E2E / "e2e.sh"), "--fast"]])
        self.assertIsNone(td)

    def test_fast_docker_single_is_leg_gate(self):
        st, td = self.steps(sel(mode="docker-single"), ["fast"])
        leg = str(E2E / "e2e-docker-single.sh")
        self.assertEqual(st, [[leg, "up"], [leg, "smoke"]])
        self.assertEqual(td, [leg, "down"])

    def test_fast_release(self):
        st, _ = self.steps(sel(mode="release"), ["fast", "--keep"])
        self.assertEqual(st, [[str(E2E / "release-e2e.sh"), "--keep", "fast"]])

    def test_live_routes(self):
        st, _ = self.steps(sel(mode="release"), ["live"])
        self.assertEqual(st, [[str(E2E / "release-e2e.sh"), "live"]])
        st, _ = self.steps(sel(env="dev_e2e"), ["live", "boot"])
        self.assertEqual(st, [[str(E2E / "e2e-live.sh"), "dev_e2e", "boot"]])

    def test_leg_passthrough_and_default(self):
        leg = str(E2E / "e2e-docker-single.sh")
        st, _ = self.steps(sel(), ["leg"])
        self.assertEqual(st[0], [leg, "up"])
        st, td = self.steps(sel(), ["leg", "status"])
        self.assertEqual(st, [[leg, "status"]])
        self.assertIsNone(td)

    def test_live_env_and_reset(self):
        st, _ = self.steps(sel(env="dev_e2e"), ["live-env"])
        self.assertEqual(st, [[str(E2E / "e2e-live.sh"), "dev_e2e"]])
        st, _ = self.steps(sel(env="dev_e2e"), ["reset", "--profile", "fixture"])
        self.assertEqual(st, [[str(E2E / "e2e-env-reset.sh"), "dev_e2e",
                               "--profile", "fixture"]])
        with self.assertRaises(blue.BlueError):
            self.steps(sel(mode="release"), ["reset"])
        with self.assertRaises(blue.BlueError):
            self.steps(sel(), [])
        with self.assertRaises(blue.BlueError):
            self.steps(sel(), ["bogus"])


class E2EStepsTest(unittest.TestCase):
    def test_host_up_gate(self):
        st = blue.e2e_steps(sel(e2e="fast", env="dev_e2e"))
        self.assertEqual(st, [[str(E2E / "e2e-live.sh"), "dev_e2e", "--fast"]])
        st = blue.e2e_steps(sel(e2e="live", env="dev_e2e"))
        self.assertEqual(st, [[str(E2E / "e2e-live.sh"), "dev_e2e"]])

    def test_docker_single_gate(self):
        st = blue.e2e_steps(sel(e2e="fast", mode="docker-single", env="leg"))
        self.assertEqual(st, [[BDOCKER, "-e", "leg", "smoke"]])
        with self.assertRaises(blue.BlueError):
            blue.e2e_steps(sel(e2e="live", mode="docker-single"))

    def test_release_gate(self):
        st = blue.e2e_steps(sel(e2e="fast", mode="release"))
        self.assertEqual(st[0][-1], "smoke")
        with self.assertRaises(blue.BlueError):
            blue.e2e_steps(sel(e2e="live", mode="release"))


class ValidateTest(unittest.TestCase):
    def test_bad_mode_and_users(self):
        for s in (sel(mode="bogus"), sel(users="bogus"),
                  sel(mode="host-single", users="multi"),
                  sel(mode="host-multi", users="single")):
            with self.assertRaises(blue.BlueError):
                blue.validate(s, "up")

    def test_release_only_flags(self):
        for key in ("dev", "name", "image", "state_dir", "config_dir"):
            s = sel()
            s[key] = True if key == "dev" else "x"
            with self.assertRaises(blue.BlueError):
                blue.validate(s, "up")

    def test_e2e_only_on_up(self):
        with self.assertRaises(blue.BlueError):
            blue.validate(sel(e2e="fast"), "status")
        with self.assertRaises(blue.BlueError):
            blue.validate(sel(e2e="bogus"), "up")


class MainDryRunTest(unittest.TestCase):
    def dry(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = blue.main(["-n", *argv])
        return rc, out.getvalue()

    def test_routes(self):
        rc, out = self.dry(["up", "-e", "dev"])
        self.assertEqual(rc, 0)
        self.assertIn(BDOCKER, out)
        rc, out = self.dry(["status", "--mode", "release"])
        self.assertEqual(rc, 0)
        self.assertIn("stack.sh", out)
        rc, out = self.dry(["test", "fast", "--mode", "docker-single"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("+"), 3)   # up + smoke + down

    def test_bsec_routes(self):
        rc, out = self.dry(["user", "list", "-e", "dev"])
        self.assertEqual(rc, 0)
        self.assertIn(BSEC, out)
        self.assertIn("BLUEDIRECTOR_ENV=dev", out)
        rc, out = self.dry(["init"])          # init stays a blue verb
        self.assertIn(BDOCKER, out)
        rc, out = self.dry(["bsec", "init"])  # the hatch reaches bsec
        self.assertIn(BSEC, out)

    def test_errors(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = blue.main(["--dev", "up"])
        self.assertEqual(rc, 2)
        err = io.StringIO()
        with redirect_stderr(err):
            rc = blue.main(["-n", "sync"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
