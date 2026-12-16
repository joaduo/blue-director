"""BlueClient — REST calls against an httpx.MockTransport sidecar."""

import json
import unittest

import httpx

from bluedirector.sidecar_client import BlueApiError, BlueClient


def _client(handler) -> BlueClient:
    return BlueClient(
        "http://sidecar.test",
        transport=httpx.MockTransport(handler),
    )


class BlueClientTest(unittest.TestCase):
    def test_create_session_posts_and_returns_blue_id(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(
                201,
                json={
                    "blue_id": "devin-x-1",
                    "cwd": "/tmp/proj",
                    "worktree": False,
                },
            )

        c = _client(handler)
        res = c.create_session(
            cwd="/tmp/proj",
            agent="devin",
            plan_path="/tmp/plan.md",
            name="plan",
            permission={"mode": "bypass"},
            worktree="auto",
        )
        self.assertEqual(res["blue_id"], "devin-x-1")
        self.assertEqual(res["cwd"], "/tmp/proj")
        self.assertFalse(res["worktree"])
        self.assertEqual(seen["url"], "http://sidecar.test/sessions")
        self.assertEqual(seen["body"]["cwd"], "/tmp/proj")
        self.assertEqual(seen["body"]["agent"], "devin")
        self.assertEqual(seen["body"]["permission"], {"mode": "bypass"})
        self.assertEqual(seen["body"]["worktree"], "auto")
        # None fields are stripped from the body
        self.assertNotIn("model", seen["body"])
        c.close()

    def test_push_runner_config_puts_payload(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"changed": True})

        c = _client(handler)
        payload = {
            "agent_users": {"work": {"path": "~/projects"}},
            "agent_user_setup_scripts": {},
            "devin_path": None,
        }
        out = c.push_runner_config(payload)
        self.assertEqual(seen["method"], "PUT")
        self.assertEqual(seen["url"], "http://sidecar.test/config")
        self.assertEqual(seen["body"], payload)
        self.assertEqual(out, {"changed": True})
        c.close()

    def test_push_runner_config_404_returns_none(self):
        # Sidecar predates PUT /config — caller treats as unsupported.
        c = _client(
            lambda r: httpx.Response(404, json={"detail": "Not Found"})
        )
        self.assertIsNone(c.push_runner_config({}))
        c.close()

    def test_status_get(self):
        def handler(request):
            self.assertEqual(
                request.url.path, "/sessions/devin-x-1"
            )
            return httpx.Response(
                200, json={"blue_id": "devin-x-1", "state": "idle"}
            )

        c = _client(handler)
        st = c.status("devin-x-1")
        self.assertEqual(st["state"], "idle")
        c.close()

    def test_send_posts_text(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(202, json={"accepted": True})

        c = _client(handler)
        c.send("devin-x-1", "follow up")
        self.assertEqual(seen["path"], "/sessions/devin-x-1/messages")
        self.assertEqual(seen["body"], {"text": "follow up"})
        c.close()

    def test_events_since_param(self):
        seen = {}

        def handler(request):
            seen["since"] = request.url.params.get("since")
            return httpx.Response(
                200,
                json={
                    "events": [
                        {"seq": 2, "kind": "message", "data": {}}
                    ]
                },
            )

        c = _client(handler)
        events = c.events("devin-x-1", since=1)
        self.assertEqual(seen["since"], "1")
        self.assertEqual(events[0]["kind"], "message")
        c.close()

    def test_events_window_params(self):
        seen = {}

        def handler(request):
            seen.update(dict(request.url.params))
            return httpx.Response(200, json={"events": []})

        c = _client(handler)
        c.events(
            "devin-x-1",
            since=2,
            limit=5,
            kinds="message,thought",
            before_seq=9,
        )
        self.assertEqual(seen["since"], "2")
        self.assertEqual(seen["limit"], "5")
        self.assertEqual(seen["kinds"], "message,thought")
        self.assertEqual(seen["before_seq"], "9")
        c.close()

    def test_history_get(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen.update(dict(request.url.params))
            return httpx.Response(
                200, json={"view": "turns", "items": [], "total": 0}
            )

        c = _client(handler)
        out = c.history(
            "devin-x-1",
            view="messages",
            n=3,
            kinds="all",
            before_seq=7,
            max_chars=500,
        )
        self.assertEqual(seen["path"], "/sessions/devin-x-1/history")
        self.assertEqual(seen["view"], "messages")
        self.assertEqual(seen["n"], "3")
        self.assertEqual(seen["kinds"], "all")
        self.assertEqual(seen["before_seq"], "7")
        self.assertEqual(seen["max_chars"], "500")
        self.assertEqual(out["view"], "turns")
        c.close()

    def test_interrupt_and_list_sessions(self):
        paths = []

        def handler(request):
            paths.append(request.url.path)
            if request.url.path == "/sessions/devin-x-1/interrupt":
                return httpx.Response(
                    200, json={"ok": True, "interrupted": True}
                )
            return httpx.Response(
                200, json={"sessions": [{"blue_id": "devin-x-1"}]}
            )

        c = _client(handler)
        self.assertTrue(c.interrupt("devin-x-1")["interrupted"])
        sessions = c.list_sessions("/tmp/proj")
        self.assertEqual(sessions[0]["blue_id"], "devin-x-1")
        self.assertIn("/sessions", paths[1])
        c.close()

    def test_http_error_raises(self):
        def handler(request):
            return httpx.Response(400, json={"detail": "bad cwd"})

        c = _client(handler)
        with self.assertRaises(BlueApiError) as ctx:
            c.status("nope")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.detail, "bad cwd")
        c.close()


if __name__ == "__main__":
    unittest.main()
