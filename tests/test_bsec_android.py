"""`bsec android` — the adb reverse supervisor for the SMS phone.

Covers the device-selection matrix, reverse-list parsing, the env
selector (pin wins / sole env autopick / several unpinned / shared
ignored), the reconcile path (issue / no-op / re-issue on serial or
port drift), spawn/stop plumbing and the `smsclient up|down` hooks —
all against fake `adb` output (same fake-command style as
test_gitserver / test_linux_install); no device, adb binary or docker
daemon involved.

Run: uv run python -m unittest tests.test_bsec_android -v
"""

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from bsec import android, docker, smsclient
from bsec.users import BsecError


def _proc(rc=0, out="", err=""):
    return CompletedProcess([], rc, stdout=out, stderr=err)


DEVICES_ONE = "List of devices attached\nabc123\tdevice\n\n"
DEVICES_MIXED = (
    "List of devices attached\n"
    "abc123\tdevice\n"
    "def456\tunauthorized\n"
    "192.168.1.20:5555\toffline\n"
)
DEVICES_TWO = (
    "List of devices attached\n"
    "abc123\tdevice\n"
    "192.168.1.20:5555\tdevice\n"
)
DEVICES_NONE = "List of devices attached\n\n"


class ConfigDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name)

    def _enter(self, stack, *, port=8029, ports=None, pid=None):
        enter = stack.enter_context
        enter(mock.patch.object(android, "_config_dir", return_value=self.cfg))
        enter(mock.patch.object(
            android, "_sms_ports",
            return_value=ports if ports is not None else {"dev": port},
        ))
        enter(mock.patch.object(android, "_supervisor_pid", return_value=pid))


class ParseDevicesTest(unittest.TestCase):
    def test_parses_serial_and_state(self):
        self.assertEqual(
            android._parse_devices(DEVICES_MIXED),
            [("abc123", "device"),
             ("def456", "unauthorized"),
             ("192.168.1.20:5555", "offline")],
        )

    def test_ignores_header_and_daemon_noise(self):
        # Daemon chatter lines (stderr on real builds, but defensive)
        # and the header never parse as <serial><tab>state pairs.
        out = (
            "* daemon not running; starting now at tcp:5037\n"
            "List of devices attached\nabc123\tdevice\n"
            "* daemon started successfully\n"
        )
        self.assertEqual(
            android._parse_devices(out), [("abc123", "device")]
        )


class ResolveSerialTest(unittest.TestCase):
    def test_configured_pin_wins_even_over_several_devices(self):
        devices = android._parse_devices(DEVICES_TWO)
        self.assertEqual(
            android._resolve_serial(devices, "def456"), "def456"
        )

    def test_sole_online_device_is_picked(self):
        devices = android._parse_devices(DEVICES_MIXED)
        self.assertEqual(android._resolve_serial(devices), "abc123")

    def test_no_device_returns_none(self):
        self.assertIsNone(
            android._resolve_serial(android._parse_devices(DEVICES_NONE))
        )

    def test_several_online_devices_is_an_error(self):
        devices = android._parse_devices(DEVICES_TWO)
        with self.assertRaisesRegex(BsecError, "device_serial"):
            android._resolve_serial(devices)


class ParseReversesTest(unittest.TestCase):
    def test_prefixed_lines_become_device_to_host(self):
        # Newer adb prefixes each line with "(reverse)".
        out = "(reverse) tcp:8013 tcp:8029\n(reverse) tcp:9999 tcp:1\n"
        self.assertEqual(
            android._parse_reverses(out), {8013: "tcp:8029", 9999: "tcp:1"}
        )

    def test_bare_pairs_parse_too(self):
        # Older adb prints bare "tcp:D tcp:H" pairs.
        self.assertEqual(
            android._parse_reverses("tcp:8013 tcp:8029\n"),
            {8013: "tcp:8029"},
        )

    def test_non_tcp_specs_are_ignored(self):
        out = "(reverse) localfilesystem:/tmp/a localabstract:x\n"
        self.assertEqual(android._parse_reverses(out), {})

    def test_empty(self):
        self.assertEqual(android._parse_reverses(""), {})


