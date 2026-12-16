"""`runtime: docker` — per-user container routing.

Covers the secretary side of the feature (no Docker needed):

- ``AgentProjectsRegistry`` resolves docker users' projects under the
  container home (``/home/<user>``) and surfaces
  ``runtime``/``sidecar_url``;
- ``BlueRunner`` splits the pushed agent_users payload per sidecar —
  host users to the env sidecar, each docker sidecar gets only its
  own users with the routing keys stripped and the docker
  lifecycle-script defaults merged in;
- ``client_for`` routes repo ops/session calls to the right client;
- ``start()`` sends ``plan_content`` (the container can't read the
  secretary's plan file);
- delegated checkout probing feeds ``projects_overview`` /
  ``checkout_gate`` / the claims probe through ``repo_status``.
"""

import os
import tempfile
import unittest
from pathlib import Path

from tests.blue_fakes import FakeBlueClient, make_echo_secretary
from bluedirector.conversation import Conversation
from bluedirector.dispatcher import (
    BlueRunner,
    RunnerError,
    runner_config_payload,
)
from bluedirector.events import EventBus
from bluedirector.plan_queue import lane_key
from bluedirector.projects import AgentProjectsRegistry
from bluedirector.sessions import SessionStore

DOCKER_URL = "http://127.0.0.1:8901"


def _agent_users() -> dict:
    return {
        "work": {
            "path": "~/projects",
            "projects": {"web": {"repo": "/srv/src/web"}},
        },
        "worker": {
            "runtime": "docker",
            "sidecar_url": DOCKER_URL,
            "path": "~/projects",
            "projects": {
                "blue-secretary": {
                    "repo": "ssh://git@gitserver/blue-secretary.git"
                }
            },
        },
    }


def _payload() -> dict:
    return runner_config_payload(
        {
            "agent_users": _agent_users(),
            "agent_user_setup_scripts": {},
            "devin_path": None,
            "claude_path": None,
        }
    )


def _registry() -> AgentProjectsRegistry:
    return AgentProjectsRegistry(
        _agent_users(),
        home_lookup=lambda n: f"/Users/{n}",
    )


def _runner(tmp: Path):
    """(runner, env fake, docker fake) — docker client via factory."""
    docker_client = FakeBlueClient()
    env_client = FakeBlueClient()
    runner = BlueRunner(
        env_client,
        _registry(),
        bus=EventBus(),
        poll_s=0.05,
        config_payload=_payload(),
        client_factory=lambda url, token=None: docker_client,
    )
    return runner, env_client, docker_client


class RegistryTest(unittest.TestCase):
    def test_docker_entry_container_paths(self):
        reg = _registry()
        entry = reg.entry("blue-secretary")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["runtime"], "docker")
        self.assertEqual(entry["sidecar_url"], DOCKER_URL)
        self.assertEqual(
            entry["path"], "/home/worker/projects/blue-secretary"
        )
        self.assertEqual(entry["agent_user"], "worker")

    def test_host_entry_unchanged(self):
        reg = _registry()
        entry = reg.entry("web")
        self.assertEqual(entry["path"], "/Users/work/projects/web")
        self.assertIsNone(entry["runtime"])
        # resolve() and entry() agree on user/name refs.
        self.assertEqual(
            reg.resolve("worker/blue-secretary"),
            Path("/home/worker/projects/blue-secretary"),
        )


class PayloadSplitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.env, self.docker = _runner(self.tmp)

    def test_config_push_initializes_authenticated_docker_client(self):
        from unittest import mock

        factory = mock.Mock(return_value=self.docker)
        token = mock.Mock(return_value="peer-token")
        self.runner._client_factory = factory
        self.runner._peer_token_fn = token
        with mock.patch("bluedirector.dispatcher._env_name", return_value="dev"):
            self.runner._push_config()
            self.assertIs(self.runner.client_for("blue-secretary"), self.docker)
        token.assert_called_once_with("dev", "blue-agent-worker")
        factory.assert_called_once_with(DOCKER_URL, "peer-token")

    def test_env_sidecar_gets_only_host_users(self):
        self.runner._push_config()
        host = self.env.pushed_configs[-1]["agent_users"]
        self.assertEqual(sorted(host), ["work"])
        self.assertNotIn("runtime", host["work"])

    def test_docker_sidecar_gets_its_users_normalized(self):
        self.runner._push_config()
        block = self.docker.pushed_configs[-1]["agent_users"]
        self.assertEqual(sorted(block), ["worker"])
        spec = block["worker"]
        self.assertNotIn("runtime", spec)
        self.assertNotIn("sidecar_url", spec)
        # Docker provisioning default merged in; user overrides win.
        self.assertEqual(
            spec["setup_scripts"]["setup_project"],
            "scripts/setup_project_docker.sh",
        )
        self.assertEqual(
            spec["projects"]["blue-secretary"]["repo"],
            "ssh://git@gitserver/blue-secretary.git",
        )

    def test_setup_scripts_override_wins(self):
        payload = _payload()
        payload["agent_users"]["worker"]["setup_scripts"] = {
            "setup_project": "scripts/custom.sh"
        }
        self.runner._config_payload = payload
        self.runner._push_config()
        spec = self.docker.pushed_configs[-1]["agent_users"]["worker"]
        self.assertEqual(
            spec["setup_scripts"]["setup_project"], "scripts/custom.sh"
        )

    def test_capabilities_are_per_sidecar(self):
        self.env.push_result = {"capabilities": ["worktree"]}
        self.docker.push_result = {"capabilities": []}
        self.runner._push_config()
        self.assertTrue(self.runner.supports_worktree("web"))
        self.assertFalse(self.runner.supports_worktree("blue-secretary"))
        self.assertTrue(self.runner.supports_worktree())  # env default


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.env, self.docker = _runner(self.tmp)
        self.env.push_result = {
            "capabilities": ["worktree", "repo_admin", "repo_commit"]
        }
        self.docker.push_result = dict(self.env.push_result)

    def test_client_for_routes_docker_projects(self):
        self.assertIs(self.runner.client_for("web"), self.env)
        self.assertIs(
            self.runner.client_for("blue-secretary"), self.docker
        )
        self.assertIs(self.runner.client_for(None), self.env)
        # user/name refs resolve too.
        self.assertIs(
            self.runner.client_for("worker/blue-secretary"),
            self.docker,
        )

    def test_sidecar_clients_lists_all(self):
        pairs = self.runner.sidecar_clients()
        self.assertEqual(pairs[0], ("", self.env))
        self.assertEqual(pairs[1], (DOCKER_URL, self.docker))

    def test_start_sends_plan_content_to_docker_sidecar(self):
        plan = self.tmp / "plan.md"
        plan.write_text("# Do the thing\n\n- step\n")
        self.runner._push_config()
        d = self.runner.start(plan, project="blue-secretary")
        self.assertEqual(len(self.docker.created), 1)
        self.assertEqual(len(self.env.created), 0)
        call = self.docker.created[0]
        self.assertEqual(call["plan_content"], "# Do the thing\n\n- step\n")
        self.assertEqual(
            call["cwd"], "/home/worker/projects/blue-secretary"
        )
        self.assertIn(d.blue_id, self.docker.sessions)

    def test_start_host_project_sends_no_plan_content(self):
        plan = self.tmp / "plan.md"
        plan.write_text("x")
        self.runner._push_config()
        self.runner.start(plan, project="web")
        self.assertEqual(len(self.env.created), 1)
        self.assertIsNone(self.env.created[0]["plan_content"])
        self.assertEqual(len(self.docker.created), 0)

    def test_start_missing_plan_fails_early(self):
        self.runner._push_config()
        with self.assertRaises(RunnerError):
            self.runner.start(
                self.tmp / "nope.md", project="blue-secretary"
            )
        self.assertEqual(len(self.docker.created), 0)

    def test_status_and_send_route_to_owning_sidecar(self):
        plan = self.tmp / "p.md"
        plan.write_text("x")
        self.runner._push_config()
        d = self.runner.start(plan, project="blue-secretary")
        self.runner.send(d.id, "follow up")
        self.assertEqual(len(self.docker.sent), 1)
        self.assertEqual(len(self.env.sent), 0)
        st = self.runner.status(d.id)
        self.assertEqual(st["blue_id"], d.blue_id)


