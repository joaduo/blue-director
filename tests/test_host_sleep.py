"""host_sleep secretary tool — wake_at parsing, pmset scheduling and
the detached delayed sleep (bluedirector/host_sleep.py). Everything is
faked at the module's _run/_spawn_sleep seams — no real pmset, sudo
or sleep ever runs.

Run: .venv/bin/python -m unittest tests.test_host_sleep -v
"""

import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from bluedirector import host_sleep
from bluedirector.secretary import Secretary

NOW = datetime(2026, 11, 22, 20, 0, 0)
SCHED_APPLE = """\
Scheduled power events:
 [0]  wake at 11/22/2026 11:37:35 by 'com.apple.alarm.user-invisible-com.apple.calaccessd.travelEngine.periodicRefreshTimer'
 [1]  wake at 11/22/2026 20:54:18 by 'com.apple.alarm.user-invisible-com.apple.osanalytics.hardhighengagementtimer'
"""
SCHED_OWNED = SCHED_APPLE + """\
 [2]  wakeorpoweron at 11/23/2026 07:00:00
 [3]  wake at 11/24/2026 06:30:00
"""


def _cp(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


class ParseWakeAtTest(unittest.TestCase):
    def test_hhmm_future_is_today(self):
        self.assertEqual(
            host_sleep.parse_wake_at("21:30", now=NOW),
            datetime(2026, 11, 22, 21, 30),
        )

    def test_hhmm_past_rolls_to_tomorrow(self):
        self.assertEqual(
            host_sleep.parse_wake_at("08:00", now=NOW),
            datetime(2026, 11, 23, 8, 0),
        )

    def test_hhmmss(self):
        self.assertEqual(
            host_sleep.parse_wake_at("22:15:45", now=NOW),
            datetime(2026, 11, 22, 22, 15, 45),
        )

    def test_iso(self):
        self.assertEqual(
            host_sleep.parse_wake_at("2026-11-25 07:00", now=NOW),
            datetime(2026, 11, 25, 7, 0),
        )

    def test_pmset_format(self):
        self.assertEqual(
            host_sleep.parse_wake_at("11/25/2026 07:00:00", now=NOW),
            datetime(2026, 11, 25, 7, 0),
        )

    def test_garbage(self):
        with self.assertRaises(ValueError):
            host_sleep.parse_wake_at("wake me up Scotty", now=NOW)


class OwnWakesTest(unittest.TestCase):
    def test_only_ownerless_wake_entries_are_ours(self):
        self.assertEqual(
            host_sleep._own_wakes(SCHED_OWNED),
            [
                ("wakeorpoweron", "11/23/2026 07:00:00"),
                ("wake", "11/24/2026 06:30:00"),
            ],
        )

    def test_apple_alarms_untouched(self):
        self.assertEqual(host_sleep._own_wakes(SCHED_APPLE), [])


class ScheduleWakeTest(unittest.TestCase):
    def test_schedule_replaces_own_wakes(self):
        when = datetime(2026, 11, 23, 8, 0)
        with mock.patch.object(host_sleep, "_run") as run:
            run.side_effect = [
                _cp(stdout=SCHED_OWNED),  # pmset -g sched (before)
                _cp(),  # cancel wakeorpoweron
                _cp(),  # cancel wake
                _cp(),  # schedule wakeorpoweron
                _cp(stdout=SCHED_OWNED),  # pmset -g sched (after)
            ]
            out = host_sleep.schedule_wake(when)
        calls = [c.args[0] for c in run.call_args_list]
        self.assertEqual(calls[0], [host_sleep.PMSET, "-g", "sched"])
        self.assertEqual(
            calls[1],
            ["sudo", "-n", host_sleep.PMSET, "schedule", "cancel",
             "wakeorpoweron", "11/23/2026 07:00:00"],
        )
        self.assertEqual(
            calls[2],
            ["sudo", "-n", host_sleep.PMSET, "schedule", "cancel",
             "wake", "11/24/2026 06:30:00"],
        )
        self.assertEqual(
            calls[3],
            ["sudo", "-n", host_sleep.PMSET, "schedule", "wakeorpoweron",
             "11/23/2026 08:00:00"],
        )
        self.assertEqual(out["wake_at"], "11/23/2026 08:00:00")
        self.assertEqual(
            out["replaced_wakes"],
            ["wakeorpoweron at 11/23/2026 07:00:00",
             "wake at 11/24/2026 06:30:00"],
        )
        self.assertIn("scheduled_events", out)

    def test_sudo_failure_is_a_setup_error(self):
        when = datetime(2026, 11, 23, 8, 0)
        with mock.patch.object(host_sleep, "_run") as run:
            run.side_effect = [
                _cp(stdout=SCHED_APPLE),
                _cp(rc=1, stderr="sudo: a password is required"),
            ]
            out = host_sleep.schedule_wake(when)
        self.assertEqual(out["error"], "wake_scheduling_unavailable")
        self.assertIn("password is required", out["message"])
        self.assertIn("setup_wake_schedule.sh", out["setup"])

    def test_cancel_failure_warns_but_schedules(self):
        when = datetime(2026, 11, 23, 8, 0)
        with mock.patch.object(host_sleep, "_run") as run:
            run.side_effect = [
                _cp(stdout=" [0]  wake at 11/23/2026 06:00:00\n"),
                _cp(rc=1, stderr="nope"),  # cancel fails
                _cp(),  # schedule succeeds
                _cp(stdout=""),
            ]
            out = host_sleep.schedule_wake(when)
        self.assertEqual(out["wake_at"], "11/23/2026 08:00:00")
        self.assertEqual(len(out["warnings"]), 1)


class RequestSleepTest(unittest.TestCase):
    def setUp(self):
        # request_sleep is macOS-only by contract — the seams
        # (_spawn_sleep/pmset) are faked, so pin the platform check.
        p = mock.patch.object(sys, "platform", "darwin")
        p.start()
        self.addCleanup(p.stop)

    def test_non_darwin_refuses(self):
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep()
        self.assertIn("macOS-only", out["error"])
        spawn.assert_not_called()

    def test_sleep_only(self):
        with mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep(delay_s=5)
        self.assertEqual(out["sleep_in_s"], 5)
        self.assertTrue(out["ok"])
        spawn.assert_called_once_with(5, None)

    def test_delay_is_clamped(self):
        with mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep(delay_s=9999)
        self.assertEqual(out["sleep_in_s"], host_sleep.MAX_DELAY_S)
        spawn.assert_called_once_with(host_sleep.MAX_DELAY_S, None)

    def test_wake_failure_does_not_sleep(self):
        with mock.patch.object(host_sleep, "schedule_wake",
                               return_value={"error": "nope"}) as sched, \
                mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep(wake_at="08:00")
        sched.assert_called_once()
        spawn.assert_not_called()
        self.assertEqual(out["error"], "nope")
        self.assertFalse(out["slept"])
        self.assertIn("without wake_at", out["hint"])

    def test_past_wake_at_is_an_error(self):
        past = (datetime.now() - timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M"
        )
        with mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep(wake_at=past)
        self.assertIn("past", out["error"])
        spawn.assert_not_called()

    def test_bad_wake_at_is_an_error(self):
        with mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep(wake_at="banana")
        self.assertIn("cannot parse wake_at", out["error"])
        spawn.assert_not_called()

    def test_wake_at_schedules_then_sleeps(self):
        with mock.patch.object(
            host_sleep, "schedule_wake",
            return_value={"wake_at": "11/23/2026 08:00:00"},
        ) as sched, mock.patch.object(host_sleep, "_spawn_sleep") as spawn:
            out = host_sleep.request_sleep(wake_at="8:00", delay_s=0)
        sched.assert_called_once()
        spawn.assert_called_once()
        self.assertTrue(out["ok"])
        self.assertEqual(out["wake_at"], "11/23/2026 08:00:00")


class SpawnSleepTest(unittest.TestCase):
    def test_detached_delayed_chain(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "hs.log"
            with mock.patch("subprocess.Popen") as popen:
                host_sleep._spawn_sleep(7, log_path)
            log = log_path.read_text()
        argv, kwargs = popen.call_args
        script = argv[0][2]
        self.assertIn("sleep 7", script)
        self.assertIn("osascript", script)
        self.assertIn("pmset sleepnow", script)
        self.assertIn("sudo -n /usr/bin/pmset sleepnow", script)
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])
        self.assertIn("host_sleep", log)


