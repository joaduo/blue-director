#!/usr/bin/env python3
"""Blue SMS Client — the server-side SMS leg of Blue Director.

Two transports meet here:

- **The Blue SMS Android gateway app** connects over TCP (one socket,
  newline-delimited JSON, UTF-8 — see blue-sms/README.md). It is a dumb
  SMS↔socket pipe: raw payloads move untouched, all policy lives here.
- **The director event bus** (`WS /events`, contract in
  `docs/reference/event-bus.md`): the client hellos as
  `client: "sms-client"`, submits prompts as bus `prompt` messages on
  the same socket, and watches `agent_message`/`turn_end` to decide
  what crosses the air.

Inbound:  sms_in → codec → client gate (`outbound_senders` — the only
          auth list) → optional `__hdr` control header → bus `prompt`
          on the tracked conversation. `inbound_senders` is
          observe-only: matching SMS reach the log, never the agent.
          The app allowlist we push is the union of both lists.
Outbound: a turn in the tracked conversation sends its last non-quiet
          `agent_message` at `turn_end` (or every non-quiet one when the
          phone asked `v=all`). Automated turns cross only when the
          agent marked the message `__IMPORTANT__`; `quiet` never
          crosses. Music-mode bus events go out as header-only
          `__hdr mus=…` SMS. When no app is connected, outbound frames
          queue in memory and drain on the next connect. Every `sms_out`
          carries a unique `id`; the app's `ack` frames report the
          retrying/sent/failed lifecycle per id — a final failure on
          reporting traffic becomes one automated `system_note` on the
          tracked conversation (replies to such a note send
          non-reporting, so a failed one can never loop).

Session: outbound traffic is bound to a mono-session — one phone holds
          it at a time. Any outbound-allowed sender opens it (or takes
          it, handing off from the previous phone, which inherits the
          tracked conversation and the pending replies); a `sms_session`
          bus event (the secretary's `sms_session_end` tool), an inbound
          `ses=off` header from the holder, or `session_idle_s` without
          inbound SMS closes it — silently, no goodbye SMS.

With no `director.url` configured there is no bus leg — the client
falls back to its bootstrap behaviour: log every inbound SMS and echo
back the ones whose sender matches `outbound_senders`.

Usage: client.py [--config PATH] (default /etc/blue-sms/config.yaml).
"""

import base64
import fnmatch
import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from pathlib import Path

import yaml

LOG = logging.getLogger("blue-sms-client")

DEFAULT_CONFIG_PATH = "/etc/blue-sms/config.yaml"

#: Launcher-injected wiring (``bsec smsclient up --env`` / the bdirector
#: window) — resolved from Port Keeper, never written to the config
#: file. They override the matching config keys when set, so a manual
#: ``director:`` block still works for bootstrap runs.
DIRECTOR_URL_ENV = "BLUE_SMS_DIRECTOR_URL"
DIRECTOR_TOKEN_ENV = "PKEEPER_TOKEN_BLUE_DIRECTOR"
CONFIG_POLL_S = 2.0
MAX_LINE_BYTES = 256 * 1024

BUS_CLIENT_KIND = "sms-client"
DEFAULT_CLIENT_ID = "sms-client"
BUS_BACKOFF_INIT_S = 1.0
BUS_BACKOFF_MAX_S = 30.0
BUS_OUTBOX_MAX = 64
PENDING_OUT_MAX = 100
TURN_BUFFER_MAX = 64
SENDER_MAP_MAX = 256
#: Correlated outbound deliveries awaiting a terminal `ack` status.
PENDING_DELIVERY_MAX = 256
#: turn_ids minted for SMS-delivery-failure `system_note`s — replies
#: to them must not report again (loop guard).
REPORT_TURNS_MAX = 256
#: Chars of an outbound SMS kept for the failure report's preview.
DELIVERY_PREVIEW_CHARS = 160

#: Request-line methods that mark a connection as an HTTP probe, not
#: the app's JSON-lines stream (an app frame always opens with `{`,
#: so the protocols never collide).
HTTP_METHODS = frozenset({b"GET", b"HEAD", b"POST", b"PUT", b"DELETE",
                          b"OPTIONS", b"PATCH"})
#: Seconds `serve_client` waits for a connection's first bytes before
#: defaulting to the app protocol. Probes write their request line
#: immediately on connect (loopback — single-digit ms), so a short
#: window is a wide margin; an app that instead waits for the config
#: push pays it once per connect.
FIRST_BYTES_S = 0.5

#: Default idle timeout of the SMS session — no inbound SMS from the
#: session phone for this long closes it (config: `session_idle_s`).
SESSION_IDLE_DEFAULT_S = 2 * 60 * 60
#: How often the sweeper thread checks the session's last activity.
SESSION_SWEEP_S = 30.0

#: Marker of the control header (docs: blue-sms/README.md "Control
#: header"): a single first line `__hdr k=v k=v` of space-separated
#: fields, stripped before the payload reaches the agent or the user.
HDR_PREFIX = "__hdr"
#: Channel marker the agent writes to push a message across the air
#: even though nobody asked (the SMS twin of speaking up
#: unannounced). Never part of the readable text — stripped on send.
IMPORTANT_TOKEN = "__IMPORTANT__"


# ---------------------------------------------------------------- codec seam


class Codec:
    """Translator between on-air payload bytes and cleartext.

    Selected and parameterized by the `codec` config dict. Stacked codecs
    (compression, crypto/HMAC) plug in here later — config change, not a
    protocol change.
    """

    def encode(self, clear: bytes) -> bytes:
        raise NotImplementedError

    def decode(self, payload: bytes) -> bytes:
        raise NotImplementedError


class IdentityCodec(Codec):
    def encode(self, clear: bytes) -> bytes:
        return clear

    def decode(self, payload: bytes) -> bytes:
        return payload


