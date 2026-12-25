"""Shared fakes for blue-agent tests — no sidecar, no network.

``FakeBlueClient`` mimics the ``BlueClient`` surface (REST verbs +
``stream``) against an in-memory session table, so ``BlueRunner`` can
be exercised end to end: dispatch, cap, follow-ups, interrupt,
watcher/reaper finalization and boot adoption.
"""

import copy
import os
import queue
import re
import threading
import time
import unittest.mock as mock
from pathlib import Path

from bluedirector.dispatcher import BlueRunner
from bluedirector.events import EventBus
from bluedirector.projects import ProjectRegistry

_END = object()

#: The echo ACP agent's `!sleep N` turn hook.
_ECHO_SLEEP_RE = re.compile(r"^!sleep\s+(\d+(?:\.\d+)?)\s*")
_ECHO_SLEEP_MAX_S = 30.0


class FakeBlueClient:
    """In-memory stand-in for the blue-agent sidecar."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.created: list[dict] = []
        self.sent: list[tuple[str, str]] = []
        self.interrupted: list[str] = []
        self.closed_streams: list[str] = []
        self.fail_create: Exception | None = None
        self.pushed_configs: list[dict] = []
        self.push_result = {"changed": True}
        self.config_push_error: Exception | None = None
        self.history_calls: list[dict] = []
        self.order: list[str] = []
        self.purged: list[str] = []
        self.purge_errors: dict[str, Exception] = {}
        # When set, the NEXT create_session lands its session on this
        # cwd instead of the requested one — emulates `worktree="auto"`
        # resolving to a `<project>-N` sibling.
        self.next_cwd: str | None = None
        self._seq = 0
        self._stream_queues: dict[str, list[queue.Queue]] = {}
        self._lock = threading.Lock()
        # Repo-admin surface — canned passthrough; tests pre-seed
        # `repo_results` per method or `repo_fail`.
        self.repo_calls: list[tuple[str, dict]] = []
        self.repo_results: dict[str, dict] = {}
        self.repo_fail: Exception | None = None
        # GET /backends stand-in — seeded per test.
        self.backends_result: dict = {
            "supported": ["devin", "claude", "echo", "opencode"],
            "agent_users_mode": True,
            "backends": {},
        }
        self.backends_fail: Exception | None = None
        # GET /models stand-in — per-backend reports; create_session /
        # set_model validate against them like the sidecar does.
        self.models_result: dict = {
            "devin": {
                "models": [
                    {"value": "swe-1", "name": "SWE 1"},
                    {"value": "gpt-x", "name": "GPT X"},
                ],
                "default": "swe-1",
                "live_switch": True,
                "source": "acp",
            },
            "claude": {
                "models": [
                    {"value": "opus", "name": "Opus (latest)"},
                    {"value": "sonnet", "name": "Sonnet (latest)"},
                ],
                "default": None,
                "live_switch": False,
                "source": "static",
                "accepts_prefix": "claude-",
            },
        }
        self.models_fail: Exception | None = None
        self.set_model_calls: list[tuple[str, str]] = []
        # Echo mode — the deterministic test-agent contract: each
        # prompt gets a verbatim reply turn (``!sleep N`` holds it).
        self.echo = False
        # ``text -> reply`` override — a gate/fn that resolves the
        # reply (may block; stands in for the records-era `_echo`
        # patch point). Wins over the script + verbatim echo.
        self.echo_fn = None
        # Scripted replies — the records-era e2e backend's contract:
        # exact-match map, then a FIFO queue drained per prompt.
        self.script_map: dict[str, str] = {}
        self.script_queue: list[str] = []
        # /processes/kill stand-in — recorded calls + canned results.
        self.kill_calls: list[dict] = []
        self.kill_result: dict = {"results": []}

    @staticmethod
    def _unwrap(text: str) -> str:
        """The agent backend wraps prompts — a `[System note: ...]`
        resume-transcript prefix and a trailing `[System note: ...]`
        note (e.g. the on-call decision prompt). The records-era echo
        replied to the user's text, so resolve replies against it."""
        text = text.split("Reply only to what follows.]\n", 1)[-1]
        head, sep, _ = text.rpartition("\n\n[System note:")
        return head if sep else text

    def _echo_turn(self, blue_id: str, text: str) -> None:
        """`!sleep N <text>` holds the turn, then the resolved reply
        lands as a message + turn_result — the echo ACP agent's
        reply shape."""
        text = self._unwrap(text)
        m = _ECHO_SLEEP_RE.match(text)
        if m:
            time.sleep(min(float(m.group(1)), _ECHO_SLEEP_MAX_S))
            text = text[m.end():] or text
        if self.echo_fn is not None:
            reply = self.echo_fn(text)
        elif text in self.script_map:
            reply = self.script_map[text]
        elif self.script_queue:
            reply = self.script_queue.pop(0)
        else:
            reply = text
        self.add_event(
            blue_id, "message", {"role": "assistant", "text": reply}
        )
        self.add_event(
            blue_id,
            "turn_result",
            {"stop_reason": "end_turn", "text": reply},
        )
        s = self.sessions.get(blue_id)
        if s is not None:
            s["state"] = "idle"

    # -- session table -------------------------------------------------

    def _new(
        self,
        cwd: str,
        agent: str,
        name: str | None,
        plan_path: str | None = None,
    ) -> str:
        self._seq += 1
        slug = (name or "session").lower().replace(" ", "-")[:20]
        blue_id = f"{agent}-{slug}-{self._seq:04x}"
        self.sessions[blue_id] = {
            "blue_id": blue_id,
            "agent": agent,
            "cwd": str(Path(cwd).resolve()),
            "name": name,
            "state": "running",
            "pending_permission": False,
            "last_activity": time.time(),
            "usage": None,
            "model": None,
            "plan_path": plan_path,
            "events": [],
        }
        return blue_id

    def add_event(self, blue_id: str, kind: str, data: dict | None = None):
        s = self.sessions[blue_id]
        frame = {
            "seq": len(s["events"]) + 1,
            "ts": time.time(),
            "kind": kind,
            "data": data or {},
        }
        s["events"].append(frame)
        s["last_activity"] = frame["ts"]
        return frame

    # -- BlueClient surface ---------------------------------------------

    def create_session(self, **kw) -> dict:
        self.order.append("create")
        if self.fail_create is not None:
            raise self.fail_create
        model = kw.get("model")
        if model:
            self._check_model(kw["agent"], model)
        self.created.append(kw)
        blue_id = self._new(
            kw["cwd"],
            kw["agent"],
            kw.get("name"),
            plan_path=kw.get("plan_path"),
        )
        # Effective model: the requested one, else the backend default
        # (the real adapters report it on connect).
        self.sessions[blue_id]["model"] = model or (
            self.models_result.get(kw["agent"]) or {}
        ).get("default")
        # Mirrors the real contract; tests emulate a worktree landing
        # by rewriting sessions[blue_id]["cwd"] to a `<dir>-N` sibling
        # and setting worktree=True here via `next_cwd`.
        cwd = self.next_cwd or kw["cwd"]
        self.next_cwd = None
        if str(Path(cwd).resolve()) != str(Path(kw["cwd"]).resolve()):
            self.sessions[blue_id]["cwd"] = str(Path(cwd).resolve())
        s = self.sessions[blue_id]
        if kw.get("prompt"):
            self.add_event(
                blue_id, "user_message", {"text": kw["prompt"]}
            )
            if self.echo:
                self._echo_turn(blue_id, kw["prompt"])
        return {
            "blue_id": blue_id,
            "cwd": s["cwd"],
            "worktree": s["cwd"] != str(Path(kw["cwd"]).resolve()),
        }

    def status(self, blue_id: str) -> dict:
        s = self.sessions.get(blue_id)
        if s is None:
            raise KeyError(f"unknown session {blue_id!r}")
        return {
            "blue_id": blue_id,
            "agent": s["agent"],
            "cwd": s["cwd"],
            "name": s["name"],
            "state": s["state"],
            "pending_permission": s["pending_permission"],
            "last_activity": s["last_activity"],
            "usage": s["usage"],
            "model": s.get("model"),
        }

    def send(self, blue_id: str, text: str) -> None:
        if blue_id not in self.sessions:
            raise KeyError(f"unknown session {blue_id!r}")
        self.sent.append((blue_id, text))
        s = self.sessions[blue_id]
        s["state"] = "running"
        self.add_event(blue_id, "user_message", {"text": text})
        if self.echo:
            self._echo_turn(blue_id, text)

    def kill_processes(
        self, processes: list[dict], signal: int = 15
    ) -> dict:
        with self._lock:
            self.kill_calls.append(
                {"processes": processes, "signal": signal}
            )
            return dict(self.kill_result)

    def events(
        self,
        blue_id: str,
        since: int = 0,
        *,
        limit: int | None = None,
        kinds: str | None = None,
        before_seq: int | None = None,
    ) -> list[dict]:
        s = self.sessions.get(blue_id)
        if s is None:
            raise KeyError(f"unknown session {blue_id!r}")
        out = [e for e in s["events"] if e["seq"] > since]
        if before_seq is not None:
            out = [e for e in out if e["seq"] < before_seq]
        if kinds is not None and str(kinds).strip().lower() != "all":
            wanted = {k.strip() for k in str(kinds).split(",") if k.strip()}
            out = [e for e in out if e["kind"] in wanted]
        if limit is not None:
            out = out[-limit:]
        return out

    def history(
        self,
        blue_id: str,
        *,
        view: str = "turns",
        n: int = 5,
        before_seq: int | None = None,
        kinds: str | None = None,
        max_chars: int = 1600,
    ) -> dict:
        """Minimal journal-history stand-in — naive turn grouping over
        the in-memory frames; records calls for assertions."""
        s = self.sessions.get(blue_id)
        if s is None:
            raise KeyError(f"unknown session {blue_id!r}")
        self.history_calls.append(
            {
                "blue_id": blue_id,
                "view": view,
                "n": n,
                "before_seq": before_seq,
                "kinds": kinds,
                "max_chars": max_chars,
            }
        )
        events = s["events"]
        if view == "messages":
            if kinds is None:
                wanted = {"user_message", "message"}
            elif str(kinds).strip().lower() == "all":
                wanted = None
            else:
                wanted = {
                    k.strip() for k in str(kinds).split(",") if k.strip()
                }
            matches = [
                e for e in events
                if (wanted is None or e["kind"] in wanted)
                and (before_seq is None or e["seq"] < before_seq)
            ]
            page = matches[-n:]
            return {
                "view": "messages",
                "items": [
                    {
                        "seq": e["seq"],
                        "ts": e["ts"],
                        "kind": e["kind"],
                        "data": e["data"],
                    }
                    for e in page
                ],
                "total": len(matches),
                "has_more": len(matches) > n,
                "oldest_seq": page[0]["seq"] if page else None,
                "newest_seq": page[-1]["seq"] if page else None,
            }
        turns = []
        cur = None
        for e in events:
            if e["kind"] == "user_message":
                if cur is not None:
                    turns.append(cur)
                cur = {
                    "seq_start": e["seq"],
                    "seq_end": e["seq"],
                    "prompt": e["data"].get("text"),
                    "outcome": "open",
                }
            elif cur is not None:
                cur["seq_end"] = e["seq"]
                if e["kind"] == "turn_result":
                    cur["outcome"] = "finished"
                elif e["kind"] in ("error", "interrupted"):
                    cur["outcome"] = e["kind"]
        if cur is not None:
            turns.append(cur)
        if before_seq is not None:
            turns = [t for t in turns if t["seq_end"] < before_seq]
        page = turns[-n:]
        return {
            "view": "turns",
            "items": page,
            "total": len(turns),
            "has_more": len(turns) > n,
            "oldest_seq": page[0]["seq_start"] if page else None,
            "newest_seq": page[-1]["seq_end"] if page else None,
        }

    def interrupt(self, blue_id: str) -> dict:
        self.interrupted.append(blue_id)
        s = self.sessions.get(blue_id)
        running = s is not None and s["state"] == "running"
        if running:
            s["state"] = "interrupted"
            self.add_event(blue_id, "interrupted", {})
        return {"ok": True, "interrupted": running}

    def delete_session(self, blue_id: str, purge: bool = False) -> dict:
        """DELETE /sessions/{id} stand-in: detach is a no-op; purge
        removes the session row. A busy session refuses like the real
        sidecar's 409; ``purge_errors[blue_id]`` injects any other
        refusal (e.g. a ``BlueApiError`` purge_unavailable 409)."""
        self.order.append("delete_session")
        if not purge:
            return {"ok": True}
        s = self.sessions.get(blue_id)
        if s is None:
            raise KeyError(f"unknown session {blue_id!r}")
        err = self.purge_errors.get(blue_id)
        if err is not None:
            raise err
        if s["state"] in ("running", "waiting_permission"):
            raise RuntimeError(
                f"session {blue_id} has a turn in flight"
            )
        self.sessions.pop(blue_id)
        self.purged.append(blue_id)
        return {"ok": True, "purged": True}

    def push_runner_config(self, payload: dict):
        self.order.append("push")
        if self.config_push_error is not None:
            raise self.config_push_error
        self.pushed_configs.append(payload)
        return self.push_result

    def backends(self) -> dict:
        """GET /backends stand-in — canned readiness report; tests
        pre-seed `backends_result` or `backends_fail`."""
        self.order.append("backends")
        if self.backends_fail is not None:
            raise self.backends_fail
        return self.backends_result

    def _check_model(self, agent: str, model: str) -> None:
        from bluedirector.sidecar_client import BlueApiError

        rep = self.models_result.get(agent) or {}
        valid = [m["value"] for m in rep.get("models") or []]
        prefix = rep.get("accepts_prefix")
        if valid and model not in valid and not (
            prefix and model.startswith(prefix)
        ):
            raise BlueApiError(
                400,
                {
                    "code": "invalid_model",
                    "agent": agent,
                    "model": model,
                    "valid": valid,
                    "message": f"invalid model {model!r} for {agent}",
                },
            )

    def models(self, agent: str, cwd: str | None = None) -> dict:
        self.order.append("models")
        if self.models_fail is not None:
            raise self.models_fail
        return self.models_result[agent]

    def set_model(self, blue_id: str, model: str) -> dict:
        from bluedirector.sidecar_client import BlueApiError

        s = self.sessions.get(blue_id)
        if s is None:
            raise BlueApiError(400, f"unknown session {blue_id!r}")
        self._check_model(s["agent"], model)
        if s["agent"] == "claude" and s["state"] == "running":
            raise BlueApiError(
                409, {"code": "session_busy", "message": "busy"}
            )
        self.set_model_calls.append((blue_id, model))
        s["model"] = model
        return {
            "blue_id": blue_id,
            "model": model,
            "requested_model": model,
            "applied": "live" if s["agent"] == "devin" else "reconnect",
        }

    # -- repo administration ---------------------------------------------

    def _repo_call(self, name: str, kw: dict) -> dict:
        self.order.append(name)
        self.repo_calls.append((name, kw))
        if self.repo_fail is not None:
            raise self.repo_fail
        return self.repo_results.get(name, {"ok": True})

    def repo_status(self, project: str, checkout: str = "main") -> dict:
        return self._repo_call(
            "repo_status", {"project": project, "checkout": checkout}
        )

    def repo_sync(
        self,
        project: str,
        direction: str,
        **kw,
    ) -> dict:
        return self._repo_call(
            "repo_sync",
            {"project": project, "direction": direction, **kw},
        )

    def repo_branch(self, project: str, action: str, **kw) -> dict:
        return self._repo_call(
            "repo_branch",
            {"project": project, "action": action, **kw},
        )

    def repo_commit(self, project: str, **kw) -> dict:
        return self._repo_call(
            "repo_commit", {"project": project, **kw}
        )

    def repo_archive_dirty(self, project: str, **kw) -> dict:
        return self._repo_call(
            "repo_archive_dirty", {"project": project, **kw}
        )

    def project_provision(self, project: str, **kw) -> dict:
        return self._repo_call(
            "project_provision", {"project": project, **kw}
        )

    def exec(self, project: str, command: str, **kw) -> dict:
        return self._repo_call(
            "exec", {"project": project, "command": command, **kw}
        )

    def list_sessions(
        self, cwd: str, include_worktrees: bool = False
    ) -> list[dict]:
        root = Path(cwd).resolve()

        def checkout(c: str) -> str | None:
            cp = Path(c)
            if cp == root:
                return str(root)
            if not include_worktrees:
                return None
            # `<root.name>-N` sibling — same shape the sidecar unions.
            base, _, n = cp.name.rpartition("-")
            if cp.parent == root.parent and n.isdigit() and base == root.name:
                return str(cp)
            return None

        out = []
        for s in self.sessions.values():
            co = checkout(s["cwd"])
            if co is None:
                continue
            out.append(
                {
                    "blue_id": s["blue_id"],
                    "agent": s["agent"],
                    "name": s["name"],
                    "state": s["state"],
                    "plan_path": s.get("plan_path"),
                    "created_at": s["last_activity"],
                    "checkout": co,
                    "model": None,
                    "effective_model": s.get("model"),
                }
            )
        return out

    # -- live stream ------------------------------------------------------

    def stream(self, blue_id: str):
        """Yield frames pushed via ``push_frame``; ends on
        ``close_stream`` — mirrors the sidecar's live-only SSE."""
        q: queue.Queue = queue.Queue()
        self._stream_queues.setdefault(blue_id, []).append(q)
        try:
            while True:
                frame = q.get()
                if frame is _END:
                    return
                yield frame
        finally:
            qs = self._stream_queues.get(blue_id, [])
            if q in qs:
                qs.remove(q)

    def push_frame(self, blue_id: str, frame: dict) -> None:
        for q in self._stream_queues.get(blue_id, []):
            q.put(frame)

    def close_stream(self, blue_id: str) -> None:
        self.closed_streams.append(blue_id)
        for q in self._stream_queues.get(blue_id, []):
            q.put(_END)

    def close(self) -> None:
        for blue_id in list(self._stream_queues):
            self.close_stream(blue_id)


