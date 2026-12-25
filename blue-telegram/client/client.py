#!/usr/bin/env python3
"""Blue Telegram Client — the server-side Telegram leg of Blue Director.

One client **per environment** — a sibling of the env's blue-director,
not shared infra (the SMS client stays shared: one phone). Each env's
client holds its own bot token and talks to that env's director.

Two transports meet here:

- **The Telegram Bot API** (`python-telegram-bot`, long polling — no
  inbound port to publish). The bot receives text and voice/audio
  messages and sends replies. Each Telegram chat is a *device*, not a
  user — the system stays single-user, exactly like having several
  browsers or phones open.
- **The director event bus** (`WS /events`, contract in
  `docs/reference/event-bus.md`): every allowed chat gets its own
  WebSocket hellod as `client: "mobile"`, `client_id:
  "telegram-<chat_id>"` — a full bus follower with its own pinned
  focus, so per-chat conversation tracking (coupled/decoupled) rides
  the same machinery as web/mobile clients, and the secretary's
  `new_conversation`/`resume_conversation` tools isolate to the chat
  that asked (`focus_directive`).

Inbound:  text message → auth gate (`allowed_chats` — the only auth;
          Telegram already verified the sender) → bus `prompt` on the
          chat's tracked conversation. Voice/audio/video-note → the
          shared STT service (`POST /transcribe`) → the transcript
          becomes the prompt. `/…` commands manage the chat's own
          focus and settings.
Outbound: a turn in the chat's tracked conversation sends its
          non-quiet `agent_message`s — all of them as they land
          (`verbosity: all`, the default) or only the turn's last one
          at `turn_end` (`last`). Automated turns cross per the chat's
          `automation` setting (`important` = only `__IMPORTANT__`
          -marked messages, `all`, `none`). `quiet` never crosses. A
          chat's own prompts route their replies back to it even when
          it re-pins mid-turn.
Lifecycle: each chat's bus leg is explicit — `/off` drops it
          (nothing crosses; commands stay Telegram-local), `/on` or
          the next plain message/voice note rebuilds it, and
          `idle_timeout_s` of inbound silence drops it silently
          (`/timeout` sets it per chat, `0` = never — the SMS
          session model, per chat).

Wiring is **never config** — the launcher (`bsec telegram up --env` or
the bdirector window) resolves everything from Port Keeper and injects
it as environment variables (see `Wiring.from_env`): the bot token,
the env director's URL + access token, the shared STT service's URL +
access token. With no director URL there is no bus leg — the client
falls back to echoing every inbound text (and transcript) back.

Usage: client.py [--config PATH] (default /etc/blue-telegram/config.yaml).
The bot token comes from $TELEGRAM_BOT_TOKEN.
"""

import fnmatch
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import yaml

LOG = logging.getLogger("blue-telegram-client")

DEFAULT_CONFIG_PATH = "/etc/blue-telegram/config.yaml"
CONFIG_POLL_S = 2.0

# Environment wiring — injected by the launcher after resolving it
# from Port Keeper. The peer-token names follow the
# ``PKEEPER_TOKEN_<ROLE>`` convention the keeper itself exports.
TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
DIRECTOR_URL_ENV = "BLUE_TELEGRAM_DIRECTOR_URL"
DIRECTOR_TOKEN_ENV = "PKEEPER_TOKEN_BLUE_DIRECTOR"
STT_URL_ENV = "BLUE_TELEGRAM_STT_URL"
STT_TOKEN_ENV = "PKEEPER_TOKEN_STT_SERVER"

BUS_CLIENT_KIND = "mobile"           # a full bus follower — pins work
DEFAULT_CLIENT_ID = "telegram"
BUS_BACKOFF_INIT_S = 1.0
BUS_BACKOFF_MAX_S = 30.0
BUS_OUTBOX_MAX = 64
TURN_BUFFER_MAX = 64
TURN_MAP_MAX = 256
CHATS_MAX = 64
STATE_MAX = 256

#: Telegram's per-message text limit — chunks split at the last newline
#: or space before it.
TG_MAX_LEN = 4096

#: Marker an `agent_message` opens with when it must cross even though
#: nobody asked (an automated turn's push). Stripped before sending.
IMPORTANT_TOKEN = "__IMPORTANT__"

#: Re-denial cooldown for non-allowlisted chats — they get one
#: "private bot" reply per this window, then silence.
DENIED_COOLDOWN_S = 3600.0

#: `POST /tools/{name}` can run slow tools (dispatch_plan spawns a
#: worker) — longer than the 15s management-call default.
TOOL_TIMEOUT_S = 60

#: Per-chat notification lifecycle: a receiving chat's bus leg
#: disconnects after this many seconds without accepted inbound
#: activity (silent — the SMS session rule). `defaults.idle_timeout_s`
#: overrides it for new chats; `0` disables expiry.
IDLE_TIMEOUT_DEFAULT_S = 7200
#: How often the sweeper checks receiving chats for expiry.
IDLE_SWEEP_S = 30.0
#: Minimum gap between state-file writes for activity touches —
#: `/on`, `/off`, `/timeout` and settings changes save immediately.
STATE_SAVE_MIN_S = 60.0


def glob_match(patterns: list, value: str) -> bool:
    return any(fnmatch.fnmatchcase(value, pat) for pat in patterns)


def split_important(text: str) -> "tuple[str, bool]":
    """`(body, marked)` — a leading `__IMPORTANT__` token stripped."""
    if text.startswith(IMPORTANT_TOKEN):
        rest = text[len(IMPORTANT_TOKEN):]
        if not rest or rest[0].isspace():
            return rest.strip(), True
    return text, False


def split_tg(text: str, limit: int = TG_MAX_LEN) -> "list[str]":
    """Split a message into Telegram-sized chunks: the last newline
    before the limit wins, else the last space, else a hard cut."""
    chunks = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit + 1)
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut].rstrip("\n "))
        rest = rest[cut:].lstrip("\n ")
    if rest:
        chunks.append(rest)
    return chunks or [""]


def split_kv_args(args: str) -> "tuple[list, dict]":
    """Command args -> `(positionals, options)`. Options are
    `key=value`, `--key value` or `--key=value` tokens (dashes
    normalize to the tool's underscore names); everything else keeps
    its positional order."""
    positional, opts = [], {}
    toks = (args or "").split()
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok.startswith("--"):
            k = tok[2:].replace("-", "_")
            if "=" in k:
                k, _, v = k.partition("=")
                opts[k] = v
            elif i + 1 < len(toks):
                opts[k] = toks[i + 1]
                i += 1
        elif "=" in tok and not tok.startswith("="):
            k, _, v = tok.partition("=")
            opts[k.replace("-", "_")] = v
        else:
            positional.append(tok)
        i += 1
    return positional, opts


_TIMEOUT_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")


def parse_timeout(arg: str) -> "float | None":
    """A `/timeout` argument -> seconds (0 disables expiry), or None
    when the input isn't a duration."""
    s = (arg or "").strip().lower()
    if s in ("off", "never", "none"):
        return 0.0
    m = _TIMEOUT_RE.match(s)
    if not m:
        return None
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60,
                                "h": 3600, "d": 86400}[m.group(2)]