class DelegatedProbeTest(unittest.TestCase):
    """the secretary's drawer/gate paths read docker checkouts through
    repo_status(checkout="all") on the container sidecar."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runner, self.env, self.docker = _runner(self.tmp)
        store = SessionStore(
            self.tmp / "conversations", index_delay_s=0
        )
        self.sec, _ = make_echo_secretary(
            {"agent": {"plans_dir": "plans"}},
            EventBus(),
            Conversation(),
            self.runner,
            self.tmp,
            store,
        )
        self.docker.repo_results["repo_status"] = {
            "project": "blue-secretary",
            "checkouts": [
                {
                    "name": "main",
                    "path": "/home/worker/projects/blue-secretary",
                    "worktree": False,
                    "provisioned": True,
                    "branch": "feature-x",
                    "head": "abc123",
                    "dirty": False,
                    "files": 0,
                    "bytes": 0,
                    "busy": False,
                    "sessions": [],
                }
            ],
        }
        # Host agent_users delegate to the env sidecar too.
        self.env.repo_results["repo_status"] = {
            "project": "web",
            "checkouts": [
                {
                    "name": "main",
                    "path": "/Users/work/projects/web",
                    "worktree": False,
                    "provisioned": True,
                    "branch": "main",
                    "head": "def456",
                    "dirty": False,
                    "files": 0,
                    "bytes": 0,
                    "busy": False,
                    "sessions": [],
                }
            ],
        }

    def test_overview_uses_container_probe(self):
        ov = self.sec.projects_overview()
        proj = next(
            p for p in ov["projects"] if p["name"] == "blue-secretary"
        )
        self.assertEqual(len(proj["checkouts"]), 1)
        co = proj["checkouts"][0]
        self.assertEqual(co["branch"], "feature-x")
        self.assertEqual(co["head"], "abc123")
        self.assertTrue(co["provisioned"])
        # Host agent_users are probed through the env sidecar too.
        web = next(p for p in ov["projects"] if p["name"] == "web")
        self.assertEqual(web["checkouts"][0]["name"], "main")
        self.assertEqual(web["checkouts"][0]["head"], "def456")

    def test_gate_uses_container_probe(self):
        gate = self.sec.checkout_gate("blue-secretary", "main")
        # No claim yet — but the live state came from the container.
        self.assertFalse(gate["enabled"])
        self.assertEqual(gate["reason"], "no agent has claimed this checkout")
        self.assertEqual(gate["live"]["branch"], "feature-x")

    def test_gate_unknown_checkout(self):
        gate = self.sec.checkout_gate("blue-secretary", "7")
        self.assertFalse(gate["enabled"])
        self.assertIn("not a verified worktree", gate["reason"])

    def test_sidecar_down_reports_unreachable(self):
        self.docker.repo_fail = RuntimeError("boom")
        gate = self.sec.checkout_gate("blue-secretary", "main")
        self.assertFalse(gate["enabled"])
        self.assertIn("unreachable", gate["reason"])

    def test_repo_ops_route_to_docker_sidecar(self):
        self.docker.push_result = {"capabilities": ["repo_admin"]}
        self.env.push_result = {"capabilities": ["repo_admin"]}
        out = self.sec._tool_repo_status("blue-secretary")
        self.assertEqual(out["project"], "blue-secretary")
        self.assertEqual(self.docker.repo_calls[-1][0], "repo_status")
        self.assertEqual(len(self.env.repo_calls), 0)

    def test_claim_probe_reads_container_state(self):
        plan = self.tmp / "p.md"
        plan.write_text("x")
        self.runner._push_config()
        d = self.runner.start(plan, project="blue-secretary")
        self.sec.notify_started(d)
        claim = self.sec.claims.get(lane_key("blue-secretary", "main"))
        self.assertEqual(claim["branch"], "feature-x")
        self.assertEqual(claim["head"], "abc123")


class ConfigMountTest(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        from bsec import docker

        self.docker = docker
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        self.patch = mock.patch.object(docker, "_config_dir", return_value=self.config)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        users_patch = mock.patch("bsec.users._config_dir", return_value=self.config)
        users_patch.start()
        self.addCleanup(users_patch.stop)
        self.env_patch = mock.patch.dict("os.environ", {}, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        for name in ("dev.config.yaml", "dev.agent_config.yaml"):
            (self.config / name).write_text("agent: {}\n")

    def test_permissions_and_resolved_sources(self):
        target = self.root / "agent $ config.yaml"
        target.write_text("agent: {}\n")
        agent = self.config / "dev.agent_config.yaml"
        agent.unlink()
        agent.symlink_to(Path("..") / target.name)
        mounts = self.docker._config_mounts("dev")
        self.assertEqual(len(mounts), 2)
        self.assertTrue(mounts[0]["read_only"])
        self.assertFalse(mounts[1]["read_only"])
        self.assertEqual(mounts[1]["source"], str(target.resolve()).replace("$", "$$"))
        self.assertFalse(mounts[1]["bind"]["create_host_path"])
        self.assertTrue(agent.is_symlink())

    def test_chained_local_env_and_override(self):
        from unittest import mock

        target = self.root / "override.yaml"
        target.write_text("agent: {}\n")
        link = self.root / "chain"
        link.symlink_to(target)
        (self.config / "local.env").symlink_to(link)
        with mock.patch.dict("os.environ", {"BSEC_AGENT_CONFIG": str(link)}):
            mounts = self.docker._config_mounts("dev")
        self.assertEqual(mounts[1]["source"], str(target.resolve()))
        self.assertTrue(mounts[1]["target"].endswith("dev.agent_config.yaml"))
        self.assertEqual(mounts[2]["source"], str(target.resolve()))
        self.assertTrue(mounts[2]["read_only"])
        explicit = self.docker._config_mounts("dev", str(target))
        self.assertEqual(explicit[1]["source"], str(target.resolve()))

    def test_unprefixed_optional_files(self):
        self.assertEqual(self.docker._config_mounts(""), [])
        (self.config / "agent_config.yaml").write_text("agent: {}\n")
        mounts = self.docker._config_mounts("")
        self.assertEqual(len(mounts), 1)
        self.assertFalse(mounts[0]["read_only"])

    def test_invalid_targets(self):
        source = self.config / "dev.config.yaml"
        source.unlink()
        for target in (self.root / "missing", self.root):
            with self.subTest(target=target):
                source.symlink_to(target)
                with self.assertRaises(self.docker.BsecError):
                    self.docker._config_mounts("dev")
                source.unlink()
        with self.assertRaises(self.docker.BsecError):
            self.docker._config_mounts("dev")

    def test_project_mutations_preserve_host_symlink(self):
        from unittest import mock
        from bsec import projects
        import yaml

        target = self.root / "agent.yaml"
        target.write_text("agent:\n  runner:\n    agent_users:\n      worker:\n        projects: {}\n")
        source = self.config / "dev.agent_config.yaml"
        source.unlink()
        source.symlink_to(target)
        mount = self.docker._config_mounts("dev")[1]
        with mock.patch.object(projects, "sh"), mock.patch.object(
            projects, "harden_repo"
        ), mock.patch.object(projects, "_new_project_script", return_value=Path("/fake/setup")):
            projects.create_project(
                "example", user="worker", repo_path=str(self.root / "repo"),
                canonical="host", config_path=mount["source"],
            )
        registered = yaml.safe_load(target.read_text())["agent"]["runner"]["agent_users"]["worker"]["projects"]
        self.assertIn("example", registered)
        projects.cmd_project_rm("example", config_path=mount["source"])
        worker = yaml.safe_load(target.read_text())["agent"]["runner"]["agent_users"]["worker"] or {}
        self.assertFalse(worker.get("projects"))
        self.assertTrue(source.is_symlink())

    def test_validation_precedes_build_and_compose(self):
        from unittest import mock

        (self.config / "dev.config.yaml").unlink()
        cfg = {"agent": {"secretary": {"runtime": "docker"}}}
        with mock.patch.object(self.docker, "_require_docker"), mock.patch.object(
            self.docker, "_load_agent_config", return_value=cfg
        ), mock.patch.object(self.docker, "cmd_build") as build, mock.patch.object(
            self.docker, "_compose"
        ) as compose:
            with self.assertRaises(self.docker.BsecError):
                self.docker.cmd_up(env="dev", build=True)
        build.assert_not_called()
        compose.assert_not_called()


class ComposeRenderTest(unittest.TestCase):
    """The rendered compose project — network attach and service
    stanzas are pure dicts, no daemon needed."""

    @staticmethod
    def _cfg(**secretary):
        return {
            "agent": {
                "runner": {
                    "agent_users": {
                        "myuser": {
                            "runtime": "docker",
                            "path": "~/projects",
                        }
                    }
                },
                "secretary": dict(secretary),
            }
        }

    @staticmethod
    def _render(**kw):
        """_render_env_compose with the host-touching helpers stubbed
        out — keeper port reads, image inspection and the gitserver
        state-dir touch never fire."""
        from unittest import mock

        from bsec import docker as bdocker
        from bsec import gitserver

        with mock.patch.object(
            bdocker, "_image_id", return_value="sha256:x"
        ), mock.patch.object(
            bdocker, "_reserve_port", return_value=9000
        ), mock.patch.object(
            gitserver, "ensure_mount_state",
            return_value=(Path("/gs/remotes.yaml"), Path("/gs/repos")),
        ):
            return bdocker._render_env_compose("dev", **kw)

    def test_secretary_runtime_key(self):
        from unittest import mock

        from bsec import docker as bdocker

        self.assertEqual(bdocker.secretary_runtime(None), "host")
        self.assertEqual(
            bdocker.secretary_runtime(self._cfg(runtime="docker")),
            "docker",
        )
        cfg = self._cfg(runtime="docker")
        with mock.patch.object(
            bdocker, "_load_agent_config", return_value=cfg
        ):
            self.assertTrue(bdocker.cmd_secretary_enabled())
        cfg = self._cfg()
        with mock.patch.object(
            bdocker, "_load_agent_config", return_value=cfg
        ):
            self.assertFalse(bdocker.cmd_secretary_enabled())

    def _render_kwargs(self, **over):
        kw = {
            "users": {
                "myuser": {"runtime": "docker", "path": "~/projects"}
            },
            "sec_name": "secretary",
            "sec_server": True,
            "home_dir": Path("/Users/myuser/sec-home"),
            "seed_dirs": {
                "director": Path("/seed/sec"),
                "secagent": Path("/seed/qa"),
                "agents": {"myuser": Path("/seed/myuser")},
            },
            "uid_gid": ("501", "20"),
            "gateway": "host.docker.internal",
            "extra_hosts": [],
            "echo": False,
            "no_auth": False,
        }
        kw.update(over)
        return kw

    def test_networks_attach(self):
        doc, _dotenv = self._render(**self._render_kwargs())
        svcs = doc["services"]
        self.assertEqual(
            set(svcs), {"director", "secagent", "agent-myuser"}
        )
        # The director attaches to BOTH networks — it dials agent
        # sidecars and the secagent dials it.
        self.assertEqual(
            set(svcs["director"]["networks"]),
            {"blue-agent", "director"},
        )
        # The secagent sits ONLY on the private director net — no
        # blue-agent, no gitserver reachability.
        self.assertEqual(
            set(svcs["secagent"]["networks"]), {"director"}
        )
        # Agent users only see the shared net.
        self.assertEqual(
            set(svcs["agent-myuser"]["networks"]), {"blue-agent"}
        )
        # The env owns its blue-agent-<env> bridge — no external
        # shared network.
        self.assertEqual(
            doc["networks"]["blue-agent"],
            {"name": "blue-agent-dev"},
        )
        self.assertEqual(
            doc["networks"]["director"],
            {"name": "blue-director-dev"},
        )

    def test_configuration_mounts_are_director_only(self):
        mounts = [{"type": "bind", "source": "/config/agent.yaml",
                   "target": "/home/secretary/.config/blue-secretary/dev.agent_config.yaml",
                   "read_only": False, "bind": {"create_host_path": False}}]
        doc, _ = self._render(**self._render_kwargs(config_mounts=mounts))
        self.assertIn(mounts[0], doc["services"]["director"]["volumes"])
        for name in ("secagent", "agent-myuser"):
            self.assertNotIn(mounts[0], doc["services"][name]["volumes"])
        self.assertFalse(any(
            isinstance(mount, str) and "CONFIG_DIR" in mount
            for mount in doc["services"]["director"]["volumes"]
        ))

    def test_director_mounts_gitserver_state(self):
        doc, _ = self._render(**self._render_kwargs())
        volumes = doc["services"]["director"]["volumes"]
        self.assertIn(
            "/gs/remotes.yaml:/home/secretary/.config/blue-secretary"
            "/docker/gitserver/remotes.yaml",
            volumes,
        )
        self.assertIn(
            "/gs/repos:/home/secretary/.config/blue-secretary"
            "/docker/gitserver/repos:ro",
            volumes,
        )

    def test_service_shapes(self):

        home = Path("/Users/myuser/sec-home")
        doc, _ = self._render(
            **self._render_kwargs(
                extra_hosts=["host.docker.internal:host-gateway"],
                echo=True,
                no_auth=True,
            )
        )
        sec = doc["services"]["director"]
        self.assertEqual(sec["image"], "blue-director")
        self.assertEqual(sec["container_name"], "blue-director-dev")
        self.assertEqual(
            sec["ports"], ["127.0.0.1:${BLUE_DIRECTOR_PORT}:8766"]
        )
        self.assertIn(
            "git-ws:/srv/blue/git", sec["volumes"]
        )
        self.assertIn(
            "host.docker.internal:host-gateway", sec["extra_hosts"]
        )
        env_map = sec["environment"]
        self.assertEqual(env_map["BLUEDIRECTOR_DOCKER"], "1")
        self.assertEqual(env_map["BLUEDIRECTOR_ENV"], "dev")
        self.assertEqual(env_map["BLUEDIRECTOR_BACKEND"], "echo")
        self.assertEqual(env_map["BLUEDIRECTOR_NO_AUTH"], "1")
        self.assertEqual(
            env_map["BLUEBUTTON_SECAGENT_URL"],
            "http://blue-secagent-dev:8767",
        )

        qa = doc["services"]["secagent"]
        self.assertEqual(qa["image"], "blue-agent")
        self.assertEqual(qa["container_name"], "blue-secagent-dev")
        self.assertEqual(
            qa["environment"]["BLUE_AGENT_CONFIG"],
            "/run/blue-seed/secagent-config.json",
        )
        # The home mounts same-path; the seed rides read-only.
        self.assertIn(f"{home}:{home}", qa["volumes"])
        self.assertIn("/seed/qa:/run/blue-seed:ro", qa["volumes"])

        agent = doc["services"]["agent-myuser"]
        self.assertEqual(agent["container_name"], "blue-agent-dev-myuser")
        self.assertIn(
            "agent-myuser-home:/home/myuser", agent["volumes"]
        )
        self.assertIn(
            "/seed/myuser:/run/blue-seed:ro", agent["volumes"]
        )

    def test_shared_project(self):
        from bsec import gitserver

        # Bind-mounted store (the default) — the repos are host files.
        doc = gitserver.render_shared_compose()
        svc = doc["services"]["gitserver"]
        self.assertEqual(svc["container_name"], "blue-gitserver")
        # 0.0.0.0 — foreign-VM daemons + LAN peers reach the store.
        self.assertEqual(
            svc["ports"], ["0.0.0.0:${GITSERVER_PORT}:22"]
        )
        self.assertIn("${GITSERVER_STORE}:/srv/git", svc["volumes"])
        self.assertIn(
            "${AUTHORIZED_KEYS}:/etc/blue/authorized_keys:ro",
            svc["volumes"],
        )
        # External-service render — no networks at all; envs and
        # clients reach the store over host.docker.internal:<port>.
        self.assertEqual(set(doc["services"]), {"gitserver"})
        self.assertNotIn("networks", doc)
        self.assertNotIn("volumes", doc)
        # Rollback mode keeps the legacy named volume.
        doc = gitserver.render_shared_compose(volume_mode=True)
        self.assertEqual(
            doc["services"]["gitserver"]["volumes"][0],
            "repos:/srv/git",
        )
        self.assertEqual(
            doc["volumes"]["repos"], {"name": "blue-gitserver-repos"}
        )

    def test_secagent_seed_has_no_gitserver_key(self):
        import tempfile

        from bsec import docker as bdocker

        cfg = self._cfg(
            user={
                "name": "secretary",
                "path": "/Users/myuser/sec-home",
                "repo": "ssh://git@gitserver/home.git",
                "branch": "dev",
            }
        )
        with tempfile.TemporaryDirectory() as td:
            from unittest import mock

            with mock.patch.object(
                bdocker, "_docker_dir", return_value=Path(td)
            ), mock.patch.object(
                bdocker, "_pk_credential", return_value="tok"
            ), mock.patch.object(
                bdocker, "_keeper_available", return_value=False
            ):
                seed = bdocker._secagent_seed(
                    "dev",
                    "secretary",
                    cfg,
                    Path("/Users/myuser/sec-home"),
                    "http://blue-director-dev:8766",
                )
            self.assertFalse((seed / "gitserver_key").exists())
            self.assertTrue(
                (seed / "secagent-config.json").exists()
            )
            self.assertEqual(
                (
                    seed / "home" / ".config" / "blue-secretary"
                    / "secretary_url"
                ).read_text().strip(),
                "http://blue-director-dev:8766",
            )

    def test_director_seed_peers(self):
        import tempfile

        from bsec import docker as bdocker

        written = {}

        def fake_write(seed_dir, **kw):
            written.update(kw)
            (seed_dir / "credentials.json").write_text("{}")

        with tempfile.TemporaryDirectory() as td:
            from unittest import mock

            key = Path(td) / "k"
            key.write_text("priv")
            with mock.patch.object(
                bdocker, "_docker_dir", return_value=Path(td)
            ), mock.patch.object(
                bdocker, "_write_credentials", side_effect=fake_write
            ):
                bdocker._director_seed(
                    "dev", key,
                    {"myuser": {}, "jane": {}},
                )
        self.assertEqual(
            written["identity"],
            "blue-secretary/dev/blue-director",
        )
        self.assertEqual(
            written["peers"],
            [
                "blue-agent",
                "blue-agent-secretary",
                ("stt-server", "shared"),
                "blue-agent-jane",
                "blue-agent-myuser",
            ],
        )
        self.assertEqual(written["shared_role"], "blue-director")
        # The keeper identity key seeds the live /clients/verify path;
        # no client hash map is exported into the container.
        self.assertTrue(written["identity_key"])
        self.assertNotIn("client_verify", written)

    def test_no_auth_opens_sidecars(self):
        """``--no-auth``/``BLUEDIRECTOR_NO_AUTH`` extends explicit open
        mode to the sidecar gates (they fail closed otherwise)."""
        from unittest import mock

        nauth = mock.patch.dict(os.environ)
        nauth.start()
        self.addCleanup(nauth.stop)
        os.environ.pop("BLUEDIRECTOR_NO_AUTH", None)
        doc, _ = self._render(**self._render_kwargs(no_auth=True))
        for svc in ("secagent", "agent-myuser"):
            self.assertEqual(
                doc["services"][svc]["environment"]["BLUE_AGENT_NO_AUTH"],
                "1",
            )
        self.assertNotIn(
            "BLUE_AGENT_NO_AUTH", doc["services"]["director"]["environment"]
        )
        # Without the flag nothing is injected.
        doc, _ = self._render(**self._render_kwargs(no_auth=False))
        for svc in ("secagent", "agent-myuser"):
            self.assertNotIn(
                "BLUE_AGENT_NO_AUTH",
                doc["services"][svc]["environment"],
            )


class NonOwnerSeedTest(unittest.TestCase):
    """``_write_credentials`` without registry-owner rights: every
    file-owner read fails, so each value comes from a self-read with
    a minted identity key (peer tokens with the PEER's key, the
    shared secret copy with the service's own key)."""

    def test_self_read_fallback(self):
        import json
        import tempfile
        from unittest import mock

        from bsec import docker as bdocker

        reads = []

        def read_as(key, group, env, role, name=None):
            reads.append((key, f"{group}/{env}/{role}", name))
            store = {
                ("key-blue-director", "blue-secretary/dev/blue-director", None): "own",
                ("key-blue-agent-x", "blue-secretary/dev/blue-agent-x", None): "peer",
                ("key-blue-director", "blue-secretary/shared/blue-director", "GROQ_API_KEY"): "gem",
            }
            return store.get((key, f"{group}/{env}/{role}", name))

        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            bdocker, "_keeper_available", return_value=True
        ), mock.patch.object(
            bdocker, "_pk_credential", return_value=None
        ), mock.patch.object(
            bdocker, "_pk_identity",
            side_effect=lambda g, e, r: f"key-{r}",
        ), mock.patch.object(
            bdocker, "_pk_read_as", side_effect=read_as
        ), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            path = bdocker._write_credentials(
                Path(td),
                identity="blue-secretary/dev/blue-director",
                peers=["blue-agent-x"],
                secrets=("GROQ_API_KEY",),
                shared_role="blue-director",
                identity_key=True,
            )
            doc = json.loads(path.read_text())
        self.assertEqual(doc["own_access_token"], "own")
        self.assertEqual(doc["peer_tokens"], {"blue-agent-x": "peer"})
        self.assertEqual(doc["secrets"], {"GROQ_API_KEY": "gem"})
        self.assertEqual(doc["identity_key"], "key-blue-director")
        self.assertNotIn("client_verify", doc)
        # The peer token is read with the peer's own key, never the
        # director's.
        self.assertIn(
            ("key-blue-agent-x", "blue-secretary/dev/blue-agent-x", None),
            reads,
        )

    def test_owner_read_wins(self):
        import tempfile
        from unittest import mock

        from bsec import docker as bdocker

        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            bdocker, "_keeper_available", return_value=True
        ), mock.patch.object(
            bdocker, "_pk_credential", return_value="tok"
        ), mock.patch.object(
            bdocker, "_pk_identity"
        ) as mint, mock.patch.object(bdocker, "_pk_read_as") as read_as:
            bdocker._write_credentials(
                Path(td), identity="blue-secretary/dev/blue-agent-x"
            )
        mint.assert_not_called()
        read_as.assert_not_called()


