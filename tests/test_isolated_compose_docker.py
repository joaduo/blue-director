import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
import uuid

import yaml

from bsec import docker, docker_network as network
from tests.test_worker_guard_docker import IMAGE, ROOT, SERVER


@unittest.skipUnless(os.environ.get("BLUE_GUARD_DOCKER_TEST") == "1", "opt-in disposable Compose rehearsal")
class IsolatedComposeTest(unittest.TestCase):
    def command(self, *args, check=True):
        return subprocess.run(list(args), text=True, capture_output=True, check=check, timeout=120)

    def compose(self, name, *args, check=True):
        return self.command(*self.frontend, "-p", name, "-f", str(self.paths[name]), *args, check=check)

    def setUp(self):
        self.frontend = docker._compose_cmd()
        self.prefix = "guardpoc" + uuid.uuid4().hex[:8]
        self.envs = [self.prefix + "a", self.prefix + "b"]
        self.shared = self.prefix + "shared"
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "temp", prefix="guard-compose-")
        self.root = Path(self.tmp.name)
        self.paths = {name: self.root / (name + ".yaml") for name in [self.shared, *self.envs]}
        self.net_names = set()
        self.addCleanup(self.cleanup)
        occupied, protected = docker._isolation_inputs({"envs": {}})
        self.occupied = occupied
        self.inventory = network.plan({"version": 1, "envs": {}}, self.envs[0], {"work": {}}, occupied, protected=protected)
        self.inventory = network.plan(self.inventory, self.envs[1], {"work": {}}, occupied, protected=protected)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.git_port = sock.getsockname()[1]
        sock.close()

    def cleanup(self):
        for env in [*reversed(self.envs), self.shared]:
            if self.paths[env].exists():
                self.compose(env, "down", "-v", "--remove-orphans", check=False)
        for name in self.net_names:
            self.command("docker", "network", "rm", name, check=False)
        self.tmp.cleanup()

    def server(self, name, port):
        return {"image": IMAGE, "container_name": name, "read_only": True,
                "entrypoint": ["python3", "-u", "-c", SERVER, str(port)],
                "healthcheck": {"disable": True}, "cap_drop": ["ALL"]}

    def render_shared(self):
        # External-service model: the shared project is just the
        # gitserver on its own bridge, published on the host — envs
        # reach it via host.docker.internal:<port>, never a shared
        # network.
        doc = {"services": {"gitserver": {
            **self.server(self.prefix + "-git", 22),
            "ports": [f"127.0.0.1:{self.git_port}:22"],
        }}, "networks": {}}
        self.paths[self.shared].write_text(yaml.safe_dump(doc))
        self.compose(self.shared, "config", "-q")
        self.compose(self.shared, "up", "-d")

    def render_env(self, env):
        record = self.inventory["envs"][env]
        services = {"director": self.server("blue-director-" + env, 8766),
                    "secagent": {**self.server("blue-secagent-" + env, 8767),
                               "extra_hosts": ["host.docker.internal:host-gateway"]}}
        volumes = {}
        for user in record["workers"]:
            service = self.server("blue-agent-" + env + "-" + user, 8767)
            service["volumes"] = [f"state-{user}:/state"]
            services["agent-" + user] = service
            volumes["state-" + user] = {}
        doc = network.environment({"services": services, "volumes": volumes}, env, record,
                                  network.policy_files(self.root, env, record, gport=self.git_port),
                                  extra_hosts=["host.docker.internal:host-gateway"])
        self.net_names.update(doc["networks"])
        self.paths[env].write_text(yaml.safe_dump(doc))
        self.compose(env, "config", "-q")
        targets = [target for user in record["workers"] for target in ("guard-" + user, "agent-" + user)]
        self.compose(env, "up", "-d", "--force-recreate", *targets)
        self.compose(env, "up", "-d")
        for user in record["workers"]:
            guard = "blue-guard-" + env + "-" + user
            worker = "blue-agent-" + env + "-" + user
            docker._verify_guard(env, user)
            identity = self.command("docker", "inspect", guard, "--format", "{{.Id}}").stdout.strip()
            actual = self.command("docker", "inspect", worker, "--format", "{{.HostConfig.NetworkMode}}").stdout.strip()
            self.assertEqual(actual, "container:" + identity)
            published = json.loads(self.command("docker", "inspect", worker, "--format", "{{json .HostConfig.PortBindings}}").stdout)
            self.assertFalse(published)

    def request(self, source, address, port, allowed=True):
        code = "import urllib.request; assert b'finished' in urllib.request.urlopen('http://%s:%s/',timeout=0.8).read()" % (address, port)
        result = self.command("docker", "exec", source, "python3", "-c", code, check=False)
        self.assertEqual(result.returncode == 0, allowed, result.stderr)

    def test_two_environments_recreation_addition_and_removal(self):
        self.render_shared()
        for env in self.envs:
            self.render_env(env)
            record = self.inventory["envs"][env]
            self.request("blue-director-" + env, network.address(record["workers"]["work"], 4), 8767)
            self.request("blue-agent-" + env + "-work", network.address(record["workers"]["work"], 2), 8766, False)
            # The gitserver is reached over the host gateway, not any
            # env network.
            self.request("blue-secagent-" + env, "host.docker.internal", self.git_port)
        a, b = self.envs
        worker = "blue-agent-" + a + "-work"
        self.command("docker", "exec", worker, "sh", "-c", "printf preserved > /state/marker")
        occupied, protected = docker._isolation_inputs(self.inventory)
        self.inventory = network.plan(self.inventory, a, {"work": {}, "extra": {}}, occupied, protected=protected)
        self.render_shared()
        self.render_env(a)
        self.request("blue-director-" + b, network.address(self.inventory["envs"][b]["workers"]["work"], 4), 8767)
        marker = self.command("docker", "exec", worker, "python3", "-c", "print(open('/state/marker').read())").stdout.strip()
        self.assertEqual(marker, "preserved")
        self.request(worker, network.address(self.inventory["envs"][a]["workers"]["extra"], 4), 8767, False)
        self.compose(a, "down")
        self.inventory = network.plan(self.inventory, a, {"work": {}}, self.occupied)
        self.render_shared()
        self.render_env(a)
        self.request("blue-director-" + b, network.address(self.inventory["envs"][b]["workers"]["work"], 4), 8767)
        self.request("blue-director-" + a, network.address(self.inventory["envs"][a]["workers"]["work"], 4), 8767)
        self.compose(b, "down")
        self.request("blue-director-" + a, network.address(self.inventory["envs"][a]["workers"]["work"], 4), 8767)
