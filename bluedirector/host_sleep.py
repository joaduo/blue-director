"""Host sleep + scheduled wake alarms (macOS) — the ``host_sleep``
tool backend.

Sleeping the host needs no root: ``osascript`` asks System Events to
sleep from a user session; ``pmset sleepnow`` is the fallback (last
resort under ``sudo -n`` for service users with no GUI session — the
dev-as-secretary layout). Scheduling a wake (``pmset schedule``)
does need root: a one-time, args-pinned sudoers fragment grants the
stack's run user just the wake-family verbs —
``sudo scripts/setup/setup_wake_schedule.sh`` installs it.

Sleep is deferred a few seconds (``DEFAULT_DELAY_S``) so the spoken
confirmation can leave before the machine goes down; the sleep runs
in a detached shell so the tool call returns at once.
"""

import logging
import os
import pwd
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

PMSET = "/usr/bin/pmset"
WAKE_TYPE = "wakeorpoweron"
DEFAULT_DELAY_S = 10
MAX_DELAY_S = 120

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?$"
)
_PMSET_RE = re.compile(
    r"^(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$"
)
# `pmset -g sched`: ` [0]  wakeorpoweron at 11/23/2026 08:00:00` plus an
# optional `by 'owner'` — entries owned by com.apple.* are macOS's own
# (com.apple.alarm.user-invisible-*), never ours to cancel.
_SCHED_RE = re.compile(
    r"^\s*\[\d+\]\s+(wakeorpoweron|wake|poweron)\s+at\s+"
    r"(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}:\d{2})"
    r"(?:\s+by\s+'([^']+)')?",
    re.MULTILINE,
)


def _run(argv, timeout=15):
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout
    )


def parse_wake_at(text: str, now: Optional[datetime] = None) -> datetime:
    """Local wall-clock ``wake_at`` → a future ``datetime``.

    Accepts ``HH:MM[:SS]`` (today, or tomorrow once that time has
    passed), ISO ``YYYY-MM-DD[ T]HH:MM[:SS]`` and pmset's own
    ``MM/DD/YYYY HH:MM[:SS]``. ValueError on anything else — the tool
    relays it to the model.
    """
    now = now or datetime.now()
    s = text.strip()
    m = _TIME_RE.match(s)
    if m:
        when = now.replace(
            hour=int(m[1]),
            minute=int(m[2]),
            second=int(m[3] or 0),
            microsecond=0,
        )
        if when <= now:
            when += timedelta(days=1)
        return when
    m = _ISO_RE.match(s)
    if m:
        return datetime(
            int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]),
            int(m[6] or 0),
        )
    m = _PMSET_RE.match(s)
    if m:
        return datetime(
            int(m[3]), int(m[1]), int(m[2]), int(m[4]), int(m[5]),
            int(m[6] or 0),
        )
    raise ValueError(
        f"cannot parse wake_at {text!r} — use 'HH:MM' (next "
        "occurrence), 'YYYY-MM-DD HH:MM' or 'MM/DD/YYYY HH:MM:SS'"
    )


def _pmset_date(when: datetime) -> str:
    return when.strftime("%m/%d/%Y %H:%M:%S")