def format_duration(seconds: float) -> str:
    """`90` -> '1m30s', `7200` -> '2h' — compact for /status replies."""
    s = max(0, int(round(seconds)))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    out = ""
    if days:
        out += f"{days}d"
    if hours:
        out += f"{hours}h"
    if mins:
        out += f"{mins}m"
    if secs or not out:
        out += f"{secs}s"
    return out


# -- tool result renderers --------------------------------------------
# Compact Telegram text out of `POST /tools/{name}` payloads — one
# line per row. Tools without a renderer fall back to truncated JSON.


def _render_projects(result: dict) -> str:
    rows = result.get("projects") or []
    if not rows:
        return "No projects declared."
    lines = []
    for p in rows:
        line = str(p.get("name") or "?")
        if p.get("agent_user"):
            line += f" — {p['agent_user']}"
        where = p.get("repo") or p.get("path")
        if where:
            line += f" — {where}"
        lines.append(line)
    return "\n".join(lines)


def _render_plans(result: dict) -> str:
    rows = result.get("plans") or []
    if not rows:
        return "No plan drafts in this conversation."
    lines = []
    for p in rows:
        line = str(p.get("name") or p.get("path") or "?")
        d = p.get("dispatch")
        if d:
            state = d.get("state") or ("done" if d.get("done") else "?")
            line += f" — {state}"
            if d.get("agent"):
                line += f" ({d['agent']})"
        lines.append(line)
    lines.append("\n/dispatch <name> <project> sends a draft to a worker")
    return "\n".join(lines)


def _render_queue(result: dict) -> str:
    lanes = result.get("queues") or []
    if not lanes:
        return "No plan queues."
    lines = []
    for lane in lanes:
        entries = lane.get("entries") or []
        counts = {}
        for e in entries:
            phase = e.get("phase") or e.get("status") or "?"
            counts[phase] = counts.get(phase, 0) + 1
        summary = " ".join(
            f"{n} {k}" for k, n in sorted(counts.items())
        ) or "empty"
        lines.append(f"{lane.get('key') or '?'} — {summary}")
        shown = entries[:12]
        for e in shown:
            phase = e.get("phase") or e.get("status") or "?"
            name = Path(str(e.get("plan_path") or "")).name or "?"
            extra = [
                x for x in (
                    e.get("agent"),
                    "merged" if e.get("merged") else None,
                ) if x
            ]
            lines.append(
                f"  {phase} — {name}"
                + (f" ({', '.join(str(x) for x in extra)})"
                   if extra else "")
            )
        if len(entries) > len(shown):
            lines.append(f"  … +{len(entries) - len(shown)} more")
    return "\n".join(lines)


def _render_sessions(result: dict) -> str:
    rows = result.get("sessions") or []
    if not rows:
        return "No agent sessions."
    ordered = [s for s in rows if not s.get("done")] + [
        s for s in rows if s.get("done")
    ]
    lines = []
    for s in ordered[:15]:
        label = (
            Path(str(s.get("plan_path") or "")).stem
            or s.get("title") or s.get("name") or s.get("blue_id") or "?"
        )
        line = (
            f"{s.get('project') or '?'} — {label}"
            f" — {s.get('state') or '?'}"
        )
        if s.get("agent"):
            line += f" ({s['agent']})"
        lines.append(line)
    if len(ordered) > 15:
        lines.append(f"… +{len(ordered) - 15} more")
    return "\n".join(lines)


def _render_dispatch(result: dict) -> str:
    line = (
        f"Dispatched — {result.get('project') or '?'} "
        f"({result.get('agent') or 'agent'}"
        + (f", {result['model']}" if result.get("model") else "")
        + ")"
    )
    checkout = result.get("checkout")
    if checkout and checkout != "main":
        line += f" checkout {checkout}"
    lines = [line]
    if result.get("worktree"):
        lines.append("on a parallel worktree checkout")
    lines.append(
        f"session: {result.get('blue_id') or result.get('dispatch_id')}"
    )
    for w in result.get("warnings") or []:
        lines.append(f"warning: {w}")
    return "\n".join(lines)


def _render_json(result: dict) -> str:
    """Fallback for tools without a renderer — the payload, truncated."""
    return json.dumps(result, indent=1, ensure_ascii=False)[:3500]


TOOL_RENDERERS = {
    "list_projects": _render_projects,
    "list_plans": _render_plans,
    "plan_queue": _render_queue,
    "agent_sessions": _render_sessions,
    "dispatch_plan": _render_dispatch,
}


def _md(text: str) -> str:
    """Best-effort translation for Telegram's legacy Markdown mode —
    GFM `**bold**` becomes `*bold*`; everything else passes through.
    The send path falls back to plain text on BadRequest."""
    return text.replace("**", "*")


# ---------------------------------------------------------------- wiring


@dataclass(frozen=True)
class Wiring:
    """Runtime wiring — resolved from the environment by the launcher
    (`bsec telegram up --env` / the bdirector window) after Port Keeper
    lookups. Never config: the secrets and service URLs live in the
    keeper registry, not in a file a user edits."""
    bot_token: str = ""
    director_url: str = ""
    director_token: str = ""
    stt_url: str = ""
    stt_token: str = ""

    @classmethod
    def from_env(cls, env=os.environ.get) -> "Wiring":
        return cls(
            bot_token=(env(TOKEN_ENV) or "").strip(),
            director_url=(env(DIRECTOR_URL_ENV) or "").strip().rstrip("/"),
            director_token=(env(DIRECTOR_TOKEN_ENV) or "").strip(),
            stt_url=(env(STT_URL_ENV) or "").strip().rstrip("/"),
            stt_token=(env(STT_TOKEN_ENV) or "").strip(),
        )


# ---------------------------------------------------------------- config


class Config:
    """YAML config with mtime hot-reload — the per-chat policy only;
    the service wiring lives in `Wiring`."""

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
    def allowed_chats(self) -> list:
        """Glob patterns matched against `str(chat_id)` — THE auth
        gate (private chats: chat_id == the user's Telegram id)."""
        return [str(p) for p in (self._get("allowed_chats", []) or [])]

    @property
    def client_id(self) -> str:
        """Per-chat bus ids are `<client_id>-<chat_id>`."""
        return str(self._get("client_id", "") or DEFAULT_CLIENT_ID)

    @property
    def stt_timeout_s(self) -> float:
        return float(self._get("stt_timeout_s", 120) or 120)

    @property
    def defaults(self) -> dict:
        return dict(self._get("defaults", {}) or {})

    @property
    def default_verbosity(self) -> str:
        v = str(self.defaults.get("verbosity") or "all")
        return v if v in ("all", "last") else "all"

    @property
    def default_automation(self) -> str:
        v = str(self.defaults.get("automation") or "important")
        return v if v in ("important", "all", "none") else "important"

    @property
    def default_idle_timeout_s(self) -> float:
        """`defaults.idle_timeout_s` — seconds of inbound silence
        before a new chat's notifications disconnect. An explicit `0`
        disables expiry; absent uses `IDLE_TIMEOUT_DEFAULT_S`."""
        raw = self.defaults.get("idle_timeout_s")
        if raw is None:
            return IDLE_TIMEOUT_DEFAULT_S
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return IDLE_TIMEOUT_DEFAULT_S

    @property
    def state_file(self) -> str:
        return str(self._get("state_file", "") or "").strip()