def build_codec(cfg: dict) -> Codec:
    kind = (cfg or {}).get("type", "identity")
    if kind == "identity":
        return IdentityCodec()
    raise ValueError(f"unknown codec type: {kind!r}")


# ---------------------------------------------------------------- control header


def parse_header(text: str) -> "tuple[dict, str]":
    """Split a message into `(header fields, body)`.

    The header is an optional first line `__hdr k=v k=v` —
    space-separated `key=value` fields, no JSON, human-legible on the
    phone's raw SMS view. `({}, text)` when there is none. A header-only
    message returns an empty body.
    """
    if not text.startswith(HDR_PREFIX):
        return {}, text
    rest = text[len(HDR_PREFIX):]
    if rest and not rest.startswith((" ", "\n", "\r")):
        return {}, text
    line, _, body = text.partition("\n")
    fields = {}
    for tok in line[len(HDR_PREFIX):].split():
        key, sep, value = tok.partition("=")
        if sep and key:
            fields[key] = value
    return fields, body


def format_header(fields: dict) -> str:
    """The `__hdr` line for a fields dict (insertion order kept)."""
    return HDR_PREFIX + "".join(f" {k}={v}" for k, v in fields.items())


def split_important(text: str) -> "tuple[str, bool]":
    """`(body, marked)` — a leading `__IMPORTANT__` token stripped."""
    if text.startswith(IMPORTANT_TOKEN):
        rest = text[len(IMPORTANT_TOKEN):]
        if not rest or rest[0].isspace():
            return rest.strip(), True
    return text, False


# ---------------------------------------------------------------- config