class ParsePsTest(unittest.TestCase):
    """_parse_ps — only args ending in `bsec android run` count, so
    the `status` invocation itself, adb's fork-server and greps never
    show up as supervisors."""

    def test_keeps_only_supervisor_lines_with_users(self):
        out = (
            "49626 myuser             /opt/homebrew/bin/python3 "
            "-m bsec android run\n"
            "50123 worker         /usr/bin/python3 "
            "-m bsec android run\n"
            "50200 worker         adb -L tcp:5037 fork-server server\n"
            "50210 worker         /usr/bin/python3 "
            "-m bsec android status\n"
            "    1 root             /sbin/launchd\n"
        )
        self.assertEqual(
            android._parse_ps(out),
            [(49626, "myuser"), (50123, "worker")],
        )

    def test_empty(self):
        self.assertEqual(android._parse_ps(""), [])


class EnsureReverseTest(unittest.TestCase):
    def _fake_sh(self, reverses_out):
        calls = []

        def fake_sh(argv, **kw):
            calls.append(argv)
            if argv[-2:] == ["reverse", "--list"]:
                return _proc(0, reverses_out)
            return _proc(0)

        return calls, fake_sh

    def test_correct_reverse_is_a_noop(self):
        calls, fake = self._fake_sh("(reverse) tcp:8013 tcp:8029\n")
        with mock.patch.object(android, "sh", side_effect=fake):
            self.assertFalse(
                android._ensure_reverse("abc123", 8013, 8029)
            )
        self.assertEqual(len(calls), 1)  # only the --list probe

    def test_missing_reverse_is_issued(self):
        calls, fake = self._fake_sh("")
        with mock.patch.object(android, "sh", side_effect=fake):
            self.assertTrue(android._ensure_reverse("abc123", 8013, 8029))
        add = calls[-1]
        self.assertEqual(
            add, ["adb", "-s", "abc123", "reverse", "tcp:8013", "tcp:8029"]
        )

    def test_stale_reverse_is_removed_first(self):
        calls, fake = self._fake_sh("(reverse) tcp:8013 tcp:7000\n")
        with mock.patch.object(android, "sh", side_effect=fake):
            self.assertTrue(android._ensure_reverse("abc123", 8013, 8029))
        remove = calls[1]
        self.assertEqual(
            remove,
            ["adb", "-s", "abc123", "reverse", "--remove", "tcp:8013"],
        )
        self.assertEqual(
            calls[2],
            ["adb", "-s", "abc123", "reverse", "tcp:8013", "tcp:8029"],
        )


class SmsPortsTest(unittest.TestCase):
    """_sms_ports — keeper list filtering: the env's own client role
    only; `shared`-env leftovers never count as candidates."""

    LIST = (
        "blue-secretary/dev/blue-sms-client\tport 8029\ttoken -\n"
        "blue-secretary/shared/blue-sms-client\tport 8013\ttoken -\n"
        "blue-secretary/shared/blue-sms-gateway\tport 8012\ttoken -\n"
        "blue-secretary/beta/blue-director\tport 8031\ttoken -\n"
    )

    def test_shared_env_records_are_skipped(self):
        with mock.patch.object(
            android.docker, "_pk", return_value=self.LIST
        ):
            self.assertEqual(android._sms_ports(), {"dev": 8029})

    def test_no_keeper_or_no_records(self):
        with mock.patch.object(
            android.docker, "_pk", return_value=None
        ):
            self.assertEqual(android._sms_ports(), {})


class SelectEnvTest(unittest.TestCase):
    def test_pin_wins_over_several_envs(self):
        ports = {"dev": 8029, "beta": 8036}
        self.assertEqual(
            android._select_env(ports, "beta"), ("beta", 8036)
        )

    def test_pin_without_a_record_binds_nothing(self):
        self.assertEqual(
            android._select_env({"dev": 8029}, "ghost"), ("ghost", None)
        )

    def test_sole_registered_env_is_picked(self):
        self.assertEqual(
            android._select_env({"dev": 8029}), ("dev", 8029)
        )

    def test_several_envs_unpinned_is_an_error(self):
        with self.assertRaisesRegex(BsecError, "pin one as env"):
            android._select_env({"dev": 8029, "beta": 8036})

    def test_no_envs_binds_nothing(self):
        self.assertEqual(android._select_env({}), (None, None))


