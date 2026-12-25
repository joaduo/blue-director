"""Tests for scripts/bdocker — the Docker-first install/lifecycle surface.

Covers the service table (aliases, groups, dependency order), CLI parsing
and legacy-compatible flags, env naming / fixed-vs-ephemeral separation,
config seeding + doctor remediations, Docker/legacy command construction
(recording runner and fake executables), non-owner coexistence and
installer idempotence in a disposable HOME. No real Docker, keeper or
host services are touched.

Run: .venv/bin/python -m unittest tests.test_bdocker -v
"""
from __future__ import annotations

import io
import os
import re
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BDOCKER = ROOT / "scripts" / "bdocker"
sys.path.insert(0, str(BDOCKER))

from bdockerlib import (  # noqa: E402
    cli, config, dockersingle, doctor, envs, ephemeral, hostenv, installer,
    lifecycle, modes, paths, services, tailscale,
)
from bdockerlib.envs import EnvSpec  # noqa: E402
from bdockerlib.lifecycle import Options, Stack, StackError  # noqa: E402
from bdockerlib.runner import RecordingRunner, Result, Runner  # noqa: E402

def quiet():
    return redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())


class TmpHome(unittest.TestCase):
    """Disposable HOME / XDG dirs for every test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("BLUEDIRECTOR_ENV", None)
        os.environ.pop("BSEC_AGENT_CONFIG", None)
        # The VM-share boundary is the account-db home; point it here.
        p = mock.patch.object(doctor, "_invoking_home", return_value=self.home)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self._tmp.cleanup()


# -- fakes ------------------------------------------------------------------------


class FakeKeeper:
    def __init__(self, *, reachable=True, port=3000, records=None):
        self._reachable = reachable
        self._port = port
        self.records = dict(records or {
            ("dev", "voice-server"): 8020, ("dev", "blue-director"): 8021,
            ("dev", "blue-web-client"): 8022, ("dev", "blue-agent-secretary"): 8024,
            ("shared", "stt-server"): 8010, ("shared", "blue-gitserver"): 8011,
        })
        self.registered = []
        self.envs = {}
        self.released = []
        self.created = 0

    def address(self):
        return "127.0.0.1", self._port

    def port(self):
        return self._port

    def reachable(self):
        return self._reachable

    def register(self, env, role):
        self.registered.append((env, role))
        return self.records.setdefault((env, role), 9000 + len(self.records))

    def resolve(self, env, role):
        return self.records.get((env, role))

    def env_create(self, ttl=None):
        self.created += 1
        name = f"dev-{self.created:06x}"
        self.envs[name] = {"env": name}
        return {"env": name, "minter_key": "pkm_secret", "expires_at": 2_000_000_000,
                "ports": {"voice-server": 8120, "blue-director": 8121,
                          "blue-agent": 8122, "blue-agent-secretary": 8123,
                          "blue-web-client": 8124}}

    def env_get(self, env):
        return self.envs.get(env)

    def env_release(self, env, key):
        self.released.append((env, key))
        return self.envs.pop(env, None) is not None

    def env_list(self):
        return list(self.envs.values())

    def launch(self, env):
        """The keeper groups: launch profile — no profiles in the
        fixture world (bdirector-era overrides tested separately)."""
        return {}


class FakeProbe:
    """Ports in ``healthy`` answer; ``after_up`` ports answer once a
    `bsec docker up` was recorded; ``busy`` are bound but unhealthy."""

    def __init__(self, runner=None, healthy=(), after_up=(), busy=(), owners=None,
                 ssh=(8011,)):
        self.runner = runner
        self.healthy = set(healthy)
        self.after_up = set(after_up)
        self.busy = set(busy)
        self.owners = dict(owners or {})
        self.ssh = set(ssh)

    def _up(self):
        return self.runner is not None and any(
            c[1:3] == ["docker", "up"] for c in self.runner.calls)

    def http_ok(self, port, path="/", timeout=0):
        return port in self.healthy or (port in self.after_up and self._up())

    def port_in_use(self, port, timeout=0):
        return port in self.busy or self.http_ok(port)

    def ssh_banner(self, port, timeout=0):
        return "SSH-2.0-OpenSSH_8.9" if port in self.ssh else ""

    def ownership(self, port):
        return self.owners.get(port, "mine")


def docker_runner(states=None, labels=None, docker_ok=True):
    """RecordingRunner answering docker inspect/info like a daemon with
    the given container ``states`` and compose working_dir ``labels``."""
    responses = {
        ("docker", "info"): Result(0 if docker_ok else 1, "29.0\n"),
        ("docker", "inspect"): Result(1, "", "No such object"),
        ("docker", "context", "show"): Result(0, "colima\n"),
    }
    for name, st in (states or {}).items():
        responses[("docker", "inspect", "-f", "{{.State.Status}}", name)] = Result(0, st + "\n")
        if st == "running":
            port = 8021 if "director" in name else 8024 if "secagent" in name else 0
            if port:
                responses[("docker", "port", name)] = Result(
                    0, f"8766/tcp -> 127.0.0.1:{port}\n")
    for name, wd in (labels or {}).items():
        responses[("docker", "inspect", "-f",
                   '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
                   name)] = Result(0, wd + "\n")
    return RecordingRunner(responses)


def docker_first_cfg(home, **bdocker):
    return {
        "agent": {"secretary": {"runtime": "docker", "user": {
            "name": "secretary", "path": str(home), "repo": str(home),
            "runtime": "docker"}}},
        "bdocker": {"voice": False, "web": True, **bdocker},
    }


def make_stack(test, *, cfg=None, runner=None, keeper=None, probe=None,
               opts=None, kind="fixed", name="dev"):
    home = test.home / "sec-home"
    spec = EnvSpec(name=name, kind=kind, home=home)
    runner = runner or docker_runner()
    keeper = keeper or FakeKeeper()
    probe = probe or FakeProbe(runner, healthy={3000, 8010}, after_up={8021})
    opts = opts or Options(health_timeout=0)
    return Stack(spec, opts, runner=runner, keeper=keeper,
                 cfg=cfg if cfg is not None else docker_first_cfg(home),
                 repo=ROOT, probes=probe, sleep=lambda s: None)


def mutating(runner):
    """Recorded calls minus read-only docker probes."""
    skip = (("docker", "info"), ("docker", "inspect"), ("docker", "context"),
            ("docker", "port"))
    return [c for c in runner.calls if tuple(c[:2]) not in skip]


def is_bsec(call, *args):
    return call[0].endswith("scripts/bsec") and call[1:1 + len(args)] == list(args)


def is_launcher(call, op=None):
    """A host-delegation call — blauncher is the only host window
    engine (paths.host_launcher)."""
    return call[0].endswith("blauncher") \
        and (op is None or op in call)


# -- service table ------------------------------------------------------------------


class TestServices(unittest.TestCase):
    def test_lookup_keys_aliases_roles(self):
        for tok, key in [
            ("pk", "pkeeper"), ("port-keeper", "pkeeper"), ("stt-server", "stt"),
            ("git", "gitserver"), ("blue-gitserver", "gitserver"),
            ("and", "android"), ("android", "android"),
            ("sms", "smsclient"), ("sec", "secagent"),
            ("blue-agent-secretary", "secagent"), ("dr", "director"),
            ("agent", "director"), ("blue-director", "director"),
            ("dk", "workers"), ("worker", "workers"),
            ("vo", "voice"), ("voice-server", "voice"), ("web", "client"),
            ("blue-web-client", "client"),
            ("tail", "tail"), ("tailscale", "tail"),
            ("wk", "sidecar"), ("sidecar", "sidecar"),
            ("blue-agent", "sidecar"),
        ]:
            self.assertEqual(services.lookup(tok), key, tok)

    def test_lookup_rejects_removed_spellings(self):
        for tok in ("docker", "docker-agents", "hud", "blue-hud",
                    "smsgateway", "blue-sms-gateway", "blue-agent-personal"):
            with self.assertRaises(services.ServiceError, msg=tok):
                services.lookup(tok)

    def test_unknown_service_lists_known(self):
        with self.assertRaises(services.ServiceError) as cm:
            services.lookup("nope")
        self.assertIn("dr", str(cm.exception))
        self.assertIn("groups", str(cm.exception))

    def test_groups(self):
        self.assertEqual(services.expand(["env"])[0],
                         ["sidecar", "secagent", "director", "workers",
                          "smsclient", "telegram", "voice", "client",
                          "tail"])
        self.assertEqual(services.expand(["shared"])[0],
                         ["pkeeper", "stt", "gitserver", "android"])
        self.assertEqual(len(services.expand(["all"])[0]), len(services.SERVICES))
        for removed in ("docker", "host"):
            with self.assertRaises(services.ServiceError, msg=removed):
                services.expand([removed])

    def test_expand_comma_lists_dedupe_and_table_order(self):
        keys, groups = services.expand(["web,dr", "sec dr"])
        self.assertEqual(keys, ["secagent", "director", "client"])
        self.assertEqual(groups, set())
        self.assertEqual(services.explicit(["env,sms"]), {"smsclient"})

    def test_table_is_dependency_ordered(self):
        keys = [s.key for s in services.SERVICES]
        self.assertEqual(services.ordered(keys), keys)
        pos = {k: i for i, k in enumerate(keys)}
        for s in services.SERVICES:
            for dep in s.after:
                self.assertLess(pos[dep], pos[s.key], f"{dep} before {s.key}")

    def test_stop_order_is_reverse(self):
        self.assertEqual(services.stop_order(["director", "client", "gitserver"]),
                         ["client", "director", "gitserver"])

    def test_runtime_boundary(self):
        docker = {s.key for s in services.SERVICES if s.runtime == "docker"}
        self.assertEqual(docker, {"director", "secagent", "workers", "gitserver", "smsclient", "telegram"})
        self.assertTrue(services.BY_KEY["smsclient"].optional)
        self.assertTrue(services.BY_KEY["telegram"].optional)

    def test_container_names(self):
        self.assertEqual(services.container_name("director", "dev"), "blue-director-dev")
        self.assertEqual(services.container_name("secagent", "dev-a1b2c3"),
                         "blue-secagent-dev-a1b2c3")
        self.assertEqual(services.container_name("gitserver", "dev"), "blue-gitserver")
        self.assertEqual(services.container_name("telegram", "dev"),
                         "blue-telegram-dev")


# -- CLI ------------------------------------------------------------------------------


class TestCli(unittest.TestCase):
    def parse(self, *argv):
        rest, lists, bare = cli.preparse_status(list(argv))
        return cli.app(args=rest, standalone_mode=False, prog_name="bdocker"), lists, bare

    def test_preparse_status(self):
        self.assertEqual(cli.preparse_status(["-e", "dev", "-S"]), (["-e", "dev"], [], True))
        self.assertEqual(cli.preparse_status(["-S", "dr,web"]), ([], ["dr,web"], False))
        self.assertEqual(cli.preparse_status(["-S", "up"]), (["up"], [], True))
        self.assertEqual(cli.preparse_status(["-S", "-e", "dev"]), (["-e", "dev"], [], True))

    def test_legacy_compatible_flags(self):
        o, _, _ = self.parse(
            "-e", "beta", "--home", "/h", "-p", "dr=1,web=2", "--single-user",
            "--stt-reuse-only", "--no-seed-grants", "--ts-port", "8443", "--reload",
            "--echo", "-br", "-s", "dr", "-b", "web", "-r", "sec", "-k", "env",
            "--stop", "vo", "--supervisor", "screen")
        self.assertEqual(o["env"], "beta")
        self.assertEqual(o["ports"], ["dr=1,web=2"])
        self.assertTrue(o["single_user"] and o["stt_reuse_only"] and o["no_seed_grants"])
        self.assertTrue(o["reload"] and o["echo"] and o["browser"])
        self.assertEqual(o["start"], ["dr"])
        self.assertEqual(o["build"], ["web"])
        self.assertEqual(o["restart"], ["sec"])
        self.assertEqual(o["kill"], ["env", "vo"])
        self.assertEqual(o["ts_port"], "8443")

    def test_tailscale_flag_parses(self):
        o, _, _ = self.parse("-e", "dev")
        self.assertTrue(o["tailscale"])
        o, _, _ = self.parse("-e", "dev", "--no-tailscale")
        self.assertFalse(o["tailscale"])
        o, _, _ = self.parse("-e", "dev", "--tailscale")
        self.assertTrue(o["tailscale"])

    def test_action_and_args(self):
        o, _, _ = self.parse("-e", "dev", "--echo", "up")
        self.assertEqual(o["action"], "up")
        o, _, _ = self.parse("env", "up", "--ttl", "24h")
        self.assertEqual((o["action"], o["args"], o["ttl"]), ("env", ["up"], "24h"))

    def test_parse_ports(self):
        self.assertEqual(cli.parse_ports(["dr=9001,web=9002", "vo=9003"]),
                         {"director": 9001, "client": 9002, "voice": 9003})
        for bad in (["dr"], ["dr=0"], ["dr=x"], ["dk=1"]):
            with self.assertRaises(StackError):
                cli.parse_ports(bad)

    def test_version_and_unknown_action(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["-v"]), 0)
        self.assertIn("bdocker", out.getvalue())
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["frobnicate"]), 1)
        self.assertIn("unknown action", err.getvalue())

    def test_help(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["-h"]), 0)
        # rich emits a separate style span per hyphenated option
        # segment under color-capable terminals — compare plain text.
        help_text = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
        self.assertIn("--stt-reuse-only", help_text)


# -- env model ---------------------------------------------------------------------------


class TestEnvs(TmpHome):
    def test_naming(self):
        self.assertEqual(envs.classify("dev"), "fixed")
        self.assertEqual(envs.classify("beta"), "fixed")
        self.assertEqual(envs.classify("dev-a1b2c3"), "ephemeral")
        self.assertEqual(envs.classify("dev_e2e"), "custom")
        self.assertEqual(envs.compose_project("dev-a1b2c3"), "dev-a1b2c3")
        for bad in ("", "Dev", "1x", "a b", "../x"):
            with self.assertRaises(envs.EnvError):
                envs.validate_name(bad)

    def test_env_config_paths_are_per_env(self):
        a, v = paths.env_config_files("dev")
        self.assertEqual(a.name, "dev.agent_config.yaml")
        self.assertEqual(v.name, "dev.config.yaml")
        self.assertEqual(a.parent, self.home / ".config" / "blue-director")

    def test_ephemeral_state_private_and_isolated(self):
        repo = self.tmp / "repo"
        (repo / "port-keeper" / "src" / "port_keeper").mkdir(parents=True)
        f = envs.save_ephemeral({"env": "dev-abc123", "minter_key": "k", "home": "/h",
                                 "ports": {}}, repo)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.parent.stat().st_mode), 0o700)
        spec = envs.ephemeral_spec(envs.load_ephemeral(repo), repo)
        env = spec.subprocess_env()
        self.assertEqual(env["PKEEPER_MASTER_KEY"], "k")
        self.assertTrue(env["PATH"].startswith(str(repo / ".bdocker-env" / "bin")))
        self.assertEqual(env["BLUEDIRECTOR_ENV"], "dev-abc123")
        with self.assertRaises(envs.EnvError):
            envs.ephemeral_spec({"env": "dev", "minter_key": "k", "home": "/h"}, repo)

    def test_fixed_env_has_no_minter_key(self):
        spec = EnvSpec("dev", "fixed", self.home)
        env = spec.subprocess_env()
        self.assertNotIn("PKEEPER_MASTER_KEY", env)
        self.assertTrue(env["PATH"].startswith(str(paths.state_dir() / "bin")))

    def test_resolve_home(self):
        self.assertEqual(envs.resolve_home("dev", "/x/y", None), (Path("/x/y").resolve(), True))
        cfg = {"agent": {"secretary": {"user": {"path": "/abs/home"}}}}
        self.assertEqual(envs.resolve_home("dev", None, cfg)[0], Path("/abs/home").resolve())
        self.assertEqual(envs.resolve_home("dev", None, None)[0],
                         (self.home / ".local/share/blue-director/dev").resolve())

    def test_fingerprint_detects_config_change(self):
        config.seed("dev")
        spec = EnvSpec("dev", "fixed", self.home)
        envs.record_up(spec)
        self.assertEqual(envs.last_up("dev")["config_sha"], envs.config_fingerprint(spec))
        spec.agent_config.write_text(spec.agent_config.read_text() + "\n# edit\n")
        self.assertNotEqual(envs.last_up("dev")["config_sha"], envs.config_fingerprint(spec))


# -- env modes + host delegation -------------------------------------------------------------


class TestModes(unittest.TestCase):
    def test_resolve_mode(self):
        home = Path("/h")
        self.assertEqual(modes.resolve_mode(docker_first_cfg(home)),
                         "docker-multi")
        self.assertEqual(modes.resolve_mode(
            {"agent": {"secretary": {"user": {"name": "s", "path": "/h"}},
                       "runner": {"agent_users": {"alice": {}}}}}),
            "host-multi")
        self.assertEqual(modes.resolve_mode({"agent": {}}), "host-single")
        self.assertEqual(modes.resolve_mode({}), "host-single")
        self.assertEqual(modes.resolve_mode(
            {"agent": {"env_mode": "docker-single"}}), "docker-single")
        # Declared env_mode wins over stray runtime keys.
        self.assertEqual(modes.resolve_mode(
            {"agent": {"env_mode": "docker-single",
                       "secretary": {"runtime": "docker"}}}),
            "docker-single")
        # A dockerized worker alone is enough for docker-multi.
        self.assertEqual(modes.resolve_mode(
            {"agent": {"runner": {"agent_users": {
                "alice": {"runtime": "docker"}}}}}),
            "docker-multi")
        with self.assertRaises(ValueError):
            modes.resolve_mode({"agent": {"env_mode": "bogus"}})


class TestHostEnv(TmpHome):
    """host-single/host-multi envs — the whole env delegates to
    blauncher with the REAL agent_config (never the docker-multi
    host-view stub)."""

    def o(self, **over):
        d = dict(action=None, args=[], single_user=False, multi_user=False,
                 attach=False, static=False,
                 start=[], build=[], restart=[], kill=[])
        d.update(over)
        return d

    def host_multi_cfg(self, home):
        return {"agent": {
            "secretary": {"user": {"name": "secretary", "path": str(home)}},
            "runner": {"agent_users": {"alice": {}}}}}

    def write_cfg(self, cfg=None):
        cfg = cfg or self.host_multi_cfg(self.home / "h")
        a, _ = paths.env_config_files("dev")
        a.parent.mkdir(parents=True, exist_ok=True)
        import yaml
        a.write_text(yaml.safe_dump(cfg))
        return cfg

    def run_host(self, o=None, *, cfg=None, keeper=None, read_only=False):
        spec = EnvSpec("dev", "fixed", self.home / "h")
        cfg = self.write_cfg(cfg)
        runner = RecordingRunner()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = hostenv.run(spec, cfg, "host-multi", o or self.o(), [], [],
                             False, Options(health_timeout=0), runner,
                             keeper or FakeKeeper(), read_only)
        return runner, rc

    def test_up_invokes_launcher_with_real_config(self):
        runner, rc = self.run_host()
        self.assertEqual(rc, 0)
        [call] = [c for c in runner.calls if is_launcher(c)]
        self.assertTrue(call[0].endswith("blauncher"))
        self.assertIn("--multi-user", call)
        self.assertIn("-e", call)
        pairs = call[call.index("-p") + 1]
        for k in ("vo", "dr", "sec", "web", "wk", "stt"):
            self.assertIn(f"{k}=", pairs)
        env = runner.envs[runner.calls.index(call)]
        # The real config — never the docker-multi host-view stub.
        self.assertEqual(env["BSEC_AGENT_CONFIG"],
                         str(paths.env_config_files("dev")[0]))
        self.assertNotIn("host-view", env["BSEC_AGENT_CONFIG"])
        self.assertEqual(env["BLUEDIRECTOR_ENV"], "dev")

    def test_single_user_lane_flag(self):
        runner, rc = self.run_host(self.o(single_user=True))
        [call] = [c for c in runner.calls if is_launcher(c)]
        self.assertIn("--single-user", call)
        self.assertNotIn("--multi-user", call)

    def test_down_status_kill_delegation(self):
        runner, _ = self.run_host(self.o(action="down"), read_only=True)
        [call] = [c for c in runner.calls if is_launcher(c)]
        self.assertEqual(call[-2:], ["-k", "env"])
        runner, _ = self.run_host(self.o(action="status"), read_only=True)
        [call] = [c for c in runner.calls if is_launcher(c)]
        self.assertEqual(call[-1], "-S")
        runner, _ = self.run_host(self.o(kill=["vo"]), read_only=True)
        [call] = [c for c in runner.calls if is_launcher(c)]
        self.assertEqual(call[-2:], ["-k", "vo"])

    def test_host_multi_missing_account_fails_the_gate(self):
        cfg = {"agent": {"runner": {"agent_users": {"alice": {}}}}}
        spec = EnvSpec("dev", "fixed", self.home / "h")
        self.write_cfg(cfg)
        with self.assertRaises(StackError), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            hostenv.run(spec, cfg, "host-multi", self.o(), [], [], False,
                        Options(health_timeout=0), RecordingRunner(),
                        FakeKeeper(), False)


# -- config seeding + doctor ----------------------------------------------------------------


class TestConfigAndDoctor(TmpHome):
    def test_seed_is_idempotent_and_never_overwrites(self):
        first = config.seed("dev")
        self.assertTrue(all(created for _, created in first))
        agent_cfg = first[0][0]
        agent_cfg.write_text(agent_cfg.read_text() + "# operator edit\n")
        second = config.seed("dev")
        self.assertFalse(any(created for _, created in second))
        self.assertIn("# operator edit", agent_cfg.read_text())

    def test_seeded_config_is_docker_first_and_passes_static_doctor(self):
        config.seed("dev")
        spec = EnvSpec("dev", "fixed", config.default_home("dev"))
        cfg = config.load(spec.agent_config)
        self.assertEqual(config.secretary_runtime(cfg), "docker")
        self.assertEqual(config.secagent_runtime(cfg), "docker")
        self.assertTrue(config.secretary_user(cfg)["path"].startswith("/"))
        self.assertEqual(config.secretary_user(cfg)["repo"], config.secretary_user(cfg)["path"])
        self.assertEqual(config.bdocker_options(cfg)["sms"], False)
        self.assertEqual(doctor.blocking(doctor.static_checks(spec)), [])

    def checks_for(self, cfg_text, **spec_kw):
        a, v = paths.env_config_files("dev")
        a.parent.mkdir(parents=True, exist_ok=True)
        a.write_text(cfg_text)
        v.write_text("device: null\n")
        spec = EnvSpec("dev", "fixed", spec_kw.pop("home", self.home / "h"), **spec_kw)
        return doctor.static_checks(spec)

    def fails(self, checks):
        return {c.name: c for c in checks if c.status == "fail"}

    def test_missing_config_remedy(self):
        spec = EnvSpec("beta", "fixed", self.home / "h")
        bad = self.fails(doctor.static_checks(spec))
        self.assertIn("bdocker -e beta init", bad["config file"].remedy)

    def test_host_runtime_remediation(self):
        # A `runtime: docker` anywhere makes the env docker-multi —
        # each remaining host runtime then fails with the docker remedy.
        bad = self.fails(self.checks_for(
            "agent:\n  secretary:\n    user:\n      name: s\n"
            f"      path: {self.home}/h\n      repo: {self.home}/h\n"
            "      runtime: docker\n"))
        self.assertIn("agent.secretary.runtime: docker",
                      bad["director runtime"].remedy)
        bad = self.fails(self.checks_for(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n"
            f"      name: s\n      path: {self.home}/h\n"
            f"      repo: {self.home}/h\n"))
        self.assertIn("agent.secretary.user.runtime: docker",
                      bad["secagent runtime"].remedy)

    def test_host_modes_are_valid_configs(self):
        # No runtime: keys at all → host-single (one uid); isolated
        # accounts declared → host-multi. Neither is a config failure.
        checks = self.checks_for("agent: {}\n")
        self.assertEqual(self.fails(checks), {})
        self.assertIn("host-single",
                      {c.name: c for c in checks}["env mode"].detail)
        checks = self.checks_for(
            "agent:\n  secretary:\n    user:\n      name: s\n"
            f"      path: {self.home}/h\n"
            "  runner:\n    agent_users:\n      alice: {}\n")
        self.assertEqual(self.fails(checks), {})
        self.assertIn("host-multi",
                      {c.name: c for c in checks}["env mode"].detail)

    def test_host_multi_requires_the_secretary_account(self):
        bad = self.fails(self.checks_for(
            "agent:\n  runner:\n    agent_users:\n      alice: {}\n"))
        self.assertIn("agent.secretary.user", bad["secretary user"].detail
                      + bad["secretary user"].remedy)

    def test_host_multi_tilde_path_resolves_under_the_account_home(self):
        # `~` anchors at the declared account's home (the _agent_rel
        # contract) — the historical beta config form.
        with mock.patch.object(config, "user_home", return_value=self.home):
            checks = self.checks_for(
                "agent:\n  secretary:\n    user:\n"
                "      name: secretary\n      path: \"~\"\n"
                "  runner:\n    agent_users:\n      alice: {}\n")
        self.assertEqual(self.fails(checks), {})
        self.assertEqual(
            {c.name: c for c in checks}["secretary home"].detail,
            str(self.home))

    def test_relative_home_remediation(self):
        # ``~`` anchors at the named account's home; an unprovisioned
        # account resolves to /Users/<name>, which then fails the
        # invoking-home boundary for a dockerized secagent.
        bad = self.fails(self.checks_for(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n      name: s\n"
            "      path: ~/projects/dev\n      runtime: docker\n"))
        self.assertIn("outside", bad["secretary home"].detail)
        self.assertIn("agent.secretary.user.path", bad["secretary home"].remedy)

    def test_tilde_home_resolves_under_the_named_account(self):
        # The account home is the `~` anchor; inside the (mocked)
        # invoking-home boundary it passes the docker check.
        with mock.patch.object(config, "user_home", return_value=self.home):
            checks = self.checks_for(
                "agent:\n  secretary:\n    runtime: docker\n    user:\n"
                "      name: s\n      path: ~/projects/dev\n"
                f"      repo: {self.home}/h\n      runtime: docker\n")
            self.assertNotIn("secretary home", self.fails(checks))
            self.assertEqual(config.resolve_user_path("s", "~/projects/dev"),
                             self.home / "projects/dev")

    def test_home_outside_invoking_home(self):
        bad = self.fails(self.checks_for(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n      name: s\n"
            "      path: /opt/elsewhere\n      runtime: docker\n"))
        self.assertIn("outside", bad["secretary home"].detail)

    def test_cli_home_conflict(self):
        bad = self.fails(self.checks_for(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n      name: s\n"
            f"      path: {self.home}/a\n      runtime: docker\n",
            home=self.home / "b", home_explicit=True))
        self.assertIn("disagrees", bad["secretary home"].detail)

    def test_missing_repo_remediation(self):
        bad = self.fails(self.checks_for(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n      name: s\n"
            f"      path: {self.home}/h\n      runtime: docker\n"))
        self.assertIn("agent.secretary.user.repo", bad["secretary repo"].remedy)

    def test_bad_yaml(self):
        bad = self.fails(self.checks_for("agent: [unclosed\n"))
        self.assertIn("YAML", bad["config parse"].remedy)

    def test_warnings_host_workers_unknown_keys_secret_perms(self):
        (self.home / ".config" / "blue-director").mkdir(parents=True)
        le = self.home / ".config" / "blue-director" / "local.env"
        le.write_text("K=v\n")
        le.chmod(0o644)
        checks = self.checks_for(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n      name: s\n"
            f"      path: {self.home}/h\n      repo: {self.home}/h\n      runtime: docker\n"
            "  runner:\n    agent_users:\n      alice: {}\n      bob: {runtime: docker}\n"
            "bdocker:\n  bogus: 1\n")
        warns = {c.name: c for c in checks if c.status == "warn"}
        self.assertIn("alice", warns["workers"].detail)
        self.assertIn("bogus", warns["bdocker block"].detail)
        self.assertIn("chmod 600", warns["secrets"].remedy)
        self.assertEqual(self.fails(checks), {})

    def test_report_exit_code(self):
        with redirect_stdout(io.StringIO()) as out:
            rc = doctor.report([doctor.Check("x", "fail", "boom", "fix it"),
                                doctor.Check("y", "ok", "fine")])
        self.assertEqual(rc, 1)
        self.assertIn("→ fix it", out.getvalue())


# -- lifecycle: command construction ------------------------------------------------------


class TestLifecycle(TmpHome):
    def test_up_order_and_commands(self):
        runner = docker_runner(states={"blue-gitserver": "running"},
                               labels={"blue-gitserver": str(self.home / ".config/blue-director/docker/shared")})
        stack = make_stack(self, runner=runner, opts=Options(echo=True, health_timeout=0))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.up(), 0)
        calls = mutating(runner)
        ups = [i for i, c in enumerate(calls) if is_bsec(c, "docker", "up")]
        self.assertEqual(len(ups), 1)
        up = calls[ups[0]]
        self.assertEqual(up[up.index("--env") + 1], "dev")
        self.assertEqual(up[up.index("--home") + 1], str(self.home / "sec-home"))
        self.assertIn("--echo", up)
        self.assertFalse(any(is_bsec(c, "gitserver", "up") for c in calls), "running gitserver reused")
        leg = [i for i, c in enumerate(calls) if is_launcher(c, "-s")]
        self.assertEqual(len(leg), 1)
        self.assertLess(ups[0], leg[0], "docker env before host windows")
        lc = calls[leg[0]]
        self.assertEqual(lc[-2:], ["-s", "web"])
        self.assertIn("dr=8021", lc[lc.index("-p") + 1])
        env = runner.envs[runner.calls.index(lc)]
        self.assertTrue(env["BSEC_AGENT_CONFIG"].endswith("dev.host-view.agent_config.yaml"))
        self.assertEqual(env["BLUEDIRECTOR_ENV"], "dev")
        self.assertTrue(env["PATH"].startswith(str(paths.state_dir() / "bin")))
        shim = paths.state_dir() / "bin" / "pkeeper"
        self.assertTrue(shim.is_file())
        self.assertIn("port_keeper/client.py", shim.read_text())
        self.assertIsNotNone(envs.last_up("dev"))

    def test_up_fails_fast_when_the_gitserver_is_absent(self):
        # The shared gitserver is external infra — a plain `bdocker`
        # up never bootstraps it; the error names the owner action.
        runner = docker_runner()
        stack = make_stack(self, runner=runner,
                           probe=FakeProbe(runner, ssh=()))
        with self.assertRaises(StackError) as cm, redirect_stdout(io.StringIO()):
            stack.up()
        self.assertIn("gitserver not reachable", str(cm.exception))
        self.assertIn("bsec gitserver up", str(cm.exception))
        self.assertFalse(any(is_bsec(c, "docker", "up") for c in runner.calls))

    def test_explicit_s_git_bootstraps_the_gitserver(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner,
                           probe=FakeProbe(runner, ssh=()))
        keys = stack.select(["git"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.start(keys), 0)
        self.assertTrue(
            any(is_bsec(c, "gitserver", "up") for c in runner.calls))

    def test_sms_only_when_enabled_or_selected(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        stack = make_stack(self, runner=runner)
        self.assertNotIn("smsclient", stack.default_keys())
        self.assertIn("smsclient", stack.select(["sms"]))
        self.assertNotIn("smsclient", stack.select(["all"]))
        on = make_stack(self, runner=runner, cfg=docker_first_cfg(self.home, sms=True))
        self.assertIn("smsclient", on.default_keys())

    def test_explicit_voice_uses_keeper_port(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        keeper = FakeKeeper(records={
            ("dev", "voice-server"): 8020, ("dev", "blue-director"): 8021,
            ("dev", "blue-web-client"): 8022, ("dev", "blue-agent-secretary"): 8024,
            ("shared", "stt-server"): 8010,
        })
        stack = make_stack(self, runner=runner, keeper=keeper)
        self.assertNotIn("voice", stack.default_keys())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.start(["voice"]), 0)
        leg = [c for c in mutating(runner) if is_launcher(c, "-s")]
        self.assertEqual(len(leg), 1)
        self.assertEqual(leg[0][-2:], ["-s", "vo"])
        self.assertIn("vo=8020", leg[0][leg[0].index("-p") + 1])
        self.assertIn(("dev", "voice-server"), keeper.registered)

    def test_voice_with_shared_stt(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        stack = make_stack(self, runner=runner, cfg=docker_first_cfg(self.home, voice=True))
        with mock.patch.object(lifecycle.platform, "system", return_value="Darwin"), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(stack.up(), 0)
        leg = [c for c in mutating(runner) if is_launcher(c, "-s")]
        self.assertEqual([c[-1] for c in leg], ["vo,web"], "STT reused, not started")

    def test_stt_reuse_only_skips_voice(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        probe = FakeProbe(runner, healthy={3000}, after_up={8021})
        stack = make_stack(self, runner=runner, probe=probe,
                           cfg=docker_first_cfg(self.home, voice=True),
                           opts=Options(stt_reuse_only=True, health_timeout=0))
        with mock.patch.object(lifecycle.platform, "system", return_value="Darwin"), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(stack.up(), 0)
        leg = [c for c in mutating(runner) if is_launcher(c, "-s")]
        self.assertEqual([c[-1] for c in leg], ["web"])

    def test_preflight_blocks_host_runtime_config(self):
        spec = EnvSpec("dev", "fixed", self.home / "h")
        config.seed("dev")
        spec.agent_config.write_text(
            "agent:\n  secretary:\n    runtime: docker\n    user:\n"
            f"      name: s\n      path: {self.home}/h\n")
        with self.assertRaises(StackError), redirect_stdout(io.StringIO()):
            cli.preflight(spec, ["director"])
        cli.preflight(spec, ["client"])   # host-only ops need no docker config

    def test_stop_env_scoped(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        stack = make_stack(self, runner=runner)
        keys, groups = services.expand(["env"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.stop(keys, groups), 0)
        calls = mutating(runner)
        self.assertTrue(any(is_launcher(c) and c[-2:] == ["-k", "env"] for c in calls))
        self.assertTrue(any(is_bsec(c, "docker", "down", "--env", "dev") for c in calls))
        self.assertFalse(any(is_bsec(c, "gitserver") for c in calls), "shared infra untouched")

    def test_stop_single_container(self):
        runner = docker_runner(states={"blue-director-dev": "running",
                                       "blue-secagent-dev": "running"})
        stack = make_stack(self, runner=runner)
        with redirect_stdout(io.StringIO()):
            stack.stop(["director"])
        calls = mutating(runner)
        self.assertIn(["docker", "stop", "blue-director-dev"], calls)
        self.assertFalse(any(is_bsec(c, "docker", "down") for c in calls))

    def test_restart_recreates_on_drift(self):
        config.seed("dev")
        runner = docker_runner(states={"blue-director-dev": "running",
                                       "blue-secagent-dev": "running"})
        stack = make_stack(self, runner=runner)
        envs.record_up(stack.spec)
        stack.spec.agent_config.write_text(stack.spec.agent_config.read_text() + "#x\n")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            stack.restart(["secagent", "director"])
        calls = mutating(runner)
        down = next(i for i, c in enumerate(calls) if is_bsec(c, "docker", "down"))
        up = next(i for i, c in enumerate(calls) if is_bsec(c, "docker", "up"))
        self.assertLess(down, up)

    def test_ensure_home_seeds_self_sourced_checkout(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner)
        stack.ensure_home()
        self.assertTrue(any(c[0].endswith("create_secretary_home_repo.sh") for c in runner.calls))
        cfg = docker_first_cfg(self.home / "sec-home")
        cfg["agent"]["secretary"]["user"]["repo"] = "ssh://git@gitserver/secretary-home.git"
        runner2 = docker_runner()
        make_stack(self, runner=runner2, cfg=cfg).ensure_home()
        self.assertFalse(any(c[0].endswith("create_secretary_home_repo.sh") for c in runner2.calls),
                         "bsec clones a remote repo into the empty home")

    def test_ensure_home_creates_missing_env_branch(self):
        home = self.home / "sec-home"
        (home / ".git").mkdir(parents=True)
        cfg = docker_first_cfg(home)
        cfg["agent"]["secretary"]["user"]["branch"] = "dev"
        runner = docker_runner()
        runner.responses[("git", "-C", str(home), "rev-parse")] = Result(1)
        with redirect_stdout(io.StringIO()):
            make_stack(self, runner=runner, cfg=cfg).ensure_home()
        self.assertIn(["git", "-C", str(home), "branch", "dev"], runner.calls)
        runner.responses[("git", "-C", str(home), "branch")] = Result(128)
        with self.assertRaises(StackError):
            make_stack(self, runner=runner, cfg=cfg).ensure_home()

    def test_echo_is_sticky_until_env_stop(self):
        config.seed("dev")
        runner = docker_runner(states={"blue-director-dev": "running",
                                       "blue-secagent-dev": "running"})
        stack = make_stack(self, runner=runner, opts=Options(echo=True, health_timeout=0))
        envs.record_up(stack.spec, echo=True)
        again = make_stack(self, runner=runner)          # no --echo
        self.assertTrue(again.opts.echo)
        self.assertFalse(again.drifted())
        with redirect_stdout(io.StringIO()):
            again.stop(*services.expand(["env"]))
        self.assertIsNone(envs.last_up("dev"))

    def test_drift_restart_restores_every_container(self):
        config.seed("dev")
        runner = docker_runner(states={"blue-director-dev": "running",
                                       "blue-secagent-dev": "running"})
        stack = make_stack(self, runner=runner)
        envs.record_up(stack.spec)
        stack.spec.agent_config.write_text(stack.spec.agent_config.read_text() + "#x\n")
        seen = []
        stack.start_docker_env = lambda keys: seen.append(list(keys)) or 0
        with redirect_stdout(io.StringIO()):
            stack.restart(["director"])
        self.assertEqual(seen, [["secagent", "director"]])
        up = [c for c in mutating(runner) if is_bsec(c, "docker", "up")]
        self.assertFalse(any("--no-secagent" in c for c in up))

    def test_restart_without_drift_restarts_in_place(self):
        runner = docker_runner(states={"blue-director-dev": "running"})
        stack = make_stack(self, runner=runner)
        with redirect_stdout(io.StringIO()):
            stack.restart(["director"])
        self.assertIn(["docker", "restart", "blue-director-dev"], mutating(runner))

    def test_start_reconciles_container_port_drift(self):
        runner = docker_runner(states={"blue-gitserver": "running",
                                       "blue-director-dev": "running",
                                       "blue-secagent-dev": "running"})
        runner.responses[("docker", "port", "blue-director-dev")] = Result(
            0, "8766/tcp -> 127.0.0.1:8013\n")
        stack = make_stack(self, runner=runner)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.up(), 0)
        self.assertTrue(any(is_bsec(c, "docker", "up") for c in mutating(runner)))

    def test_restart_recreates_on_container_port_drift(self):
        runner = docker_runner(states={"blue-director-dev": "running"})
        runner.responses[("docker", "port", "blue-director-dev")] = Result(
            0, "8766/tcp -> 127.0.0.1:8013\n")
        stack = make_stack(self, runner=runner)
        with redirect_stdout(io.StringIO()):
            stack.restart(["director"])
        calls = mutating(runner)
        down = next(i for i, c in enumerate(calls) if is_bsec(c, "docker", "down"))
        up = next(i for i, c in enumerate(calls) if is_bsec(c, "docker", "up"))
        self.assertLess(down, up)
        self.assertNotIn(["docker", "restart", "blue-director-dev"], calls)

    def test_build_routes(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        stack = make_stack(self, runner=runner)
        with redirect_stdout(io.StringIO()):
            stack.build(["director", "client"])
        calls = mutating(runner)
        self.assertTrue(any(is_bsec(c, "docker", "build", "--secretary") for c in calls))
        self.assertTrue(any(is_bsec(c, "docker", "up") and "--build" in c for c in calls))
        self.assertTrue(any(is_launcher(c) and c[-2:] == ["-b", "web"] for c in calls))

    def test_port_fight_detected(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        probe = FakeProbe(runner, healthy={3000, 8010}, busy={8021})
        stack = make_stack(self, runner=runner, probe=probe)
        with self.assertRaises(StackError) as cm, redirect_stdout(io.StringIO()):
            stack.up()
        self.assertIn("fight", str(cm.exception))

    def test_status_rows(self):
        runner = docker_runner(states={"blue-gitserver": "running",
                                       "blue-director-dev": "running",
                                       "blue-secagent-dev": "exited"})
        probe = FakeProbe(runner, healthy={3000, 8010, 8021, 8022})
        stack = make_stack(self, runner=runner, probe=probe)
        stack.read_only = True
        out = io.StringIO()
        with redirect_stdout(out):
            rc = stack.status()
        self.assertEqual(rc, 1, "secagent exited")
        text = out.getvalue()
        self.assertIn("compose project dev", text)
        self.assertRegex(text, r"director .*ok running")
        self.assertRegex(text, r"secagent .*!! exited")
        self.assertEqual(stack.keeper.registered, [], "status never registers")

    def test_logs_and_dry_run(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner, opts=Options(tail=5, follow=True))
        with redirect_stdout(io.StringIO()):
            stack.logs(["director", "client"])
        self.assertIn(["docker", "logs", "--tail", "5", "-f", "blue-director-dev"], runner.calls)
        r = Runner(dry_run=True)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(r.run(["false"]).returncode, 0)
        self.assertIn("+ false", out.getvalue())


# -- env_services (agent_config.yaml root key) -------------------------------------------


def env_services_cfg(home, tokens, **bdocker):
    cfg = docker_first_cfg(home, **bdocker)
    if tokens is not None:
        cfg["env_services"] = tokens
    return cfg


class TestEnvServices(TmpHome):
    def test_reader_absent_list_string_and_types(self):
        self.assertIsNone(config.env_services({}))
        self.assertEqual(config.env_services({"env_services": "vo"}), ["voice"])
        self.assertEqual(
            config.env_services({"env_services": ["dr", "web", "and"]}),
            ["android", "director", "client"])
        self.assertEqual(
            config.env_services({"env_services": ["shared", "vo"]}),
            ["pkeeper", "stt", "gitserver", "android", "voice"])
        with self.assertRaises(ValueError):
            config.env_services({"env_services": 42})
        with self.assertRaises(ValueError):
            config.env_services({"env_services": ["vo", 3]})

    def test_env_token_is_self_referential(self):
        with self.assertRaises(services.ServiceError):
            config.env_services({"env_services": ["env"]})
        with self.assertRaises(services.ServiceError):
            config.env_services({"env_services": ["vo", "bogus"]})

    def test_env_group_resolves_through_the_configured_set(self):
        stack = make_stack(self, cfg=env_services_cfg(self.home, ["vo", "web"]))
        self.assertEqual(stack.expand(["env"])[0], ["voice", "client"])
        self.assertEqual(stack.select(["env"]), ["voice", "client"])
        # Explicit tokens still resolve on top of the configured set.
        self.assertEqual(stack.select(["env", "tail"]),
                         ["voice", "client", "tail"])

    def test_env_services_replaces_the_bare_launch_set(self):
        stack = make_stack(self, cfg=env_services_cfg(self.home, ["web"]))
        self.assertNotIn("voice", stack.default_keys())
        self.assertIn("client", stack.default_keys())
        # Required shared infra still rides along.
        self.assertIn("pkeeper", stack.default_keys())
        self.assertIn("gitserver", stack.default_keys())
        # `all` = the configured env set + the shared group.
        self.assertEqual(
            stack.expand(["all"])[0],
            ["pkeeper", "stt", "gitserver", "android", "client"])

    def test_env_services_voice_carries_stt(self):
        # stt participates whenever the configured set has voice —
        # same as the built-in semantics.
        stack = make_stack(self, cfg=env_services_cfg(self.home, ["vo"]))
        self.assertIn("stt", stack.default_keys())
        no_stt = make_stack(self, cfg=env_services_cfg(self.home, ["web"]))
        self.assertNotIn("stt", no_stt.default_keys())

    def test_env_services_members_count_as_explicit(self):
        # A declared gitserver may bootstrap — `-s env` under
        # env_services=[git] is explicit intent.
        runner = docker_runner()
        stack = make_stack(self, runner=runner,
                           cfg=env_services_cfg(self.home, ["git"]),
                           probe=FakeProbe(runner, ssh=()))
        keys = stack.select(["env"])
        self.assertIn("gitserver", keys)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.start(keys), 0)
        self.assertTrue(
            any(is_bsec(c, "gitserver", "up") for c in runner.calls))

    def test_env_services_shared_members_ride_up_never_down(self):
        runner = docker_runner()
        cfg = env_services_cfg(self.home, ["web", "and"])
        stack = make_stack(self, runner=runner, cfg=cfg)
        keys, groups = stack.expand(["env"])
        self.assertIn("android", keys)
        with redirect_stdout(io.StringIO()):
            stack.stop(keys, groups)
        self.assertFalse(
            any(is_bsec(c, "android", "down") for c in runner.calls))
        # ...but `-k env,and` names it explicitly — that stops it.
        keys, groups = stack.expand(["env", "and"])
        with redirect_stdout(io.StringIO()):
            stack.stop(keys, groups, explicit={"android"})
        self.assertTrue(
            any(is_bsec(c, "android", "down") for c in runner.calls))

    def test_env_services_restart_leaves_shared_members(self):
        runner = docker_runner(states={"blue-gitserver": "running"},
                               labels={"blue-gitserver": "/tmp/x"})
        cfg = env_services_cfg(self.home, ["and"])
        stack = make_stack(self, runner=runner, cfg=cfg)
        keys = stack.select(["env"])
        self.assertIn("android", keys)
        with redirect_stdout(io.StringIO()):
            stack.restart(keys)
        self.assertFalse(
            any(is_bsec(c, "android", "up") for c in runner.calls))
        keys = stack.select(["and"])
        with redirect_stdout(io.StringIO()):
            stack.restart(keys)
        self.assertTrue(
            any(is_bsec(c, "android", "up") for c in runner.calls))

    def test_android_start_requires_adb(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner)
        with mock.patch.object(lifecycle.shutil, "which", return_value=None), \
                self.assertRaises(StackError) as cm:
            stack.start(["android"])
        self.assertIn("platform-tools", str(cm.exception))

    def test_android_up_down_status(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner)
        with mock.patch.object(lifecycle.shutil, "which",
                               return_value="/usr/bin/adb"), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(stack.start(["android"]), 0)
        self.assertTrue(
            any(is_bsec(c, "android", "up") for c in runner.calls))
        with redirect_stdout(io.StringIO()):
            stack.stop(["android"], explicit={"android"})
        self.assertTrue(
            any(is_bsec(c, "android", "down") for c in runner.calls))
        # Status reads the supervisor pidfile — `bsec android status`
        # holds the device/binding detail.
        pidfile = paths.config_dir() / "android-reverse.pid"
        self.assertEqual(stack.android_row()["state"], "down")
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(os.getpid()))
        row = stack.android_row()
        self.assertTrue(row["healthy"])
        self.assertIn(f"pid {os.getpid()}", row["state"])
        pidfile.unlink()

    def test_host_view_carries_env_services(self):
        stack = make_stack(self, cfg=env_services_cfg(self.home, ["vo", "and"]))
        f = stack.write_host_view()
        self.assertIn("env_services:", f.read_text())
        self.assertIn("- and", f.read_text())
        plain = make_stack(self)
        self.assertNotIn("env_services", plain.write_host_view().read_text())


# -- tailnet publication -----------------------------------------------------------------


SERVE_STATUS = """\
https://host.tail1234.ts.net (tailnet only)
|-- /        proxy http://127.0.0.1:8022
|-- /agent   proxy http://127.0.0.1:8021
|-- /voice   proxy http://127.0.0.1:8020
https://host.tail1234.ts.net:8443 (tailnet only)
|-- /        proxy http://127.0.0.1:9022
"""


class TestTailscale(TmpHome):
    def test_resolve_ts_port_defaults(self):
        self.assertEqual(envs.resolve_ts_port("beta", "fixed", "", True), "443")
        self.assertEqual(envs.resolve_ts_port("dev", "fixed", "", True), "8443")
        self.assertEqual(envs.resolve_ts_port("dev_e2e", "custom", "", True), "")
        self.assertEqual(envs.resolve_ts_port("dev-a1b2c3", "ephemeral", "", True), "")
        self.assertEqual(envs.resolve_ts_port("dev_e2e", "custom", "9443", True), "9443")
        self.assertEqual(envs.resolve_ts_port("dev", "fixed", "9443", True), "9443")
        self.assertEqual(envs.resolve_ts_port("dev", "fixed", "", False), "")
        # --ts-port wins on Linux too; custom host envs default to :443
        # there; the bdocker.tailscale config key overrides the platform
        # default but never the CLI flag.
        with mock.patch.object(envs.platform, "system", return_value="Linux"):
            self.assertEqual(envs.resolve_ts_port("dev", "fixed", "9443", True),
                             "9443")
            self.assertEqual(
                envs.resolve_ts_port("dev_e2e", "custom", "", True,
                                     host_env=True), "443")
            self.assertEqual(
                envs.resolve_ts_port("dev_e2e", "custom", "", True), "")

    def test_resolve_ts_port_config_value(self):
        self.assertEqual(
            envs.resolve_ts_port("x", "custom", "", True, config_value=9443),
            "9443")
        self.assertEqual(
            envs.resolve_ts_port("x", "custom", "", True, config_value=True),
            "443")
        self.assertEqual(
            envs.resolve_ts_port("x", "custom", "", True, config_value=False),
            "")
        self.assertEqual(
            envs.resolve_ts_port("x", "custom", "8443", True,
                                 config_value=False), "8443")
        self.assertEqual(
            envs.resolve_ts_port("beta", "fixed", "", True,
                                 config_value=True), "443")

    def test_mounts_parses_both_block_forms(self):
        m = tailscale.mounts(SERVE_STATUS, "443")
        self.assertEqual(m["/"], "http://127.0.0.1:8022")
        self.assertEqual(m["/agent"], "http://127.0.0.1:8021")
        self.assertEqual(m["/voice"], "http://127.0.0.1:8020")
        self.assertEqual(tailscale.mounts(SERVE_STATUS, 8443),
                         {"/": "http://127.0.0.1:9022"})
        self.assertEqual(tailscale.mounts(SERVE_STATUS, 9999), {})
        self.assertEqual(tailscale.target_port("http://127.0.0.1:8022"), 8022)
        self.assertEqual(tailscale.target_port(""), 0)

    def test_allow_env_defaults_and_operator_override(self):
        for v in ("TAILNET_NAME", "BLUE_WEB_CLIENT_ALLOW_HOST",
                  "BLUE_DIRECTOR_ALLOW_ORIGIN", "VOICE_SERVER_ALLOW_ORIGIN"):
            os.environ.pop(v, None)
        with mock.patch.object(tailscale.platform, "system", return_value="Darwin"):
            env = tailscale.allow_env()
            self.assertEqual(env["TAILNET_NAME"], tailscale.DEFAULT_TAILNET)
            self.assertEqual(env["BLUE_WEB_CLIENT_ALLOW_HOST"], tailscale.DEFAULT_TAILNET)
            self.assertEqual(env["BLUE_DIRECTOR_ALLOW_ORIGIN"], tailscale.DEFAULT_TAILNET)
            self.assertEqual(env["VOICE_SERVER_ALLOW_ORIGIN"], tailscale.DEFAULT_TAILNET)
            with mock.patch.dict(os.environ, {"TAILNET_NAME": "x.ts.net"}):
                self.assertEqual(tailscale.allow_env()["TAILNET_NAME"], "x.ts.net")
        with mock.patch.object(tailscale.platform, "system", return_value="Linux"):
            self.assertEqual(tailscale.allow_env(), {})

    def test_tail_participates_only_when_publishing(self):
        stack = make_stack(self)
        self.assertFalse(stack.participates("tail"))
        self.assertNotIn("tail", stack.default_keys())
        pub = make_stack(self, opts=Options(ts_port="8443", health_timeout=0))
        with mock.patch.object(lifecycle.platform, "system", return_value="Darwin"):
            self.assertTrue(pub.participates("tail"))
            self.assertIn("tail", pub.default_keys())
            self.assertEqual(pub.select(["env"])[-1], "tail",
                             "group ops pick it up; explicit works either way")
        with mock.patch.object(lifecycle.platform, "system", return_value="Linux"):
            self.assertFalse(pub.participates("tail"))

    def test_up_publishes_through_launcher(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        stack = make_stack(self, runner=runner,
                           opts=Options(ts_port="8443", health_timeout=0))
        with mock.patch.object(lifecycle.platform, "system", return_value="Darwin"), \
                mock.patch.dict(os.environ, {"TAILNET_NAME": "x.ts.net"}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(stack.up(), 0)
        leg = next(c for c in mutating(runner) if is_launcher(c, "-s"))
        self.assertEqual(leg[leg.index("--ts-port") + 1], "8443")
        self.assertEqual(leg[-2:], ["-s", "web,tail"])
        env = runner.envs[runner.calls.index(leg)]
        self.assertEqual(env["TAILNET_NAME"], "x.ts.net")
        self.assertEqual(env["BLUE_DIRECTOR_ALLOW_ORIGIN"], "x.ts.net")
        self.assertEqual(envs.last_up("dev")["ts_port"], "8443")

    def test_stop_env_unpublishes_on_recorded_port(self):
        runner = docker_runner(states={"blue-gitserver": "running"})
        stack = make_stack(self, runner=runner)   # no --ts-port this call
        envs.record_up(stack.spec, ts_port="9999")
        keys, groups = services.expand(["env"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.stop(keys, groups), 0)
        leg = next(c for c in mutating(runner) if is_launcher(c, "-k"))
        self.assertEqual(leg[leg.index("--ts-port") + 1], "9999",
                         "unpublish on the recorded port, not the resolved default")
        self.assertEqual(leg[-2:], ["-k", "env"])

    def test_tailnet_row(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner)
        self.assertEqual(stack.tailnet_row()["state"], "not enabled")
        stack = make_stack(self, runner=runner,
                           opts=Options(ts_port="443", health_timeout=0),
                           probe=FakeProbe(runner, healthy={8020, 8021, 8022}))
        with mock.patch.object(tailscale, "cli", return_value=None):
            self.assertEqual(stack.tailnet_row()["state"], "tailscale CLI not found")
        with mock.patch.object(tailscale, "cli", return_value="/fake/tailscale"):
            self.assertEqual(stack.tailnet_row()["state"], "not published")
            runner.responses[("/fake/tailscale", "serve", "status")] = \
                Result(0, SERVE_STATUS)
            row = stack.tailnet_row()
            self.assertIn("published", row["state"])
            self.assertTrue(row["healthy"])
            stack.probe.healthy.clear()
            row = stack.tailnet_row()
            self.assertIn("backend down", row["state"])
            self.assertFalse(row["healthy"])

    def test_doctor_tailnet_check(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner,
                           opts=Options(ts_port="8443", health_timeout=0))
        stack.read_only = True
        with mock.patch.object(tailscale, "cli", return_value="/fake/tailscale"):
            runner.responses[("/fake/tailscale", "serve", "status")] = \
                Result(0, SERVE_STATUS)
            checks = {c.name: c for c in doctor.live_checks(stack)}
            self.assertEqual(checks["tailnet"].status, "ok")
            stack.opts.ts_port = "9999"
            checks = {c.name: c for c in doctor.live_checks(stack)}
            self.assertEqual(checks["tailnet"].status, "warn")
            self.assertIn("-s tail", checks["tailnet"].remedy)
        with mock.patch.object(tailscale, "cli", return_value=None):
            checks = {c.name: c for c in doctor.live_checks(stack)}
            self.assertEqual(checks["tailnet"].status, "fail")

    def test_logs_tail_explains_no_window(self):
        stack = make_stack(self)
        with redirect_stdout(io.StringIO()) as out:
            stack.logs(["tail"])
        self.assertIn("tailscaled", out.getvalue())


# -- non-owner coexistence ------------------------------------------------------------------


class TestCoexistence(TmpHome):
    """The unprivileged `secretary` user inside a multi-user host: Port
    Keeper and STT belong to another account (lsof can't see them), the
    gitserver was rendered by another user's compose project."""

    def foreign(self):
        runner = docker_runner(states={"blue-gitserver": "running"},
                               labels={"blue-gitserver": "/Users/owner/.config/blue-director/docker/shared"})
        probe = FakeProbe(runner, healthy={3000, 8010}, after_up={8021},
                          owners={3000: "unknown", 8010: "foreign"})
        return runner, probe

    def test_reuses_healthy_foreign_shared_services(self):
        runner, probe = self.foreign()
        stack = make_stack(self, runner=runner, probe=probe,
                           cfg=docker_first_cfg(self.home, voice=True))
        out = io.StringIO()
        with mock.patch.object(lifecycle.platform, "system", return_value="Darwin"), \
                redirect_stdout(out):
            self.assertEqual(stack.up(), 0)
        calls = mutating(runner)
        self.assertFalse(any(is_launcher(c) and ("pk" in c[-1].split(",") or "stt" in c[-1].split(","))
                             for c in calls))
        self.assertFalse(any(is_bsec(c, "gitserver") for c in calls))
        self.assertIn("gitserver reuse", out.getvalue())
        self.assertIn("foreign", out.getvalue())

    def test_never_stops_foreign_shared_infra(self):
        runner, probe = self.foreign()
        stack = make_stack(self, runner=runner, probe=probe)
        keys, groups = services.expand(["all"])
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            stack.stop(keys, groups)
        calls = mutating(runner)
        self.assertFalse(any(is_bsec(c, "gitserver", "down") for c in calls))
        self.assertFalse(any(is_launcher(c) and c[-1] in ("pk", "stt") for c in calls))
        self.assertIn("not touched", err.getvalue())
        self.assertTrue(any(is_bsec(c, "docker", "down", "--env", "dev") for c in calls),
                        "own env still torn down")

    def test_owned_gitserver_stops_on_all(self):
        runner = docker_runner(states={"blue-gitserver": "running"},
                               labels={"blue-gitserver": str(self.home / ".config/blue-director/docker/shared")})
        stack = make_stack(self, runner=runner)
        keys, groups = services.expand(["all"])
        with redirect_stdout(io.StringIO()):
            stack.stop(keys, groups)
        self.assertTrue(any(is_bsec(c, "gitserver", "down") for c in mutating(runner)))

    def test_keeper_down_non_owner_fails_with_remedy(self):
        stack = make_stack(self, keeper=FakeKeeper(reachable=False))
        with self.assertRaises(StackError) as cm:
            stack.ensure_keeper()
        self.assertIn("ask its owner", str(cm.exception))

    def test_keeper_port_busy_unhealthy(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner, keeper=FakeKeeper(reachable=False),
                           probe=FakeProbe(runner, busy={3000}))
        with self.assertRaises(StackError) as cm:
            stack.ensure_keeper()
        self.assertIn("occupied", str(cm.exception))

    def test_keeper_owner_may_start_it(self):
        (self.home / ".config" / "port-keeper").mkdir(parents=True)
        runner = docker_runner()
        keeper = FakeKeeper(reachable=False)
        stack = make_stack(self, runner=runner, keeper=keeper, probe=FakeProbe(runner))

        def started(argv):
            keeper._reachable = True
            return Result(0)
        runner.responses[(str(paths.host_launcher(ROOT)),)] = started
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stack.ensure_keeper(), 0)
        self.assertEqual(mutating(runner)[-1][-2:], ["-s", "pk"])

    def test_stt_busy_unhealthy_fails(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner,
                           probe=FakeProbe(runner, healthy={3000}, busy={8010}))
        with mock.patch.object(lifecycle.platform, "system", return_value="Darwin"), \
                self.assertRaises(StackError) as cm:
            stack.ensure_stt()
        self.assertIn("occupied", str(cm.exception))

    def test_host_env_port_busy_unhealthy_fails(self):
        runner = docker_runner()
        stack = make_stack(self, runner=runner,
                           probe=FakeProbe(runner, healthy={3000}, busy={8022}))
        with self.assertRaises(StackError) as cm, redirect_stdout(io.StringIO()):
            stack.host_env_to_start(["client"])
        self.assertIn("-p web=PORT", str(cm.exception))