class Config:
    """YAML config with mtime hot-reload."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._mtime = None
        self._lock = threading.Lock()
        self._data = {}
        self.reload()

    def reload(self) -> bool:
        raw = yaml.safe_load(self.path.read_text()) or {}
        with self._lock:
            self._data = raw
            self._mtime = self.path.stat().st_mtime
        return True

    def poll(self) -> bool:
        """Reload if the file changed since last load."""
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return False
        if mtime != self._mtime:
            LOG.info("config %s changed, reloading", self.path)
            return self.reload()
        return False

    def _get(self, key, default):
        with self._lock:
            return self._data.get(key, default)

    @property
    def listen_port(self) -> int:
        return int(self._get("listen_port", 8791))

    @property
    def inbound_senders(self) -> list:
        return list(self._get("inbound_senders", ["*"]) or [])

    @property
    def outbound_senders(self) -> list:
        return list(self._get("outbound_senders", []) or [])

    @property
    def app_allowlist(self) -> list:
        """The sender list pushed to the app as `config {allowlist}` —
        the union of `inbound_senders` (observe-only) and
        `outbound_senders` (clients), deduplicated in order. A client
        number must always reach us even when not inbound-listed."""
        seen, out = set(), []
        for pat in self.inbound_senders + self.outbound_senders:
            if pat not in seen:
                seen.add(pat)
                out.append(pat)
        return out

    @property
    def sim_routes(self) -> dict:
        """sim → env map; empty = annotate only, no routing. Keys are
        normalized to str so YAML `1:` and `"1"` both match."""
        return {str(k): v for k, v
                in dict(self._get("sim_routes", {}) or {}).items()}

    @property
    def codec(self) -> Codec:
        return build_codec(self._get("codec", {"type": "identity"}))

    @property
    def session_idle_s(self) -> float:
        """Seconds of inbound silence before the SMS session closes;
        0 disables the idle timeout."""
        return float(self._get("session_idle_s", SESSION_IDLE_DEFAULT_S))

    @property
    def director(self) -> dict:
        """The `director:` block — url/token/user/password/client_id —
        with the launcher's env vars overlaid (they win when set:
        BLUE_SMS_DIRECTOR_URL, PKEEPER_TOKEN_BLUE_DIRECTOR)."""
        d = dict(self._get("director", {}) or {})
        url = os.environ.get(DIRECTOR_URL_ENV, "").strip()
        if url:
            d["url"] = url
        token = os.environ.get(DIRECTOR_TOKEN_ENV, "").strip()
        if token:
            d["token"] = token
        return d

    @property
    def director_url(self) -> str:
        return str(self.director.get("url") or "").strip()

    @property
    def client_id(self) -> str:
        return str(self.director.get("client_id") or DEFAULT_CLIENT_ID)


def glob_match(patterns: list, value: str) -> bool:
    return any(fnmatch.fnmatchcase(value, pat) for pat in patterns)


# ---------------------------------------------------------------- app socket


class AppConn:
    """One connected Blue SMS Android gateway app."""

    def __init__(self, sock: socket.socket, addr):
        self.sock = sock
        self.addr = addr
        self._wlock = threading.Lock()
        self.alive = True

    def send(self, obj: dict) -> bool:
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with self._wlock:
                self.sock.sendall(line)
            return True
        except OSError:
            self.alive = False
            return False

    def close(self):
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------- director bus


class BusClient:
    """The `/events` WebSocket — transport only.

    Connects, consumes the `hello_ack` snapshot, sends the `hello` the
    service builds, forwards live events to `service.on_bus_event` and
    carries outbound sends (`prompt`, `focus`). Reconnects with
    exponential backoff; sends made while down queue in a bounded
    outbox that drains after the next hello.
    """

    def __init__(self, service: "SmsClient"):
        self.service = service
        self._ws = None
        self._ready = False          # hello sent — sends go on the wire
        self._outbox = deque()
        self._lock = threading.Lock()
        self._kick = threading.Event()   # force reconnect (config change)
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="bus", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        self.kick()

    def kick(self):
        """Drop the current connection so the loop reconnects (reads
        fresh config) immediately."""
        self._kick.set()
        with self._lock:
            ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._ready

    def send(self, obj: dict) -> bool:
        """True when it went on the wire; else it queues for the next
        connect (bounded — oldest dropped)."""
        with self._lock:
            if self._ready and self._ws is not None:
                try:
                    self._ws.send(json.dumps(obj, separators=(",", ":")))
                    return True
                except Exception:
                    self._ready = False
            if len(self._outbox) >= BUS_OUTBOX_MAX:
                self._outbox.popleft()
                LOG.warning("bus outbox full — dropped oldest message")
            self._outbox.append(obj)
            return False

    def _ws_url(self) -> str:
        base = self.service.config.director_url.rstrip("/")
        if base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        elif base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        return base + "/events"

    def _ws_headers(self) -> list:
        d = self.service.config.director
        token = str(d.get("token") or "")
        if token:
            return [f"Authorization: Bearer {token}"]
        user = str(d.get("user") or "")
        if user:
            cred = base64.b64encode(
                f"{user}:{d.get('password') or ''}".encode()
            ).decode()
            return [f"Authorization: Basic {cred}"]
        return []

    def _run(self):
        import websocket  # websocket-client — only needed on the bus path

        backoff = BUS_BACKOFF_INIT_S
        while not self._stop.is_set():
            if not self.service.config.director_url:
                self._stop.wait(CONFIG_POLL_S)
                continue
            try:
                self._connect_once(websocket)
                backoff = BUS_BACKOFF_INIT_S
            except Exception as e:
                LOG.warning("bus link down (%s) — retrying in %.0fs",
                            e, backoff)
            self._detach()
            self.service.on_bus_disconnected()
            self._stop.wait(backoff)
            backoff = min(backoff * 2, BUS_BACKOFF_MAX_S)

    def _detach(self):
        with self._lock:
            self._ready = False
            self._ws = None

    def _connect_once(self, websocket):
        ws = websocket.create_connection(
            self._ws_url(),
            timeout=15,
            header=self._ws_headers(),
            ping_interval=20,
            ping_timeout=10,
        )
        self._kick.clear()
        try:
            # The snapshot is always first; anything else is a protocol
            # violation worth reconnecting over.
            first = json.loads(ws.recv())
            if first.get("type") != "hello_ack":
                raise RuntimeError(f"expected hello_ack, got {first!r}")
            # Handshake done — blocking reads from here; liveness is the
            # WS pinger's job (ping_interval/ping_timeout above).
            ws.settimeout(None)
            self.service.on_bus_hello(first)
            hello = {
                "type": "hello",
                "client": BUS_CLIENT_KIND,
                "client_id": self.service.config.client_id,
            }
            pin = self.service.pinned_ref
            if pin:
                hello["focus"] = {"conversation": pin}
            with self._lock:
                self._ws = ws
                self._ready = True
                ws.send(json.dumps(hello, separators=(",", ":")))
                while self._outbox:
                    ws.send(
                        json.dumps(self._outbox[0], separators=(",", ":"))
                    )
                    self._outbox.popleft()
            LOG.info("bus connected: %s as %s",
                     self._ws_url(), hello["client_id"])
            while not self._stop.is_set() and not self._kick.is_set():
                raw = ws.recv()
                if not raw:
                    raise ConnectionError("socket closed")
                try:
                    ev = json.loads(raw)
                except ValueError:
                    LOG.warning("bad JSON from bus — ignored")
                    continue
                self.service.on_bus_event(ev)
        finally:
            try:
                ws.close()
            except Exception:
                pass


# ---------------------------------------------------------------- the service


class SmsClient:
    """The SMS client: owns the app socket, the bus link, conversation
    tracking and the crossing policy.

    Threading: app connections each run a reader thread, the bus runs
    its own, the config watcher a third — all state mutations go
    through ``self._lock``.
    """

    def __init__(self, config: Config, bus=None):
        self.config = config
        self.bus = bus if bus is not None else BusClient(self)
        self._apps = []
        self._lock = threading.RLock()
        # -- conversation tracking (bus side)
        self._server_ref = None     # server-current conversation
        self._pinned_ref = None     # decoupled pin (`mode=dec` / `ref=`)
        # turn_id -> {"ref", "source_kind", "msgs": [(n, text, quiet, important)]}
        self._turns = OrderedDict()
        # turn_id -> SMS sender that prompted it (replies route back)
        self._turn_senders = OrderedDict()
        # -- phone side state
        # sender -> {"sim": <last seen>, "verbosity": "last"|"all"}
        self._senders = {}
        # The mono-session {"number", "last_activity"} — one phone holds
        # it at a time; a new outbound-allowed sender takes it (handoff),
        # a `sms_session` bus event, the holder's `ses=off` header or the
        # idle sweeper ends it. None = no SMS session: nothing crosses
        # the air.
        self._session = None
        self._pending_out = deque()  # sms_out frames while no app is up
        # outbound id -> {"to", "text_preview", "sim", "created_at",
        # "notify_on_failure"} — lives until the send's terminal status.
        self._pending_deliveries = OrderedDict()
        # turn_ids minted for delivery-failure system notes (ordered
        # set) — a secretary reply to one must never report again.
        self._report_turns = OrderedDict()
        self.ready = threading.Event()  # set once the app socket listens

    # -- computed state ---------------------------------------------------

    @property
    def pinned_ref(self):
        with self._lock:
            return self._pinned_ref

    def tracked_ref(self):
        """The conversation mirrored onto SMS: the pin when decoupled,
        else the server-current one."""
        with self._lock:
            return self._pinned_ref or self._server_ref

    def bus_enabled(self) -> bool:
        return bool(self.config.director_url)

    # -- the SMS session ---------------------------------------------------

    def _session_number(self) -> "str | None":
        """The phone holding the live session — destination of
        notifications and of turns nobody prompted over SMS."""
        with self._lock:
            return self._session["number"] if self._session else None

    def _open_session(self, number: str):
        """The mono-session moves to `number`: a fresh open, an activity
        touch when `number` already holds it, or a handoff from the
        previous phone — the new holder inherits the tracked
        conversation/pin (singular state, nothing to move) and the
        pending replies of SMS-prompted turns."""
        with self._lock:
            sess = self._session
            if sess is not None and sess["number"] == number:
                sess["last_activity"] = time.monotonic()
                return
            if sess is not None:
                for tid, s in list(self._turn_senders.items()):
                    if s == sess["number"]:
                        self._turn_senders[tid] = number
                LOG.info("sms session handoff: %r -> %r",
                         sess["number"], number)
            else:
                LOG.info("sms session opened for %r", number)
            self._session = {
                "number": number,
                "last_activity": time.monotonic(),
            }

    def _close_session(self, reason: str):
        """End the mono-session: the phone stops receiving replies and
        notifications, and the session's pin is released (the client is
        coupled again). Silent — no courtesy SMS."""
        with self._lock:
            sess = self._session
            if sess is None:
                return
            self._session = None
            number = sess["number"]
            # Turns the closed phone prompted lose their reply
            # destination — it stopped receiving.
            for tid, s in list(self._turn_senders.items()):
                if s == number:
                    del self._turn_senders[tid]
        LOG.info("sms session closed for %r (%s)", number, reason)
        if self.pinned_ref is not None:
            self._pin(None)

    def _sweep_sessions(self):
        """Idle-timeout check: the session ends once its phone has sent
        nothing for `session_idle_s` — any inbound SMS from it resets
        the clock. The watcher thread calls this; tests may too."""
        with self._lock:
            sess = self._session
            idle_s = self.config.session_idle_s
            expired = (
                sess is not None
                and idle_s > 0
                and time.monotonic() - sess["last_activity"] > idle_s
            )
        if expired:
            self._close_session("idle timeout")

    # -- app-facing sends -------------------------------------------------

    def push_config(self, app: AppConn):
        app.send({"type": "config", "allowlist": self.config.app_allowlist})

    def broadcast_config(self):
        with self._lock:
            apps = list(self._apps)
        for a in apps:
            if not a.send({"type": "config",
                           "allowlist": self.config.app_allowlist}):
                self._drop(a)

    def _drop(self, app: AppConn):
        app.close()
        with self._lock:
            if app in self._apps:
                self._apps.remove(app)

    def _new_outbound_id(self) -> str:
        return "out" + uuid.uuid4().hex[:10]

    def _sms_out_frame(self, dest: str, body: str, sim=None) -> dict:
        """The wire frame for one outbound SMS — every one carries a
        unique `id` the app echoes back on its `ack` status frames."""
        frame = {
            "type": "sms_out",
            "id": self._new_outbound_id(),
            "to": dest,
            "payload_b64": base64.b64encode(
                self.config.codec.encode(body.encode("utf-8"))
            ).decode("ascii"),
        }
        if sim is not None:
            frame["sim"] = sim  # reply leaves by the SIM it came in on
        return frame

    def _track_delivery(self, frame: dict, body: str,
                        notify_on_failure: bool):
        """Remember an outbound send until its terminal `ack` arrives —
        the id-correlated side of the delivery lifecycle."""
        with self._lock:
            self._pending_deliveries[frame["id"]] = {
                "to": frame["to"],
                "text_preview": body[:DELIVERY_PREVIEW_CHARS],
                "sim": frame.get("sim"),
                "created_at": time.monotonic(),
                "notify_on_failure": notify_on_failure,
            }
            self._pending_deliveries.move_to_end(frame["id"])
            while len(self._pending_deliveries) > PENDING_DELIVERY_MAX:
                evicted, _ = self._pending_deliveries.popitem(last=False)
                LOG.warning("delivery tracking full — evicted sms_out "
                            "%s; its ack resolves as unknown", evicted)

    def _send_sms(self, dest: str, text: str, fields: "dict | None" = None,
                  sim=None, notify_on_failure: bool = True) -> bool:
        """One outbound SMS: `__hdr` first line when `fields` has
        control data, then the text. Queued while no app is connected.
        `notify_on_failure=False` marks sends that must never raise a
        delivery-failure system note (replies to one)."""
        body = text
        if fields:
            body = format_header(fields) + ("\n" + text if text else "")
        if not body.strip():
            LOG.warning("sms_out to %r dropped: empty body", dest)
            return False
        if sim is None:
            sim = self._senders.get(dest, {}).get("sim")
        out = self._sms_out_frame(dest, body, sim)
        self._track_delivery(out, body, notify_on_failure)
        with self._lock:
            apps = [a for a in self._apps if a.alive]
            if apps:
                if not apps[0].send(out):
                    self._drop(apps[0])
                    self._pending_out.append(out)
                    LOG.warning("sms_out %s to %r: app send failed — "
                                "queued for the next connect",
                                out["id"], dest)
                    return False
                LOG.info("sms_out %s to %r: %r", out["id"], dest,
                         body[:80])
                return True
            if len(self._pending_out) >= PENDING_OUT_MAX:
                dropped = self._pending_out.popleft()
                LOG.warning("outbound queue full — dropped oldest "
                            "sms_out %s to %r", dropped["id"],
                            dropped["to"])
            self._pending_out.append(out)
            LOG.info("queued sms_out %s to %r (no app connected): %r",
                     out["id"], dest, body[:80])
            return False

    def _drain_pending(self, app: AppConn):
        with self._lock:
            queued = len(self._pending_out)
        if queued:
            LOG.info("draining %d queued sms_out frame(s)", queued)
        while True:
            with self._lock:
                if not self._pending_out or not app.alive:
                    return
                frame = self._pending_out[0]
            if not app.send(frame):
                self._drop(app)
                with self._lock:
                    left = len(self._pending_out)
                LOG.warning("drain aborted: app link lost — %d "
                            "sms_out frame(s) still queued", left)
                return
            with self._lock:
                if self._pending_out and self._pending_out[0] is frame:
                    self._pending_out.popleft()
                preview = self._pending_deliveries.get(
                    frame["id"], {}).get("text_preview")
            LOG.info("drained sms_out %s to %r: %r",
                     frame["id"], frame["to"], preview)

    # -- inbound path: SMS -> prompt ---------------------------------------

    def _sender_state(self, sender: str, sim=None) -> dict:
        with self._lock:
            st = self._senders.get(sender)
            if st is None:
                st = {"sim": None, "verbosity": "last"}
                self._senders[sender] = st
                while len(self._senders) > SENDER_MAP_MAX:
                    self._senders.pop(next(iter(self._senders)))
            if sim is not None:
                st["sim"] = sim
            return st

    def _pin(self, ref: "str | None"):
        """Coupled/decoupled: announce the focus over the bus and track
        it locally. ``None`` re-couples (leader rule: `current` names
        what we were showing — the server ignores us for leadership
        anyway, we are not a web/mobile follower)."""
        with self._lock:
            if ref == self._pinned_ref:
                return
            current = self._pinned_ref or self._server_ref
            self._pinned_ref = ref
        if ref:
            self.bus.send({"type": "focus", "conversation": ref})
            LOG.info("decoupled: pinned to %r", ref)
        else:
            self.bus.send({"type": "focus", "conversation": None,
                           "current": current})
            LOG.info("coupled: following server-current conversation")

    def _apply_fields(self, sender: str, fields: dict):
        """Header fields meant for the SMS client — the phone's own
        fields (e.g. `mus`) pass through untouched and are simply
        logged here; unknown keys are ignored for forward compat."""
        if not fields:
            return
        st = self._sender_state(sender)
        for key, value in fields.items():
            if key == "v":
                with self._lock:
                    st["verbosity"] = "all" if value == "all" else "last"
                LOG.info("%r verbosity -> %s", sender, st["verbosity"])
            elif key == "mode":
                if value in ("dec", "decoupled"):
                    self._pin(self._pinned_ref or self._server_ref)
                elif value in ("cpl", "coupled"):
                    self._pin(None)
                else:
                    LOG.warning("unknown mode=%r — ignored", value)
            elif key == "ref":
                self._pin(value or None)
            elif key == "mus":
                LOG.info("hdr mus=%r from %r (phone field — no local "
                         "action)", value, sender)
            elif key == "ses":
                if value == "off":
                    # The offline session-close path (e.g. a button in
                    # the phone's SMS view with no internet). Only the
                    # holder's own `ses=off` counts — anyone else has
                    # no session to end.
                    holder = self._session_number()
                    if holder == sender:
                        self._close_session("ses=off header")
                    else:
                        LOG.info("hdr ses=off from %r — not the session "
                                 "holder, ignored", sender)
                else:
                    LOG.warning("unknown ses=%r — ignored", value)
            else:
                LOG.info("hdr field %r=%r from %r — ignored",
                         key, value, sender)

    def on_sms_in(self, app: AppConn, msg: dict):
        sender = str(msg.get("from", ""))
        ts = msg.get("ts")
        sim = msg.get("sim")
        route = (
            self.config.sim_routes.get(str(sim)) if sim is not None else None
        )
        is_client = glob_match(self.config.outbound_senders, sender)
        if not is_client and not glob_match(
                self.config.inbound_senders, sender):
            LOG.info("sms_in ignored (in neither sender list): from=%r "
                     "ts=%s sim=%s", sender, ts, sim)
            return
        try:
            payload = base64.b64decode(msg.get("payload_b64", ""), validate=True)
        except (ValueError, TypeError):
            LOG.warning("sms_in with bad payload_b64 from %r — dropped", sender)
            return

        codec = self.config.codec
        try:
            clear = codec.decode(payload)
        except Exception:
            LOG.exception("codec.decode failed for sender %r", sender)
            return
        text = clear.decode("utf-8", errors="replace")

        fields, body = parse_header(text)
        LOG.info("sms_in from=%r ts=%s sim=%s route=%s hdr=%s payload=%r",
                 sender, ts, sim, route, fields or "-", body)

        # `inbound_senders` is observe-only — the SMS above is the whole
        # point. Only `outbound_senders` numbers are clients: theirs may
        # apply `__hdr`, hold the session, become prompts and get
        # replies. Everything below is client-only.
        if not is_client:
            LOG.info("sms_in from=%r observed only (not a client)",
                     sender)
            return
        with self._lock:
            self._sender_state(sender, sim)
            self._open_session(sender)
        self._apply_fields(sender, fields)

        body = body.strip()
        if not body:
            return  # header-only control message — nothing to forward

        if not self.bus_enabled():
            self._echo(app, sender, body, sim)
            return

        turn_id = "sms" + uuid.uuid4().hex[:5]
        ref = self.tracked_ref()
        with self._lock:
            self._turn_senders[turn_id] = sender
            while len(self._turn_senders) > SENDER_MAP_MAX:
                self._turn_senders.popitem(last=False)
            # Register now: a refused prompt closes with `turn_end
            # {error}` and no speech_assign ever ran — the entry is
            # what lets the error still reach the phone.
            if ref is not None:
                self._ensure_turn(turn_id, ref, "user")
        prompt = {"type": "prompt", "text": body, "turn_id": turn_id}
        if ref:
            prompt["conversation"] = ref
        if self.bus.send(prompt):
            LOG.info("prompt %s -> %r: %r", turn_id, ref, body[:80])
        else:
            LOG.info("prompt %s queued (bus down): %r", turn_id, body[:80])

    def _echo(self, app: AppConn, sender: str, text: str, sim):
        """No director configured — the bootstrap behaviour."""
        if not glob_match(self.config.outbound_senders, sender):
            LOG.info("no echo: %r not in outbound_senders", sender)
            return
        body = f"Echo: {text}"
        out = self._sms_out_frame(sender, body, sim)
        # Nobody to report to without a bus leg — logged only.
        self._track_delivery(out, body, notify_on_failure=False)
        if app.send(out):
            LOG.info("echoed sms_out %s to %r", out["id"], sender)
        else:
            self._drop(app)
            LOG.warning("echo sms_out %s to %r: app send failed — "
                        "dropped", out["id"], sender)

    # -- outbound path: bus -> SMS -----------------------------------------

    def on_bus_hello(self, ack: dict):
        """`hello_ack` — the authoritative snapshot on every (re)connect."""
        with self._lock:
            self._server_ref = ack.get("ref")
            # Turns still open in the tracked conversation are adopted
            # so their turn_end resolves cleanly; their messages while
            # we were down are lost anyway (live socket, no replay).
            self._turns.clear()
            ref = self.tracked_ref()
            for t in ack.get("open_turns") or []:
                if t.get("ref") == ref:
                    self._turns[t["turn_id"]] = {
                        "ref": ref,
                        "source_kind": t.get("source_kind"),
                        "msgs": [],
                    }
        LOG.info("bus hello_ack: ref=%r tracked=%r open_turns=%d",
                 self._server_ref, ref, len(self._turns))

    def on_bus_disconnected(self):
        with self._lock:
            self._turns.clear()
        LOG.info("bus disconnected")

    def on_bus_event(self, ev: dict):
        kind = ev.get("type")
        if kind == "conversation_changed":
            with self._lock:
                self._server_ref = ev.get("ref")
                LOG.info("server-current conversation -> %r (tracked %r)",
                         self._server_ref, self.tracked_ref())
        elif kind == "speech_assign":
            self._ensure_turn(ev.get("turn_id"), ev.get("ref"),
                              ev.get("source_kind"))
        elif kind == "agent_message":
            self._buffer_message(ev)
        elif kind == "turn_end":
            self._close_turn(ev)
        elif kind == "music_mode":
            # Phone-directed control: the agent entered or left music
            # mode — crosses as a header-only SMS (`mus=on|off`).
            action = ev.get("action")
            mus = "on" if action == "enter" else "off"
            self._notify(fields={"mus": mus})
            LOG.info("music_mode %s -> __hdr mus=%s", action, mus)
        elif kind == "sms_session":
            # Secretary tool (`sms_session_end`) -> bus: the user asked
            # to end the SMS session — voice or an online UI. Silent.
            if ev.get("action") == "end":
                if self._session is None:
                    LOG.info("sms_session end — no live SMS session")
                self._close_session("sms_session bus event")
        elif kind == "focus_refused":
            if ev.get("client_id") == self.config.client_id:
                LOG.warning("focus %r refused (%s) — back to coupled",
                            ev.get("conversation"), ev.get("reason"))
                with self._lock:
                    self._pinned_ref = None
        elif kind == "conversation_deleted":
            with self._lock:
                if ev.get("current"):
                    self._server_ref = ev["current"]
                gone = ev.get("ref")
            if gone and gone == self._pinned_ref:
                LOG.info("pinned conversation %r deleted — re-pinning to "
                         "server-current", gone)
                self._pin(ev.get("current"))

    def _ensure_turn(self, turn_id, ref, source_kind=None):
        """Register a turn in the tracked conversation so its close —
        even with no buffered messages (an error, a silent turn) —
        flushes correctly."""
        if not turn_id or not ref:
            return None
        with self._lock:
            if ref != self.tracked_ref():
                return None
            turn = self._turns.get(turn_id)
            if turn is None:
                turn = {"ref": ref, "source_kind": source_kind, "msgs": []}
                self._turns[turn_id] = turn
                self._turns.move_to_end(turn_id)
                while len(self._turns) > TURN_BUFFER_MAX:
                    self._turns.popitem(last=False)
            return turn

    def _buffer_message(self, ev: dict):
        ref = ev.get("ref")
        turn_id = ev.get("turn_id")
        with self._lock:
            turn = self._ensure_turn(turn_id, ref, ev.get("source_kind"))
            if turn is None:
                return
            if ev.get("source_kind"):
                turn["source_kind"] = ev["source_kind"]
            text, important = split_important(str(ev.get("text") or ""))
            turn["msgs"].append(
                (ev.get("n"), text, bool(ev.get("quiet")), important)
            )

    def _close_turn(self, ev: dict):
        turn_id = ev.get("turn_id")
        with self._lock:
            # A merged prompt's reply rides the batch turn: forward our
            # sender mapping so the reply reaches the SMS user who asked.
            if ev.get("merged_into"):
                sender = self._turn_senders.pop(turn_id, None)
                if sender is not None:
                    self._turn_senders[ev["merged_into"]] = sender
                # A folded report turn keeps its flag on the batch.
                if self._report_turns.pop(turn_id, None) is not None:
                    self._report_turns[ev["merged_into"]] = True
                tracked = self._turns.pop(turn_id, None) is not None
                if sender is not None or tracked:
                    LOG.info("turn %s merged into %s — its reply "
                             "rides the batch turn",
                             turn_id, ev["merged_into"])
                return
            if ev.get("unqueued"):
                orphaned = (
                    self._turn_senders.pop(turn_id, None) is not None
                    or self._turns.pop(turn_id, None) is not None
                    or self._report_turns.pop(turn_id, None) is not None
                )
                if orphaned:
                    LOG.info("turn %s unqueued — reply dropped",
                             turn_id)
                return
            turn = self._turns.pop(turn_id, None)
            sender = self._turn_senders.pop(turn_id, None)
            report_turn = self._report_turns.pop(turn_id, None) is not None
            dest = sender or self._session_number()
            ref = self.tracked_ref()
        if turn is None:
            if sender is not None:
                LOG.info("turn %s ended untracked — reply to %r "
                         "dropped (tracked ref %r)",
                         turn_id, sender, ref)
            return
        if turn.get("ref") != ref:
            LOG.info("turn %s ended on %r while tracking %r — "
                     "reply to %r dropped",
                     turn_id, turn.get("ref"), ref, dest)
            return
        self._flush_turn(turn_id, turn, dest, error=ev.get("error"),
                         notify=not report_turn)

    def _flush_turn(self, turn_id: str, turn: dict, dest: "str | None",
                    error=None, notify: bool = True):
        """What of this turn crosses the air. User turns: non-quiet
        messages — the last one, or all of them under `v=all`.
        Automated turns: only `__IMPORTANT__`-marked ones. `notify`
        is False for a delivery-failure report turn — its replies are
        marked non-reporting so a failed one cannot loop a new
        system note."""
        if not dest:
            LOG.info("turn %s flush: no destination sender — dropped",
                     turn_id)
            return
        if not glob_match(self.config.outbound_senders, dest):
            LOG.info("turn %s flush: %r not in outbound_senders",
                     turn_id, dest)
            return
        msgs = [(n, text, quiet, imp)
                for n, text, quiet, imp in turn["msgs"] if not quiet]
        nonquiet = len(msgs)
        automation = turn.get("source_kind") == "automation"
        if automation:
            msgs = [m for m in msgs if m[3]]
        texts = [text.strip() for _n, text, _q, _i in msgs if text.strip()]
        if error and not texts:
            texts = [f"Error: {error}"]
        if not texts:
            if automation and nonquiet:
                reason = "automation with no __IMPORTANT__"
            elif turn["msgs"] and not nonquiet:
                reason = "all messages quiet"
            elif not turn["msgs"]:
                reason = "no agent messages"
            else:
                reason = "no non-empty text"
            LOG.info("turn %s flush: nothing to send to %r (%s)",
                     turn_id, dest, reason)
            return
        st = self._senders.get(dest, {})
        verbosity = st.get("verbosity") or "last"
        if verbosity != "all":
            texts = texts[-1:]
        LOG.info("turn %s flush: %d buffered msg(s) -> %d sms_out to "
                 "%r (source=%s v=%s%s)",
                 turn_id, len(turn["msgs"]), len(texts), dest,
                 turn.get("source_kind") or "-", verbosity,
                 "" if notify else " non-reporting")
        for text in texts:
            self._send_sms(dest, text, notify_on_failure=notify)

    def _notify(self, fields: dict):
        """A control-header SMS to the session phone (no body)."""
        dest = self._session_number()
        if not dest:
            LOG.info("notification %s — no live SMS session", fields)
            return
        if not glob_match(self.config.outbound_senders, dest):
            LOG.info("notification %s — %r not in outbound_senders",
                     fields, dest)
            return
        self._send_sms(dest, "", fields=fields)

    # -- delivery status: app `ack` frames ----------------------------------

    def _on_ack(self, msg: dict):
        """Delivery status from the app. A legacy `{to, ok}` ack (no
        `id`) keeps its plain log line; an id-correlated lifecycle is
        `retrying` per failed attempt, then `sent`/`failed` once — a
        final failure on reporting traffic becomes one automated
        `system_note` for the secretary."""
        oid = msg.get("id")
        if not oid:
            LOG.info("sms_out delivered: to=%r ok=%s",
                     msg.get("to"), msg.get("ok"))
            return
        state = msg.get("state") or (
            "sent" if msg.get("ok") else "failed")
        with self._lock:
            # `retrying` leaves the delivery pending; a terminal state
            # retires it. Unknown/evicted ids are a log line only.
            if state == "retrying":
                info = self._pending_deliveries.get(oid)
            else:
                info = self._pending_deliveries.pop(oid, None)
        to = msg.get("to") or (info or {}).get("to")
        if info is None:
            LOG.info("sms_out %s: %s status for unknown/evicted "
                     "delivery (to=%r)", oid, state, to)
            return
        if state == "retrying":
            LOG.info("sms_out %s to %r: attempt %s/%s failed (%s) — "
                     "retrying in %ss",
                     oid, to, msg.get("attempt"), msg.get("max_attempts"),
                     msg.get("error"), msg.get("retry_in_s"))
        elif state == "sent":
            LOG.info("sms_out %s to %r: sent on attempt %s/%s",
                     oid, to, msg.get("attempt"), msg.get("max_attempts"))
        elif state == "failed":
            code = msg.get("error_code")
            LOG.warning("sms_out %s to %r: failed after %s attempts "
                        "(%s%s)", oid, to, msg.get("attempt"),
                        msg.get("error"),
                        f" code={code}" if code is not None else "")
            if info.get("notify_on_failure"):
                self._report_delivery_failure(info, msg)
            else:
                LOG.info("sms_out %s: non-reporting send — no "
                         "delivery-failure note", oid)
        else:
            LOG.info("sms_out %s to %r: unknown delivery state %r",
                     oid, to, state)

    def _report_delivery_failure(self, info: dict, msg: dict):
        """The last configured attempt failed for normal SMS traffic:
        submit one automated `system_note` on the tracked conversation
        — never a user prompt; the secretary decides what to do. Its
        turn_id is remembered so a reply SMS to it sends with
        notify_on_failure=False (no report loops). With no director
        (echo mode) the failure stays a log line."""
        if not self.bus_enabled():
            return
        attempts = msg.get("max_attempts") or msg.get("attempt") or 1
        sim = f", sim={info['sim']}" if info.get("sim") is not None else ""
        note = (
            "[System note: SMS delivery failure — "
            f"to={info['to']}, attempts={attempts}, "
            f"error={msg.get('error') or 'unknown'}{sim}. "
            f"Message preview: {info['text_preview']}]"
        )
        turn_id = "smsr" + uuid.uuid4().hex[:5]
        ref = self.tracked_ref()
        frame = {"type": "system_note", "text": note, "turn_id": turn_id}
        if ref:
            frame["conversation"] = ref
        with self._lock:
            self._report_turns[turn_id] = True
            self._report_turns.move_to_end(turn_id)
            while len(self._report_turns) > REPORT_TURNS_MAX:
                self._report_turns.popitem(last=False)
        if self.bus.send(frame):
            LOG.info("delivery failure reported as %s: %r",
                     turn_id, note)
        else:
            LOG.info("delivery failure note %s queued (bus down)",
                     turn_id)

    # -- app socket plumbing ------------------------------------------------

    def handle(self, app: AppConn, msg: dict):
        kind = msg.get("type")
        if kind == "sms_in":
            self.on_sms_in(app, msg)
        elif kind == "ack":
            self._on_ack(msg)
        elif kind == "hello":
            LOG.info("app hello: %s", {k: v for k, v in msg.items() if k != "type"})
        elif kind == "ping":
            app.send({"type": "pong"})
        else:
            LOG.warning("unknown message type %r — ignored", kind)

    @staticmethod
    def _first_chunk(sock: socket.socket) -> "bytes | None":
        """The connection's first bytes — bounded wait, protocol sniff
        only. `None` on EOF/error before any data (peer gone — a bare
        port_open probe or a dead connect), b"" on timeout (connected
        but silent — could still be an app waiting on the config
        push), the bytes otherwise."""
        try:
            sock.settimeout(FIRST_BYTES_S)
            data = sock.recv(65536)
            return data if data else None
        except socket.timeout:
            return b""
        except OSError:
            return None
        finally:
            sock.settimeout(None)

    @staticmethod
    def _answer_probe(sock: socket.socket, req: bytes, addr):
        """The plain-HTTP side of the listener — launcher health
        probes only. `GET /health` is the readiness signal (bound +
        serving); other GETs 404, other methods 405. One response,
        then close; never registered as an app, never logged at INFO."""
        method, _, rest = req.partition(b" ")
        target, _, _ = rest.partition(b" ")
        if method != b"GET":
            status, body = b"405 Method Not Allowed", b""
        elif target == b"/health":
            status, body = b"200 OK", b'{"status":"ok"}'
        else:
            status, body = b"404 Not Found", b""
        LOG.debug("http probe %s %s from %s:%d -> %s",
                  method, target, *addr, status)
        resp = (
            b"HTTP/1.1 " + status + b"\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        try:
            sock.sendall(resp)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def serve_client(self, sock: socket.socket, addr):
        # First-bytes sniff: an HTTP request line is a launcher probe —
        # answer and close quietly. A peer that FINs/RSTs before
        # sending anything (a bare port_open probe, a dead connect) is
        # never an app either — close it without a trace. Anything
        # else is the app's JSON-lines stream, fed the already-read
        # bytes and handled as before.
        peeked = self._first_chunk(sock)
        if peeked and peeked.split(b" ", 1)[0] in HTTP_METHODS:
            self._answer_probe(sock, peeked, addr)
            return
        if peeked is None:
            try:
                sock.close()
            except OSError:
                pass
            return
        app = AppConn(sock, addr)
        with self._lock:
            self._apps.append(app)
        LOG.info("app connected from %s:%d", *addr)
        self.push_config(app)
        self._drain_pending(app)
        try:
            buf = b""
            while app.alive:
                data = peeked or sock.recv(65536)
                peeked = b""
                if not data:
                    break
                buf += data
                if len(buf) > MAX_LINE_BYTES:
                    LOG.warning("oversized frame from %s — disconnecting", addr)
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        LOG.warning("bad JSON from %s — ignored", addr)
                        continue
                    self.handle(app, msg)
        except OSError:
            pass
        finally:
            self._drop(app)
            with self._lock:
                left = len(self._pending_out)
            LOG.info("app disconnected: %s:%d%s", *addr,
                     f" — {left} sms_out still queued" if left else "")

    def run(self, port: int, bind: str = "0.0.0.0"):
        watcher = threading.Thread(target=self._watch_config, daemon=True)
        watcher.start()
        threading.Thread(
            target=self._watch_session, daemon=True, name="session-sweep"
        ).start()
        if self.bus_enabled():
            self.bus.start()
        else:
            LOG.info("no director.url configured — echo mode "
                     "(director bus disabled)")
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((bind, port))
        srv.listen(8)
        self.ready.set()
        LOG.info("listening on %s:%d", bind, port)
        try:
            while True:
                sock, addr = srv.accept()
                threading.Thread(
                    target=self.serve_client, args=(sock, addr), daemon=True
                ).start()
        finally:
            srv.close()

    def _watch_config(self):
        old = (self.config.app_allowlist, self.config.director)
        while True:
            time.sleep(CONFIG_POLL_S)
            if not self.config.poll():
                continue
            new = (self.config.app_allowlist, self.config.director)
            if new[0] != old[0]:
                self.broadcast_config()
            if new[1] != old[1]:
                LOG.info("director config changed — reconnecting bus")
                if self.bus_enabled():
                    self.bus.start()
                self.bus.kick()
            old = new

    def _watch_session(self):
        while True:
            time.sleep(SESSION_SWEEP_S)
            self._sweep_sessions()


# ---------------------------------------------------------------- main


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    config_path = argv[argv.index("--config") + 1] if "--config" in argv else (
        argv[0] if argv and not argv[0].startswith("-") else DEFAULT_CONFIG_PATH
    )
    # --port N wins over config `listen_port` — the launcher passes the
    # env's keeper port this way so the recorded command names the
    # listener it owns. --bind H narrows the listen address: the
    # container needs the 0.0.0.0 default (docker-proxy forwards to the
    # container IP); the bdirector host window passes --bind 127.0.0.1
    # so the port stays off the LAN — the phone reaches it via
    # `adb reverse`.
    port = None
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    bind = argv[argv.index("--bind") + 1] if "--bind" in argv else "0.0.0.0"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config(config_path)
    SmsClient(config).run(
        port if port is not None else config.listen_port, bind=bind
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