class ReconcileTest(ConfigDirCase):
    def _sh(self, devices_out, reverses_out):
        calls = []

        def fake_sh(argv, **kw):
            calls.append(argv)
            if argv[1:] == ["devices"] or argv[:2] == ["adb", "devices"]:
                return _proc(0, devices_out)
            if "reverse" in argv and "--list" in argv:
                return _proc(0, reverses_out)
            return _proc(0)

        return calls, fake_sh

    def test_online_device_gets_the_reverse(self):
        calls, fake = self._sh(DEVICES_ONE, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertTrue(state["device"])
        self.assertTrue(state["reverse"])
        self.assertEqual(state["serial"], "abc123")
        self.assertEqual(state["env"], "dev")
        self.assertEqual(state["host_port"], 8029)
        self.assertEqual(state["phone_port"], android.PHONE_PORT)
        self.assertEqual(state["ports"], {"dev": 8029})
        self.assertIn(
            ["adb", "-s", "abc123", "reverse", "tcp:8013", "tcp:8029"],
            calls,
        )
        written = json.loads(
            (self.cfg / android.STATE_NAME).read_text()
        )
        self.assertTrue(written["reverse"])

    def test_absent_device_notes_the_wait(self):
        calls, fake = self._sh(DEVICES_NONE, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertFalse(state["device"])
        self.assertFalse(state["reverse"])
        self.assertEqual(state["note"], "no device attached")
        self.assertEqual(
            [c for c in calls if "reverse" in c and "--list" not in c], []
        )

    def test_unauthorized_counts_as_absent(self):
        out = "List of devices attached\nabc123\tunauthorized\n"
        calls, fake = self._sh(out, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertFalse(state["reverse"])

    def test_reissue_on_new_serial_and_port(self):
        """A re-enumerated serial or a keeper reallocation re-issues —
        nothing is cached between reconciles."""
        devices = "List of devices attached\nnewser9\tdevice\n"
        calls, fake = self._sh(devices, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack, port=8020)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertEqual(state["serial"], "newser9")
        self.assertEqual(state["ports"], {"dev": 8020})
        self.assertIn(
            ["adb", "-s", "newser9", "reverse", "tcp:8013", "tcp:8020"],
            calls,
        )

    def test_env_pin_picks_that_envs_port(self):
        (self.cfg / android.CONFIG_NAME).write_text("env: beta\n")
        calls, fake = self._sh(DEVICES_ONE, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack, ports={"dev": 8029, "beta": 8036})
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertEqual(state["env"], "beta")
        self.assertTrue(state["reverse"])
        self.assertIn(
            ["adb", "-s", "abc123", "reverse", "tcp:8013", "tcp:8036"],
            calls,
        )

    def test_pinned_env_without_a_record_binds_nothing(self):
        (self.cfg / android.CONFIG_NAME).write_text("env: ghost\n")
        calls, fake = self._sh(DEVICES_ONE, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertFalse(state["reverse"])
        self.assertEqual(state["env"], "ghost")
        self.assertIn("ghost", state["note"])
        self.assertEqual(
            [c for c in calls if "reverse" in c and "--list" not in c], []
        )

    def test_several_envs_unpinned_is_a_note(self):
        calls, fake = self._sh(DEVICES_ONE, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack, ports={"dev": 8029, "beta": 8036})
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertFalse(state["reverse"])
        self.assertIn("pin one as env", state["note"])
        self.assertEqual(
            [c for c in calls if "reverse" in c and "--list" not in c], []
        )

    def test_phone_port_override_binds_that_device_port(self):
        (self.cfg / android.CONFIG_NAME).write_text("phone_port: 9099\n")
        calls, fake = self._sh(DEVICES_ONE, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertEqual(state["phone_port"], 9099)
        self.assertIn(
            ["adb", "-s", "abc123", "reverse", "tcp:9099", "tcp:8029"],
            calls,
        )

    def test_adb_failure_is_noted_not_raised(self):
        def fake_sh(argv, **kw):
            raise BsecError("command failed (1): adb\nadb exploded")

        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake_sh)
            )
            state = android._reconcile()
        self.assertIn("adb exploded", state["note"])
        self.assertFalse(state["reverse"])

    def test_pinned_serial_waits_for_its_device(self):
        (self.cfg / android.CONFIG_NAME).write_text(
            "device_serial: pinned1\n"
        )
        calls, fake = self._sh(DEVICES_TWO, "")
        with contextlib.ExitStack() as stack:
            self._enter(stack)
            stack.enter_context(
                mock.patch.object(android, "sh", side_effect=fake)
            )
            state = android._reconcile()
        self.assertEqual(state["serial"], "pinned1")
        self.assertIn("waiting", state["note"])


class PollIntervalTest(ConfigDirCase):
    def _interval(self, env=None, yaml_text=None):
        if yaml_text is not None:
            (self.cfg / android.CONFIG_NAME).write_text(yaml_text)
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                android, "_config_dir", return_value=self.cfg
            ))
            if env is None:
                enter(mock.patch.dict(os.environ, {}, clear=False))
                os.environ.pop(android.POLL_ENV, None)
            else:
                enter(mock.patch.dict(
                    os.environ, {android.POLL_ENV: env}
                ))
            return android._poll_interval()

    def test_default_when_nothing_is_set(self):
        self.assertEqual(self._interval(), (20.0, "default"))

    def test_yaml_value_wins_over_default(self):
        self.assertEqual(
            self._interval(yaml_text="poll_interval_s: 5\n"),
            (5.0, android.CONFIG_NAME),
        )

    def test_env_wins_over_yaml(self):
        self.assertEqual(
            self._interval(env="2.5", yaml_text="poll_interval_s: 5\n"),
            (2.5, "$BSEC_ANDROID_POLL_S"),
        )

    def test_invalid_env_falls_through_to_yaml(self):
        self.assertEqual(
            self._interval(env="bogus", yaml_text="poll_interval_s: 7\n"),
            (7.0, android.CONFIG_NAME),
        )

    def test_invalid_yaml_falls_through_to_default(self):
        self.assertEqual(
            self._interval(yaml_text="poll_interval_s: -3\n"),
            (20.0, "default"),
        )

    def test_seeded_stub_parses_and_sets_20(self):
        import yaml

        cfg = yaml.safe_load(android._CONFIG_STUB)
        self.assertEqual(cfg["poll_interval_s"], 20)
        self.assertEqual(cfg["phone_port"], android.PHONE_PORT)
        self.assertEqual(cfg["env"], "")
        self.assertEqual(
            self._interval(yaml_text=android._CONFIG_STUB),
            (20.0, android.CONFIG_NAME),
        )


class SupervisorTest(ConfigDirCase):
    def test_pidfile_lifecycle_in_supervise(self):
        ticks = []

        def fake_reconcile():
            ticks.append(1)
            return {}

        def fake_sleep(_s):
            raise KeyboardInterrupt  # one tick, then out

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                android, "_config_dir", return_value=self.cfg
            ))
            enter(mock.patch.object(
                android, "_reconcile", side_effect=fake_reconcile
            ))
            enter(mock.patch.object(
                android.time, "sleep", side_effect=fake_sleep
            ))
            with self.assertRaises(KeyboardInterrupt):
                android.supervise(poll=0)
        self.assertEqual(len(ticks), 1)
        # The finally removed our pidfile on the way out.
        self.assertFalse((self.cfg / android.PIDFILE_NAME).exists())

    def test_supervise_resolves_the_configured_cadence(self):
        """poll=None → _poll_interval each tick (env > yaml > default);
        an explicit poll wins outright."""
        slept = []

        def fake_sleep(s):
            slept.append(s)
            raise KeyboardInterrupt

        def run(poll, env=None):
            slept.clear()
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.object(
                    android, "_config_dir", return_value=self.cfg
                ))
                enter(mock.patch.object(android, "_reconcile"))
                enter(mock.patch.object(
                    android.time, "sleep", side_effect=fake_sleep
                ))
                if env is None:
                    enter(mock.patch.dict(os.environ, {}, clear=False))
                    os.environ.pop(android.POLL_ENV, None)
                else:
                    enter(mock.patch.dict(
                        os.environ, {android.POLL_ENV: env}
                    ))
                with self.assertRaises(KeyboardInterrupt):
                    android.supervise(poll=poll)

        (self.cfg / android.CONFIG_NAME).write_text("poll_interval_s: 9\n")
        run(None)            # yaml wins
        self.assertEqual(slept, [9.0])
        run(None, env="3")   # env beats yaml
        self.assertEqual(slept, [3.0])
        run(1.5, env="3")    # explicit flag beats both
        self.assertEqual(slept, [1.5])

    def test_ensure_supervisor_reuses_a_live_one(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(android, "_require_adb"))
            enter(mock.patch.object(
                android, "_supervisor_pid", return_value=4242
            ))
            spawn = enter(mock.patch.object(android, "_spawn"))
            self.assertEqual(android.ensure_supervisor(), 4242)
            spawn.assert_not_called()

    def test_ensure_supervisor_requires_adb(self):
        with mock.patch.object(
            android.shutil, "which", return_value=None
        ):
            with self.assertRaisesRegex(BsecError, "adb not found"):
                android.ensure_supervisor()

    def test_spawn_invokes_python_dash_m_bsec_android_run(self):
        captured = {}
        cfg_dir = self.cfg

        class FakeProc:
            pid = 5150

            def __init__(self, argv, **kw):
                captured["argv"] = argv
                captured["kw"] = kw
                (cfg_dir / android.PIDFILE_NAME).write_text("5150\n")

            def poll(self):
                return None

            def kill(self):
                pass

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                android, "_config_dir", return_value=self.cfg
            ))
            enter(mock.patch.object(
                android.subprocess, "Popen", side_effect=FakeProc
            ))
            enter(mock.patch.dict(os.environ, {"PYTHONPATH": ""}))
            self.assertEqual(android._spawn(), 5150)
        self.assertEqual(
            captured["argv"][1:], ["-m", "bsec", "android", "run"]
        )
        self.assertTrue(captured["kw"]["start_new_session"])
        self.assertIn(
            str(android._repo_root()), captured["kw"]["env"]["PYTHONPATH"]
        )