# -- ephemeral envs -------------------------------------------------------------------------------


class TestEphemeral(TmpHome):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "worktree"
        (self.repo / "port-keeper" / "src" / "port_keeper").mkdir(parents=True)
        (self.repo / "port-keeper" / "src" / "port_keeper" / "client.py").write_text("")
        # A fixed env this user already runs — must stay untouched.
        config.seed("dev")
        self.dev_files = {p: p.read_bytes() for p in paths.env_config_files("dev")}

    def runner(self):
        return docker_runner(states={"blue-gitserver": "running"})

    def stacks(self, runner, keeper):
        real = lifecycle.Stack

        def make(spec, opts, runner=None, keeper=None):
            return real(spec, opts, runner=runner, keeper=keeper, repo=ROOT,
                        probes=FakeProbe(runner, healthy={3000}, after_up={8121}),
                        sleep=lambda s: None)
        return mock.patch.object(ephemeral, "Stack", side_effect=make)

    def test_ttl_parsing(self):
        self.assertEqual(ephemeral.ttl_seconds("24h"), 86400)
        self.assertEqual(ephemeral.ttl_seconds("90m"), 5400)
        self.assertEqual(ephemeral.ttl_seconds("2d"), 172800)
        self.assertEqual(ephemeral.ttl_seconds("3600"), 3600)
        self.assertIsNone(ephemeral.ttl_seconds(None))
        with self.assertRaises(ValueError):
            ephemeral.ttl_seconds("soon")

    def test_up_status_down_lifecycle(self):
        runner, keeper = self.runner(), FakeKeeper()
        with self.stacks(runner, keeper), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            rc = ephemeral.up(ttl="1h", opts=Options(echo=True, health_timeout=0),
                              runner=runner, keeper=keeper, repo=self.repo)
        self.assertEqual(rc, 0)
        state = envs.load_ephemeral(self.repo)
        name = state["env"]
        self.assertRegex(name, r"^dev-[0-9a-f]{6}$")
        self.assertTrue(paths.env_config_files(name)[0].is_file())
        up = next(c for c in runner.calls if is_bsec(c, "docker", "up"))
        self.assertEqual(up[up.index("--env") + 1], name)
        env = runner.envs[runner.calls.index(up)]
        self.assertEqual(env["PKEEPER_MASTER_KEY"], "pkm_secret")
        self.assertTrue(env["PATH"].startswith(str(self.repo / ".bdocker-env" / "bin")))
        leg = next(c for c in runner.calls if is_launcher(c, "-s"))
        self.assertIn("--stt-reuse-only", leg)
        self.assertIn("--no-seed-grants", leg)
        self.assertIn("dr=8121", leg[leg.index("-p") + 1])
        self.assertEqual(keeper.registered, [], "ephemeral ports come from env create")

        for seed in (f"seed-director-{name}", f"seed-secagent-{name}", "seed-secretary-keep"):
            (paths.config_dir() / "docker" / seed).mkdir(parents=True)
        runner2 = self.runner()
        with self.stacks(runner2, keeper), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(ephemeral.down(runner=runner2, keeper=keeper, repo=self.repo), 0)
        self.assertEqual(keeper.released, [(name, "pkm_secret")])
        self.assertTrue(any(is_bsec(c, "docker", "down", "--env", name) for c in runner2.calls))
        self.assertFalse(paths.env_config_files(name)[0].exists())
        self.assertFalse((self.repo / ".bdocker-env").exists())
        self.assertFalse((paths.config_dir() / "docker" / f"seed-director-{name}").exists())
        self.assertTrue((paths.config_dir() / "docker" / "seed-secretary-keep").exists())
        for p, data in self.dev_files.items():
            self.assertEqual(p.read_bytes(), data, "fixed env untouched")
        self.assertFalse(any("dev" == c[c.index("--env") + 1] for c in runner2.calls
                             if "--env" in c), "never targets dev")

    def test_down_volumes_explicit_only(self):
        keeper = FakeKeeper()
        for volumes in (False, True):
            runner = self.runner()
            with self.stacks(None, keeper), redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()):
                ephemeral.up(opts=Options(health_timeout=0), runner=runner,
                             keeper=keeper, repo=self.repo)
            name = envs.load_ephemeral(self.repo)["env"]
            vol = f"blue-director-{name}-git"
            runner2 = self.runner()
            runner2.responses[("docker", "volume", "ls")] = Result(0, vol + "\n")
            with self.stacks(None, keeper), redirect_stdout(io.StringIO()) as out, \
                    redirect_stderr(io.StringIO()):
                ephemeral.down(volumes=volumes, runner=runner2, keeper=keeper, repo=self.repo)
            removed = ["docker", "volume", "rm", vol] in runner2.calls
            self.assertEqual(removed, volumes)
            if not volumes:
                self.assertIn("kept volumes", out.getvalue())

    def test_up_reuses_live_env_and_recreates_expired(self):
        keeper = FakeKeeper()
        with self.stacks(None, keeper), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            ephemeral.up(opts=Options(health_timeout=0), runner=self.runner(),
                         keeper=keeper, repo=self.repo)
            first = envs.load_ephemeral(self.repo)["env"]
            ephemeral.up(opts=Options(health_timeout=0), runner=self.runner(),
                         keeper=keeper, repo=self.repo)
            self.assertEqual(envs.load_ephemeral(self.repo)["env"], first)
            keeper.envs.clear()   # expired / reaped by the keeper
            ephemeral.up(opts=Options(health_timeout=0), runner=self.runner(),
                         keeper=keeper, repo=self.repo)
        second = envs.load_ephemeral(self.repo)["env"]
        self.assertNotEqual(first, second)
        self.assertFalse(paths.env_config_files(first)[0].exists())

    def test_keeper_required_never_started(self):
        with self.assertRaises(StackError):
            ephemeral.up(runner=self.runner(), keeper=FakeKeeper(reachable=False),
                         repo=self.repo)

    def test_down_without_state(self):
        with self.assertRaises(StackError):
            ephemeral.down(runner=self.runner(), keeper=FakeKeeper(), repo=self.repo)


