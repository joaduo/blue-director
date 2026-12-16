"""bsec android — adb reverse supervisor for the Blue SMS phone.

The Blue SMS Android gateway app is the connecting side: it dials
``127.0.0.1:PHONE_PORT`` on the phone, and the host carries
``adb reverse tcp:PHONE_PORT tcp:P`` over USB so the connection lands
on the serving env's smsclient keeper host port (``P`` =
``blue-secretary/<env>/blue-sms-client``). ``adb reverse`` needs
Android 5.0+ (API 21) on the gateway phone — it is host-side plumbing,
so the app's minSdk is unaffected.

There is exactly one gateway phone, so the device-side port is a fixed
constant (``PHONE_PORT`` = 8013; ``phone_port`` in android.yaml
overrides) and the host side follows whichever env serves the phone.
One device port maps to exactly one host port, so the supervisor needs
an env selector: an ``env:`` pin in android.yaml wins; when unset and
exactly one env has a ``blue-sms-client`` keeper record that env is
picked; several registered envs without a pin is an operator error
(``shared``-env leftovers from the shared-client era never count).
The reverse does not survive unplug/replug, device re-enumeration or
a keeper reallocation, so `bsec android up` spawns a detached
supervisor (pidfile + state + log under
``~/.config/blue-secretary/``) that polls ``adb devices`` every
``POLL_S`` seconds and re-issues the reverse whenever the target
phone is online but the binding has drifted.

Device selection: ``device_serial`` in
``~/.config/blue-secretary/android.yaml`` wins; otherwise the sole
``state == "device"`` entry is picked (``unauthorized``/``offline``
entries count as absent); several online devices without a pin is an
operator error — `bsec android devices` lists the candidates to put in
the file. WiFi-adb serials (``host:port``) work the same via ``adb -s``.
The poll cadence resolves ``$BSEC_ANDROID_POLL_S`` >
``poll_interval_s`` in the same yaml > ``POLL_S``.

Lifecycle: `bsec smsclient up` ensures the supervisor (same self-heal
semantics as the container — a manual `bsec android down` returns on
the next env bringup); `bsec android down` stops it. The supervisor
is shared plumbing across envs — `smsclient down` never kills it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import docker, smsclient
from .users import BsecError, _config_dir, _repo_root, ok, say, sh, warn

POLL_S = 20  # default cadence; poll_interval_s / $BSEC_ANDROID_POLL_S override
POLL_ENV = "BSEC_ANDROID_POLL_S"
PHONE_PORT = 8013  # device-side port the app dials; phone_port overrides
SHARED_ENV = "shared"  # retired shared-era keeper env — never a candidate
CONFIG_NAME = "android.yaml"
PIDFILE_NAME = "android-reverse.pid"
STATE_NAME = "android-reverse.json"
LOG_NAME = "android-reverse.log"

_CONFIG_STUB = """\
# bsec android — adb reverse supervisor for the Blue SMS phone.
# Pin the target when more than one device shows up in `adb devices`
# (WiFi-adb serials like 192.168.1.20:5555 work too — anything `adb -s`
# accepts). Empty = the sole online device is picked automatically.
device_serial: ""

# Which env's blue-sms-client keeper port the phone's fixed reverse
# lands on. Empty = auto: the sole registered env serves the phone;
# several registered envs without a pin is an operator error.
env: ""

# Device-side port the gateway app dials — the app defaults to the
# same value, so a fresh install needs zero config. One phone, one
# fixed port; the host side follows `env` above.
phone_port: 8013

# Seconds between `adb devices` polls — how fast unplug/replug and
# keeper port reallocations get picked up. $BSEC_ANDROID_POLL_S
# overrides this.
poll_interval_s: 20
"""


# -- paths + config ------------------------------------------------------------


def _config_file() -> Path:
    return _config_dir() / CONFIG_NAME


def _pidfile() -> Path:
    return _config_dir() / PIDFILE_NAME


def _statefile() -> Path:
    return _config_dir() / STATE_NAME


def _logfile() -> Path:
    return _config_dir() / LOG_NAME


def _load_config() -> dict:
    p = _config_file()
    if not p.is_file():
        return {}
    try:
        import yaml

        return yaml.safe_load(p.read_text()) or {}
    except Exception as e:
        warn(f"could not parse {p}: {e}")
        return {}


def _configured_serial() -> str:
    return str(_load_config().get("device_serial") or "").strip()


def _configured_env() -> str:
    """The ``env:`` pin — which env's smsclient port the reverse binds."""
    return str(_load_config().get("env") or "").strip()