class StatusStraysTest(ConfigDirCase):
    """cmd_status — the machine-wide ps scan flags every `bsec
    android run` beyond the one supervisor as a competing stray."""

    def _status(self, procs, pid, procs_exc=None):
        said, warned = [], []
        with contextlib.ExitStack() as stack:
            self._enter(stack, pid=pid)
            enter = stack.enter_context
            enter(mock.patch.object(
                android.shutil, "which", return_value="/usr/bin/adb"
            ))
            enter(mock.patch.object(
                android, "_supervisor_procs",
                side_effect=procs_exc, return_value=procs,
            ))
            enter(mock.patch.object(
                android, "say", side_effect=said.append
            ))
            enter(mock.patch.object(
                android, "warn", side_effect=warned.append
            ))
            android.cmd_status()
        return said, warned

    def test_extra_supervisors_are_flagged_as_strays(self):
        said, warned = self._status(
            [(5150, "worker"), (95518, "myuser")], pid=5150
        )
        stray = [w for w in warned if "strays" in w]
        self.assertEqual(len(stray), 1)
        self.assertIn("95518", stray[0])
        self.assertIn("myuser", stray[0])
        out = "\n".join(said + warned)
        self.assertIn("5150", out)
        self.assertIn("95518", out)

    def test_a_single_supervisor_is_not_a_stray(self):
        _said, warned = self._status([(5150, "worker")], pid=5150)
        self.assertFalse(any("strays" in w for w in warned))

    def test_strays_without_a_pidfile_match_are_all_listed(self):
        _said, warned = self._status(
            [(95518, "myuser"), (17526, "myuser")], pid=None
        )
        stray = [w for w in warned if "strays" in w]
        self.assertEqual(len(stray), 1)
        self.assertIn("95518", stray[0])
        self.assertIn("17526", stray[0])

    def test_ps_failure_stays_report_only(self):
        said, warned = self._status(
            [], pid=5150, procs_exc=BsecError("ps exploded")
        )
        self.assertFalse(any("strays" in w for w in warned))
        self.assertTrue(any("supervisor:" in s for s in said))

    def test_up_warns_when_a_stray_is_already_alive(self):
        warned = []
        state = {"reverse": False, "note": "pending",
                 "phone_port": android.PHONE_PORT}
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                android, "_config_dir", return_value=self.cfg
            ))
            enter(mock.patch.object(
                android.shutil, "which", return_value="/usr/bin/adb"
            ))
            enter(mock.patch.object(
                android, "_supervisor_pid", return_value=None
            ))
            enter(mock.patch.object(android, "_spawn", return_value=9999))
            enter(mock.patch.object(
                android, "_supervisor_procs",
                return_value=[(9999, "worker"), (95518, "myuser")],
            ))
            enter(mock.patch.object(
                android, "_reconcile", return_value=state
            ))
            enter(mock.patch.object(android, "say"))
            enter(mock.patch.object(android, "ok"))
            enter(mock.patch.object(
                android, "warn", side_effect=warned.append
            ))
            android.cmd_up()
        stray = [w for w in warned if "strays" in w]
        self.assertEqual(len(stray), 1)
        self.assertIn("95518", stray[0])
        self.assertNotIn("9999", stray[0])


