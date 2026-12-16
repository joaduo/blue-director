import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "blue-worker-guard"
SPEC = importlib.util.spec_from_file_location("worker_guard", ROOT / "docker/worker-guard/guard.py")
GUARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)
SERVER = '''
import http.server, sys, threading
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'data: message\\n\\ndata: finished\\n\\n')
    def log_message(self, *args): pass
for port in map(int, sys.argv[1:]):
    server = http.server.ThreadingHTTPServer(('0.0.0.0', port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
threading.Event().wait()
'''


class GuardRulesTest(unittest.TestCase):
    def test_default_deny_and_narrow_private_exception(self):
        v4, v6 = GUARD.rules({"director_ip": "172.25.0.2", "gitserver_ip": "172.25.0.3"})
        self.assertIn(":INPUT DROP", v4)
        self.assertIn(":OUTPUT DROP", v4)
        self.assertIn(":FORWARD DROP", v4)
        self.assertIn("-d 172.25.0.3/32 -p tcp --dport 22 -j ACCEPT", v4)
        self.assertLess(v4.index("--dport 22"), v4.index("-d 172.16.0.0/12 -j DROP"))
        self.assertIn("--ctstate ESTABLISHED,RELATED -j ACCEPT", v4)
        self.assertIn("-s 172.25.0.2/32 -p tcp --dport 8767", v4)
        self.assertIn(":OUTPUT DROP", v6)
        self.assertNotIn("-A OUTPUT -j ACCEPT", v6)

    def test_public_protected_destinations_and_invalid_input(self):
        v4, _ = GUARD.rules({"director_ip": "172.25.0.2", "gitserver_ip": "172.25.0.3",
                             "protected_cidrs": ["8.8.8.8/32"]})
        self.assertIn("-d 8.8.8.8/32 -j DROP", v4)
        for policy in ({"director_ip": "bad", "gitserver_ip": "172.25.0.3"},
                       {"director_ip": "172.25.0.2", "gitserver_ip": "172.25.0.2"}):
            with self.assertRaises(ValueError):
                GUARD.rules(policy)

    def test_gateway_form_resolves_host_and_allows_the_keeper_port(self):
        """The current policy carries host+port — the guard resolves
        host.docker.internal at install time and allows ONLY that
        ip:port, before the RFC1918 drops the gateway IP lands in."""
        from unittest import mock

        with mock.patch.object(
            GUARD.socket, "gethostbyname", return_value="192.168.5.2"
        ) as resolve:
            v4, _ = GUARD.rules({
                "director_ip": "172.25.0.2",
                "gitserver": {
                    "host": "host.docker.internal", "port": 8901,
                },
            })
        resolve.assert_called_once_with("host.docker.internal")
        self.assertIn(
            "-A OUTPUT -d 192.168.5.2/32 -p tcp --dport 8901 -j ACCEPT",
            v4,
        )
        self.assertLess(
            v4.index("--dport 8901"), v4.index("192.168.0.0/16 -j DROP")
        )
        with mock.patch.object(
            GUARD.socket, "gethostbyname", return_value="192.168.5.2"
        ):
            for policy in (
                {"director_ip": "172.25.0.2",
                 "gitserver": {"host": "host.docker.internal"}},
                {"director_ip": "172.25.0.2",
                 "gitserver": {"host": "host.docker.internal", "port": 0}},
                {"director_ip": "172.25.0.2",
                 "gitserver": {"host": "host.docker.internal", "port": 99999}},
            ):
                with self.assertRaises(ValueError):
                    GUARD.rules(policy)