def _phone_port() -> int:
    """Device-side port the app dials — ``phone_port`` in android.yaml
    > ``PHONE_PORT``. Invalid values warn and fall back."""
    raw = _load_config().get("phone_port")
    if raw in (None, ""):
        return PHONE_PORT
    try:
        v = int(raw)
        if 0 < v <= 65535:
            return v
    except (TypeError, ValueError):
        pass
    warn(f"ignoring invalid phone_port in {_config_file()}: {raw!r}")
    return PHONE_PORT


def _poll_interval() -> tuple[float, str]:
    """Poll cadence + its source — ``$BSEC_ANDROID_POLL_S`` >
    ``poll_interval_s`` in android.yaml > the ``POLL_S`` default.
    Invalid values warn and fall through to the next layer."""
    raw = os.environ.get(POLL_ENV, "").strip()
    if raw:
        try:
            v = float(raw)
            if v > 0:
                return v, f"${POLL_ENV}"
        except ValueError:
            pass
        warn(f"ignoring invalid {POLL_ENV}={raw!r}")
    raw = _load_config().get("poll_interval_s")
    if raw not in (None, ""):
        try:
            v = float(raw)
            if v > 0:
                return v, CONFIG_NAME
        except (TypeError, ValueError):
            pass
        warn(f"ignoring invalid poll_interval_s in {_config_file()}: {raw!r}")
    return float(POLL_S), "default"


def _seed_config() -> Path:
    cfg = _config_file()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    if not cfg.exists():
        cfg.write_text(_CONFIG_STUB)
        ok(f"seeded {cfg} — pin device_serial there with several phones")
    return cfg


# -- adb plumbing ----------------------------------------------------------------


def _require_adb() -> str:
    adb = shutil.which("adb")
    if not adb:
        raise BsecError(
            "adb not found on PATH — install the Android platform-tools "
            "(brew install --cask android-platform-tools) or run "
            "blue-smart/scripts/setup_macos_dev_env.sh"
        )
    return adb


def _adb(*args: str, serial: str | None = None, check: bool = True):
    argv = ["adb"]
    if serial:
        argv += ["-s", serial]
    return sh([*argv, *args], check=check)


def _parse_devices(output: str) -> list[tuple[str, str]]:
    """``adb devices`` -> [(serial, state)]; skips the header and the
    daemon chatter lines."""
    devices = []
    for line in (output or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) == 2:
            devices.append((parts[0], parts[1]))
    return devices


def _list_devices() -> list[tuple[str, str]]:
    return _parse_devices(_adb("devices").stdout or "")


def _resolve_serial(
    devices: list[tuple[str, str]], configured: str = ""
) -> str | None:
    """Target serial — the configured pin wins, then the sole online
    device; None when nothing usable is attached. Several online
    devices without a pin is an error (pin ``device_serial``)."""
    if configured:
        return configured
    online = [s for s, st in devices if st == "device"]
    if len(online) == 1:
        return online[0]
    if len(online) > 1:
        raise BsecError(
            "multiple devices attached: "
            + ", ".join(online)
            + f" — pin one as device_serial in {_config_file()}"
        )
    return None


def _parse_reverses(output: str) -> dict[int, str]:
    """``adb reverse --list`` -> {device tcp port: host spec}. Newer
    adb prefixes each line with ``(reverse)``; older builds print bare
    ``tcp:D tcp:H`` pairs — both parse. Non-tcp specs are ignored."""
    reverses = {}
    for line in (output or "").splitlines():
        parts = line.split()
        if parts and parts[0] == "(reverse)":
            parts = parts[1:]
        if (
            len(parts) == 2
            and parts[0].startswith("tcp:")
            and parts[0][4:].isdigit()
        ):
            reverses[int(parts[0][4:])] = parts[1]
    return reverses


def _reverses(serial: str) -> dict[int, str]:
    return _parse_reverses(
        _adb("reverse", "--list", serial=serial).stdout or ""
    )