def make_echo_secretary(
    cfg: dict,
    bus: EventBus,
    conversation,
    runner,
    base_dir: Path,
    store,
    *,
    client: "FakeBlueClient | None" = None,
    sec_overrides: dict | None = None,
):
    """The records-era ``backend="echo"`` stand-in: a blue-agent
    Secretary bound to a ``FakeBlueClient`` that answers each prompt
    with a verbatim echo turn. Returns ``(secretary, client)``."""
    from bluedirector.secretary import Secretary

    client = client or FakeBlueClient()
    client.echo = True
    merged = copy.deepcopy(cfg or {})
    sec_cfg = merged.setdefault("agent", {}).setdefault("secretary", {})
    sec_cfg.update(
        {
            "backend": "blue-agent",
            "url": "http://127.0.0.1:1",
            "poll_s": 0.01,
            "timeout_s": 30,
            **(sec_overrides or {}),
        }
    )
    with mock.patch.dict(os.environ, {}, clear=True), mock.patch(
        "bluedirector.secretary.core.BlueClient", return_value=client
    ):
        sec = Secretary(
            merged,
            bus,
            conversation,
            runner,
            base_dir,
            store,
            backend="blue-agent",
        )
    return sec, client


def make_projects(tmp: Path, *names: str) -> ProjectRegistry:
    """ProjectRegistry over ``tmp/projects`` holding ``names`` dirs."""
    root = tmp / "projects"
    root.mkdir(exist_ok=True)
    for name in names:
        (root / name).mkdir(exist_ok=True)
    return ProjectRegistry([root])