# -- fake executables: real Runner, real subprocesses ---------------------------------------------


class TestFakeExecutables(TmpHome):
    def test_commands_reach_fake_bsec_docker_and_launcher(self):
        repo = self.tmp / "repo"
        log = self.tmp / "calls.log"
        fake = (f'#!/bin/sh\necho "$(basename "$0") $*" >> "{log}"\n'
                'case "$1 $2 $3" in\n'
                '  "inspect -f {{.State.Status}}") exit 1 ;;\n'
                'esac\nexit 0\n')
        for rel in ("scripts/bsec", "scripts/blauncher/blauncher",
                    "scripts/setup/create_secretary_home_repo.sh", "bin/docker"):
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(fake)
            p.chmod(0o755)
        runner = Runner(base_env={**os.environ, "PATH": f"{repo / 'bin'}:/usr/bin:/bin"})
        spec = EnvSpec("dev", "fixed", self.home / "h")
        class LogProbe(FakeProbe):
            def _up(self):
                return log.exists() and "bsec docker up" in log.read_text()

        stack = Stack(spec, Options(echo=True, health_timeout=0), runner=runner,
                      keeper=FakeKeeper(), cfg=docker_first_cfg(self.home / "h"),
                      repo=repo, probes=LogProbe(None, healthy={3000, 8010},
                                                 after_up={8021}, ssh=()),
                      sleep=lambda s: None)
        # No ssh answer on the keeper port → the env's gitserver
        # dependency is explicitly selected so the bootstrap path
        # (the one place `bsec gitserver up` is invoked) runs.
        stack.select(["git"])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(stack.up(), 0)
        lines = log.read_text().splitlines()
        self.assertIn("bsec gitserver up", lines)
        self.assertTrue(any(l.startswith("bsec docker up --env dev --home") and l.endswith("--echo")
                            for l in lines), lines)
        self.assertTrue(any(l.startswith("blauncher -e dev") and l.endswith("-s web")
                            for l in lines), lines)
        self.assertTrue(any(l.startswith("create_secretary_home_repo.sh") for l in lines))