@unittest.skipUnless(os.environ.get("BLUE_GUARD_DOCKER_TEST") == "1", "opt-in disposable Docker integration")
class GuardDockerTest(unittest.TestCase):
    def docker(self, *args, check=True):
        return subprocess.run(["docker", *args], text=True, capture_output=True, check=check, timeout=60)

    def setUp(self):
        self.prefix = "blue-guard-test-" + uuid.uuid4().hex[:10]
        self.networks = []
        self.containers = []
        self.addCleanup(self.cleanup)
        for suffix in ("a", "b", "core"):
            name = self.prefix + "-" + suffix
            self.docker("network", "create", "--label", "blue.guard.test=" + self.prefix, name)
            self.networks.append(name)
        self.core = self.server("director", self.networks[0], "8766")
        self.git = self.server("gitserver", self.networks[0], "22", "8766")
        for container in (self.core, self.git):
            for network in self.networks[1:]:
                self.docker("network", "connect", network, container)
        self.guards = []
        self.workers = []
        for index, network in enumerate(self.networks[:2]):
            guard = self.prefix + "-guard-" + str(index)
            policy = {"director_ip": self.ip(self.core, network), "gitserver_ip": self.ip(self.git, network)}
            self.containers.append(guard)
            self.docker("run", "-d", "--name", guard, "--network", network,
                        "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
                        "--security-opt", "no-new-privileges:true", "--read-only", "--tmpfs", "/run",
                        "-e", "BLUE_GUARD_POLICY=" + json.dumps(policy), IMAGE)
            self.wait_healthy(guard)
            worker = self.server("worker-" + str(index), "container:" + guard, "8767")
            self.guards.append(guard)
            self.workers.append(worker)

    def server(self, suffix, network, *ports):
        name = self.prefix + "-" + suffix
        self.containers.append(name)
        caps = ["--cap-drop", "NET_ADMIN", "--cap-drop", "NET_RAW"] if suffix.startswith("worker-") else ["--cap-drop", "ALL"]
        self.docker("run", "-d", "--name", name, "--network", network,
                    *caps, "--security-opt", "no-new-privileges:true",
                    "--read-only", "--no-healthcheck", "--entrypoint", "python3", IMAGE,
                    "-u", "-c", SERVER, *ports)
        return name

    def cleanup(self):
        for name in reversed(self.containers):
            self.docker("kill", "--signal", "CONT", name, check=False)
            self.docker("rm", "-f", "-v", name, check=False)
        for name in reversed(self.networks):
            self.docker("network", "rm", name, check=False)

    def ip(self, name, network):
        info = json.loads(self.docker("inspect", name).stdout)[0]
        return info["NetworkSettings"]["Networks"][network]["IPAddress"]

    def wait_healthy(self, name):
        for _ in range(60):
            state = json.loads(self.docker("inspect", name).stdout)[0]["State"]
            if state.get("Health", {}).get("Status") == "healthy":
                return
            if not state["Running"]:
                self.fail(self.docker("logs", name).stderr + self.docker("logs", name).stdout)
            time.sleep(0.25)
        self.fail("guard never installed healthy policy")

    def request(self, source, host, port, allowed):
        code = "import urllib.request; r=urllib.request.urlopen('http://%s:%s/stream',timeout=0.8); assert b'finished' in r.read()" % (host, port)
        result = self.docker("exec", source, "python3", "-c", code, check=False)
        self.assertEqual(result.returncode == 0, allowed, result.stderr)

    def test_real_worker_bootstrap_and_bearer_auth(self):
        self.docker("rm", "-f", self.workers[0])
        name = self.prefix + "-actual-worker"
        self.containers.append(name)
        self.docker("run", "-d", "--name", name, "--network", "container:" + self.guards[0],
                    "--cap-drop", "NET_ADMIN", "--cap-drop", "NET_RAW",
                    "--security-opt", "no-new-privileges:true", "-e", "AGENT_USER=guardpoc",
                    "-e", "PKEEPER_ACCESS_TOKEN=synthetic-worker-token", "blue-agent")
        address = self.ip(self.guards[0], self.networks[0])
        code = "import urllib.request; r=urllib.request.Request('http://%s:8767/sessions?cwd=/tmp',headers={'Authorization':'Bearer synthetic-worker-token'}); assert urllib.request.urlopen(r,timeout=0.5).status == 200" % address
        for _ in range(60):
            ready = self.docker("exec", self.core, "python3", "-c", code, check=False)
            if ready.returncode == 0:
                break
            time.sleep(0.2)
        self.assertEqual(ready.returncode, 0, self.docker("logs", name).stderr)
        code = '''
import urllib.request, urllib.error
for token in ('', 'wrong', 'synthetic-worker-token'):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    req = urllib.request.Request('http://%s:8767/sessions?cwd=/tmp', headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=3) as r: print(r.status)
    except urllib.error.HTTPError as e: print(e.code)
''' % address
        statuses = self.docker("exec", self.core, "python3", "-c", code).stdout.split()
        self.assertEqual(statuses, ["401", "401", "200"])

    def test_real_git_clone_and_secagent_write_from_core(self):
        git_ip = self.ip(self.git, self.networks[0])
        core_ip = self.ip(self.git, self.networks[2])
        clients = []
        public = []
        for suffix, net in (("git-worker", "container:" + self.guards[0]), ("secagent", self.networks[2])):
            name = self.prefix + "-" + suffix
            self.containers.append(name)
            self.docker("run", "-d", "--name", name, "--network", net,
                        "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                        "--entrypoint", "python3", "blue-agent", "-c", "import threading; threading.Event().wait()")
            self.docker("exec", name, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "/tmp/test-key")
            public.append(self.docker("exec", name, "cat", "/tmp/test-key.pub").stdout.strip())
            clients.append(name)
        self.docker("network", "disconnect", self.networks[0], self.git)
        self.docker("network", "disconnect", self.networks[2], self.git)
        name = self.prefix + "-real-gitserver"
        self.containers.append(name)
        keys = "\n".join('command="/usr/local/bin/git-serve",no-port-forwarding,no-agent-forwarding,no-pty ' + key for key in public)
        self.docker("run", "-d", "--name", name, "--network", self.networks[0], "--ip", git_ip,
                    "-e", "TEST_AUTHORIZED_KEYS=" + keys, "--entrypoint", "sh", "blue-gitserver", "-c",
                    'printf "%s\\n" "$TEST_AUTHORIZED_KEYS" > /etc/blue/authorized_keys; exec /usr/local/bin/gitserver-entrypoint')
        self.docker("network", "connect", "--ip", core_ip, self.networks[2], name)
        self.docker("exec", name, "sh", "-c", "git init --bare /srv/git/example.git && chown -R git:git /srv/git/example.git")
        ssh = "ssh -i /tmp/test-key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=2"
        for _ in range(30):
            clone = self.docker("exec", "-e", "GIT_SSH_COMMAND=" + ssh, clients[1], "git", "clone",
                                "ssh://git@" + core_ip + "/example.git", "/tmp/repo", check=False)
            if clone.returncode == 0:
                break
            time.sleep(0.1)
        self.assertEqual(clone.returncode, 0, clone.stderr)
        self.docker("exec", clients[1], "git", "-C", "/tmp/repo", "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "synthetic")
        self.docker("exec", "-e", "GIT_SSH_COMMAND=" + ssh, clients[1], "git", "-C", "/tmp/repo", "push", "origin", "HEAD")
        self.docker("exec", "-e", "GIT_SSH_COMMAND=" + ssh, clients[0], "git", "clone",
                    "ssh://git@" + git_ip + "/example.git", "/tmp/repo")
        commit = self.docker("exec", clients[0], "git", "-C", "/tmp/repo", "log", "-1", "--format=%s").stdout.strip()
        self.assertEqual(commit, "synthetic")

    def test_directional_isolation_and_guard_failure(self):
        for index, worker in enumerate(self.workers):
            network = self.networks[index]
            director = self.ip(self.core, network)
            gitserver = self.ip(self.git, network)
            worker_ip = self.ip(self.guards[index], network)
            self.request(self.core, worker_ip, 8767, True)
            self.request(worker, gitserver, 22, True)
            self.request(worker, gitserver, 8766, False)
            self.request(worker, director, 8766, False)
            self.request(worker, self.ip(self.core, self.networks[2]), 8766, False)
            self.request(worker, self.ip(self.guards[1-index], self.networks[1-index]), 8767, False)
            for address in ("169.254.169.254", "100.100.100.100", "fd00::1"):
                code = "import socket; socket.create_connection((%r,8766),timeout=0.5)" % address
                self.assertNotEqual(self.docker("exec", worker, "python3", "-c", code, check=False).returncode, 0)
            code = "status=open('/proc/self/status').read(); bits=int(status.split('CapBnd:')[1].split()[0],16); assert not bits & ((1<<12)|(1<<13)|(1<<21))"
            self.docker("exec", worker, "python3", "-c", code)
            result = self.docker("exec", worker, "iptables", "-P", "OUTPUT", "ACCEPT", check=False)
            self.assertNotEqual(result.returncode, 0)
            code = "import socket; socket.socket(socket.AF_PACKET,socket.SOCK_RAW)"
            self.assertNotEqual(self.docker("exec", worker, "python3", "-c", code, check=False).returncode, 0)
            code = "import urllib.request; assert urllib.request.urlopen('https://pypi.org/simple/pip/',timeout=15).status == 200"
            self.docker("exec", worker, "python3", "-c", code)
        guard = self.guards[0]
        self.docker("kill", "--signal", "STOP", guard)
        self.request(self.workers[0], self.ip(self.core, self.networks[0]), 8766, False)
        self.request(self.workers[0], self.ip(self.git, self.networks[0]), 22, True)
        self.docker("kill", "--signal", "CONT", guard)
        self.docker("restart", guard)
        self.wait_healthy(guard)
        self.request(self.workers[0], self.ip(self.core, self.networks[0]), 8766, False)