def _sms_ports() -> dict[str, int]:
    """env -> keeper host port for every registered ``blue-sms-client``
    role — re-listed on every reconcile so keeper reallocations and
    newly registered envs can't strand the binding. Resolve-only:
    inspecting never registers a record. ``shared``-env records are
    leftovers from the retired shared client and never count."""
    out = docker._pk("list") or ""
    ports: dict[str, int] = {}
    for line in out.splitlines():
        svc, _, rest = line.partition("\t")
        group, _, env_role = svc.partition("/")
        env, _, role = env_role.partition("/")
        if (
            group != docker.GROUP
            or env == SHARED_ENV
            or role != smsclient.KEEPER_ROLE
        ):
            continue
        m = re.search(r"port\s+(\d+)", rest)
        if m:
            ports[env] = int(m.group(1))
    return ports


def _select_env(
    ports: dict[str, int], configured: str = ""
) -> tuple[str | None, int | None]:
    """(env, host port) the phone's reverse binds. The ``env:`` pin
    wins — a pin naming an env with no keeper record yet binds nothing
    (a note, not an error: the env may register on a later poll);
    unpinned, the sole registered env is picked and several envs is an
    operator error (pin ``env`` in android.yaml)."""
    if configured:
        return configured, ports.get(configured)
    if len(ports) == 1:
        return next(iter(ports.items()))
    if len(ports) > 1:
        raise BsecError(
            "multiple envs registered a "
            f"{docker.GROUP}/*/{smsclient.KEEPER_ROLE} port: "
            + ", ".join(sorted(ports))
            + f" — pin one as env in {_config_file()}"
        )
    return None, None


def _ensure_reverse(serial: str, phone_port: int, host_port: int) -> bool:
    """True when the reverse had to be (re)issued — already correct is
    a no-op, a reverse for tcp:<phone_port> pointing at another host
    port is replaced."""
    target = f"tcp:{host_port}"
    reverses = _reverses(serial)
    if reverses.get(phone_port) == target:
        return False
    if phone_port in reverses:
        _adb("reverse", "--remove", f"tcp:{phone_port}", serial=serial)
    _adb("reverse", f"tcp:{phone_port}", target, serial=serial)
    return True


def _remove_reverses(ports) -> list[str]:
    """Drop tcp:P for every known device-side port from every online
    device that carries it — covers a re-enumerated serial the
    configured pin no longer names."""
    if not shutil.which("adb"):
        return []
    removed = []
    for serial, state in _parse_devices(
        _adb("devices", check=False).stdout or ""
    ):
        if state != "device":
            continue
        try:
            for port in ports:
                if port in _reverses(serial):
                    _adb(
                        "reverse", "--remove", f"tcp:{port}",
                        serial=serial, check=False,
                    )
                    removed.append(f"{serial}:tcp:{port}")
        except BsecError:
            continue
    return removed


# -- supervisor ------------------------------------------------------------------


def _read_state() -> dict | None:
    try:
        return json.loads(_statefile().read_text())
    except (OSError, ValueError):
        return None


def _write_state(state: dict) -> None:
    # Per-process tmp name: `up` reconciles inline while the spawned
    # supervisor does its own — a shared .tmp raced the child dead.
    target = _statefile()
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(target)


def _reconcile() -> dict:
    """One poll cycle — re-list the env smsclient ports, pick the
    serving env, resolve the device and re-issue the reverse when the
    target is online but the binding has drifted; the outcome is
    recorded for `status`. Never raises: adb hiccups get noted and the
    next tick retries."""
    state = {
        "ts": time.time(),
        "ports": {},
        "serial": None,
        "device": False,
        "reverse": False,
        "env": None,
        "host_port": None,
        "phone_port": _phone_port(),
        "last_seen": (_read_state() or {}).get("last_seen"),
        "note": "",
    }
    try:
        ports = _sms_ports()
        state["ports"] = ports
        env, host_port = _select_env(ports, _configured_env())
        state["env"] = env
        state["host_port"] = host_port
        devices = _list_devices()
        serial = _resolve_serial(devices, _configured_serial())
        state["serial"] = serial
        online = dict(devices).get(serial or "") == "device"
        if serial and online and host_port:
            state["device"] = True
            state["last_seen"] = state["ts"]
            _ensure_reverse(serial, state["phone_port"], host_port)
            state["reverse"] = True
        elif serial and online:
            state["device"] = True
            state["last_seen"] = state["ts"]
            state["note"] = (
                f"env {env} has no {smsclient.KEEPER_ROLE} keeper port"
                if env
                else "no sms-client ports registered"
            )
        elif serial:
            state["note"] = f"waiting for {serial}"
        else:
            state["note"] = "no device attached"
    except (BsecError, OSError) as e:
        state["note"] = str(e)
    try:
        _write_state(state)
    except OSError:
        pass  # a state-write hiccup must never kill the loop
    return state