# -- installer ----------------------------------------------------------------------------------------


class TestDockerSingle(TmpHome):
    """agent.env_mode: docker-single — the bdocker dispatch onto the
    shared stack.sh orchestrator (RecordingRunner; no daemon)."""

    def ds_cfg(self, **ds):
        return {"agent": {"env_mode": "docker-single", "docker_single": ds}}

    def ds_spec(self, name="dsx", with_config=True):
        spec = EnvSpec(name, "custom", self.home / "h")
        if with_config:
            spec.agent_config.parent.mkdir(parents=True, exist_ok=True)
            spec.agent_config.write_text("agent:\n  env_mode: docker-single\n")
        return spec

    def cli_opts(self, **over):
        o = dict(action=None, args=[], env="dsx", home="", ports=[],
                 single_user=False, multi_user=False, stt_reuse_only=False,
                 no_seed_grants=False, preview=False, kill_window=False,
                 pkeeper_reinstall=False,
                 ts_port="", tailscale=True, reload=False, echo=False,
                 browser=False, supervisor="", sidecar="", attach=False,
                 start=[], build=[], restart=[], kill=[], ttl="", tail=200,
                 follow=False, static=False, volumes=False, multi=False,
                 context="", docker_single=False, dry_run=False,
                 verbose=False, version=False)
        o.update(over)
        return o

    def run_ds(self, ds=None, o=None, lists=None, bare=False,
               keeper=None, ports=None):
        runner = RecordingRunner()
        with quiet()[0], quiet()[1]:
            rc = dockersingle.run(
                self.ds_spec(), self.ds_cfg(**(ds or {})),
                o or self.cli_opts(), lists or [], bare, runner,
                keeper or FakeKeeper(), ports or {})
        return runner, rc

    def stack_calls(self, runner):
        return [c for c in runner.calls
                if c[1:2] == [str(dockersingle.STACK)]]

    # -- config readers ------------------------------------------------

    def test_env_mode_reader(self):
        self.assertEqual(config.env_mode(self.ds_cfg()), "docker-single")
        self.assertEqual(config.env_mode({}), "")
        self.assertEqual(config.env_mode({"agent": {}}), "")

    def test_docker_single_options_defaults(self):
        opts = config.docker_single_options(self.ds_cfg())
        self.assertEqual(opts["inner_users"], "single")
        self.assertEqual(opts["git"], "gitserver")
        self.assertEqual(opts["publish"], "")

    def test_docker_single_options_publish_normalization(self):
        opts = config.docker_single_options(
            self.ds_cfg(publish="18022"))
        self.assertEqual(opts["publish"], "127.0.0.1:18022")
        opts = config.docker_single_options(
            self.ds_cfg(publish="0.0.0.0:18022"))
        self.assertEqual(opts["publish"], "0.0.0.0:18022")

    def test_docker_single_options_validation(self):
        for bad in (dict(inner_users="few"), dict(git="nowhere"),
                    dict(publish="nope"), dict(unknown_key=1),
                    dict(git_port="abc")):
            with self.assertRaises(ValueError, msg=bad):
                config.docker_single_options(self.ds_cfg(**bad))
        with self.assertRaises(ValueError):
            config.docker_single_options(self.ds_cfg(git="shared"))

    def test_seed_docker_single_template(self):
        for path, created in config.seed("dsx", docker_single=True):
            self.assertTrue(created)
        cfg = config.load(paths.env_config_files("dsx")[0])
        self.assertEqual(config.env_mode(cfg), "docker-single")
        self.assertEqual(config.docker_single_options(cfg)["inner_users"],
                         "single")

    # -- dispatch --------------------------------------------------------

    def test_up_invokes_stack_with_publish(self):
        runner, rc = self.run_ds()
        self.assertEqual(rc, 0)
        [call] = self.stack_calls(runner)
        self.assertIn("--env", call)
        self.assertIn("dsx", call)
        self.assertIn("--inner-users", call)
        self.assertIn("--git", call)
        self.assertIn("--seed", call)
        self.assertEqual(call[-2], "--publish")  # ... up --publish HOST:PORT
        self.assertEqual(call[-3], "up")
        self.assertTrue(call[-1].startswith("127.0.0.1:"))

    def test_up_publish_order(self):
        # -p web= > docker_single.publish > keeper record.
        runner, _ = self.run_ds(o=self.cli_opts(action="up"),
                                ports={"client": 18000},
                                ds={"publish": "9"})
        self.assertIn("127.0.0.1:18000", self.stack_calls(runner)[0])
        runner, _ = self.run_ds(o=self.cli_opts(action="up"),
                                ds={"publish": "9"})
        self.assertIn("127.0.0.1:9", self.stack_calls(runner)[0])
        keeper = FakeKeeper(records={("dsx", "blue-web-client"): 17777})
        runner, _ = self.run_ds(o=self.cli_opts(action="up"), keeper=keeper)
        self.assertIn("127.0.0.1:17777", self.stack_calls(runner)[0])
        self.assertIn(("dsx", "blue-web-client"), keeper.registered)

    def test_up_requires_a_publication(self):
        with self.assertRaises(StackError):
            self.run_ds(o=self.cli_opts(action="up"),
                        keeper=FakeKeeper(reachable=False))

    def test_multi_flag_overrides_config(self):
        runner, _ = self.run_ds(o=self.cli_opts(action="up", multi=True))
        call = self.stack_calls(runner)[0]
        self.assertEqual(call[call.index("--inner-users") + 1], "multi")

    def test_kill_env_is_down(self):
        runner, _ = self.run_ds(o=self.cli_opts(kill=["env"]))
        self.assertEqual(self.stack_calls(runner)[0][-1], "down")

    def test_kill_service_delegates_inner(self):
        runner, _ = self.run_ds(o=self.cli_opts(kill=["dr"]))
        [call] = self.stack_calls(runner)
        self.assertEqual(call[-5:], ["exec", "bash",
                                     dockersingle.LAUNCH, "-k", "dr"])

    def test_restart_env_reloads_service_delegates(self):
        runner, _ = self.run_ds(o=self.cli_opts(restart=["env"]))
        self.assertEqual(self.stack_calls(runner)[0][-1], "reload")
        runner, _ = self.run_ds(o=self.cli_opts(restart=["web"]))
        self.assertEqual(self.stack_calls(runner)[0][-2:], ["-r", "web"])

    def test_start_and_build_lanes(self):
        runner, _ = self.run_ds(o=self.cli_opts(build=["env"]))
        self.assertEqual(self.stack_calls(runner)[0][-1], "build")
        runner, _ = self.run_ds(o=self.cli_opts(start=["sec"]))
        self.assertEqual(self.stack_calls(runner)[0][-2:], ["-s", "sec"])

    def test_status_delegation(self):
        runner, _ = self.run_ds(bare=True)
        self.assertEqual(self.stack_calls(runner)[0][-1], "status")
        runner, _ = self.run_ds(lists=["dr,web"])
        self.assertEqual(self.stack_calls(runner)[0][-2:], ["-S", "dr,web"])
        runner, _ = self.run_ds(o=self.cli_opts(action="status"))
        self.assertEqual(self.stack_calls(runner)[0][-1], "status")

    def test_passthrough_actions(self):
        for action in ("smoke", "smoke-multi", "reload", "reset", "clean",
                       "build", "shell", "down"):
            runner, rc = self.run_ds(o=self.cli_opts(action=action))
            self.assertEqual(rc, 0, action)
            self.assertIn(action, self.stack_calls(runner)[0], action)
        runner, rc = self.run_ds(o=self.cli_opts(action="logs", args=["dr"]))
        self.assertEqual(rc, 0)
        # bdocker tokens map onto the inner window stems (dr → agent).
        self.assertEqual(self.stack_calls(runner)[0][-2:],
                         ["logs", "agent"])
        runner, rc = self.run_ds(
            o=self.cli_opts(action="exec", args=["bash", "-lc", "true"]))
        self.assertEqual(rc, 0)
        self.assertEqual(self.stack_calls(runner)[0][-4:],
                         ["exec", "bash", "-lc", "true"])
        with self.assertRaises(StackError):
            self.run_ds(o=self.cli_opts(action="exec"))

    def test_attach_is_shell(self):
        runner, _ = self.run_ds(o=self.cli_opts(attach=True))
        self.assertEqual(self.stack_calls(runner)[0][-1], "shell")

    def test_shared_git_lane_resolution(self):
        ident = self.home / "key"
        ident.write_text("PRIVATE\n")
        keeper = FakeKeeper(records={("shared", "blue-gitserver"): 8011})
        runner, _ = self.run_ds(
            ds={"git": "shared", "ssh_identity": str(ident)}, keeper=keeper)
        call = self.stack_calls(runner)[0]
        self.assertEqual(call[call.index("--git-port") + 1], "8011")
        self.assertEqual(call[call.index("--ssh-identity") + 1], str(ident))

    def test_shared_git_lane_failures(self):
        # no ssh_identity at all → config validation
        with self.assertRaises(ValueError):
            config.docker_single_options(self.ds_cfg(git="shared"))
        # identity configured but file missing → dispatch error
        with self.assertRaises(StackError):
            self.run_ds(ds={"git": "shared",
                            "ssh_identity": str(self.home / "nope")},
                        keeper=FakeKeeper(
                            records={("shared", "blue-gitserver"): 8011}))

    def test_context_flag(self):
        runner, _ = self.run_ds(o=self.cli_opts(action="status",
                                                context="colima"))
        call = self.stack_calls(runner)[0]
        self.assertEqual(call[call.index("--context") + 1], "colima")

    def test_ds_action_on_plain_env_refused(self):
        # A non-docker-single env can't take stack actions.
        spec = self.ds_spec("plain")
        spec.agent_config.write_text("agent: {}\n")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.main(["-e", "plain", "smoke"])
        self.assertEqual(rc, 1)
        self.assertIn("docker-single command", err.getvalue())

    def test_doctor_ds_checks(self):
        spec = self.ds_spec()
        spec.voice_config.write_text("device: null\n")
        checks = doctor.ds_static_checks(spec, self.ds_cfg())
        self.assertFalse([c for c in checks if c.status == "fail"],
                         [c.detail for c in checks])
        checks = doctor.ds_static_checks(spec, self.ds_cfg(inner_users="x"))
        self.assertTrue([c for c in checks if c.status == "fail"])
        # stray runtime: docker on the outer config → warn
        cfg = self.ds_cfg()
        cfg["agent"]["secretary"] = {"runtime": "docker"}
        checks = doctor.ds_static_checks(spec, cfg)
        self.assertIn("stray runtime: docker",
                      {c.name for c in checks if c.status == "warn"})