# ---------------------------------------------------------------- director bus


class ChatBus:
    """One `/events` WebSocket per Telegram chat — transport only.

    Hellod as `client: "mobile"` with `client_id = telegram-<chat_id>`:
    a real bus follower, so the chat holds its own pinned focus
    server-side, its prompts' `source` names it, and `speech_assign` /
    `focus_directive` apply to it alone. Reconnects with exponential
    backoff; sends made while down queue in a bounded outbox that
    drains after the next hello.
    """

    def __init__(self, service: "TelegramClient", chat: "Chat"):
        self.service = service
        self.chat = chat
        self._ws = None
        self._ready = False          # hello sent — sends go on the wire
        self._outbox = []
        self._lock = threading.Lock()
        self._kick = threading.Event()   # force reconnect (config change)
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name=f"bus-{self.chat.chat_id}", daemon=True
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
                self._outbox.pop(0)
                LOG.warning("bus outbox full — dropped oldest message")
            self._outbox.append(obj)
            return False

    def _ws_url(self) -> str:
        base = self.service.wiring.director_url.rstrip("/")
        if base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        elif base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        return base + "/events"

    def _ws_headers(self) -> list:
        return self.service._auth_headers(as_list=True)

    def _run(self):
        import websocket  # websocket-client — only needed on the bus path

        backoff = BUS_BACKOFF_INIT_S
        while not self._stop.is_set():
            if not self.service.wiring.director_url:
                self._stop.wait(CONFIG_POLL_S)
                continue
            try:
                self._connect_once(websocket)
                backoff = BUS_BACKOFF_INIT_S
            except Exception as e:
                LOG.warning("bus link down (%s) — retrying in %.0fs",
                            e, backoff)
            self._detach()
            self.service.on_bus_disconnected(self.chat)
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
            self.service.on_bus_hello(self.chat, first)
            hello = {
                "type": "hello",
                "client": BUS_CLIENT_KIND,
                "client_id": self.chat.client_id,
            }
            pin = self.chat.pin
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
                    self._outbox.pop(0)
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
                self.service.on_bus_event(self.chat, ev)
        finally:
            try:
                ws.close()
            except Exception:
                pass


# ---------------------------------------------------------------- per-chat state


class Chat:
    """One Telegram chat = one bus device.

    Holds its bus connection, conversation tracking (coupled = follows
    `server_ref`, decoupled = `pin`), the turn buffers of its tracked
    conversation and its own settings (verbosity, automation). The
    `receiving` flag is the notification lifecycle: off means no bus
    leg at all (no events, no follower/focus server-side); the bus
    object is replaced wholesale on `/on` or an implicit reopen, so a
    stopped leg never drains a stale outbox.
    """

    def __init__(self, service: "TelegramClient", chat_id: int):
        self.service = service
        self.chat_id = int(chat_id)
        self.client_id = f"{service.config.client_id}-{self.chat_id}"
        self.bus = ChatBus(service, self)
        self.server_ref = None      # server-current conversation
        self.pin = None             # decoupled focus (`/use`, `/new`)
        self.turns = OrderedDict()  # turn_id -> {ref, source_kind, msgs}
        self.verbosity = service.config.default_verbosity
        self.automation = service.config.default_automation
        # Notification lifecycle — `/off` drops the bus leg, `/on` or
        # the next plain message rebuilds it, `idle_timeout_s` of
        # inbound silence drops it silently (0 = never).
        self.receiving = True
        self.idle_timeout_s = service.config.default_idle_timeout_s
        self.last_activity = time.monotonic()   # idle-sweep clock
        self.activity_at = time.time()          # wall clock — state_file
        self.bus_started = False

    def tracked_ref(self):
        """The conversation this chat follows: the pin when decoupled,
        else the server-current one."""
        return self.pin or self.server_ref


# ---------------------------------------------------------------- the service