class DownTest(ConfigDirCase):
    def test_down_removes_reverse_on_every_carrier(self):
        def fake_sh(argv, **kw):
            if argv[:2] == ["adb", "devices"]:
                return _proc(0, DEVICES_TWO)
            if "--list" in argv:
                serial = argv[argv.index("-s") + 1]
                if serial == "abc123":
                    return _proc(0, "(reverse) tcp:8013 tcp:8029\n")
                return _proc(0)
            return _proc(0)

        calls = []

        def tracking(argv, **kw):
            calls.append(argv)
            return fake_sh(argv, **kw)

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            self._enter(stack)
            enter(mock.patch.object(android.shutil, "which", return_value="/usr/bin/adb"))
            enter(mock.patch.object(
                android, "_stop_supervisor", return_value=True
            ))
            enter(mock.patch.object(android, "sh", side_effect=tracking))
            android.cmd_down()
        removes = [c for c in calls if "--remove" in c]
        self.assertEqual(
            removes,
            [["adb", "-s", "abc123", "reverse", "--remove", "tcp:8013"]],
        )


class SmsclientHookTest(unittest.TestCase):
    def test_up_ensures_the_supervisor_but_warns_not_fails(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object(
                docker, "_container_running", return_value=False
            ))
            enter(mock.patch.object(docker, "_image_id", return_value="img"))
            enter(mock.patch.object(
                smsclient, "_seed_config",
                return_value=Path("/tmp/x.yaml"),
            ))
            enter(mock.patch.object(
                docker, "_reserve_port", return_value=8013
            ))
            enter(mock.patch.object(
                docker, "_load_agent_config", return_value={}
            ))
            enter(mock.patch.object(
                smsclient, "_resolve_wiring", return_value={}
            ))
            enter(mock.patch.object(smsclient, "_compose_up"))
            ensure = enter(mock.patch.object(
                android, "ensure_supervisor",
                side_effect=BsecError("adb not found on PATH"),
            ))
            # adb-less host: the client still comes up, the supervisor
            # skip is a warning.
            smsclient.cmd_up("dev")
            ensure.assert_called_once()

    def test_down_leaves_the_supervisor_alone(self):
        """The supervisor is shared plumbing across envs — one env's
        client going down must not kill it (`bsec android down` owns
        the lifecycle)."""
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.object(docker, "_require_docker"))
                enter(mock.patch.object(
                    smsclient, "_client_dir", return_value=Path(tmp)
                ))
                enter(mock.patch.object(
                    docker, "_container_exists", return_value=False
                ))
                compose = enter(mock.patch.object(docker, "_compose"))
                down = enter(mock.patch.object(android, "cmd_down"))
                smsclient.cmd_down("dev")
                down.assert_not_called()
                compose.assert_not_called()


if __name__ == "__main__":
    unittest.main()
