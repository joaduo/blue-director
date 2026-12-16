import contextlib
import fcntl
import ipaddress
import json
import re

from .users import BsecError


GUARD_IMAGE = "blue-worker-guard"
PRIVATE_POOLS = tuple(ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def mode(cfg):
    runner = (((cfg or {}).get("agent") or {}).get("runner") or {})
    value = runner.get("docker_network", "legacy")
    if value not in ("legacy", "isolated"):
        raise BsecError("agent.runner.docker_network must be legacy or isolated")
    return value


def git_mode(cfg):
    runner = (((cfg or {}).get("agent") or {}).get("runner") or {})
    value = runner.get("docker_git", "worker")
    if value not in ("worker", "secagent"):
        raise BsecError("agent.runner.docker_git must be worker or secagent")
    return value


@contextlib.contextmanager
def inventory_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "network-inventory.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load(root):
    path = root / "network-inventory.json"
    if not path.exists():
        return {"version": 1, "envs": {}}
    try:
        result = json.loads(path.read_text())
        if result["version"] != 1 or not isinstance(result["envs"], dict):
            raise ValueError("unsupported network inventory")
        for env, record in result["envs"].items():
            validate_name(env)
            for user in record["workers"]:
                validate_name(user)
            for item in networks({"envs": {env: record}}):
                subnet = ipaddress.ip_network(item["subnet"])
                if subnet.version != 4 or subnet.prefixlen != 24 or not any(subnet.subnet_of(pool) for pool in PRIVATE_POOLS):
                    raise ValueError("inventory subnet must be RFC1918 IPv4 /24")
        return result
    except (KeyError, TypeError, ValueError) as exc:
        raise BsecError(f"invalid Docker network inventory: {path}") from exc


def save(root, inventory):
    path = root / "network-inventory.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(inventory, indent=2) + "\n")
    temporary.replace(path)


def validate_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
        raise BsecError(f"invalid isolated Docker identity: {name!r}")


def networks(inventory):
    return [item for record in inventory.get("envs", {}).values()
            for item in [record["core"], *record["workers"].values()]]


def address(network, offset):
    return str(ipaddress.ip_network(network["subnet"])[offset])


def plan(inventory, env, users, occupied, pool="172.16.0.0/12", protected=()):
    validate_name(env)
    for user in users:
        validate_name(user)
    try:
        pool = ipaddress.ip_network(pool)
        if pool.version != 4 or pool.prefixlen > 24 or not any(pool.subnet_of(private) for private in PRIVATE_POOLS):
            raise ValueError("subnet pool must be RFC1918 IPv4 with prefix <= 24")
        protected = sorted({str(ipaddress.ip_network(n)) for n in protected})
        occupied = [ipaddress.ip_network(n) for n in occupied]
    except ValueError as exc:
        raise BsecError(str(exc)) from exc
    for item in networks(inventory):
        subnet = ipaddress.ip_network(item["subnet"])
        if any(subnet.overlaps(other) for other in occupied if other.version == subnet.version):
            raise BsecError(f"saved network {item['name']} now overlaps an external route/network; stop the affected environments before reallocating")
    result = json.loads(json.dumps(inventory))
    previous = result["envs"].get(env, {})
    used = occupied + [ipaddress.ip_network(n["subnet"]) for n in networks(inventory)]

    def allocate(name):
        for subnet in pool.subnets(new_prefix=24):
            if not any(subnet.overlaps(other) for other in used if other.version == 4):
                used.append(subnet)
                return {"name": name, "subnet": str(subnet)}
        raise BsecError("no unused worker subnet: choose agent.runner.docker_subnet_pool")

    core = previous.get("core") or allocate(f"blue-control-{env}")
    workers = {user: previous.get("workers", {}).get(user) or allocate(f"blue-worker-{env}-{user}")
               for user in sorted(users)}
    result["envs"][env] = {"core": core, "workers": workers, "protected_cidrs": protected}
    return result


def policy_files(root, env, record, *, gitserver=True, gport=None):
    result = {}
    for user, network in record["workers"].items():
        directory = root / f"guard-{env}-{user}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "policy.json"
        policy = {
            "director_ip": address(network, 2),
            "sidecar_port": 8767,
            "protected_cidrs": record.get("protected_cidrs", []),
        }
        if gitserver:
            # Git egress leaves the worker over the host gateway —
            # the allowlist carries host+port; the guard resolves the
            # name (host.docker.internal → the VM's gateway IP) when
            # it installs its rules, and the allow must precede the
            # RFC1918 block drops (the gateway IP is often inside
            # 192.168.0.0/16 or 172.16.0.0/12).
            policy["gitserver"] = {
                "host": "host.docker.internal",
                "port": gport,
            }
        path.write_text(json.dumps(policy, indent=2) + "\n")
        path.chmod(0o644)
        result[user] = path
    return result


def environment(doc, env, record, policies, *, docker_git="worker",
                extra_hosts=()):
    core = record["core"]
    # Env networks are env-owned — the env project declares them
    # with their planned subnets (they used to be declared by the
    # shared project as `external`; nothing env-side joins foreign
    # networks now).
    doc["networks"] = {
        n["name"]: {"name": n["name"],
                    "ipam": {"config": [{"subnet": n["subnet"]}]}}
        for n in [core, *record["workers"].values()]
    }
    director = doc["services"]["director"]
    director["networks"] = {core["name"]: {"ipv4_address": address(core, 2)}}
    director["sysctls"] = {"net.ipv4.ip_forward": "0", "net.ipv6.conf.all.forwarding": "0"}
    if "secagent" in doc["services"]:
        doc["services"]["secagent"]["networks"] = {core["name"]: {"ipv4_address": address(core, 4)}}
    if docker_git == "secagent":
        secagent = doc["services"].get("secagent")
        if secagent is None:
            raise BsecError("agent.runner.docker_git: secagent requires a dockerized secagent service")
        # The DIRECTOR administers every worker's repos — each
        # worker's projects volume mounts rw at the SAME absolute
        # path it has inside the worker (linked-worktree
        # gitdir/commondir metadata stores absolute paths). The
        # secagent keeps them read-only: journals/state stay
        # readable for inspection, with zero write power.
        dvolumes = director.setdefault("volumes", [])
        svolumes = secagent.setdefault("volumes", [])
        for user in record["workers"]:
            service = doc["services"].get(f"agent-{user}") or {}
            for vol in service.get("volumes") or []:
                if not (isinstance(vol, str)
                        and vol.startswith(f"agent-{user}-projects:")):
                    continue
                if vol not in dvolumes:
                    dvolumes.append(vol)
                ro = f"{vol}:ro"
                if ro not in svolumes and vol not in svolumes:
                    svolumes.append(ro)
    for user, network in record["workers"].items():
        guard = f"guard-{user}"
        alias = f"blue-agent-{env}-{user}"
        guard_svc = {
            "image": GUARD_IMAGE, "container_name": f"blue-guard-{env}-{user}",
            "restart": "unless-stopped", "read_only": True, "tmpfs": ["/run"],
            "cap_drop": ["ALL"], "cap_add": ["NET_ADMIN"],
            "security_opt": ["no-new-privileges:true"],
            "sysctls": {"net.ipv4.ip_forward": "0", "net.ipv6.conf.all.forwarding": "0"},
            "networks": {network["name"]: {"ipv4_address": address(network, 4), "aliases": [alias]}},
            "volumes": [{"type": "bind", "source": str(policies[user]).replace("$", "$$"),
                         "target": "/etc/blue-guard/policy.json", "read_only": True,
                         "bind": {"create_host_path": False}}],
        }
        if extra_hosts:
            # The guard owns the worker's network namespace AND its
            # /etc/hosts (network_mode: service) — the host-gateway
            # mapping must live here so both the guard's own rule
            # resolution and the worker's git traffic resolve
            # host.docker.internal on Linux.
            guard_svc["extra_hosts"] = list(extra_hosts)
        doc["services"][guard] = guard_svc
        director["networks"][network["name"]] = {"ipv4_address": address(network, 2)}
        worker = doc["services"][f"agent-{user}"]
        worker.pop("networks", None)
        worker.pop("ports", None)
        # The guard's /etc/hosts (incl. any host-gateway mapping) is
        # shared through network_mode — extra_hosts on the worker
        # itself would conflict with it.
        worker.pop("extra_hosts", None)
        worker["network_mode"] = f"service:{guard}"
        worker["depends_on"] = {guard: {"condition": "service_healthy", "restart": True}}
        worker["cap_drop"] = ["NET_ADMIN", "NET_RAW"]
        worker["security_opt"] = ["no-new-privileges:true"]
    return doc