class SecretaryToolsUrlFileTest(unittest.TestCase):
    """``secretary-tools _base_url`` — the seeded secretary_url file
    step between env override and pkeeper (docker stacks seed it into
    the secagent's home)."""

    @staticmethod
    def _load():
        import importlib.util

        import importlib.machinery

        spec = importlib.util.spec_from_file_location(
            "secretary_tools",
            Path(__file__).parent.parent
            / "home-skel" / "scripts" / "secretary-tools",
            loader=importlib.machinery.SourceFileLoader(
                "secretary_tools",
                str(
                    Path(__file__).parent.parent
                    / "home-skel" / "scripts" / "secretary-tools"
                ),
            ),
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_url_file_wins_over_keeper_env(self):
        import os
        from unittest import mock

        tools = self._load()
        with tempfile.TemporaryDirectory() as home:
            cfg = (
                Path(home) / ".config" / "blue-secretary"
            )
            cfg.mkdir(parents=True)
            (cfg / "secretary_url").write_text(
                "http://blue-director-dev:8766\n"
            )
            env = {
                "HOME": home,
                "PKEEPER_ENV": "dev",
                # pkeeper would answer a different port — the file
                # must win and _pkeeper_port must never run.
                "PKEEPER_PORT": "1",
            }
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(
                        tools, "_pkeeper_port",
                        side_effect=AssertionError("keeper called"),
                    ):
                url, err = tools._base_url()
        self.assertIsNone(err)
        self.assertEqual(url, "http://blue-director-dev:8766")

    def test_env_override_wins_over_file(self):
        import os
        from unittest import mock

        tools = self._load()
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".config" / "blue-secretary"
            cfg.mkdir(parents=True)
            (cfg / "secretary_url").write_text("http://x:1\n")
            with mock.patch.dict(
                os.environ,
                {"HOME": home, "SECRETARY_URL": "http://explicit:9/"},
                clear=True,
            ):
                url, err = tools._base_url()
        self.assertIsNone(err)
        self.assertEqual(url, "http://explicit:9")


if __name__ == "__main__":
    unittest.main()
