import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys


BLOCKED_V4 = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
)
STATE = Path("/run/blue-guard")


def _gitserver_endpoint(policy):
    """(ip, port) for the git egress allow — the current form carries
    ``{"host": "host.docker.internal", "port": <keeper port>}`` (the
    host-gateway route the external gitserver is reached over);
    legacy policies carried a same-LAN ``gitserver_ip`` on :22.
    None when the worker has no git role (docker_git: secagent)."""
    spec = policy.get("gitserver")
    if isinstance(spec, dict):
        host = (spec.get("host") or "").strip()
        port = spec.get("port")
        if not host or not port:
            raise ValueError("policy gitserver entry needs host+port")
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError("invalid gitserver port")
        # The guard's /etc/hosts maps host.docker.internal → the VM
        # gateway (extra_hosts on linux, embedded DNS elsewhere).
        return socket.gethostbyname(host), port
    raw = (policy.get("gitserver_ip") or "").strip()
    if raw:
        return str(ipaddress.IPv4Address(raw)), 22
    return None


def rules(policy):
    director = str(ipaddress.IPv4Address(policy["director_ip"]))
    endpoint = _gitserver_endpoint(policy)
    if endpoint is not None and director == endpoint[0]:
        raise ValueError("director and gitserver addresses must differ")
    port = int(policy.get("sidecar_port", 8767))
    if not 1 <= port <= 65535:
        raise ValueError("invalid sidecar port")
    protected = [ipaddress.ip_network(n) for n in policy.get("protected_cidrs", [])]
    v4 = [
        "*filter", ":INPUT DROP [0:0]", ":FORWARD DROP [0:0]", ":OUTPUT DROP [0:0]",
        "-A INPUT -m conntrack --ctstate INVALID -j DROP",
        "-A INPUT -i lo -j ACCEPT",
        "-A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        f"-A INPUT -s {director}/32 -p tcp --dport {port} -m conntrack --ctstate NEW -j ACCEPT",
        "-A OUTPUT -m conntrack --ctstate INVALID -j DROP",
        "-A OUTPUT -o lo -j ACCEPT",
        "-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        f"-A OUTPUT -d {director}/32 -j DROP",
    ]
    if endpoint is not None:
        # Workers reach the store only while they run their own git —
        # docker_git: secagent policies omit the entry entirely. The
        # allow MUST precede the RFC1918 drops below:
        # host.docker.internal typically resolves into a blocked
        # range (e.g. 192.168.5.2 under Colima).
        git_ip, git_port = endpoint
        v4.insert(-1, f"-A OUTPUT -d {git_ip}/32 -p tcp --dport {git_port} -j ACCEPT")
    for network in [*BLOCKED_V4, *(str(n) for n in protected if n.version == 4)]:
        v4.append(f"-A OUTPUT -d {network} -j DROP")
    v4.extend(["-A OUTPUT -m addrtype --dst-type LOCAL -j DROP", "-A OUTPUT -j ACCEPT", "COMMIT"])
    v6 = [
        "*filter", ":INPUT DROP [0:0]", ":FORWARD DROP [0:0]", ":OUTPUT DROP [0:0]",
        "-A INPUT -i lo -j ACCEPT", "-A OUTPUT -o lo -j ACCEPT", "COMMIT",
    ]
    return "\n".join(v4) + "\n", "\n".join(v6) + "\n"


def snapshot(binary):
    result = subprocess.run([binary, "-t", "filter"], check=True, capture_output=True, text=True)
    return re.sub(r"\[\d+:\d+\]", "[0:0]", "\n".join(
        line for line in result.stdout.splitlines() if not line.startswith("#")
    ))


def main():
    if sys.argv[1:] == ["--check"]:
        for binary, name in (("iptables-save", "v4"), ("ip6tables-save", "v6")):
            if snapshot(binary) != (STATE / name).read_text():
                raise RuntimeError("worker firewall differs from installed policy")
        return
    path = os.environ.get("BLUE_GUARD_CONFIG", "/etc/blue-guard/policy.json")
    policy = json.loads(os.environ["BLUE_GUARD_POLICY"]) if "BLUE_GUARD_POLICY" in os.environ else json.loads(Path(path).read_text())
    v4, v6 = rules(policy)
    for binary, body in (("ip6tables-restore", v6), ("iptables-restore", v4)):
        subprocess.run([binary, "--wait", "5"], input=body, text=True, check=True)
    STATE.mkdir(parents=True, exist_ok=True)
    for binary, name in (("iptables-save", "v4"), ("ip6tables-save", "v6")):
        (STATE / name).write_text(snapshot(binary))
    print("worker network policy installed; IPv6 egress blocked", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