def scheduled_events() -> Optional[str]:
    """Raw ``pmset -g sched`` — unprivileged; None when pmset can't
    answer (non-macOS, missing binary)."""
    try:
        proc = _run([PMSET, "-g", "sched"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip()


def _own_wakes(sched_text: str) -> list:
    """(type, date-string) of wake-family entries we may replace —
    i.e. scheduled by root/pmset with no ``by 'owner'``, never the
    com.apple.* system alarms."""
    out = []
    for m in _SCHED_RE.finditer(sched_text or ""):
        if m[1] in ("wake", "wakeorpoweron") and not m[3]:
            out.append((m[1], m[2]))
    return out


def _sudo_pmset(*args):
    return _run(["sudo", "-n", PMSET, *args])


def schedule_wake(when: datetime) -> dict:
    """Register ``when`` as the host's wake alarm — replaces earlier
    owner-less wake/wakeorpoweron entries so a second request moves
    the alarm instead of stacking it. Error dict (no state changed
    beyond what already succeeded) on any failure."""
    before = scheduled_events()
    replaced, warnings = [], []
    for wtype, wdate in _own_wakes(before or ""):
        proc = _sudo_pmset("schedule", "cancel", wtype, wdate)
        if proc.returncode == 0:
            replaced.append(f"{wtype} at {wdate}")
        else:
            warnings.append(
                f"could not cancel existing {wtype} at {wdate}: "
                f"{(proc.stderr or proc.stdout or '').strip()}"
            )
    target = _pmset_date(when)
    proc = _sudo_pmset("schedule", WAKE_TYPE, target)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {
            "error": "wake_scheduling_unavailable",
            "message": f"`pmset schedule` failed: {detail or 'rc '
                       f'{proc.returncode}'}",
            "setup": (
                "wake scheduling needs a one-time sudo grant — run "
                f"`{setup_command()}` (pins this user's pmset "
                "schedule/sleepnow commands in /etc/sudoers.d)"
            ),
        }
    out = {"wake_at": target, "type": WAKE_TYPE}
    if replaced:
        out["replaced_wakes"] = replaced
    if warnings:
        out["warnings"] = warnings
    after = scheduled_events()
    if after is not None:
        out["scheduled_events"] = after
    return out


def _spawn_sleep(delay_s: int, log_path: Optional[Path]) -> None:
    """Detached delayed sleep — returns at once; the shell waits
    ``delay_s`` then tries osascript (GUI user sessions), plain
    ``pmset sleepnow`` and finally the sudoers-pinned
    ``sudo -n pmset sleepnow`` (service users). Output lands in
    ``log_path`` so a failed chain is diagnosable."""
    script = (
        f"sleep {delay_s}; "
        "osascript -e 'tell application \"System Events\" to sleep'"
        " || pmset sleepnow || sudo -n /usr/bin/pmset sleepnow"
    )
    logger.info("host_sleep: sleeping in %ss (%s)", delay_s, script)
    try:
        log = (
            open(log_path, "ab")
            if log_path is not None
            else open(os.devnull, "ab")
        )
    except OSError:
        log = open(os.devnull, "ab")
    try:
        log.write(
            f"--- host_sleep {datetime.now().isoformat(timespec='seconds')}"
            f" delay={delay_s}s ---\n".encode()
        )
        log.flush()
        subprocess.Popen(
            ["/bin/sh", "-c", script],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log.close()


def request_sleep(
    wake_at: Optional[str] = None,
    delay_s: int = DEFAULT_DELAY_S,
    log_path: Optional[Path] = None,
) -> dict:
    """The ``host_sleep`` tool contract: schedule the wake alarm
    first (when asked), then kick the detached sleep. A scheduling
    failure returns an error and does NOT sleep — the model can retry
    without ``wake_at`` to sleep anyway."""
    if sys.platform != "darwin":
        return {
            "error": "host_sleep is macOS-only — this host runs "
            f"{sys.platform!r}"
        }
    delay_s = max(0, min(int(delay_s), MAX_DELAY_S))
    result = {}
    if wake_at and wake_at.strip():
        try:
            when = parse_wake_at(wake_at)
        except ValueError as e:
            return {"error": str(e)}
        if when <= datetime.now():
            return {"error": f"wake_at {wake_at!r} is in the past"}
        sched = schedule_wake(when)
        if "error" in sched:
            sched["slept"] = False
            sched["hint"] = (
                "call host_sleep again without wake_at to sleep "
                "without an alarm"
            )
            return sched
        result.update(sched)
    try:
        _spawn_sleep(delay_s, log_path)
    except OSError as e:
        return {
            "error": f"could not spawn the sleep command: {e}",
            **result,
        }
    return {"ok": True, "sleep_in_s": delay_s, **result}


def setup_command() -> str:
    """Exact setup line for error messages — the checkout's script
    plus the user the director runs as."""
    script = (
        Path(__file__).resolve().parent.parent
        / "scripts"
        / "setup"
        / "setup_wake_schedule.sh"
    )
    user = pwd.getpwuid(os.getuid()).pw_name
    return f"sudo {script} {user}"