def supervise(poll: float | None = None) -> None:
    """The detached loop `up` spawns — also runnable in the foreground
    via the hidden `bsec android run` for debugging. ``poll`` overrides
    the cadence outright; unset, ``_poll_interval`` is re-resolved each
    tick so a yaml edit takes effect without a restart."""
    _config_dir().mkdir(parents=True, exist_ok=True)
    _pidfile().write_text(f"{os.getpid()}\n")
    try:
        while True:
            _reconcile()
            time.sleep(
                poll if poll is not None else _poll_interval()[0]
            )
    finally:
        try:
            if _pidfile().read_text().strip() == str(os.getpid()):
                _pidfile().unlink()
        except OSError:
            pass


def _supervisor_pid() -> int | None:
    """The live supervisor's pid — None when absent or the pidfile is
    stale (crash, reboot)."""
    try:
        pid = int(_pidfile().read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass  # alive but owned by another user
    return pid


def _parse_ps(output: str) -> list[tuple[int, str]]:
    """``ps -eo pid=,user=,args=`` -> [(pid, user)] for every
    ``bsec android run`` on the machine — any user, any env. The
    args suffix match covers the spawn form
    ``python -m bsec android run`` and keeps commands merely
    mentioning the string (this `status` call, an
    ``adb fork-server``) out."""
    procs = []
    for line in (output or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        pid, user, args = parts
        if not args.rstrip().endswith("bsec android run"):
            continue
        try:
            procs.append((int(pid), user))
        except ValueError:
            pass
    return procs


def _supervisor_procs() -> list[tuple[int, str]]:
    """Every ``bsec android run`` supervisor on the machine — the
    pidfile only ever names the calling user's, so strays (other
    users' supervisors, or a same-user orphan whose pidfile a second
    spawn overwrote) need a ps scan."""
    return _parse_ps(
        sh(["ps", "-eo", "pid=,user=,args="]).stdout or ""
    )


def _warn_strays(extras: list[tuple[int, str]]) -> None:
    if extras:
        warn(
            "strays: "
            + ", ".join(f"pid {p} ({u})" for p, u in extras)
            + " — competing supervisors race the phone's reverse; "
            "keep one, kill the rest"
        )


def _spawn() -> int:
    log = _logfile()
    log.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    root = str(_repo_root())
    env["PYTHONPATH"] = root + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    with open(log, "ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "bsec", "android", "run"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
            env=env,
        )
    deadline = time.monotonic() + 5
    while proc.poll() is None and not _pidfile().exists():
        if time.monotonic() >= deadline:
            proc.kill()
            raise BsecError(
                f"supervisor did not write {_pidfile()} — see {log}"
            )
        time.sleep(0.1)
    if proc.poll() is not None:
        raise BsecError(
            f"supervisor exited on spawn (rc {proc.returncode}) — see {log}"
        )
    return proc.pid


def ensure_supervisor() -> int:
    """The `smsclient up` reconcile hook — spawn the loop unless one is
    already running. Returns the supervisor pid."""
    _require_adb()
    pid = _supervisor_pid()
    if pid:
        return pid
    return _spawn()


def _stop_supervisor() -> bool:
    pid = _supervisor_pid()
    if not pid:
        _pidfile().unlink(missing_ok=True)
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            break
        time.sleep(0.1)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    _pidfile().unlink(missing_ok=True)
    _statefile().unlink(missing_ok=True)
    return True


# -- commands --------------------------------------------------------------------


def cmd_up() -> None:
    """Ensure the reverse now + the detached supervisor that keeps it."""
    _require_adb()
    _seed_config()
    pid = _supervisor_pid()
    if not pid:
        pid = _spawn()
        try:
            _warn_strays(
                [(p, u) for p, u in _supervisor_procs() if p != pid]
            )
        except BsecError:
            pass  # a ps hiccup must never block the spawn report
    state = _reconcile()
    poll, source = _poll_interval()
    ok(
        f"supervisor running (pid {pid}, poll {poll:g}s [{source}], "
        f"log {_logfile()})"
    )
    if state["reverse"]:
        ok(
            f"phone :{state['phone_port']} → {state['env']} "
            f"(host {state['host_port']}) on {state['serial']}"
        )
    else:
        warn(state["note"] or "reverse pending")
    say(
        f"phone app settings: host 127.0.0.1  "
        f"port {state['phone_port']}"
    )


def cmd_down() -> None:
    """Stop the supervisor and remove every sms reverse it owned."""
    if _stop_supervisor():
        ok("supervisor stopped")
    else:
        say("supervisor was not running")
    ports = {_phone_port()}
    try:
        ports |= set(_sms_ports().values())
    except BsecError:
        pass
    state = _read_state() or {}
    if state.get("phone_port"):
        ports.add(state["phone_port"])
    ports |= set((state.get("ports") or {}).values())
    removed = _remove_reverses(ports)
    if removed:
        ok(f"reverses removed on {', '.join(removed)}")
    elif shutil.which("adb"):
        say("no sms reverses present")


def cmd_status() -> None:
    """Supervisor, device, binding + the phone app settings."""
    pid = _supervisor_pid()
    say(f"adb:        {shutil.which('adb') or 'missing'}")
    poll, poll_src = _poll_interval()
    say(f"supervisor: {f'running (pid {pid})' if pid else 'down'}"
        f" — poll {poll:g}s ({poll_src})")
    try:
        procs = _supervisor_procs()
    except BsecError:
        procs = []  # status stays report-only on a ps failure
    if len(procs) > 1:
        _warn_strays([(p, u) for p, u in procs if p != pid])
    try:
        ports = _sms_ports()
        say(
            "sms ports:  "
            + ", ".join(
                f"{env}:{p} (keeper {env}/{smsclient.KEEPER_ROLE})"
                for env, p in sorted(ports.items())
            )
            if ports
            else "sms ports:  none registered"
        )
    except BsecError as e:
        say(f"sms ports:  unresolved ({e})")
    configured = _configured_serial()
    pinned_env = _configured_env()
    state = _read_state() or {}
    serial = state.get("serial") or configured
    if configured:
        say(f"target:     {configured} (pinned in {_config_file()})")
    elif serial:
        say(f"target:     {serial} (auto)")
    else:
        say("target:     none yet (auto — first online device wins)")
    env = state.get("env") or pinned_env
    if env:
        host = state.get("host_port")
        say(
            f"serving:    {env}"
            + (" (pinned)" if pinned_env else " (auto)")
            + (f" — host port {host}" if host else " — no keeper port")
        )
    if state:
        seen = (
            time.strftime("%H:%M:%S", time.localtime(state["last_seen"]))
            if state.get("last_seen")
            else "never"
        )
        say(f"device:     {'online' if state.get('device') else 'absent'}"
            f" (last seen {seen})")
        phone_port = state.get("phone_port") or _phone_port()
        binding = f"phone :{phone_port}"
        if state.get("reverse"):
            binding += f" → {state.get('env')} (host {state.get('host_port')})"
        else:
            binding += " — no reverse"
        say(
            f"binding:    {binding}"
            + (f" — {state['note']}" if state.get("note") else "")
        )
    elif pid:
        say("device:     no observation yet")
    say(
        f"phone app:  host 127.0.0.1  "
        f"port {(state.get('phone_port') or _phone_port())}"
    )


def cmd_devices() -> None:
    """`adb devices` annotated with the target — the debug aid for
    picking a ``device_serial``."""
    _require_adb()
    devices = _list_devices()
    if not devices:
        say("no devices attached")
        return
    configured = _configured_serial()
    note = ""
    try:
        target = _resolve_serial(devices, configured)
    except BsecError as e:
        target, note = None, str(e)
    for serial, state in devices:
        mark = "  <- target" if serial == target else ""
        say(f"{serial}\t{state}{mark}")
    if configured:
        say(f"(pinned: {configured} in {_config_file()})")
    elif note:
        warn(note)