class TelegramClient:
    """Owns the chats, the bus legs, the crossing policy and the
    outbound Telegram sender.

    Threading: each chat's bus runs a reader thread, the config watcher
    one more, and the Telegram handlers call in from PTB's executor —
    all state mutations go through ``self._lock``.
    """

    def __init__(self, config: Config, sender=None, http=None,
                 wiring: "Wiring | None" = None):
        self.config = config
        self.wiring = wiring or Wiring.from_env()
        self.sender = sender        # .send(chat_id, text) -> bool
        self._http = http or self._http_json
        self._chats = OrderedDict()  # chat_id -> Chat (LRU)
        self._turn_chats = OrderedDict()  # turn_id -> prompting chat_id
        self._denied = {}           # chat_id -> last denial monotonic
        self._saved = {}            # state_file contents (chat_id -> dict)
        self._last_save = 0.0       # monotonic — throttled writes
        self._lock = threading.RLock()
        self._load_state()

    # -- computed state ---------------------------------------------------

    def bus_enabled(self) -> bool:
        return bool(self.wiring.director_url)

    def allowed(self, chat_id) -> bool:
        return glob_match(self.config.allowed_chats, str(chat_id))

    # -- persistence ---------------------------------------------------------

    def _load_state(self):
        path = self.config.state_file
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return
        chats = data.get("chats")
        if isinstance(chats, dict):
            self._saved = chats
            LOG.info("restored state for %d chat(s) from %s",
                     len(chats), path)

    def _save_state(self, throttled: bool = False):
        path = self.config.state_file
        if not path:
            return
        if throttled:
            now = time.monotonic()
            if now - self._last_save < STATE_SAVE_MIN_S:
                return
            self._last_save = now
        with self._lock:
            chats = {
                str(cid): {
                    "pin": c.pin,
                    "verbosity": c.verbosity,
                    "automation": c.automation,
                    "receiving": c.receiving,
                    "idle_timeout_s": c.idle_timeout_s,
                    "activity_at": c.activity_at,
                }
                for cid, c in list(self._chats.items())[-STATE_MAX:]
            }
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(json.dumps({"chats": chats}, indent=1) + "\n")
            os.replace(tmp, p)
        except OSError:
            LOG.exception("state save failed: %s", path)

    # -- chats ---------------------------------------------------------------

    def chat_for(self, chat_id) -> Chat:
        """The chat's device state — created lazily on first allowed
        contact, its bus leg started when a director is configured."""
        cid = int(chat_id)
        with self._lock:
            chat = self._chats.get(cid)
            if chat is None:
                chat = Chat(self, cid)
                saved = self._saved.get(str(cid)) or {}
                if saved.get("pin"):
                    chat.pin = saved["pin"]
                if saved.get("verbosity") in ("all", "last"):
                    chat.verbosity = saved["verbosity"]
                if saved.get("automation") in ("important", "all", "none"):
                    chat.automation = saved["automation"]
                # Lifecycle — a state file written before these fields
                # existed defaults to receiving on, the config timeout
                # and now as the activity timestamp.
                if saved.get("receiving") is not None:
                    chat.receiving = bool(saved["receiving"])
                if saved.get("idle_timeout_s") is not None:
                    try:
                        chat.idle_timeout_s = max(
                            0.0, float(saved["idle_timeout_s"]))
                    except (TypeError, ValueError):
                        pass
                act = saved.get("activity_at")
                if isinstance(act, (int, float)):
                    chat.activity_at = float(act)
                    chat.last_activity = time.monotonic() - max(
                        0.0, time.time() - float(act))
                self._chats[cid] = chat
                while len(self._chats) > CHATS_MAX:
                    old = self._chats.pop(next(iter(self._chats)))
                    old.bus.stop()
                    LOG.info("evicted chat %s (over %d chats)",
                             old.chat_id, CHATS_MAX)
            # This contact is accepted inbound activity — the idle
            # clock restarts (`/off` closes right after anyway).
            chat.last_activity = time.monotonic()
            chat.activity_at = time.time()
            self._chats.move_to_end(cid)
            self._save_state(throttled=True)
        if (self.bus_enabled() and chat.receiving
                and not chat.bus_started):
            chat.bus_started = True
            chat.bus.start()
        return chat

    def known_chat(self, chat_id) -> "Chat | None":
        with self._lock:
            return self._chats.get(int(chat_id))

    # -- notification lifecycle ------------------------------------------------

    def _set_receiving(self, chat: Chat, on: bool, reason: str):
        """The per-chat notification switch — `/off`, `/on`, the idle
        sweep and the implicit reopen all funnel here.

        Off stops the chat's bus leg outright: no events arrive, the
        chat stops influencing server-side follower/focus state, its
        turn buffers and `_turn_chats` entries drop so nothing pending
        flushes later, and the stopped leg's outbox dies with it — a
        prompt sent just before `/off` never drains after `/on`. On
        rebuilds the leg from scratch: the fresh `hello` re-pins the
        saved focus when one exists. Serialized under the service
        lock; silent — the caller decides what to tell the user."""
        with self._lock:
            if chat.receiving == on:
                return
            chat.receiving = on
            chat.turns.clear()
            if on:
                chat.bus = ChatBus(self, chat)
                if self.bus_enabled():
                    chat.bus_started = True
                    chat.bus.start()
            else:
                chat.bus.stop()
                chat.bus_started = False
                for tid, cid in list(self._turn_chats.items()):
                    if cid == chat.chat_id:
                        del self._turn_chats[tid]
        self._save_state()
        LOG.info("chat %s notifications %s (%s)", chat.chat_id,
                 "on" if on else "off", reason)

    def _sweep_idle(self):
        """Idle-timeout check: disconnect receiving chats whose last
        accepted inbound activity is older than their
        `idle_timeout_s` (`0` = never swept). Silent — no courtesy
        message, the SMS no-goodbye rule. The watcher thread calls
        this; tests may too."""
        now = time.monotonic()
        with self._lock:
            expired = [
                c for c in self._chats.values()
                if c.receiving and c.idle_timeout_s > 0
                and now - c.last_activity > c.idle_timeout_s
            ]
        for chat in expired:
            self._set_receiving(chat, False, "idle timeout")

    # -- HTTP helpers ---------------------------------------------------------

    def _auth_headers(self, as_list=False) -> "dict | list":
        """Bearer auth toward the director — its access token, resolved
        from Port Keeper and injected as DIRECTOR_TOKEN_ENV."""
        token = self.wiring.director_token
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if as_list:
            return [f"{k}: {v}" for k, v in headers.items()]
        return headers

    def _http_json(self, method: str, path: str,
                   body: "dict | None" = None, timeout=15,
                   headers: "dict | None" = None) -> dict:
        """REST call to the director — /conversations management."""
        url = self.wiring.director_url.rstrip("/") + path
        req = urllib.request.Request(
            url,
            method=method,
            data=(json.dumps(body).encode() if body is not None else None),
            headers={
                "Accept": "application/json",
                **(
                    {"Content-Type": "application/json"}
                    if body is not None else {}
                ),
                **self._auth_headers(),
                **(headers or {}),
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read() or b"{}")

    def _tool(self, chat: Chat, name: str,
              args: "dict | None" = None) -> dict:
        """`POST /tools/{name}` on the director — the secretary-tools
        surface (event-bus.md §tools). Scoped by the chat's tracked
        ref: conversation-scoped tools (list_plans…) must resolve
        against what the chat follows, not the server-current one.
        Errors come back in-band — `{"error": …}` — so a dead call
        still surfaces; transport failures are wrapped the same way."""
        headers = {}
        ref = chat.tracked_ref() if chat is not None else None
        if ref:
            headers["X-Blue-Conversation"] = str(ref)
        try:
            out = self._http(
                "POST", f"/tools/{name}", args or {},
                timeout=TOOL_TIMEOUT_S, headers=headers,
            )
            return out if isinstance(out, dict) else {"result": out}
        except Exception as e:
            LOG.warning("tool %s failed for chat %s: %s",
                        name, chat.chat_id if chat else "?", e)
            return {"error": str(e)}

    def _transcribe(self, data: bytes, mime: str) -> str:
        """One audio blob through the shared STT service — the blob is
        posted verbatim (the service decodes ogg/mp3/mp4 itself)."""
        req = urllib.request.Request(
            f"{self.wiring.stt_url}/transcribe",
            data=data,
            headers={
                "Content-Type": mime,
                **(
                    {"Authorization": f"Bearer {self.wiring.stt_token}"}
                    if self.wiring.stt_token else {}
                ),
            },
        )
        with urllib.request.urlopen(
                req, timeout=self.config.stt_timeout_s) as res:
            payload = json.loads(res.read() or b"{}")
        return str(payload.get("text") or "").strip()

    # -- outbound -------------------------------------------------------------

    def send_chat(self, chat_id, text: str) -> bool:
        """One Telegram message (chunked to the API limit). False when
        the sender isn't attached (bot down) or a chunk failed."""
        if self.sender is None or not text.strip():
            return False
        ok_all = True
        for chunk in split_tg(text):
            try:
                sent = self.sender.send(int(chat_id), chunk)
            except Exception:
                LOG.exception("telegram send to %r failed", chat_id)
                sent = False
            ok_all = ok_all and sent
        return ok_all

    def _notify_chat(self, chat: Chat, text: str) -> bool:
        """Bus-sourced outbound send, gated on `chat.receiving` — a
        bus event racing `/off` must not leak agent-originated
        traffic (buffered messages, turn flush, errors, notices,
        focus/movement replies). Telegram-local answers — echoes and
        command replies — use `send_chat` directly and are exempt."""
        if not chat.receiving:
            LOG.info("suppressed outbound to off chat %s: %r",
                     chat.chat_id, text[:60])
            return False
        return self.send_chat(chat.chat_id, text)

    # -- inbound: Telegram -> prompt -------------------------------------------

    def _deny(self, chat_id) -> "str | None":
        """The only answer a non-allowlisted chat ever gets — once per
        cooldown, then silence."""
        now = time.monotonic()
        with self._lock:
            last = self._denied.get(int(chat_id))
            if last is not None and now - last < DENIED_COOLDOWN_S:
                return None
            self._denied[int(chat_id)] = now
        LOG.info("denied chat %s (not in allowed_chats)", chat_id)
        return "This bot is private — this chat is not authorized."

    def on_text(self, chat_id, text: str) -> "str | None":
        """An inbound Telegram text -> bus prompt (or echo)."""
        if not self.allowed(chat_id):
            return self._deny(chat_id)
        body = (text or "").strip()
        if not body:
            return None
        chat = self.chat_for(chat_id)
        if not chat.receiving:
            # Implicit reopen — the SMS "next inbound opens a new
            # session" rule: the leg comes back before prompting.
            self._set_receiving(chat, True, "inbound text")
        if not self.bus_enabled():
            self.send_chat(chat_id, f"Echo: {body}")
            return None
        return self._prompt(chat, body)

    def on_audio(self, chat_id, data: bytes, mime: str) -> "str | None":
        """A voice/audio/video-note -> STT -> prompt. Returns the
        feedback the bot answers with."""
        if not self.allowed(chat_id):
            return self._deny(chat_id)
        if not self.wiring.stt_url:
            return ("Voice messages need an STT service — none is "
                    "wired for this environment (transcription off).")
        try:
            text = self._transcribe(data, mime or "application/octet-stream")
        except Exception as e:
            LOG.warning("STT failed for chat %s: %s", chat_id, e)
            return f"Transcription failed: {e}"
        if not text:
            return "I couldn't make out any speech in that."
        chat = self.chat_for(chat_id)
        if not chat.receiving:
            self._set_receiving(chat, True, "inbound audio")
        if not self.bus_enabled():
            self.send_chat(chat_id, f"Echo: {text}")
            return f"Heard: {text}"
        reply = self._prompt(chat, text)
        return f"Heard: {text}" + (f"\n{reply}" if reply else "")

    def _prompt(self, chat: Chat, body: str) -> "str | None":
        turn_id = "tg" + uuid.uuid4().hex[:5]
        ref = chat.tracked_ref()
        with self._lock:
            self._turn_chats[turn_id] = chat.chat_id
            self._turn_chats.move_to_end(turn_id)
            while len(self._turn_chats) > TURN_MAP_MAX:
                self._turn_chats.popitem(last=False)
            # Register now: a refused prompt closes with `turn_end
            # {error}` and no speech_assign ever ran — the entry is
            # what lets the error still reach the chat.
            if ref is not None:
                self._ensure_turn(chat, turn_id, ref, "user")
        prompt = {"type": "prompt", "text": body, "turn_id": turn_id}
        if ref:
            prompt["conversation"] = ref
        if chat.bus.send(prompt):
            LOG.info("prompt %s chat=%s -> %r: %r",
                     turn_id, chat.chat_id, ref, body[:80])
            return None
        LOG.info("prompt %s queued (bus down) chat=%s: %r",
                 turn_id, chat.chat_id, body[:80])
        return ("The director link is down — your message is queued "
                "and will send on reconnect.")

    # -- commands ---------------------------------------------------------------

    HELP = (
        "Blue Telegram — each chat is a device of the secretary.\n\n"
        "/list — conversations\n"
        "/use <ref> — pin this chat to a conversation\n"
        "/new [title] — create a conversation and pin it\n"
        "/follow — track the server-current conversation again\n"
        "/interrupt — stop the running turn in the tracked conversation\n"
        "/off — stop notifications (commands still work)\n"
        "/on — resume notifications for this chat\n"
        "/timeout [s|Nm|Nh|Nd|off] — idle auto-disconnect\n"
        "/verbosity all|last — every reply message or just the last\n"
        "/auto important|all|none — what automated turns cross\n"
        "/status — this chat's tracking state\n"
        "/projects — dispatchable projects\n"
        "/plans — plan drafts in the tracked conversation\n"
        "/queue [project] — plan dispatch queues\n"
        "/dispatch <plan> <project> [agent] [key=value …] — send a "
        "draft to a worker (a dirty checkout retries with "
        "pre_setup=wipe|preserve)\n"
        "/sessions [project] — agent sessions\n"
        "Plain text becomes a prompt; voice/audio is transcribed."
    )

    #: Canonical commands Telegram's "/" menu advertises —
    #: `set_my_commands` in run_bot. Aliases stay out of the menu
    #: (Telegram would list every name as a duplicate).
    COMMAND_SPECS = [
        ("list", "Conversations — the tracked one marked"),
        ("use", "Pin this chat to a conversation (/use <ref>)"),
        ("new", "Create a conversation and pin it"),
        ("follow", "Track the server-current conversation"),
        ("interrupt", "Stop the running turn"),
        ("off", "Stop notifications (commands still work)"),
        ("on", "Resume notifications for this chat"),
        ("timeout", "Idle auto-disconnect (/timeout 2h|30m|off)"),
        ("verbosity", "all|last — replies per turn"),
        ("auto", "important|all|none — automated turns crossing"),
        ("status", "This chat's tracking state"),
        ("projects", "Dispatchable projects"),
        ("plans", "Plan drafts in the tracked conversation"),
        ("queue", "Plan dispatch queues (/queue [project])"),
        ("dispatch", "Dispatch a plan: /dispatch <plan> <project> [agent]"),
        ("sessions", "Agent sessions (/sessions [project])"),
        ("help", "This command list"),
    ]

    COMMANDS = {
        "start": "help", "help": "help",
        "list": "list", "conversations": "list", "ls": "list",
        "use": "use", "switch": "use",
        "new": "new",
        "follow": "follow", "couple": "follow",
        "interrupt": "interrupt", "stop": "interrupt", "i": "interrupt",
        "on": "on", "off": "off", "timeout": "timeout",
        "verbosity": "verbosity", "v": "verbosity",
        "auto": "auto", "automation": "auto",
        "status": "status",
        "projects": "projects",
        "plans": "plans",
        "queue": "queue",
        "dispatch": "dispatch",
        "sessions": "sessions",
    }

    def on_command(self, chat_id, cmd: str, args: str) -> "str | None":
        if not self.allowed(chat_id):
            return self._deny(chat_id)
        action = self.COMMANDS.get((cmd or "").lower())
        if action is None:
            return f"Unknown command /{cmd} — try /help"
        chat = self.chat_for(chat_id)
        if action == "help":
            return self.HELP
        if action == "list":
            return self._cmd_list(chat)
        if action == "use":
            ref = args.split()[0] if args.split() else ""
            if not ref:
                return self._cmd_list(chat)
            self._set_pin(chat, ref)
            return f"Pinned to {ref} — prompts and replies now follow it."
        if action == "new":
            title = args.strip() or None
            try:
                out = self._http(
                    "POST", "/conversations/new",
                    {"activate": False, **({"title": title} if title else {})},
                )
            except Exception as e:
                return f"Could not create the conversation: {e}"
            ref = out.get("ref")
            if not ref:
                return f"Conversation not created: {out}"
            self._set_pin(chat, str(ref))
            name = out.get("title") or ref
            return f"Created {name} ({ref}) — this chat is pinned to it."
        if action == "follow":
            self._set_pin(chat, None)
            ref = chat.tracked_ref()
            return (f"Following the server conversation"
                    + (f" ({ref})." if ref else "."))
        if action == "interrupt":
            ref = chat.tracked_ref()
            msg = {"type": "interrupt"}
            if ref:
                msg["conversation"] = ref
            if chat.bus.send(msg):
                return f"Interrupt sent for {ref or 'the active conversation'}."
            return "The director link is down — nothing to interrupt."
        if action == "off":
            self._set_receiving(chat, False, "/off")
            return ("Notifications off — no bus traffic reaches this "
                    "chat. Commands still work; /on or a plain "
                    "message resumes.")
        if action == "on":
            self._set_receiving(chat, True, "/on")
            tracked = chat.tracked_ref()
            return ("Notifications on"
                    + (f" — tracking {tracked}." if tracked else "."))
        if action == "timeout":
            return self._cmd_timeout(chat, args)
        if action == "verbosity":
            if args.split():
                v = args.split()[0].lower()
                if v not in ("all", "last"):
                    return "Usage: /verbosity all|last"
                chat.verbosity = v
                self._save_state()
            return f"verbosity: {chat.verbosity}"
        if action == "auto":
            if args.split():
                v = args.split()[0].lower()
                if v not in ("important", "all", "none"):
                    return "Usage: /auto important|all|none"
                chat.automation = v
                self._save_state()
            return (f"automation: {chat.automation} — automated turns "
                    "cross only __IMPORTANT__ messages (important), "
                    "everything (all) or nothing (none).")
        if action == "status":
            tracked = chat.tracked_ref()
            mode = "pinned" if chat.pin else "coupled"
            if chat.idle_timeout_s > 0:
                left = (chat.idle_timeout_s
                        - (time.monotonic() - chat.last_activity))
                timeout = (
                    f"{format_duration(chat.idle_timeout_s)}"
                    f" (idle close in {format_duration(left)})"
                )
            else:
                timeout = "off"
            return (
                f"chat: {chat.chat_id} ({chat.client_id})\n"
                f"receiving: {'on' if chat.receiving else 'off'}\n"
                f"tracking: {tracked or '(none)'} — {mode}\n"
                f"server-current: {chat.server_ref or '(unknown)'}\n"
                f"verbosity: {chat.verbosity} · automation: {chat.automation}\n"
                f"idle timeout: {timeout}\n"
                f"bus: {'connected' if chat.bus.connected else 'down'}"
            )
        if action == "projects":
            return self._cmd_tool(chat, "list_projects", {})
        if action == "plans":
            return self._cmd_tool(chat, "list_plans", {})
        if action == "queue":
            positional, opts = split_kv_args(args)
            targs = {"action": "list", **opts}
            if positional:
                targs["project"] = positional[0]
            return self._cmd_tool(chat, "plan_queue", targs)
        if action == "sessions":
            positional, opts = split_kv_args(args)
            if positional:
                opts.setdefault("project", positional[0])
            return self._cmd_tool(chat, "agent_sessions", opts)
        if action == "dispatch":
            return self._cmd_dispatch(chat, args)
        return f"Unhandled command /{cmd}"

    def _cmd_timeout(self, chat: Chat, args: str) -> str:
        """`/timeout` — report or set this chat's idle
        auto-disconnect. Bare reports the setting (and the remaining
        time while enabled); seconds, `Nm`/`Nh`/`Nd` suffixes or
        `0`/`off` set it. `0` means the chat receives until `/off`."""
        toks = args.split()
        if toks:
            secs = parse_timeout(toks[0])
            if secs is None:
                return ("Usage: /timeout [seconds|Nm|Nh|Nd|off] — "
                        "idle silence before notifications "
                        "disconnect; 0/off = never")
            chat.idle_timeout_s = secs
            self._save_state()
            if secs <= 0:
                return "idle timeout: off — receives until /off."
            return f"idle timeout: {format_duration(secs)}"
        if chat.idle_timeout_s <= 0:
            return "idle timeout: off — no automatic disconnect."
        left = (chat.idle_timeout_s
                - (time.monotonic() - chat.last_activity))
        return (f"idle timeout: {format_duration(chat.idle_timeout_s)}"
                f" — disconnects in {format_duration(left)}")

    def _cmd_tool(self, chat: Chat, name: str, args: dict) -> str:
        """One /tools call -> reply text: `error`/`message` verbatim on
        failure, a compact renderer on success."""
        result = self._tool(chat, name, args)
        if "error" in result:
            return self._tool_error(name, result)
        renderer = TOOL_RENDERERS.get(name)
        return renderer(result) if renderer else _render_json(result)

    @staticmethod
    def _tool_error(name: str, result: dict) -> str:
        err = str(result.get("error") or "unknown error")
        text = f"{name} failed: {err}"
        msg = str(result.get("message") or "")
        if msg and msg != err:
            text += f"\n{msg}"
        return text

    def _cmd_dispatch(self, chat: Chat, args: str) -> str:
        """`/dispatch <plan> <project> [agent] [key=value …]` — a
        draft straight to `dispatch_plan`, no secretary interview.
        `<plan>` resolves against the tracked conversation's drafts
        (name, path or basename); extra options pass through to the
        tool (`pre_setup=wipe|preserve` answers a dirty checkout)."""
        positional, opts = split_kv_args(args)
        if len(positional) < 2:
            return (
                "Usage: /dispatch <plan> <project> [agent] "
                "[key=value …]\n"
                "<plan> is a draft from /plans; extra args are "
                "dispatch_plan options (pre_setup, branch_mode, "
                "divergence…)."
            )
        plan, project = positional[0], positional[1]
        targs = {"plan_path": self._resolve_plan_arg(chat, plan),
                 "project": project}
        if len(positional) > 2:
            targs["agent"] = positional[2]
        targs.update(opts)
        result = self._tool(chat, "dispatch_plan", targs)
        if "error" in result:
            if result.get("error") == "project_dirty":
                options = result.get("options") or ["wipe", "preserve"]
                retry = " · ".join(f"pre_setup={o}" for o in options)
                return (
                    "Checkout is dirty — "
                    + (str(result.get("message") or "")
                       or "uncommitted work is in the way.")
                    + f"\nRetry with: {retry}\n"
                    f"e.g. /dispatch {plan} {project} "
                    f"pre_setup={options[0]}"
                )
            text = self._tool_error("dispatch_plan", result)
            if "not found" in text:
                text += "\n/plans lists this conversation's drafts."
            return text
        return _render_dispatch(result)

    def _resolve_plan_arg(self, chat: Chat, plan: str) -> str:
        """A /dispatch plan arg -> the draft's `path` (the form
        dispatch_plan resolves). Matches `name` or basename against
        the tracked conversation's drafts; anything else — including
        a full stored path — passes through unchanged."""
        if plan.startswith("/"):
            return plan
        rows = self._tool(chat, "list_plans").get("plans") or []
        for p in rows:
            if plan in (p.get("name"), p.get("path")):
                return p.get("path") or plan
        if "/" not in plan:
            hits = [
                p for p in rows
                if Path(str(p.get("name") or "")).name == plan
            ]
            if len(hits) == 1:
                return hits[0].get("path") or plan
        return plan

    def _cmd_list(self, chat: Chat) -> str:
        try:
            out = self._http("GET", "/conversations?recent=true")
        except Exception as e:
            return f"Could not list conversations: {e}"
        rows = out.get("conversations") or []
        current = out.get("current_ref")
        tracked = chat.tracked_ref()
        if not rows:
            return "No conversations yet — /new starts one."
        lines = []
        for e in rows:
            ref = e.get("ref")
            title = e.get("title") or "(untitled)"
            marker = "→" if ref == tracked else "·"
            suffix = " (server-current)" if ref == current else ""
            if e.get("busy"):
                suffix += " [busy]"
            if e.get("queued"):
                suffix += f" [+{e['queued']} queued]"
            lines.append(f"{marker} {ref} — {title}{suffix}")
        lines.append("\n/use <ref> pins this chat · /new creates one")
        return "\n".join(lines)

    def _set_pin(self, chat: Chat, ref: "str | None"):
        """Coupled/decoupled: announce the focus over the bus and track
        it locally. `None` re-couples (`current` names what the chat was
        showing — the leader rule applies server-side when no coupled
        follower exists)."""
        if ref == chat.pin:
            return
        current = chat.pin or chat.server_ref
        chat.pin = ref
        self._save_state()
        if ref:
            chat.bus.send({"type": "focus", "conversation": ref})
            LOG.info("chat %s decoupled: pinned to %r", chat.chat_id, ref)
        else:
            chat.bus.send({"type": "focus", "conversation": None,
                           "current": current})
            LOG.info("chat %s coupled: following server-current",
                     chat.chat_id)

    # -- bus events ---------------------------------------------------------

    def on_bus_hello(self, chat: Chat, ack: dict):
        """`hello_ack` — the authoritative snapshot on every (re)connect."""
        with self._lock:
            chat.server_ref = ack.get("ref")
            # Turns still open in the tracked conversation are adopted
            # so their turn_end resolves cleanly; their messages while
            # we were down are lost anyway (live socket, no replay).
            chat.turns.clear()
            ref = chat.tracked_ref()
            for t in ack.get("open_turns") or []:
                if t.get("ref") == ref:
                    chat.turns[t["turn_id"]] = {
                        "ref": ref,
                        "source_kind": t.get("source_kind"),
                        "msgs": [],
                        "sent": False,
                    }
        LOG.info("bus hello_ack chat=%s: ref=%r tracked=%r open_turns=%d",
                 chat.chat_id, chat.server_ref, ref, len(chat.turns))

    def on_bus_disconnected(self, chat: Chat):
        with self._lock:
            chat.turns.clear()
        LOG.info("bus disconnected (chat %s)", chat.chat_id)

    def on_bus_event(self, chat: Chat, ev: dict):
        kind = ev.get("type")
        if kind == "conversation_changed":
            with self._lock:
                chat.server_ref = ev.get("ref")
                LOG.info("server-current -> %r (chat %s tracked %r)",
                         chat.server_ref, chat.chat_id, chat.tracked_ref())
        elif kind == "speech_assign":
            self._ensure_turn(chat, ev.get("turn_id"), ev.get("ref"),
                              ev.get("source_kind"))
        elif kind == "agent_message":
            self._buffer_message(chat, ev)
        elif kind == "turn_end":
            self._close_turn(chat, ev)
        elif kind == "turn_queued":
            # The chat's prompt waits behind a running turn — say so.
            if self._turn_chats.get(ev.get("turn_id")) == chat.chat_id:
                pos = ev.get("position")
                self._notify_chat(
                    chat,
                    "Queued" + (f" (position {pos})" if pos else "")
                    + " — it runs after the current turn.",
                )
        elif kind == "notice":
            # e.g. a dropped take's explanation — deliver when it
            # belongs to a turn this chat prompted.
            cid = self._turn_chats.get(ev.get("turn_id"))
            if cid == chat.chat_id and ev.get("text"):
                self._notify_chat(chat, str(ev["text"]))
        elif kind == "focus_directive":
            # A new/resume_conversation tool call from this chat's own
            # turn ran isolated — re-pin to where it moved us.
            if ev.get("client_id") == chat.client_id and ev.get("ref"):
                ref = str(ev["ref"])
                self._set_pin(chat, ref)
                self._notify_chat(
                    chat,
                    f"→ {ev.get('title') or ref} ({ref})",
                )
        elif kind == "focus_refused":
            if ev.get("client_id") == chat.client_id:
                LOG.warning("chat %s focus %r refused (%s) — coupled",
                            chat.chat_id, ev.get("conversation"),
                            ev.get("reason"))
                chat.pin = None
                self._save_state()
                self._notify_chat(
                    chat,
                    f"Unknown conversation {ev.get('conversation')} — "
                    "back to the server-current one.",
                )
        elif kind == "conversation_deleted":
            if ev.get("ref") == chat.pin:
                LOG.info("chat %s pinned conversation %r deleted — "
                         "re-pinning to server-current",
                         chat.chat_id, ev.get("ref"))
                self._set_pin(chat, ev.get("current"))
                self._notify_chat(
                    chat,
                    f"Conversation {ev.get('ref')} was deleted — "
                    f"now tracking {ev.get('current')}.",
                )

    def _ensure_turn(self, chat: Chat, turn_id, ref, source_kind=None):
        """Register a turn this chat cares about — in its tracked
        conversation, or one it prompted itself — so its close flushes
        correctly even with no buffered messages (an error, a silent
        turn)."""
        if not turn_id or not ref:
            return None
        with self._lock:
            own = self._turn_chats.get(turn_id) == chat.chat_id
            if ref != chat.tracked_ref() and not own:
                return None
            turn = chat.turns.get(turn_id)
            if turn is None:
                turn = {"ref": ref, "source_kind": source_kind,
                        "msgs": [], "sent": False}
                chat.turns[turn_id] = turn
                chat.turns.move_to_end(turn_id)
                while len(chat.turns) > TURN_BUFFER_MAX:
                    chat.turns.popitem(last=False)
            return turn

    def _auto_allows(self, chat: Chat, turn: dict, important: bool) -> bool:
        """Whether an automated turn's message crosses for this chat
        (`automation`: important|all|none). User turns always pass."""
        if turn.get("source_kind") != "automation":
            return True
        if chat.automation == "all":
            return True
        if chat.automation == "none":
            return False
        return important

    def _buffer_message(self, chat: Chat, ev: dict):
        turn = self._ensure_turn(chat, ev.get("turn_id"), ev.get("ref"),
                                 ev.get("source_kind"))
        if turn is None:
            return
        if ev.get("source_kind"):
            turn["source_kind"] = ev["source_kind"]
        text, important = split_important(str(ev.get("text") or ""))
        entry = {"n": ev.get("n"), "text": text,
                 "quiet": bool(ev.get("quiet")), "important": important,
                 "sent": False}
        with self._lock:
            turn["msgs"].append(entry)
        if (not entry["quiet"] and text.strip()
                and chat.verbosity == "all"
                and self._auto_allows(chat, turn, important)):
            if self._notify_chat(chat, text):
                entry["sent"] = True
                turn["sent"] = True

    def _close_turn(self, chat: Chat, ev: dict):
        turn_id = ev.get("turn_id")
        with self._lock:
            # A merged prompt's reply rides the batch turn: forward our
            # chat mapping so the reply reaches the Telegram user who
            # asked.
            if ev.get("merged_into"):
                cid = self._turn_chats.pop(turn_id, None)
                if cid is not None:
                    self._turn_chats[ev["merged_into"]] = cid
                chat.turns.pop(turn_id, None)
                return
            if ev.get("unqueued"):
                self._turn_chats.pop(turn_id, None)
                chat.turns.pop(turn_id, None)
                return
            turn = chat.turns.pop(turn_id, None)
            prompted = self._turn_chats.pop(turn_id, None) == chat.chat_id
        if turn is None:
            return
        if turn.get("ref") != chat.tracked_ref() and not prompted:
            return
        self._flush_turn(chat, turn, error=ev.get("error"))

    def _flush_turn(self, chat: Chat, turn: dict, error=None):
        """What of this turn crosses. `all` already sent each message
        live — the flush only covers `last` mode, a mid-turn downgrade,
        and the error-only case."""
        msgs = [
            m for m in turn["msgs"]
            if not m["quiet"] and m["text"].strip()
            and self._auto_allows(chat, turn, m["important"])
        ]
        if chat.verbosity == "all":
            pending = [m for m in msgs if not m["sent"]]
        else:
            pending = [m for m in msgs if not m["sent"]][-1:]
        for m in pending:
            if self._notify_chat(chat, m["text"]):
                m["sent"] = True
                turn["sent"] = True
        if error and not msgs and not turn["sent"]:
            self._notify_chat(chat, f"Error: {error}")

    # -- lifecycle -----------------------------------------------------------

    def attach_sender(self, sender):
        """The PTB sender goes live once the bot's loop is up
        (`post_init`)."""
        self.sender = sender
        LOG.info("telegram sender attached")

    def run(self, token: str):
        watcher = threading.Thread(target=self._watch_config, daemon=True)
        watcher.start()
        threading.Thread(
            target=self._watch_idle, daemon=True, name="idle-sweep"
        ).start()
        run_bot(self, token)

    def _watch_config(self):
        """Hot-reload the policy file — `allowed_chats`/defaults/state
        take effect on the next message. The bus legs ride `Wiring`
        (env-frozen at launch), so nothing here reconnects them."""
        while True:
            time.sleep(CONFIG_POLL_S)
            self.config.poll()

    def _watch_idle(self):
        while True:
            time.sleep(IDLE_SWEEP_S)
            self._sweep_idle()

    def stop(self):
        with self._lock:
            chats = list(self._chats.values())
        for chat in chats:
            chat.bus.stop()


# ---------------------------------------------------------------- telegram side


class PtbSender:
    """Outbound sender over the python-telegram-bot loop: schedules a
    `send_message` coroutine from any thread. Tries legacy Markdown
    (`**` translated), falls back to plain text when Telegram's parser
    rejects the entity set."""

    def __init__(self, bot, loop):
        self.bot = bot
        self.loop = loop

    def send(self, chat_id: int, text: str) -> bool:
        import asyncio

        fut = asyncio.run_coroutine_threadsafe(
            self._send(chat_id, text), self.loop
        )
        try:
            return bool(fut.result(timeout=30))
        except Exception:
            LOG.exception("send_message to %s failed", chat_id)
            return False

    async def _send(self, chat_id: int, text: str):
        from telegram.error import BadRequest

        try:
            await self.bot.send_message(
                chat_id, _md(text), parse_mode="Markdown",
                disable_web_page_preview=True,
            )
        except BadRequest:
            await self.bot.send_message(
                chat_id, text, disable_web_page_preview=True,
            )
        return True


def run_bot(service: TelegramClient, token: str):
    """The python-telegram-bot leg — long polling on the calling
    thread's loop (blocks until the process is signalled)."""
    import asyncio

    from telegram.ext import Application, CommandHandler, MessageHandler, filters

    async def _post_init(app):
        service.attach_sender(PtbSender(app.bot, asyncio.get_running_loop()))
        # The "/" autocomplete menu — canonical names only; failures
        # are cosmetic, never worth aborting the bot over.
        try:
            from telegram import BotCommand
            await app.bot.set_my_commands([
                BotCommand(name, desc)
                for name, desc in TelegramClient.COMMAND_SPECS
            ])
        except Exception:
            LOG.warning("set_my_commands failed", exc_info=True)

    app = (
        Application.builder().token(token).post_init(_post_init).build()
    )

    async def _on_command(update, context):
        msg = update.effective_message
        if msg is None or msg.text is None:
            return
        cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
        args = " ".join(context.args or [])
        reply = await asyncio.get_running_loop().run_in_executor(
            None, service.on_command, msg.chat_id, cmd, args
        )
        if reply:
            await msg.reply_text(reply)

    async def _on_unknown_command(update, context):
        msg = update.effective_message
        if msg is None or msg.text is None:
            return
        cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
        reply = await asyncio.get_running_loop().run_in_executor(
            None, service.on_command, msg.chat_id, cmd, ""
        )
        if reply:
            await msg.reply_text(reply)

    async def _on_text(update, context):
        msg = update.effective_message
        if msg is None or not msg.text:
            return
        reply = await asyncio.get_running_loop().run_in_executor(
            None, service.on_text, msg.chat_id, msg.text
        )
        if reply:
            await msg.reply_text(reply)

    async def _on_media(update, context):
        msg = update.effective_message
        if msg is None:
            return
        att = msg.voice or msg.audio or msg.video_note
        if att is None:
            return
        f = await att.get_file()
        data = await f.download_as_bytearray()
        mime = getattr(att, "mime_type", None) or "application/octet-stream"
        reply = await asyncio.get_running_loop().run_in_executor(
            None, service.on_audio, msg.chat_id, bytes(data), mime
        )
        if reply:
            await msg.reply_text(reply)

    app.add_handler(CommandHandler(list(TelegramClient.COMMANDS), _on_command))
    app.add_handler(MessageHandler(filters.COMMAND, _on_unknown_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text))
    app.add_handler(
        MessageHandler(
            filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE, _on_media
        )
    )
    LOG.info("telegram bot starting (long polling)")
    app.run_polling(drop_pending_updates=True)


# ---------------------------------------------------------------- main


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    config_path = argv[argv.index("--config") + 1] if "--config" in argv else (
        argv[0] if argv else DEFAULT_CONFIG_PATH
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config(config_path)
    wiring = Wiring.from_env()
    if not wiring.bot_token:
        LOG.error(
            "no bot token — %s is resolved from the environment's "
            "Port Keeper secret (blue-director/<env>/"
            "blue-telegram-client %s); export it for manual runs",
            TOKEN_ENV, TOKEN_ENV,
        )
        return 2
    TelegramClient(config, wiring=wiring).run(wiring.bot_token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