class HostSleepToolTest(unittest.TestCase):
    """``host_sleep`` on the ``_tool_*`` surface — declared to the
    model and dispatching args through to host_sleep.request_sleep."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._fake = types.SimpleNamespace(
            base_dir=Path(self._tmp.name)
        )

    def _tool(self, **kw):
        return Secretary._tool_host_sleep(self._fake, **kw)

    def test_tool_exposed(self):
        # GET /tools lists every ``_tool_*`` method.
        self.assertTrue(
            callable(getattr(Secretary, "_tool_host_sleep", None))
        )

    def test_dispatch(self):
        with mock.patch(
            "bluedirector.host_sleep.request_sleep",
            return_value={"ok": True},
        ) as req:
            out = self._tool(wake_at="8:00", delay_s="30")
        req.assert_called_once()
        args, kwargs = req.call_args
        self.assertEqual(args[0], "8:00")
        self.assertEqual(args[1], 30)
        self.assertEqual(
            kwargs["log_path"],
            Path(self._tmp.name) / ".storage" / "host-sleep.log",
        )
        self.assertTrue(out["ok"])

    def test_delay_default(self):
        with mock.patch(
            "bluedirector.host_sleep.request_sleep",
            return_value={"ok": True},
        ) as req:
            self._tool()
        self.assertEqual(
            req.call_args[0][1], host_sleep.DEFAULT_DELAY_S
        )


if __name__ == "__main__":
    unittest.main()