def make_runner(
    tmp: Path,
    *,
    projects: tuple[str, ...] = ("proj",),
    bus: EventBus | None = None,
    max_sessions: int = 4,
    poll_s: float = 0.05,
    on_finish=None,
    config_payload: dict | None = None,
    worktree_auto: bool = False,
) -> tuple[BlueRunner, FakeBlueClient]:
    client = FakeBlueClient()
    registry = make_projects(tmp, *projects)
    runner = BlueRunner(
        client,
        registry,
        bus=bus or EventBus(),
        max_sessions=max_sessions,
        poll_s=poll_s,
        on_finish=on_finish,
        config_payload=config_payload,
        worktree_auto=worktree_auto,
    )
    return runner, client


class FakeRepoManager:
    """bluedirector.repo_manager.RepoManager stand-in — same canned
    call/result surface FakeBlueClient uses for repo ops; the
    runner calls it in-process under docker_git: secagent."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.results: dict[str, dict] = {}
        self.fail: Exception | None = None

    def _call(self, name: str, kw: dict) -> dict:
        self.calls.append((name, kw))
        if self.fail is not None:
            raise self.fail
        return self.results.get(name, {"ok": True})

    def prepare(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_prepare", {"user": user, "project": project, **kw}
        )

    def publish(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_publish", {"user": user, "project": project, **kw}
        )

    def commit(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_commit", {"user": user, "project": project, **kw}
        )

    def status(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_status", {"user": user, "project": project, **kw}
        )

    def unmerged(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_unmerged", {"user": user, "project": project, **kw}
        )

    def archive(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_archive", {"user": user, "project": project, **kw}
        )

    def cleanup(self, user: str, project: str, **kw) -> dict:
        return self._call(
            "repo_cleanup", {"user": user, "project": project, **kw}
        )

    def delete_merged(self, user: str, repo: str, branch: str) -> dict:
        return self._call(
            "repo_delete_merged",
            {"user": user, "repo": repo, "branch": branch},
        )