class TestInstaller(TmpHome):
    def setUp(self):
        super().setUp()
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        self.log = self.tmp / "install.log"
        for name in ("uv", "git", "docker", "node", "npm", "pkeeper"):
            p = fake_bin / name
            p.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\nexit 0\n')
            p.chmod(0o755)
        p = mock.patch.dict(os.environ, {"PATH": f"{fake_bin}:/usr/bin:/bin"})
        p.start()
        self.addCleanup(p.stop)
        d = mock.patch.object(installer, "doctor_report")
        self.doctor = d.start()
        self.addCleanup(d.stop)

    def run_install(self, *argv):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            rc = installer.main(list(argv))
        return rc, out.getvalue()

    def test_install_is_idempotent(self):
        rc, out = self.run_install()
        self.assertEqual(rc, 0, out)
        link = self.home / ".local" / "bin" / "bdocker"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.readlink(link)), BDOCKER / "bdocker")
        for env in ("dev", "beta"):
            for f in paths.env_config_files(env):
                self.assertTrue(f.is_file())
        dev_cfg = paths.env_config_files("dev")[0]
        dev_cfg.write_text(dev_cfg.read_text() + "# mine\n")
        rc, out = self.run_install()
        self.assertEqual(rc, 0, out)
        self.assertIn("kept", out)
        self.assertIn("# mine", dev_cfg.read_text())
        self.assertIn("uv sync", self.log.read_text())
        self.assertNotIn("npm ci", self.log.read_text(), "npm only with --web")
        self.assertNotIn("sudo", self.log.read_text())
        # Only bdocker lands in ~/.local/bin.
        self.assertEqual(sorted(p.name for p in link.parent.iterdir()), ["bdocker"])

    def test_web_runs_npm_ci(self):
        rc, _ = self.run_install("--web")
        self.assertEqual(rc, 0)
        self.assertIn("npm ci", self.log.read_text())

    def test_refuses_to_clobber_regular_file(self):
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "bdocker").write_text("mine")
        rc, out = self.run_install()
        self.assertEqual(rc, 1)
        self.assertEqual((bin_dir / "bdocker").read_text(), "mine")

    def test_check_detects_missing_layout(self):
        rc, out = self.run_install("--check")
        self.assertEqual(rc, 1)
        self.assertIn("bdocker missing", out)
        self.run_install()
        rc, out = self.run_install("--check", "--no-web")
        self.assertNotIn("FAIL", out.replace("FAIL blueclient", ""))

    def test_extra_env_and_invalid_names(self):
        rc, _ = self.run_install("--env", "dev_e2e")
        self.assertEqual(rc, 0)
        self.assertTrue(paths.env_config_files("dev_e2e")[0].is_file())
        with redirect_stderr(io.StringIO()):
            self.assertEqual(installer.main(["--env", "dev-abc123"]), 2)

    def test_missing_docker_fails_prereqs(self):
        (self.tmp / "fakebin" / "docker").unlink()
        rc, out = self.run_install("--check")
        self.assertEqual(rc, 1)
        self.assertIn("missing required command: docker", out)


if __name__ == "__main__":
    unittest.main()
