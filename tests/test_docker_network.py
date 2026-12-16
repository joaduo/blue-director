import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from bsec import docker, docker_network as network, gitserver


class NetworkInventoryTest(unittest.TestCase):
    def inventory(self):
        return {"version": 1, "envs": {}}

    def test_dev_beta_keep_stable_disjoint_assignments(self):
        dev = network.plan(self.inventory(), "dev", {"work": {}}, ["172.16.0.0/24"])
        beta = network.plan(dev, "beta", {"worker": {}}, ["172.16.0.0/24"])
        again = network.plan(beta, "dev", {"work": {}, "other": {}}, ["172.16.0.0/24"])
        self.assertEqual(again["envs"]["beta"], beta["envs"]["beta"])
        self.assertEqual(again["envs"]["dev"]["workers"]["work"], dev["envs"]["dev"]["workers"]["work"])
        subnets = [n["subnet"] for n in network.networks(again)]
        self.assertEqual(len(subnets), len(set(subnets)))
        self.assertNotIn("172.16.0.0/24", subnets)
        doc = gitserver.render_shared_compose(volume_mode=True)
        # The shared render carries no env networks — the gitserver is
        # an external service reached over host.docker.internal:<port>.
        self.assertNotIn("networks", doc["services"]["gitserver"])
        self.assertNotIn("networks", doc)
        self.assertEqual(doc["volumes"]["repos"]["name"], "blue-gitserver-repos")

    def test_guard_verification_detects_stale_namespace_even_with_same_container_id(self):
        outputs = ["", "guard-id", "container:guard-id", "net:[1]", "net:[2]"]
        with mock.patch.object(docker, "_docker", side_effect=[mock.Mock(stdout=value) for value in outputs]):
            with self.assertRaisesRegex(docker.BsecError, "stale guard"):
                docker._verify_guard("dev", "work")
        outputs[-1] = "net:[1]"
        with mock.patch.object(docker, "_docker", side_effect=[mock.Mock(stdout=value) for value in outputs]):
            docker._verify_guard("dev", "work")

    def test_saved_allocations_fail_on_new_route_conflict(self):
        inventory = network.plan(self.inventory(), "dev", {"work": {}}, [])
        occupied = [inventory["envs"]["dev"]["core"]["subnet"]]
        with self.assertRaisesRegex(docker.BsecError, "overlaps"):
            network.plan(inventory, "dev", {"work": {}}, occupied)

    def test_inventory_roundtrip_and_bad_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inventory = network.plan(self.inventory(), "dev", {"work": {}}, [])
            with network.inventory_lock(root):
                network.save(root, inventory)
                self.assertEqual(network.load(root), inventory)
        for env, pool in (("../dev", "172.16.0.0/12"), ("dev", "8.8.8.0/24")):
            with self.assertRaises(docker.BsecError):
                network.plan(self.inventory(), env, {}, [], pool=pool)
        with self.assertRaises(docker.BsecError):
            network.plan(self.inventory(), "dev", {"work": {}}, ["172.16.0.0/12"])
        with self.assertRaises(docker.BsecError):
            network.mode({"agent": {"runner": {"docker_network": "typo"}}})

    def test_isolated_service_shapes(self):
        record = network.plan(self.inventory(), "dev", {"work": {}}, [])["envs"]["dev"]
        legacy = {"services": {
            "director": {"networks": {"blue-agent": {}}, "ports": ["127.0.0.1:18021:8766"]},
            "secagent": {"networks": {"director": {}}},
            "agent-work": {"networks": {"blue-agent": {}}, "ports": ["127.0.0.1:18027:8767"],
                           "volumes": ["original-home:/home/work"]},
        }, "networks": {}}
        doc = network.environment(copy.deepcopy(legacy), "dev", record, {"work": Path("/guard/policy.json")})
        services = doc["services"]
        self.assertEqual(services["agent-work"]["network_mode"], "service:guard-work")
        self.assertNotIn("ports", services["agent-work"])
        self.assertNotIn("networks", services["agent-work"])
        self.assertEqual(services["agent-work"]["volumes"], legacy["services"]["agent-work"]["volumes"])
        self.assertIn("NET_ADMIN", services["agent-work"]["cap_drop"])
        self.assertIn("NET_RAW", services["agent-work"]["cap_drop"])
        self.assertEqual(services["guard-work"]["cap_add"], ["NET_ADMIN"])
        self.assertEqual(services["guard-work"]["cap_drop"], ["ALL"])
        worker_net = record["workers"]["work"]["name"]
        self.assertIn("blue-agent-dev-work", services["guard-work"]["networks"][worker_net]["aliases"])
        self.assertEqual(set(services["secagent"]["networks"]), {record["core"]["name"]})
        self.assertEqual(services["director"]["ports"], legacy["services"]["director"]["ports"])
        self.assertEqual(services["agent-work"]["depends_on"]["guard-work"]["condition"], "service_healthy")


class IsolatedLaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for patcher in (
            mock.patch.object(docker, "_docker_dir", return_value=self.root),
            mock.patch.dict("os.environ", {}, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cfg = {"agent": {"secretary": {"runtime": "docker"}, "runner": {
            "docker_network": "isolated", "agent_users": {"work": {"runtime": "docker"}}}}}

    def test_up_prepares_inventory_without_changing_other_environments(self):
        with mock.patch.object(docker, "_load_agent_config", return_value=self.cfg), mock.patch.object(
            docker, "_require_docker"
        ), mock.patch.object(docker, "_image_id", return_value="sha"), mock.patch.object(
            docker, "_isolation_inputs", return_value=([], ["192.168.1.2/32"])
        ), mock.patch.object(docker, "_cmd_up") as up:
            docker.cmd_up(env="dev")
            docker.cmd_up(env="beta")
        state = up.call_args.kwargs["network_state"]
        self.assertEqual(set(state["envs"]), {"dev", "beta"})
        self.assertEqual(network.load(self.root), state)
        self.assertEqual(state["envs"]["dev"]["protected_cidrs"], ["192.168.1.2/32"])

    def test_isolation_refuses_host_director_and_disabled_auth(self):
        self.cfg["agent"]["secretary"]["runtime"] = "host"
        with mock.patch.object(docker, "_load_agent_config", return_value=self.cfg):
            with self.assertRaisesRegex(docker.BsecError, "runtime: docker"):
                docker.cmd_up(env="dev")
            self.cfg["agent"]["secretary"]["runtime"] = "docker"
            with self.assertRaisesRegex(docker.BsecError, "require authentication"):
                docker.cmd_up(env="dev", no_auth=True)

    def test_registered_isolation_cannot_be_overwritten_by_legacy_up(self):
        network.save(self.root, {"version": 1, "envs": {}})
        with mock.patch.object(docker, "_load_agent_config", return_value={}), mock.patch.object(docker, "_cmd_up") as up:
            with self.assertRaisesRegex(docker.BsecError, "isolated networks"):
                docker.cmd_up(env="dev")
        up.assert_not_called()

    def test_urls_does_not_publish_or_reserve_worker_ports(self):
        with mock.patch.object(docker, "_load_agent_config", return_value=self.cfg), mock.patch.object(docker, "_reserve_port") as reserve:
            self.assertEqual(docker.cmd_urls(env="dev"), {})
        reserve.assert_not_called()

    def test_migration_snapshot_is_private_and_not_overwritten(self):
        project = self.root / "dev"
        project.mkdir()
        source = project / "compose.yaml"
        source.write_text("synthetic-original")
        docker._snapshot_before_isolation(self.root, "dev")
        source.write_text("synthetic-new")
        docker._snapshot_before_isolation(self.root, "dev")
        backup = self.root / "before-isolation/dev/dev-compose.yaml"
        self.assertEqual(backup.read_text(), "synthetic-original")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_worker_seeds_are_scoped_by_environment(self):
        with mock.patch.object(docker, "_seed_home_files"):
            dev = docker._seed_dir("work", env="dev")
            beta = docker._seed_dir("work", env="beta")
        self.assertNotEqual(dev, beta)
        self.assertEqual(dev.name, "seed-dev-work")
        self.assertEqual(beta.name, "seed-beta-work")

    def test_isolation_does_not_reuse_stale_seeds_without_keeper(self):
        with mock.patch.object(docker, "_load_agent_config", return_value=self.cfg), mock.patch.object(
            docker, "_require_docker"
        ), mock.patch.object(docker, "_keeper_available", return_value=False):
            with self.assertRaisesRegex(docker.BsecError, "requires Port Keeper"):
                docker._cmd_up(env="dev", network_state={"envs": {"dev": {"workers": {}}}})

    def test_secagent_git_key_is_seeded_separately(self):
        key = self.root / "dedicated-key"
        key.write_text("synthetic-key")
        with mock.patch.object(docker, "_seed_home_files"), mock.patch.object(
            docker, "_write_credentials"
        ), mock.patch.object(docker, "secagent_config", return_value={"agent_users": {"secretary": {}}}):
            seed = docker._secagent_seed("dev", "secretary", {}, self.root / "home",
                                         "http://blue-director-dev:8766", git_key=key)
        self.assertEqual((seed / "gitserver_key").read_text(), "synthetic-key")
        self.assertEqual((seed / "gitserver_key").stat().st_mode & 0o777, 0o600)

    def test_secagent_seed_carries_no_repo_manager_block(self):
        # Repo administration moved to the director — the secagent
        # config never carries the managed-user map, and a keyless
        # reseed removes a stale gitserver_key from an earlier mode.
        key = self.root / "dedicated-key"
        key.write_text("synthetic-key")
        with mock.patch.object(docker, "_seed_home_files"), mock.patch.object(
            docker, "_write_credentials"
        ), mock.patch.object(docker, "secagent_config", return_value={"agent_users": {"secretary": {}}}):
            seed = docker._secagent_seed("dev", "secretary", {}, self.root / "home",
                                         "http://blue-director-dev:8766",
                                         git_key=key)
            self.assertTrue((seed / "gitserver_key").exists())
            seed = docker._secagent_seed("dev", "secretary", {}, self.root / "home",
                                         "http://blue-director-dev:8766")
        conf = json.loads((seed / "secagent-config.json").read_text())
        self.assertNotIn("repo_manager", conf)
        self.assertFalse((seed / "gitserver_key").exists())

    def test_seed_dir_without_key_removes_stale_gitserver_key(self):
        key = self.root / "key"
        key.write_text("synthetic")
        with mock.patch.object(docker, "_seed_home_files"):
            seeded = docker._seed_dir("work", key, env="dev")
            self.assertTrue((seeded / "gitserver_key").exists())
            # The keyless reseed (migration to docker_git: secagent)
            # must not leave a stale credential behind.
            reseeded = docker._seed_dir("work", None, env="dev")
        self.assertEqual(seeded, reseeded)
        self.assertFalse((reseeded / "gitserver_key").exists())

    def test_secagent_git_mode_requires_isolation(self):
        # docker_git: secagent under legacy networking fails fast —
        # before any docker call.
        self.cfg["agent"]["runner"]["docker_network"] = "legacy"
        self.cfg["agent"]["runner"]["docker_git"] = "secagent"
        with mock.patch.object(docker, "_load_agent_config", return_value=self.cfg):
            with self.assertRaisesRegex(docker.BsecError, "isolated"):
                docker.cmd_up(env="dev")
        self.cfg["agent"]["runner"]["docker_git"] = "typo"
        with self.assertRaises(docker.BsecError):
            network.git_mode(self.cfg)


class SecagentGitModeTest(unittest.TestCase):
    """docker_git: secagent — policy/network render deltas."""

    def record(self):
        rec = network.plan(
            {"version": 1, "envs": {}}, "dev", {"work": {}}, []
        )["envs"]["dev"]
        return rec

    def test_policy_files_omit_gitserver_ip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.record()
            with_git = network.policy_files(
                root, "dev", record, gport=8123
            )
            policy = json.loads(with_git["work"].read_text())
            self.assertNotIn("gitserver_ip", policy)
            self.assertEqual(
                policy["gitserver"],
                {"host": "host.docker.internal", "port": 8123},
            )
            without = network.policy_files(
                root, "dev", record, gitserver=False
            )
            policy = json.loads(without["work"].read_text())
            self.assertNotIn("gitserver", policy)
            self.assertIn("director_ip", policy)

    def test_environment_mounts_worker_volumes(self):
        record = self.record()
        doc = {"services": {
            "director": {"volumes": ["git-ws:/srv/blue/git"]},
            "secagent": {"volumes": ["secagent-home:/home/sec"]},
            "agent-work": {
                "volumes": [
                    "agent-work-home:/home/work",
                    "agent-work-projects:/home/work/projects",
                    "seed-work:/run/blue-seed:ro",
                ],
            },
        }, "networks": {}}
        doc = network.environment(
            doc, "dev", record, {"work": Path("/guard/policy.json")},
            docker_git="secagent",
        )
        # The DIRECTOR holds the worker's projects volume rw — it is
        # the repo actor. The secagent keeps the same paths
        # read-only (journal/state inspection, no write power).
        dvolumes = doc["services"]["director"]["volumes"]
        self.assertIn("agent-work-projects:/home/work/projects", dvolumes)
        svolumes = doc["services"]["secagent"]["volumes"]
        self.assertIn("agent-work-projects:/home/work/projects:ro", svolumes)
        self.assertNotIn("agent-work-projects:/home/work/projects", svolumes)
        # The worker's own mount spec is untouched.
        self.assertIn(
            "agent-work-projects:/home/work/projects",
            doc["services"]["agent-work"]["volumes"],
        )
        # Secagent mode without a secagent service fails loudly.
        doc["services"].pop("secagent")
        with self.assertRaises(docker.BsecError):
            network.environment(
                doc, "dev", record, {"work": Path("/guard/policy.json")},
                docker_git="secagent",
            )

    def test_environment_declares_env_owned_networks(self):
        """The env project declares its own bridges — no external
        blue-agent network, no gitserver membership anywhere."""
        inventory = network.plan(
            {"version": 1, "envs": {}}, "dev", {"work": {}}, []
        )
        inventory["envs"]["dev"]["docker_git"] = "secagent"
        record = inventory["envs"]["dev"]
        doc = {"services": {
            "director": {"volumes": ["git-ws:/srv/blue/git"]},
            "secagent": {"volumes": ["secagent-home:/home/sec"]},
            "agent-work": {
                "volumes": [
                    "agent-work-home:/home/work",
                    "agent-work-projects:/home/work/projects",
                    "seed-work:/run/blue-seed:ro",
                ],
            },
        }, "networks": {}}
        doc = network.environment(
            doc, "dev", record, {"work": Path("/guard/policy.json")},
            docker_git="secagent",
        )
        self.assertNotIn("blue-agent", doc["networks"])
        for name in (record["core"]["name"],
                     record["workers"]["work"]["name"]):
            self.assertIn(name, doc["networks"])
            self.assertNotIn("external", doc["networks"][name])
        # The worker's traffic rides the guard's netns — the guard
        # holds the worker-net alias, the worker holds no networks.
        self.assertEqual(
            doc["services"]["agent-work"]["network_mode"],
            "service:guard-work",
        )
        self.assertNotIn("networks", doc["services"]["agent-work"])

    def test_guard_rules_omit_gitserver_allow_when_unset(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "guard",
            Path(__file__).resolve().parent.parent
            / "docker" / "worker-guard" / "guard.py",
        )
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        policy = {
            "director_ip": "172.16.1.2",
            "gitserver_ip": "172.16.1.3",
            "sidecar_port": 8767,
            "protected_cidrs": [],
        }
        with_rule, _ = guard.rules(policy)
        self.assertIn("-d 172.16.1.3/32 -p tcp --dport 22 -j ACCEPT",
                      with_rule)
        # The allow sits just before the director DROP — egress to
        # the gitserver must win over the core-net DROP.
        lines = with_rule.splitlines()
        allow = lines.index(
            "-A OUTPUT -d 172.16.1.3/32 -p tcp --dport 22 -j ACCEPT"
        )
        self.assertEqual(lines[allow + 1],
                         "-A OUTPUT -d 172.16.1.2/32 -j DROP")
        # docker_git: secagent policies carry no gitserver_ip at
        # all — no rule, and --check (snapshot diff) keeps it gone.
        del policy["gitserver_ip"]
        without_rule, _ = guard.rules(policy)
        self.assertNotIn("172.16.1.3", without_rule)
        self.assertNotIn("dport 22", without_rule)
