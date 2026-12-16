"""Sync httpx client for the blue-agent sidecar (`blue-agent serve`).

Wraps the REST surface + the per-session SSE stream. Thread-friendly:
watcher threads and tool handlers call it from plain sync code —
mirrors ``voice/agent.AgentClient``'s role on the voice side.
"""

import json
import logging

import httpx

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8767"


class BlueApiError(Exception):
    """HTTP error from the sidecar with the response `detail` attached
    — FastAPI may send a string or a structured object (e.g. the
    dirty_checkout 409 payload)."""

    def __init__(self, status_code: int, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"blue-agent error {status_code}: {detail}")


def _raise_for_status(resp: httpx.Response) -> None:
    """`raise_for_status` that preserves the FastAPI `detail` body —
    the secretary needs the payload, not "400 Bad Request"."""
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        try:
            detail = e.response.json().get("detail")
        except Exception:
            detail = e.response.text
        raise BlueApiError(e.response.status_code, detail) from e


class BlueClient:
    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        timeout: float = 30.0,
        transport=None,
        token: "str | None" = None,
    ) -> None:
        self.base_url = (base_url or DEFAULT_URL).rstrip("/")
        headers = (
            {"Authorization": f"Bearer {token}"} if token else {}
        )
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers=headers,
        )
        self._streams: dict[str, httpx.Response] = {}

    def close(self) -> None:
        for blue_id in list(self._streams):
            self.close_stream(blue_id)
        self._http.close()

    # -- sessions ----------------------------------------------------

    def create_session(
        self,
        *,
        cwd: str,
        agent: str,
        prompt: str = "",
        plan_path: str | None = None,
        name: str | None = None,
        permission: dict | None = None,
        model: str | None = None,
        allowed_tools: list[str] | None = None,
        inline_plan: bool = False,
        branch_mode: str | None = None,
        branch_base: str | None = None,
        branch_name: str | None = None,
        branch_fetch=None,
        pre_setup: str | None = None,
        worktree: str | None = None,
        plan_content: str | None = None,
        conversation: str | None = None,
    ) -> dict:
        """Create a session — returns the response body
        ``{"blue_id", "cwd", "worktree"}`` (``cwd`` is the resolved
        checkout, which may be a `<project>-N` sibling when
        ``worktree="auto"`` was requested). ``plan_content`` carries
        the plan text itself for sidecars that can't read the
        secretary's filesystem (docker runtimes). ``conversation``
        binds the session to a secretary conversation — its tool
        calls then scope there regardless of which one is active."""
        body = {
            "cwd": cwd,
            "agent": agent,
            "prompt": prompt,
            "plan_path": plan_path,
            "plan_content": plan_content,
            "conversation": conversation,
            "name": name,
            "permission": permission,
            "model": model,
            "allowed_tools": allowed_tools,
            "inline_plan": inline_plan,
            "branch_mode": branch_mode,
            "branch_base": branch_base,
            "branch_name": branch_name,
            "branch_fetch": branch_fetch,
            "pre_setup": pre_setup,
            "worktree": worktree,
        }
        body = {k: v for k, v in body.items() if v is not None}
        resp = self._http.post("/sessions", json=body)
        _raise_for_status(resp)
        return resp.json()

    def status(self, blue_id: str) -> dict:
        resp = self._http.get(f"/sessions/{blue_id}")
        _raise_for_status(resp)
        return resp.json()

    def send(self, blue_id: str, text: str) -> None:
        resp = self._http.post(
            f"/sessions/{blue_id}/messages", json={"text": text}
        )
        _raise_for_status(resp)

    def events(
        self,
        blue_id: str,
        since: int = 0,
        *,
        limit: int | None = None,
        kinds: str | None = None,
        before_seq: int | None = None,
    ) -> list[dict]:
        params: dict = {"since": since}
        if limit is not None:
            params["limit"] = limit
        if kinds is not None:
            params["kinds"] = kinds
        if before_seq is not None:
            params["before_seq"] = before_seq
        resp = self._http.get(
            f"/sessions/{blue_id}/events", params=params
        )
        _raise_for_status(resp)
        return resp.json().get("events", [])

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
        """Summarized session history — ``view="turns"`` or
        ``"messages"``; ``before_seq`` pages into the past."""
        params: dict = {"view": view, "n": n, "max_chars": max_chars}
        if before_seq is not None:
            params["before_seq"] = before_seq
        if kinds is not None:
            params["kinds"] = kinds
        resp = self._http.get(
            f"/sessions/{blue_id}/history", params=params
        )
        _raise_for_status(resp)
        return resp.json()

    def interrupt(self, blue_id: str) -> dict:
        resp = self._http.post(f"/sessions/{blue_id}/interrupt")
        _raise_for_status(resp)
        return resp.json()

    def delete_session(self, blue_id: str, purge: bool = False) -> dict:
        """``purge=True`` — real delete: CLI-side session state, journal
        and index entry go away (409 when a turn is in flight or the
        devin acp proc cannot be started). ``purge=False`` is plain
        detach."""
        params = {"purge": "true"} if purge else None
        resp = self._http.delete(f"/sessions/{blue_id}", params=params)
        _raise_for_status(resp)
        return resp.json()

    def list_sessions(
        self, cwd: str, include_worktrees: bool = False
    ) -> list[dict]:
        """Journal headers for a project checkout; ``include_worktrees``
        unions the repo's verified worktree checkouts, each tagged
        ``checkout`` (ignored by old sidecars — extra query params are
        dropped)."""
        params = {"cwd": cwd}
        if include_worktrees:
            params["include_worktrees"] = "1"
        resp = self._http.get("/sessions", params=params)
        _raise_for_status(resp)
        return resp.json().get("sessions", [])

    def push_runner_config(self, payload: dict) -> "dict | None":
        """PUT /config — replace the sidecar's agent-user config block
        (same shape as `bsec config` export). Returns the resolved
        summary, or None when the sidecar predates the endpoint (404) —
        agent-user isolation is then inactive (legacy mode)."""
        resp = self._http.put("/config", json=payload)
        if resp.status_code == 404:
            return None
        _raise_for_status(resp)
        return resp.json()

    def backends(self) -> dict:
        """GET /backends — per-backend spawn/auth readiness probes
        for the `agent_backend list` tool."""
        resp = self._http.get("/backends")
        _raise_for_status(resp)
        return resp.json()

    def models(self, agent: str, cwd: "str | None" = None) -> dict:
        """GET /models — the models a backend offers
        ``{models: [{value, name}], default, live_switch, source}``."""
        params = {"agent": agent}
        if cwd:
            params["cwd"] = cwd
        resp = self._http.get("/models", params=params)
        _raise_for_status(resp)
        return resp.json()

    def set_model(self, blue_id: str, model: str) -> dict:
        """POST /sessions/{id}/model — change a session's model
        (devin hot, claude on the next reconnect)."""
        resp = self._http.post(
            f"/sessions/{blue_id}/model", json={"model": model}
        )
        _raise_for_status(resp)
        return resp.json()

    def steps(self, blue_id: str) -> list[dict]:
        """GET /sessions/{id}/steps — history steps the session can be
        forked at; each step's ``fork_target_node_id`` feeds
        ``fork()`` (a node id for devin, a message uuid for claude)."""
        resp = self._http.get(f"/sessions/{blue_id}/steps")
        _raise_for_status(resp)
        return resp.json().get("steps", [])

    def fork(self, blue_id: str, target_node_id: "int | str | None") -> dict:
        """POST /sessions/{id}/fork — fork the session's CLI
        conversation at a step; returns
        ``{blue_id, forked_session_id, forked_from}`` — a NEW sidecar
        session bound to the forked CLI session. ``target_node_id``
        is the step's ``fork_target_node_id``: an int node id for
        devin, a message uuid for claude (None forks the full claude
        transcript)."""
        resp = self._http.post(
            f"/sessions/{blue_id}/fork",
            json={"target_node_id": target_node_id},
        )
        _raise_for_status(resp)
        return resp.json()

    # -- repo administration ---------------------------------------------
    # Privileged repo ops by configured project name (requires the
    # sidecar's `repo_admin` capability — BlueRunner enforces it).

    def repo_status(self, project: str, checkout: str = "main") -> dict:
        resp = self._http.post(
            "/repo/status", json={"project": project, "checkout": checkout}
        )
        _raise_for_status(resp)
        return resp.json()

    def repo_sync(
        self,
        project: str,
        direction: str,
        *,
        source_ref: str | None = None,
        target_ref: str | None = None,
        checkout: str = "main",
        switch_to_target: bool = False,
        dirty: str = "fail",
        mode: str = "ff_only",
        publish_origin: bool = False,
    ) -> dict:
        body = {
            "project": project,
            "direction": direction,
            "source_ref": source_ref,
            "target_ref": target_ref,
            "checkout": checkout,
            "switch_to_target": switch_to_target,
            "dirty": dirty,
            "mode": mode,
            "publish_origin": publish_origin,
        }
        resp = self._http.post(
            "/repo/sync",
            json={k: v for k, v in body.items() if v is not None},
        )
        _raise_for_status(resp)
        return resp.json()

    def repo_branch(
        self,
        project: str,
        action: str,
        *,
        branch: str | None = None,
        start_ref: str | None = None,
        checkout: str = "main",
        dirty: str = "fail",
        all_unmerged: bool | None = None,
        branches: "list[str] | None" = None,
        keep_branch: bool | None = None,
    ) -> dict:
        body = {
            "project": project,
            "action": action,
            "branch": branch,
            "start_ref": start_ref,
            "checkout": checkout,
            "dirty": dirty,
            "all_unmerged": all_unmerged or None,
            "branches": branches,
            "keep_branch": keep_branch or None,
        }
        resp = self._http.post(
            "/repo/branch",
            json={k: v for k, v in body.items() if v is not None},
        )
        _raise_for_status(resp)
        return resp.json()

    def repo_commit(
        self,
        project: str,
        *,
        checkout: str = "main",
        message: str | None = None,
    ) -> dict:
        body = {"project": project, "checkout": checkout, "message": message}
        resp = self._http.post(
            "/repo/commit",
            json={k: v for k, v in body.items() if v is not None},
        )
        _raise_for_status(resp)
        return resp.json()

    def repo_archive_dirty(
        self,
        project: str,
        *,
        checkout: str = "main",
    ) -> dict:
        body = {"project": project, "checkout": checkout}
        resp = self._http.post("/repo/archive-dirty", json=body)
        _raise_for_status(resp)
        return resp.json()

    def project_provision(
        self,
        project: str,
        *,
        steps: list | None = None,
        checkout: str = "main",
    ) -> dict:
        body = {"project": project, "steps": steps, "checkout": checkout}
        resp = self._http.post(
            "/projects/provision",
            json={k: v for k, v in body.items() if v is not None},
        )
        _raise_for_status(resp)
        return resp.json()

    # -- worker exec -------------------------------------------------------
    # Arbitrary shell command inside the project's own sidecar runtime
    # (requires the `worker_exec` capability — BlueRunner enforces it).

    def exec(
        self,
        project: str,
        command: str,
        *,
        checkout: str = "main",
        cwd: str | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        body = {
            "project": project,
            "command": command,
            "checkout": checkout,
            "cwd": cwd,
            "timeout_s": timeout_s,
        }
        # The sidecar enforces the command timeout (capped at 600 s) —
        # the read timeout only needs to outlast it.
        read = (timeout_s if timeout_s is not None else 60.0) + 30.0
        resp = self._http.post(
            "/exec",
            json={k: v for k, v in body.items() if v is not None},
            timeout=httpx.Timeout(10.0, read=min(read, 660.0)),
        )
        _raise_for_status(resp)
        return resp.json()

    # -- leftover processes ----------------------------------------------
    # The notifications drawer's kill button — the sidecar re-verifies
    # each pid's start-time before signalling (PID-reuse guard).

    def kill_processes(
        self, processes: list[dict], signal: int = 15
    ) -> dict:
        """POST /processes/kill — ``processes`` are the
        ``{pid, start, user}`` entries from a ``leftover_processes``
        report; returns ``{"results": [{pid, status, detail?}]}``."""
        resp = self._http.post(
            "/processes/kill",
            json={"processes": processes, "signal": signal},
        )
        _raise_for_status(resp)
        return resp.json()

    # -- live stream ---------------------------------------------------

    def stream(self, blue_id: str):
        """Yield live ``{seq, kind, data, ts}`` frames from the session
        SSE endpoint. Live-only kinds (``message_delta``, ``status``,
        …) arrive with ``seq == 0``; persisted kinds carry a journal
        seq. Blocks until the server closes the stream or it drops.

        The active response is tracked so ``close_stream`` can unblock
        a watcher from another thread — ``gen.close()`` can't, since
        the generator is usually mid-read when the reaper finalizes."""
        with self._http.stream(
            "GET",
            f"/sessions/{blue_id}/stream",
            timeout=httpx.Timeout(10.0, read=None),
        ) as resp:
            _raise_for_status(resp)
            self._streams[blue_id] = resp
            try:
                for line in resp.iter_lines():
                    if not line.startswith("data:"):
                        continue  # ": keepalive" comments and blanks
                    try:
                        yield json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
            finally:
                self._streams.pop(blue_id, None)

    def close_stream(self, blue_id: str) -> None:
        """Force-close a session's SSE stream (watcher shutdown)."""
        resp = self._streams.pop(blue_id, None)
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
