"""Unit tests for the blauncher package — the host window engine
living in scripts/blauncher/blauncherlib/.

Covers flag parsing, the service table (lookup by key/alias/keeper
role), group expansion (env/shared/all + env_services overrides), ops
dispatch order, the tailscale control ops, the docker runtime plumbing
(detect/bring-up/svc_restart mapping) and the window-command builders.

Run: .venv/bin/python -m unittest tests.test_blauncher -v
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "blauncher"))

import blauncherlib as rbd  # noqa: E402


def launcher(**kw):
    """A Launcher with a throwaway environment — hermetic: the
    keeper/config probes are pre-resolved empty so no bsec/pkeeper
    subprocess fires."""
    environ = kw.pop("environ", {"PATH": os.environ["PATH"],
                                 "HOME": tempfile.gettempdir()})
    home = kw.pop("home", tempfile.gettempdir())
    l = rbd.Launcher(environ=environ, home=home)
    l.env_services_done = 1
    l.tg_resolved = "1"
    l.sms_resolved = "1"
    for k, v in kw.items():
        setattr(l, k, v)
    return l


class TestServiceTable(unittest.TestCase):
    def test_lookup_key_alias_role(self):
        l = launcher()
        for tok, key in [
            ("voice", "voice"), ("vo", "voice"), ("voice-server", "voice"),
            ("agent", "agent"), ("dr", "agent"), ("blue-director", "agent"),
            ("sidecar", "sidecar"), ("wk", "sidecar"), ("blue-agent", "sidecar"),
            ("secagent", "secagent"), ("sec", "secagent"),
            ("blue-agent-secretary", "secagent"),
            ("client", "client"), ("web", "client"),
            ("blue-web-client", "client"),
            ("docker", "docker"), ("dk", "docker"),
            ("docker-agents", "docker"),
            ("stt", "stt"), ("stt-server", "stt"),
            ("pkeeper", "pkeeper"), ("pk", "pkeeper"),
            ("port-keeper", "pkeeper"),
            ("gitserver", "gitserver"), ("git", "gitserver"),
            ("blue-gitserver", "gitserver"),
            ("android", "android"), ("and", "android"),
            ("tail", "tail"), ("tailscale", "tail"),
            ("smsclient", "smsclient"), ("sms", "smsclient"),
            ("blue-sms-client", "smsclient"),
            ("telegram", "telegram"), ("tg", "telegram"),
            ("blue-telegram-client", "telegram"),
            # the bdocker-canonical names resolve too
            ("director", "agent"), ("workers", "docker"),
        ]:
            self.assertEqual(l.svc_lookup(tok), key, tok)

    def test_lookup_unknown(self):
        l = launcher()
        self.assertEqual(l.svc_lookup("nosvc"), "")
        self.assertEqual(l.svc_lookup("hud"), "")      # removed service
        self.assertEqual(l.svc_lookup("blue-hud"), "")

    def test_port_and_scope(self):
        l = launcher()
        self.assertEqual(l.svc_port("voice"), "8765")
        self.assertEqual(l.svc_port("smsclient"), "8791")
        self.assertEqual(l.svc_port("docker"), "")
        self.assertEqual(l.svc_port("telegram"), "")
        self.assertEqual(l.svc_scope("sidecar"), "env")
        l.sidecar_mode = "shared"
        self.assertEqual(l.svc_scope("sidecar"), "shared")
        self.assertEqual(l.svc_scope("stt"), "shared")
        self.assertEqual(l.svc_scope("android"), "shared")

    def test_health(self):
        l = launcher()
        self.assertEqual(l.svc_health("pkeeper"), "/healthz")
        self.assertEqual(l.svc_health("docker"), "")


class TestGroupExpansion(unittest.TestCase):
    def test_env_group_private_sidecar(self):
        l = launcher()
        self.assertEqual(
            l.svc_group("env"),
            ["sidecar", "secagent", "agent", "voice", "client",
             "docker", "smsclient", "telegram"])

    def test_env_group_shared_sidecar(self):
        l = launcher(sidecar_mode="shared")
        self.assertEqual(
            l.svc_group("env"),
            ["secagent", "agent", "voice", "client", "docker",
             "smsclient", "telegram"])
        self.assertEqual(
            l.svc_group("shared"),
            ["pkeeper", "stt", "sidecar", "gitserver", "android"])

    def test_tail_joins_env_only_with_ts_port(self):
        l = launcher()
        self.assertNotIn("tail", l.svc_group("env"))
        l.ts_port = "443"
        self.assertIn("tail", l.svc_group("env"))

    def test_expand_tokens(self):
        l = launcher()
        self.assertEqual(l.svc_expand("vo", "dr"), ["voice", "agent"])
        self.assertEqual(
            l.svc_expand("all"),
            l.svc_group("env") + l.svc_group("shared"))
        self.assertEqual(l.svc_expand("env", "pk"),
                         l.svc_group("env") + ["pkeeper"])

    def test_expand_unknown_dies(self):
        l = launcher()
        with self.assertRaises(rbd.LaunchError):
            l.svc_expand("bogus")


class TestEnvServices(unittest.TestCase):
    """env_services — the agent_config.yaml list redefining `env`."""

    def test_resolved_overrides_env_group(self):
        l = launcher()
        l.env_services_resolved = ["agent", "stt", "gitserver"]
        self.assertEqual(l.svc_group("env"), ["agent", "stt", "gitserver"])
        self.assertTrue(l.env_services_has("stt"))
        self.assertFalse(l.env_services_has("voice"))

    def test_empty_falls_back_to_builtin(self):
        l = launcher()
        self.assertEqual(l.svc_group("env"), l.svc_scope_group("env"))

    def test_resolve_tokens(self):
        l = launcher()
        l.env_services_done = 0
        l.out = mock.Mock(return_value="agent stt shared")
        l.env_services_resolve()
        self.assertEqual(
            l.env_services_resolved,
            ["agent", "stt", "pkeeper", "gitserver", "android"])

    def test_resolve_env_selfref_dies(self):
        l = launcher()
        l.env_services_done = 0
        l.out = mock.Mock(return_value="agent env")
        with self.assertRaises(rbd.LaunchError):
            l.env_services_resolve()

    def test_resolve_unknown_dies(self):
        l = launcher()
        l.env_services_done = 0
        l.out = mock.Mock(return_value="nope")
        with self.assertRaises(rbd.LaunchError):
            l.env_services_resolve()


class TestOpsAccumulation(unittest.TestCase):
    def test_keys_vs_groups(self):
        l = launcher()
        l.ops_list_add("KILL", "web,env")
        self.assertEqual(l.ops_kill_keys, ["client"])
        self.assertEqual(l.ops_kill_groups, ["env"])

    def test_dedupe_preserves_order(self):
        l = launcher()
        l.ops_list_add("START", "web,vo")
        l.ops_list_add("START", "vo,dr")
        self.assertEqual(l.ops_start_keys, ["client", "voice", "agent"])

    def test_status_flat_no_gating(self):
        l = launcher()
        l.ops_list_add("STATUS", "web,shared")
        self.assertEqual(l.ops_status, ["client", "shared"])

    def test_unknown_service_dies(self):
        l = launcher()
        with self.assertRaises(rbd.LaunchError):
            l.ops_list_add("KILL", "nope")

    def test_empty_tokens_skipped(self):
        l = launcher()
        l.ops_list_add("KILL", "web,,vo,")
        self.assertEqual(l.ops_kill_keys, ["client", "voice"])


class TestParsePorts(unittest.TestCase):
    def test_assignments(self):
        l = launcher()
        l.parse_ports("web=6177,vo=9765,sms=9791")
        self.assertEqual(l.client_port, 6177)
        self.assertEqual(l.voice_port, 9765)
        self.assertEqual(l.sms_port, 9791)

    def test_alias_and_role(self):
        l = launcher()
        l.parse_ports("blue-director=18766")
        self.assertEqual(l.agent_port, 18766)

    def test_errors(self):
        with self.assertRaises(rbd.LaunchError):
            launcher().parse_ports("zz=100")
        with self.assertRaises(rbd.LaunchError):
            launcher().parse_ports("vo=99999")
        with self.assertRaises(rbd.LaunchError):
            launcher().parse_ports("vo=abc")
        with self.assertRaises(rbd.LaunchError):
            launcher().parse_ports("vo")
        with self.assertRaises(rbd.LaunchError):
            launcher().parse_ports("dk=9999")   # docker has no port
        with self.assertRaises(rbd.LaunchError):
            launcher().parse_ports("tg=9999")   # telegram is portless


class TestValidateOptions(unittest.TestCase):
    def test_env_session(self):
        l = launcher()
        l.env = "beta"
        l.home_dir = tempfile.gettempdir()
        l.validate_options()
        self.assertEqual(l.session, "bluebutton-beta")

    def test_e2e_alias(self):
        l = launcher()
        l.env = "e2e"
        l.home_dir = tempfile.gettempdir()
        l.validate_options()
        self.assertEqual(l.env, "dev_e2e")
        self.assertEqual(l.session, "bluebutton-dev_e2e")

    def test_invalid_env(self):
        l = launcher(env="bad env!", home_dir=tempfile.gettempdir())
        with self.assertRaises(rbd.LaunchError):
            l.validate_options()

    def test_attach_exclusive(self):
        l = launcher(attach="", home_dir=tempfile.gettempdir())
        l.ops_list_add("KILL", "web")
        with self.assertRaises(rbd.LaunchError):
            l.validate_options()
        # -x SVC is just as exclusive as the bare flag.
        l = launcher(attach="android", home_dir=tempfile.gettempdir())
        l.ops_list_add("KILL", "web")
        with self.assertRaises(rbd.LaunchError):
            l.validate_options()

    def test_bad_port(self):
        l = launcher(ts_port="notaport", home_dir=tempfile.gettempdir())
        with self.assertRaises(rbd.LaunchError):
            l.validate_options()

    def test_bad_supervisor_and_sidecar(self):
        with self.assertRaises(rbd.LaunchError):
            launcher(supervisor="bogus",
                     home_dir=tempfile.gettempdir()).validate_options()
        with self.assertRaises(rbd.LaunchError):
            launcher(sidecar_mode="bogus",
                     home_dir=tempfile.gettempdir()).validate_options()

    def test_supervisor_exports_backend(self):
        l = launcher(supervisor="daemon", home_dir=tempfile.gettempdir())
        l.validate_options()
        self.assertEqual(l.environ["SCREEN_STACK_BACKEND"], "daemon")

    def test_no_voice_stt_stays(self):
        """RUN_STT stands on its own — disabling the voice satellite
        no longer turns the shared STT off."""
        with mock.patch("platform.system", return_value="Darwin"):
            l = launcher(run_voice=0, home_dir=tempfile.gettempdir())
            l.validate_options()
        self.assertEqual(l.run_stt, 1)


class TestCliParse(unittest.TestCase):
    """The Typer layer + apply_options = bash parse_args."""

    def parse(self, argv):
        argv, slists, bare = rbd._preparse_status(list(argv))
        argv, attach = rbd._preparse_attach(list(argv))
        opts = rbd.app(args=argv, standalone_mode=False,
                       prog_name="blauncher")
        opts.attach = attach
        l = launcher()
        rbd.apply_options(l, opts, slists, bare)
        return l

    def test_ops_lists(self):
        l = self.parse(["-k", "web,vo", "-s", "sms", "-r", "env"])
        self.assertEqual(l.ops_kill_keys, ["client", "voice"])
        self.assertEqual(l.ops_start_keys, ["smsclient"])
        self.assertEqual(l.ops_restart_groups, ["env"])
        self.assertTrue(l.ops_any())

    def test_repeated_flags_accumulate(self):
        l = self.parse(["-s", "web", "-s", "vo"])
        self.assertEqual(l.ops_start_keys, ["client", "voice"])

    def test_stop_alias(self):
        l = self.parse(["--stop", "web"])
        self.assertEqual(l.ops_kill_keys, ["client"])

    def test_status_optional_value(self):
        l = self.parse(["-S", "web,vo"])
        self.assertEqual(l.ops_status, ["client", "voice"])
        l = self.parse(["-S"])
        self.assertEqual(l.status_implicit_all, 1)
        l = self.parse(["-S", "-k", "web"])
        self.assertEqual(l.status_implicit_all, 1)
        self.assertEqual(l.ops_kill_keys, ["client"])

    def test_browser_attach_flags(self):
        l = self.parse(["-br"])
        self.assertEqual(l.open_browser_flag, 1)
        l = self.parse(["-x"])
        self.assertEqual(l.attach, "")

    def test_attach_optional_value(self):
        l = self.parse(["-x"])
        self.assertEqual(l.attach, "")
        l = self.parse(["-x", "and"])
        self.assertEqual(l.attach, "android")
        l = self.parse(["--attach", "wk"])
        self.assertEqual(l.attach, "sidecar")
        # A flag-looking next argv isn't consumed as the token.
        l = self.parse(["-x", "-br"])
        self.assertEqual(l.attach, "")
        self.assertEqual(l.open_browser_flag, 1)
        with self.assertRaises(rbd.LaunchError):
            self.parse(["-x", "nosvc"])

    def test_environment_alias_and_docker_noop(self):
        l = self.parse(["--environment", "beta", "--docker"])
        self.assertEqual(l.env, "beta")

    def test_preview_flag(self):
        l = self.parse(["--preview"])
        self.assertEqual(l.client_web, "preview")

    def test_web_server_flag(self):
        l = self.parse(["--web-server", "caddy"])
        self.assertEqual(l.client_web, "caddy")
        # --preview is shorthand for --web-server preview.
        l = self.parse(["--web-server", "preview", "--preview"])
        self.assertEqual(l.client_web, "preview")
        with self.assertRaises(rbd.LaunchError):
            self.parse(["--web-server", "caddy", "--preview"])
        l = self.parse(["--web-server", "nginx"])
        l.home_dir = tempfile.gettempdir()
        with self.assertRaises(rbd.LaunchError):
            l.validate_options()

    def test_value_flags(self):
        l = self.parse(["-p", "vo=1111", "--sidecar", "shared",
                        "--ts-port", "443", "--single-user",
                        "--stt-reuse-only", "--no-seed-grants",
                        "--kill-window", "--pkeeper-reinstall",
                        "--reload", "--echo", "--supervisor", "daemon",
                        "--home", tempfile.gettempdir()])
        self.assertEqual(l.voice_port, 1111)
        self.assertEqual(l.sidecar_mode, "shared")
        self.assertEqual(l.ts_port, "443")
        self.assertEqual(l.single_user, 1)
        self.assertEqual(l.stt_reuse_only, 1)
        self.assertEqual(l.seed_grants_flag, 0)
        self.assertEqual(l.kill_window, 1)
        self.assertEqual(l.pk_reinstall, 1)
        self.assertEqual(l.reload, 1)
        self.assertEqual(l.echo, 1)
        self.assertEqual(l.supervisor, "daemon")
        self.assertTrue(l.home_explicit)

    def test_main_exit_codes(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(rbd.main(["--bogus"]), 1)
            self.assertEqual(rbd.main(["--bogus", "-v"]), 1)
            self.assertEqual(rbd.main(["-k", "nosvc"]), 1)
            self.assertEqual(rbd.main(["-x", "-k", "web"]), 1)
            self.assertEqual(rbd.main(["-x", "web", "-k", "vo"]), 1)
            self.assertEqual(rbd.main(["-x", "nosvc"]), 1)
            self.assertEqual(rbd.main(["--status=web"]), 1)
            self.assertEqual(rbd.main(["posarg"]), 1)
            self.assertEqual(rbd.main(["-e"]), 1)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(rbd.main(["-v"]), 0)
            self.assertEqual(rbd.main(["-v", "--bogus"]), 0)
            self.assertEqual(rbd.main(["-ls"]), 0)


class RecordingLauncher(rbd.Launcher):
    """Records service ops instead of running them."""

    def __post_init__(self):
        super().__post_init__()
        self.calls = []
        self.env_state = "down"
        self.env_services_done = 1
        self.tg_resolved = "1"
        self.sms_resolved = "1"
        self.ports_dir = tempfile.mkdtemp()

    def svc_start(self, key, cmd_override=""):
        self.calls.append(("start", key))
        return 0

    def svc_stop(self, key):
        self.calls.append(("stop", key))
        return 0

    def svc_restart(self, key):
        self.calls.append(("restart", key))
        return 0

    def svc_build(self, key):
        self.calls.append(("build", key))
        return 0

    def svc_env_state(self, key):
        return self.env_state


class TestDispatchOrder(unittest.TestCase):
    def launch(self, **kw):
        l = RecordingLauncher(environ={"PATH": os.environ["PATH"],
                                       "HOME": tempfile.gettempdir()})
        for k, v in kw.items():
            setattr(l, k, v)
        l.calls = []
        return l

    def test_kill_all_env_runs_stack_teardown_once(self):
        l = self.launch()
        stopped = []
        l.stop_stack = lambda: stopped.append("stack") or 0
        l.ops_kill = l.svc_group("env")
        self.assertEqual(l.run_kill_ops(), 0)
        self.assertEqual(stopped, ["stack"])
        # every env-scope service (docker included) is covered by the
        # whole-session teardown — nothing runs individually
        self.assertEqual(l.calls, [])

    def test_kill_partial_runs_in_table_order(self):
        l = self.launch()
        l.ops_kill = ["client", "pkeeper", "voice"]
        l.ops_kill_keys = list(l.ops_kill)
        l.run_kill_ops()
        self.assertEqual(l.calls,
                         [("stop", "pkeeper"), ("stop", "voice"),
                          ("stop", "client")])

    def test_kill_shared_needs_explicit_or_shared_group(self):
        """A shared member in the kill list alone doesn't stop — it
        must arrive via a name, the shared group, or all."""
        l = self.launch()
        l.ops_kill = ["pkeeper"]
        l.run_kill_ops()
        self.assertEqual(l.calls, [])
        l = self.launch()
        l.ops_kill = ["pkeeper"]
        l.ops_kill_groups = ["env"]
        l.run_kill_ops()
        self.assertEqual(l.calls, [])
        l = self.launch()
        l.ops_kill = ["pkeeper"]
        l.ops_kill_groups = ["shared"]
        l.run_kill_ops()
        self.assertEqual(l.calls, [("stop", "pkeeper")])

    def test_kill_env_skips_shared_members(self):
        """env_services's shared members ride UP only — `env` teardown
        stays shared-safe unless named/shared/all was asked."""
        l = self.launch()
        l.env_services_resolved = ["agent", "stt"]
        l.ops_kill = ["agent", "stt"]
        l.ops_kill_keys = ["agent"]   # stt arrived via the env token
        stopped = []
        l.stop_stack = lambda: stopped.append("stack") or 0
        l.run_kill_ops()
        # every resolved member IS in ops_kill → all_env teardown; the
        # env members are covered by it and shared stt is never stopped.
        self.assertEqual(stopped, ["stack"])
        self.assertEqual(l.calls, [])

        l = self.launch()
        l.stop_stack = lambda: 0
        l.env_services_resolved = ["agent", "stt"]
        l.ops_kill = ["stt"]
        l.ops_kill_groups = ["env"]     # via -k env with a partial set
        l.run_kill_ops()
        self.assertEqual(l.calls, [])   # shared member doesn't stop

        l = self.launch()
        l.stop_stack = lambda: 0
        l.env_services_resolved = ["agent", "stt"]
        l.ops_kill = ["stt"]
        l.ops_kill_keys = ["stt"]       # explicit -k stt does stop it
        l.run_kill_ops()
        self.assertEqual(l.calls, [("stop", "stt")])

    def test_restart_group_gating(self):
        """Group-derived members restart only when participating."""
        l = self.launch(env_state="down")
        l.ops_restart = ["pkeeper", "smsclient", "voice", "docker"]
        l.ops_restart_keys = ["voice"]   # only voice was explicit
        l.run_restart_ops()
        # pkeeper: shared always participates; voice: explicit;
        # smsclient: opt-in, unconfigured and down → skipped; docker:
        # build column → skipped when down.
        self.assertEqual(l.calls,
                         [("restart", "pkeeper"), ("restart", "voice")])

    def test_restart_env_leaves_shared_alone(self):
        """`-r env` doesn't bounce shared members even when env_services
        declared them."""
        l = self.launch()
        l.env_services_resolved = ["agent", "stt"]
        l.ops_restart = ["agent", "stt"]
        l.ops_restart_groups = ["env"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [("restart", "agent")])

        l = self.launch()
        l.env_services_resolved = ["agent", "stt"]
        l.ops_restart = ["stt"]
        l.ops_restart_groups = ["env", "shared"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [("restart", "stt")])

    def test_restart_participating(self):
        l = self.launch(env_state="shell")  # a stopped service still participates
        l.ops_restart = ["smsclient"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [("restart", "smsclient")])

    def test_restart_telegram_needs_token(self):
        l = self.launch(env_state="down")
        l.ops_restart = ["telegram"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [])    # tokenless env: not participating
        l = self.launch(env_state="down")
        l.tg_token = "tok"
        l.ops_restart = ["telegram"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [("restart", "telegram")])

    def test_restart_smsclient_needs_config(self):
        l = self.launch(env_state="down")
        l.ops_restart = ["smsclient"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [])    # no <env>.sms-client.yaml
        l = self.launch(env_state="down")
        cfg = tempfile.mktemp()
        Path(cfg).write_text("x")
        l.sms_config = cfg
        l.ops_restart = ["smsclient"]
        l.run_restart_ops()
        self.assertEqual(l.calls, [("restart", "smsclient")])

    def test_start_build_in_table_order(self):
        l = self.launch()
        l.ops_start = ["client", "voice"]
        l.ops_build = ["client"]
        l.run_start_build_ops()
        self.assertEqual(l.calls,
                         [("start", "voice"), ("build", "client"),
                          ("start", "client")])

    def test_phase_order(self):
        """run_ops: kills → restarts → builds/starts."""
        l = self.launch()
        l.require_commands = lambda wants: None
        l.ops_prereqs = lambda wants: None
        l.ops_kill_keys = ["voice"]
        l.ops_restart_keys = ["voice"]
        l.ops_start_keys = ["client"]
        l.run_ops()
        self.assertEqual(l.calls,
                         [("stop", "voice"), ("restart", "voice"),
                          ("start", "client")])

    def test_run_ops_sets_no_secagent(self):
        l = self.launch()
        l.require_commands = lambda wants: None
        l.ops_prereqs = lambda wants: None
        l.ops_start_keys = ["client"]
        l.run_ops()
        self.assertEqual(l.no_secagent, 1)
        l2 = self.launch()
        l2.require_commands = lambda wants: None
        l2.ops_prereqs = lambda wants: None
        l2.ops_start_keys = ["secagent"]
        l2.run_ops()
        self.assertEqual(l2.no_secagent, 0)

    def test_tail_only_op_skips_prereqs(self):
        """A tail-only op is pure tailscaled control — no keeper/docker
        prereqs apply."""
        l = launcher()
        called = []
        l.require_commands = lambda w: called.append("rc")
        l.ops_prereqs = lambda w: called.append("pr")
        l.svc_tail_op = lambda op: called.append(op) or 0
        l.ops_kill_keys = ["tail"]
        l.run_ops()
        self.assertEqual(called, ["stop"])
        l = launcher()
        called = []
        l.require_commands = lambda w: called.append("rc")
        l.ops_prereqs = lambda w: called.append("pr")
        l.svc_tail_op = lambda op: called.append(op) or 0
        l.ops_kill_keys = ["tail", "vo"]
        l.run_ops()
        # voice's svc_stop is real here — a down window records nothing;
        # only the tail op appends.
        self.assertEqual(called, ["rc", "pr", "stop"])


class TestPortsFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.l = launcher()
        self.l.ports_dir = self.tmp
        self.l.session = "bluebutton-test"

    def test_set_get_del(self):
        self.l.ports_file_set("voice", 8765)
        self.l.ports_file_set("agent", 8766)
        self.assertEqual(self.l.ports_file_get("voice"), "8765")
        self.assertEqual(self.l.ports_file_ports(), ["8765", "8766"])
        self.l.ports_file_set("voice", 9000)  # upsert
        self.assertEqual(self.l.ports_file_get("voice"), "9000")
        self.assertEqual(self.l.ports_file_ports(), ["8766", "9000"])
        self.l.ports_file_del("agent")
        self.assertEqual(self.l.ports_file_ports(), ["9000"])

    def test_legacy_bare_ports(self):
        Path(self.l.env_ports_file()).write_text("8765\n5177\n")
        self.assertEqual(self.l.ports_file_get("voice"), "")
        self.assertEqual(sorted(self.l.ports_file_svcs()),
                         ["client", "voice"])

    def test_missing_file(self):
        self.assertEqual(self.l.ports_file_get("voice"), "")
        self.assertEqual(self.l.ports_file_ports(), [])


class TestHelpers(unittest.TestCase):
    def test_svc_title_and_stems(self):
        l = launcher()
        self.assertEqual(l.svc_title("voice"), "voice")
        l.env = "dev"
        self.assertEqual(l.svc_title("voice"), "voice:dev")
        self.assertTrue(
            l.win_marker("bluebutton-dev", "/tmp/ports", "voice:dev")
            .endswith("/bluebutton-dev-voice_dev.pgid"))
        self.assertTrue(
            l.win_hist("bluebutton-dev", "/tmp/ports", "voice:dev")
            .endswith("/bluebutton-dev-voice_dev.hist"))

    def test_restart_cmd_port(self):
        self.assertEqual(rbd.Launcher.restart_cmd_port(
            "a --port 1 b --port 2 c"), "2")
        self.assertEqual(rbd.Launcher.restart_cmd_port(
            "--port=8765 uv run"), "8765")
        self.assertEqual(rbd.Launcher.restart_cmd_port("no ports"), "")
        # The caddy client window carries no --port flag.
        self.assertEqual(rbd.Launcher.restart_cmd_port(
            "cd /x/blueclient && BLUE_WEB_CLIENT_PORT=5177 "
            "caddy run --config /x/docker/release/Caddyfile"), "5177")

    def test_pk_id_env(self):
        l = launcher()
        self.assertEqual(l.pk_id_env("blue-director", "dev", ""), "")
        self.assertEqual(
            l.pk_id_env("blue-director", "dev", "KEY"),
            "PKEEPER_IDENTITY='blue-director/dev/blue-director' "
            "PKEEPER_IDENTITY_KEY='KEY' "
            "PKEEPER_SERVER_URL='http://127.0.0.1:3000' ")

    def test_shell_map_text(self):
        l = launcher()
        l.ports_dir = tempfile.mkdtemp()
        l.session = "bluebutton-x"
        l.ports_file_set("voice", 8765)
        l.docker_users = "jd sec"
        l.docker_secagent = "sec"
        self.assertEqual(l.shell_map_text(), "0=shell voice:8765 docker-jd")

    def test_svc_docker_container(self):
        l = launcher()
        self.assertEqual(l.svc_docker_container("agent"), "")
        l.docker_director = "1"
        l.docker_secagent = "sec"
        l.docker_telegram = "1"
        l.docker_sms = "1"
        l.denv = "dev"
        self.assertEqual(l.svc_docker_container("agent"),
                         "blue-director-dev")
        self.assertEqual(l.svc_docker_container("secagent"),
                         "blue-secagent-dev")
        self.assertEqual(l.svc_docker_container("telegram"),
                         "blue-telegram-dev")
        self.assertEqual(l.svc_docker_container("smsclient"),
                         "blue-sms-dev")

    def test_early_meta(self):
        self.assertEqual(rbd._early_meta(["-v", "--bogus"]), "version")
        self.assertEqual(rbd._early_meta(["--bogus", "-v"]), "")
        self.assertEqual(rbd._early_meta(["-e", "-v"]), "")  # -v is a value
        self.assertEqual(rbd._early_meta(["-e", "dev", "-v"]), "version")
        self.assertEqual(rbd._early_meta(["-h"]), "help")
        self.assertEqual(rbd._early_meta(["-ls"]), "list")

    def test_preparse_status(self):
        rest, lists, bare = rbd._preparse_status(["-S", "web", "-k", "vo"])
        self.assertEqual((rest, lists, bare), (["-k", "vo"], ["web"], False))
        rest, lists, bare = rbd._preparse_status(["-k", "vo", "-S"])
        self.assertEqual((rest, lists, bare), (["-k", "vo"], [], True))
        rest, lists, bare = rbd._preparse_status(["-S", "-k", "vo"])
        self.assertEqual((rest, lists, bare), (["-k", "vo"], [], True))

    def test_preparse_attach(self):
        rest, attach = rbd._preparse_attach(["-x"])
        self.assertEqual((rest, attach), ([], ""))
        rest, attach = rbd._preparse_attach(["-x", "and", "-e", "dev"])
        self.assertEqual((rest, attach), (["-e", "dev"], "and"))
        rest, attach = rbd._preparse_attach(["-x", "-k", "web"])
        self.assertEqual((rest, attach), (["-k", "web"], ""))
        rest, attach = rbd._preparse_attach(["-e", "dev"])
        self.assertEqual((rest, attach), (["-e", "dev"], None))


class TestStatusBsecReport(unittest.TestCase):
    """-S and/git — the bsec reports were swallowed by capture=True."""

    def echo_run(self, l, stdout):
        proc = mock.Mock(returncode=0, stdout=stdout, stderr="")
        calls = []

        def fake_run(argv, capture=False, env_extra=None, cwd=None):
            calls.append(list(argv))
            return proc

        l.run = fake_run
        return calls

    def test_android_report_echoed(self):
        l = launcher()
        calls = self.echo_run(l, "supervisor: running (pid 7)\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(l.svc_status("android"), 0)
        self.assertEqual(calls, [[l.bsec, "android", "status"]])
        self.assertIn("supervisor: running (pid 7)", out.getvalue())

    def test_gitserver_report_echoed(self):
        l = launcher()
        calls = self.echo_run(l, "reachability: ok — sshd answers\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(l.svc_status("gitserver"), 0)
        self.assertEqual(calls, [[l.bsec, "gitserver", "status"]])
        self.assertIn("reachability: ok", out.getvalue())

    def test_implicit_all_reports_shared_infra(self):
        """Bare -S now lists android + gitserver — report-only."""
        l = launcher()
        l.status_implicit_all = 1
        seen = []
        l.svc_status = lambda key, expected=1: \
            seen.append((key, expected)) or 0
        l.ss_out = lambda *a: ""
        dead = mock.Mock(returncode=1)
        l.ss = lambda *a, **k: dead
        l.ts_serve_status = lambda: 0
        with redirect_stdout(io.StringIO()):
            self.assertEqual(l.run_status(), 0)
        exp = dict(seen)
        self.assertIn("android", exp)
        self.assertIn("gitserver", exp)
        self.assertEqual(exp["android"], 0)
        self.assertEqual(exp["gitserver"], 0)


class TestDockerSingleGuard(unittest.TestCase):
    """agent.env_mode: docker-single — the host launcher refuses; the
    env's lifecycle is bdocker's fat container."""

    def fake_probes(self, l, env_mode=""):
        proc = mock.Mock(returncode=1, stdout="", stderr="")

        def fake_run(argv, capture=False, env_extra=None, cwd=None):
            return proc

        def fake_out(argv, env_extra=None):
            return env_mode if "env-mode" in argv else ""

        l.run = fake_run
        l.out = fake_out

    def test_docker_single_env_refused(self):
        l = launcher(env="dse")
        self.fake_probes(l, "docker-single")
        with self.assertRaises(rbd.LaunchError) as ctx:
            l.docker_detect()
        self.assertIn("docker-single", str(ctx.exception))
        self.assertIn("bdocker -e dse", str(ctx.exception))

    def test_auto_env_proceeds(self):
        l = launcher(env="dev")
        self.fake_probes(l, "")
        l.docker_detect()
        self.assertEqual(l.docker_users, "")
        self.assertEqual(l.docker_secagent, "")
        self.assertEqual(l.docker_director, "")


class TestAttachService(unittest.TestCase):
    """-x SVC — window preselect on screen, log follow elsewhere."""

    def exec_capture(self, l, key):
        with mock.patch("blauncherlib.launch.os.execvpe") as ex:
            l.attach_service(key)
        ex.assert_called_once()
        return ex.call_args[0]

    def test_screen_window_preselect(self):
        l = launcher(env="dev", session="bluebutton-dev")
        answers = {"session_kind": "screen",
                   "session_ref": "42.bluebutton-dev"}
        l.ss_out = lambda *a: answers.get(a[0], "")
        argv = self.exec_capture(l, "voice")
        self.assertEqual(
            argv,
            ("screen",
             ["screen", "-x", "42.bluebutton-dev", "-p", "voice:dev"],
             dict(l.environ)))

    def test_shared_sessions(self):
        l = launcher()
        answers = {"session_kind": "screen", "session_ref": "7.blue-stt"}
        l.ss_out = lambda *a: answers.get(a[0], "")
        argv = self.exec_capture(l, "stt")
        self.assertEqual(
            argv, ("screen",
                   ["screen", "-x", "7.blue-stt", "-p", "stt"],
                   dict(l.environ)))

        l = launcher(sidecar_mode="shared")
        answers = {"session_kind": "screen",
                   "session_ref": "9.blue-agent"}
        l.ss_out = lambda *a: answers.get(a[0], "")
        argv = self.exec_capture(l, "sidecar")
        self.assertEqual(
            argv, ("screen",
                   ["screen", "-x", "9.blue-agent", "-p", "serve"],
                   dict(l.environ)))

    def test_daemon_window_tails_log(self):
        l = launcher(env="dev", session="bluebutton-dev")
        logdir = tempfile.mkdtemp()
        l.screen_stack_log_dir = logdir
        logf = Path(logdir) / "bluebutton-dev-voice.log"
        logf.write_text("x")
        answers = {"session_kind": "daemon",
                   "daemon_logfile": str(logf)}
        l.ss_out = lambda *a: answers.get(a[0], "")
        argv = self.exec_capture(l, "voice")
        self.assertEqual(
            argv, ("tail", ["tail", "-f", str(logf)], dict(l.environ)))

    def test_daemon_window_no_log(self):
        l = launcher(env="dev", session="bluebutton-dev")
        answers = {"session_kind": "daemon",
                   "daemon_logfile": "/no/such.log"}
        l.ss_out = lambda *a: answers.get(a[0], "")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(l.attach_service("voice"), 1)
        self.assertIn("no log", err.getvalue())

    def test_android_tails_supervisor_log(self):
        home = tempfile.mkdtemp()
        l = launcher(home=home)
        log = Path(home) / ".config/blue-director/android-reverse.log"
        log.parent.mkdir(parents=True)
        log.write_text("x")
        argv = self.exec_capture(l, "android")
        self.assertEqual(
            argv, ("tail", ["tail", "-f", str(log)], dict(l.environ)))

    def test_android_missing_log(self):
        l = launcher(home=tempfile.mkdtemp())
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(l.attach_service("android"), 1)
        self.assertIn("android-reverse.log", err.getvalue())

    def test_docker_container_logs(self):
        l = launcher(env="dev", session="bluebutton-dev", denv="dev")
        l.docker_secagent = "sec"
        l.docker_container_exists = lambda c: True
        argv = self.exec_capture(l, "secagent")
        self.assertEqual(
            argv, ("docker",
                   ["docker", "logs", "-f", "blue-secagent-dev"],
                   dict(l.environ)))

    def test_gitserver_container_logs(self):
        l = launcher()
        l.docker_container_exists = lambda c: True
        argv = self.exec_capture(l, "gitserver")
        self.assertEqual(
            argv, ("docker",
                   ["docker", "logs", "-f", "blue-gitserver"],
                   dict(l.environ)))

    def test_gitserver_no_container(self):
        l = launcher()
        l.docker_container_exists = lambda c: False
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(l.attach_service("gitserver"), 1)
        self.assertIn("blue-gitserver", err.getvalue())

    def test_no_follow_target(self):
        l = launcher()
        for key in ("tail", "docker"):
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(l.attach_service(key), 1)
            self.assertIn("no window or log", err.getvalue())

    def test_no_session(self):
        l = launcher(env="dev", session="bluebutton-dev")
        l.ss_out = lambda *a: ""
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(l.attach_service("voice"), 1)
        self.assertIn("bluebutton-dev", err.getvalue())


class TestAttachSession(unittest.TestCase):
    """Bare -x — daemon backend tails the session's logs."""

    def test_daemon_tails_session_logs(self):
        l = launcher(session="bluebutton-dev")
        logdir = tempfile.mkdtemp()
        l.screen_stack_log_dir = logdir
        (Path(logdir) / "bluebutton-dev-voice.log").write_text("x")
        (Path(logdir) / "bluebutton-dev-agent.log").write_text("x")
        l._screen_ref = lambda s: ""
        ok = mock.Mock(returncode=0)
        l.ss = lambda *a, **k: ok
        with mock.patch("blauncherlib.launch.os.execvpe") as ex:
            l.attach_session()
        ex.assert_called_once()
        argv = ex.call_args[0][1]
        self.assertEqual(argv[:2], ["tail", "-f"])
        self.assertEqual(len(argv), 4)
        self.assertTrue(all(p.endswith(".log") for p in argv[2:]))

    def test_daemon_no_logs_prints_hint(self):
        l = launcher(session="bluebutton-dev")
        l.screen_stack_log_dir = tempfile.mkdtemp()
        l._screen_ref = lambda s: ""
        ok = mock.Mock(returncode=0, stdout="hint\n")
        l.ss = lambda *a, **k: ok
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(l.attach_session(), 1)
        self.assertIn("hint", err.getvalue())

    def test_no_session(self):
        l = launcher(session="bluebutton-dev")
        l._screen_ref = lambda s: ""
        dead = mock.Mock(returncode=1)
        l.ss = lambda *a, **k: dead
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(l.attach_session(), 1)
        self.assertIn("no 'bluebutton-dev' session", err.getvalue())


class TestTailscale(unittest.TestCase):
    """The `tail` control service — mount spec building and the
    publish/unpublish/status ops."""

    def serve_status_text(self):
        return """https://box.ts.net:443 (tailnet only)
|-- / proxy http://127.0.0.1:5177
|-- /agent proxy http://127.0.0.1:8766
https://box.ts.net:8443 (tailnet only)
|-- /other proxy http://127.0.0.1:9999
"""

    def test_serve_mounts_parses_our_block(self):
        l = launcher(ts_port="443")
        proc = mock.Mock(returncode=0, stdout=self.serve_status_text())
        l.run = mock.Mock(return_value=proc)
        self.assertEqual(
            l.ts_serve_mounts("ts"),
            [("/", "5177"), ("/agent", "8766")])

    def test_serve_mounts_other_port(self):
        l = launcher(ts_port="8443")
        proc = mock.Mock(returncode=0, stdout=self.serve_status_text())
        l.run = mock.Mock(return_value=proc)
        self.assertEqual(l.ts_serve_mounts("ts"), [("/other", "9999")])

    def test_url_prefers_live_config(self):
        l = launcher(ts_port="443")
        proc = mock.Mock(returncode=0, stdout=self.serve_status_text())
        l.run = mock.Mock(return_value=proc)
        self.assertEqual(l.ts_url("ts"), "https://box.ts.net:443")

    def test_url_fallbacks(self):
        l = launcher(ts_port="999")
        proc = mock.Mock(returncode=0, stdout="")
        l.run = mock.Mock(return_value=proc)
        l.environ["TAILNET_NAME"] = "box.ts.net"
        self.assertEqual(l.ts_url("ts"), "https://box.ts.net:999")
        del l.environ["TAILNET_NAME"]
        self.assertEqual(l.ts_url("ts"), "https://<machine>.ts.net:999")

    def test_ops_without_ts_port_are_noops(self):
        l = launcher()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(l.svc_tail_op("start"), 0)
            self.assertEqual(l.svc_tail_op("stop"), 0)
            self.assertEqual(l.svc_tail_op("restart"), 0)
        self.assertIn("nothing to publish", out.getvalue())

    def test_apply_publishes_mounts(self):
        """serve --bg calls go out for each RUN_* service with a live
        backend; skipped mounts warn."""
        l = launcher(ts_port="8443", environ={
            "PATH": os.environ["PATH"], "HOME": tempfile.gettempdir()})
        calls = []
        l.ts_cli = lambda: "ts"
        l.ts_run = lambda *a: calls.append(a) or 0
        l.ts_url = lambda ts: "https://box.ts.net:8443"
        # client + agent run; voice doesn't run and its port is dead —
        # it falls into the skipped list.
        l.run_client = l.run_agent = 1
        l.run_voice = 0
        dead = mock.Mock(returncode=1)
        l.ss = lambda *a, **k: dead
        l.ts_log = tempfile.mktemp()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(l.ts_serve_apply(), 0)
        serve_calls = [c for c in calls if c[1] == "serve"]
        self.assertEqual(len(serve_calls), 2)
        self.assertIn("published on https://box.ts.net:8443",
                      out.getvalue())
        self.assertIn("skipped", l.ts_warn)

    def test_apply_fails_loud(self):
        l = launcher(ts_port="8443", environ={
            "PATH": os.environ["PATH"], "HOME": tempfile.gettempdir()})
        l.ts_cli = lambda: "ts"
        seq = iter([0, 1])          # status ok, serve fails
        l.ts_run = lambda *a: next(seq, 0)
        l.ts_url = lambda ts: "https://box.ts.net:8443"
        ok = mock.Mock(returncode=0)
        l.ss = lambda *a, **k: ok
        l.ts_log = tempfile.mktemp()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(l.ts_serve_apply(), 1)
        self.assertIn("mount(s) failed", l.ts_warn)

    def test_status_summary(self):
        l = launcher(ts_port="443")
        l.ts_cli = lambda: "ts"
        proc = mock.Mock(returncode=0, stdout=self.serve_status_text())
        l.run = mock.Mock(return_value=proc)
        ok = mock.Mock(returncode=0)   # backends answer
        l.ss = lambda *a, **k: ok
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(l.ts_serve_status(), 0)
        self.assertIn("published (/ /agent)", out.getvalue())


class TestWebAllowHosts(unittest.TestCase):
    """web_allow_hosts — the client window's Host allow-list: the
    operator's BLUE_WEB_CLIENT_ALLOW_HOST plus the tailnet hostname
    derived live from tailscaled when --ts-port publishes the env."""

    SERVE = """https://box.ts.net:443 (tailnet only)
|-- / proxy http://127.0.0.1:5177
|-- /agent proxy http://127.0.0.1:8766
https://box.ts.net:8443 (tailnet only)
|-- /other proxy http://127.0.0.1:9999
"""
    STATUS_JSON = '{"Self": {"DNSName": "box.ts.net."}}'

    def ts_launcher(self, serve_rc=0, serve_out="", status_out="", **kw):
        l = launcher(**kw)
        l.ts_cli = lambda: "ts"

        def fake_run(argv, capture=False, env_extra=None, cwd=None):
            argv = [str(a) for a in argv]
            if argv[1:] == ["serve", "status"]:
                return mock.Mock(returncode=serve_rc, stdout=serve_out)
            if argv[1:] == ["status", "--json"]:
                return mock.Mock(returncode=0, stdout=status_out)
            return mock.Mock(returncode=1, stdout="")

        l.run = mock.Mock(side_effect=fake_run)
        return l

    def test_serve_host_parses_bound_block(self):
        l = self.ts_launcher(serve_out=self.SERVE, ts_port="8443")
        self.assertEqual(l.ts_serve_host("ts"), "box.ts.net")

    def test_host_from_serve_status(self):
        l = self.ts_launcher(serve_out=self.SERVE, ts_port="443")
        self.assertEqual(l.ts_client_host(), "box.ts.net")
        self.assertEqual(l.web_allow_hosts(), "box.ts.net")
        self.assertIn("BLUE_WEB_CLIENT_ALLOW_HOST='box.ts.net'",
                      l.web_client_env())

    def test_operator_list_preserved_and_merged(self):
        l = self.ts_launcher(serve_out=self.SERVE, ts_port="443",
                             environ={"PATH": os.environ["PATH"],
                                      "HOME": tempfile.gettempdir(),
                                      "BLUE_WEB_CLIENT_ALLOW_HOST":
                                          "extra.example.com"})
        self.assertEqual(l.web_allow_hosts(),
                         "extra.example.com,box.ts.net")
        # Already listed → not appended twice.
        l.environ["BLUE_WEB_CLIENT_ALLOW_HOST"] = "box.ts.net"
        self.assertEqual(l.web_allow_hosts(), "box.ts.net")

    def test_fallback_to_self_dnsname(self):
        """Serve-status unavailable/empty (mounts not applied on a
        first boot) → the machine's own MagicDNS name."""
        l = self.ts_launcher(serve_rc=1, status_out=self.STATUS_JSON,
                             ts_port="443")
        self.assertEqual(l.ts_client_host(), "box.ts.net")
        self.assertEqual(l.web_allow_hosts(), "box.ts.net")
        # A matching block on another port falls through to the same
        # fallback.
        l = self.ts_launcher(serve_out=self.SERVE,
                             status_out=self.STATUS_JSON, ts_port="9999")
        self.assertEqual(l.ts_client_host(), "box.ts.net")

    def test_no_ts_port_keeps_operator_env(self):
        l = launcher(environ={"PATH": os.environ["PATH"],
                              "HOME": tempfile.gettempdir(),
                              "BLUE_WEB_CLIENT_ALLOW_HOST": "a.example.com"})
        l.run = mock.Mock(side_effect=AssertionError("no ts probes"))
        l.ts_cli = mock.Mock(side_effect=AssertionError("no ts probes"))
        self.assertEqual(l.web_allow_hosts(), "a.example.com")

    def test_no_cli_or_login_leaves_list_unchanged(self):
        l = launcher(ts_port="443")
        l.ts_cli = lambda: ""
        self.assertEqual(l.ts_client_host(), "")
        l = self.ts_launcher(serve_rc=1, status_out="", ts_port="443")
        self.assertEqual(l.ts_client_host(), "")
        # Not logged in — `status --json` without Self.DNSName.
        l = self.ts_launcher(serve_rc=1,
                             status_out='{"BackendState": "NeedsLogin"}',
                             ts_port="443")
        self.assertEqual(l.ts_client_host(), "")


class TestOriginAllow(unittest.TestCase):
    """tailnet_allow on the OriginGate vars — build_cmd_agent /
    build_cmd_voice merge the live tailnet hostname into
    BLUE_DIRECTOR_ALLOW_ORIGIN / VOICE_SERVER_ALLOW_ORIGIN the same
    way web_allow_hosts does for the client's Host list (the release
    container case, where bdocker's allow_env returns {})."""

    SERVE = """https://box.ts.net:443 (tailnet only)
|-- / proxy http://127.0.0.1:5177
|-- /agent proxy http://127.0.0.1:8766
"""
    STATUS_JSON = '{"Self": {"DNSName": "box.ts.net."}}'

    def ts_launcher(self, serve_out="", status_out="", **kw):
        l = launcher(**kw)
        l.ts_cli = lambda: "ts"

        def fake_run(argv, capture=False, env_extra=None, cwd=None):
            argv = [str(a) for a in argv]
            if argv[1:] == ["serve", "status"]:
                return mock.Mock(returncode=0, stdout=serve_out)
            if argv[1:] == ["status", "--json"]:
                return mock.Mock(returncode=0, stdout=status_out)
            return mock.Mock(returncode=1, stdout="")

        l.run = mock.Mock(side_effect=fake_run)
        l.window_env()
        return l

    def test_director_origin_merges_ts_host(self):
        l = self.ts_launcher(serve_out=self.SERVE, ts_port="443")
        self.assertIn("BLUE_DIRECTOR_ALLOW_ORIGIN='box.ts.net'",
                      l.build_cmd_agent())

    def test_voice_origin_merges_ts_host(self):
        l = self.ts_launcher(serve_out=self.SERVE, ts_port="443")
        self.assertIn("VOICE_SERVER_ALLOW_ORIGIN='box.ts.net'",
                      l.build_cmd_voice())

    def test_operator_origin_preserved_and_merged(self):
        l = self.ts_launcher(
            serve_out=self.SERVE, ts_port="443",
            environ={"PATH": os.environ["PATH"],
                     "HOME": tempfile.gettempdir(),
                     "BLUE_DIRECTOR_ALLOW_ORIGIN": "extra.example.com",
                     "VOICE_SERVER_ALLOW_ORIGIN": "v.example.com"})
        self.assertIn(
            "BLUE_DIRECTOR_ALLOW_ORIGIN='extra.example.com,box.ts.net'",
            l.build_cmd_agent())
        self.assertIn(
            "VOICE_SERVER_ALLOW_ORIGIN='v.example.com,box.ts.net'",
            l.build_cmd_voice())

    def test_fallback_to_self_dnsname(self):
        """Mounts not applied yet (first publish) → the machine's own
        MagicDNS name still lands in the Origin list."""
        l = self.ts_launcher(status_out=self.STATUS_JSON, ts_port="443")
        self.assertIn("BLUE_DIRECTOR_ALLOW_ORIGIN='box.ts.net'",
                      l.build_cmd_agent())

    def test_no_ts_port_keeps_operator_env(self):
        l = launcher(environ={"PATH": os.environ["PATH"],
                              "HOME": tempfile.gettempdir(),
                              "BLUE_DIRECTOR_ALLOW_ORIGIN": "a.example.com"})
        l.run = mock.Mock(side_effect=AssertionError("no ts probes"))
        l.ts_cli = mock.Mock(side_effect=AssertionError("no ts probes"))
        self.assertEqual(l.tailnet_allow("BLUE_DIRECTOR_ALLOW_ORIGIN"),
                         "a.example.com")


class TestDockerPlumbing(unittest.TestCase):
    """docker_detect / docker_bringup / svc_restart mapping — the bsec
    probes the launcher emits and the argv it derives from them."""

    def _launcher(self, answers=None, rc=None, **kw):
        """A Launcher whose subprocess seam replays `answers`
        ({argv-fragment-tuple: stdout}) and `rc` per fragment."""
        l = launcher(**kw)
        l.env = "dev"
        l.session = "bluebutton-dev"
        l.denv = "dev"
        l.bsec = "/fake/bsec"
        answers = answers or {}
        rc = rc or {}
        calls = []

        def fake_run(argv, capture=False, env_extra=None, cwd=None):
            argv = [str(a) for a in argv]
            calls.append(argv)
            code = next((v for frag, v in rc.items()
                         if all(f in argv for f in frag)), 0)
            return mock.Mock(returncode=code, stdout="", stderr="")

        def fake_out(argv, env_extra=None):
            argv = [str(a) for a in argv]
            return next((v for frag, v in answers.items()
                         if all(f in argv for f in frag)), "")

        l.run = mock.Mock(side_effect=fake_run)
        l.out = mock.Mock(side_effect=fake_out)
        l.calls = calls
        return l

    def test_detect_picks_up_secagent(self):
        l = self._launcher(
            answers={("docker", "secagent"): "secretary",
                     ("docker", "users"): "work\nsecretary"},
            rc={("docker", "secretary"): 1})
        l.docker_detect()
        self.assertEqual(l.docker_secagent, "secretary")
        self.assertEqual(l.run_secagent, 0)
        self.assertEqual(l.docker_users, "work secretary")

    def test_no_secagent_excludes_container(self):
        l = self._launcher(
            answers={("docker", "secagent"): "secretary",
                     ("docker", "users", "--no-secagent"): "work"},
            rc={("docker", "secretary"): 1},
            no_secagent=1)
        l.docker_detect()
        # Probed (for teardown coverage) but filtered from the
        # bring-up set via the users list.
        self.assertEqual(l.docker_secagent, "secretary")
        self.assertEqual(l.run_secagent, 0)
        self.assertEqual(l.docker_users, "work")

    def test_host_secagent_keeps_window_path(self):
        l = self._launcher()   # every probe empty/failing
        l.docker_detect()
        self.assertEqual(l.docker_secagent, "")
        self.assertEqual(l.run_secagent, 1)
        self.assertEqual(l.docker_users, "")

    def test_bringup_passes_home(self):
        l = self._launcher(
            docker_secagent="secretary", docker_users="secretary",
            home_dir="/sec/home")
        l.environ["BLUEDIRECTOR_DOCKER_SIDECARS"] = "u"
        l.docker_bringup()
        self.assertTrue(any(
            c[:4] == [l.bsec, "docker", "up", "--env"]
            and c[4:] == ["dev", "--home", "/sec/home"]
            for c in l.calls), l.calls)

    def test_bringup_no_secagent_flag(self):
        l = self._launcher(
            docker_secagent="secretary", docker_users="work",
            home_dir="/sec/home", no_secagent=1)
        l.environ["BLUEDIRECTOR_DOCKER_SIDECARS"] = "u"
        l.docker_bringup()
        [up] = [c for c in l.calls
                if c[:3] == [l.bsec, "docker", "up"]]
        self.assertIn("--no-secagent", up)
        self.assertNotIn("--home", up)

    def test_restart_secagent_bounces_container(self):
        l = self._launcher(docker_secagent="sec",
                           rc={("inspect",): 0, ("restart",): 0})
        l.restart_wait_up = mock.Mock(return_value=0)
        l.svc_restart("secagent")
        self.assertIn(["docker", "restart", "blue-secagent-dev"], l.calls)

    def _window_launcher(self, tmp, kind="daemon", **kw):
        """A Launcher wired for the window-launch path: svc 'down',
        backend `kind`, every ss probe stubbed, new_window recorded."""
        l = launcher(**kw)
        l.env = "dev"
        l.session = "bluebutton-dev"
        l.ports_dir = str(tmp)
        l.svc_env_state = mock.Mock(return_value="down")
        l.svc_foreign_port = mock.Mock(return_value=False)
        l.restart_wait_up = mock.Mock(return_value=0)
        l.win_session_pgid = mock.Mock(return_value="")
        launched = []
        ok = mock.Mock(returncode=0, stdout=kind + "\n", stderr="")

        def fake_ss(*a, **k):
            if a and a[0] == "new_window":
                launched.append(a)
            return ok

        def fake_ss_out(*a, **k):
            if a and a[0] == "session_kind":
                return kind
            return ""

        l.ss = mock.Mock(side_effect=fake_ss)
        l.ss_out = mock.Mock(side_effect=fake_ss_out)
        l.launched = launched
        return l

    def test_start_builds_fresh_command_ignoring_hist(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            l = self._window_launcher(tmp)
            hist = Path(l.win_hist(l.session, l.ports_dir,
                                   l.svc_title("voice")))
            hist.parent.mkdir(parents=True, exist_ok=True)
            hist.write_text("cd /x && pnpm dev -- --port 9999 "
                            "--strictPort\n")
            l.build_cmd = mock.Mock(return_value="fresh-cmd --port 8765")
            l.svc_start("voice")
        [call] = l.launched
        self.assertEqual(call[3], "fresh-cmd --port 8765")
        l.build_cmd.assert_called_once_with("voice")

    def test_restart_rebuilds_fresh_command_ignoring_hist(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            l = self._window_launcher(tmp)
            l.svc_env_state = mock.Mock(return_value="up")
            title = l.svc_title("voice")
            hist = Path(l.win_hist(l.session, l.ports_dir, title))
            hist.parent.mkdir(parents=True, exist_ok=True)
            hist.write_text("cd /x && pnpm dev -- --port 9999 "
                            "--strictPort\n")
            pidfile = tmp / "pidfile"
            pidfile.write_text("4242\n")
            l.ss_out = mock.Mock(side_effect=lambda *a, **k: {
                "session_kind": "daemon",
                "port_listeners": "111",
                "daemon_pidfile": str(pidfile),
            }.get(a[0], "") if a else "")
            l.out = mock.Mock(side_effect=lambda *a, **k: "4242")
            l.restart_kill_group = mock.Mock()
            launched = []
            def fake_ss(*a, **k):
                if a and a[0] == "new_window":
                    launched.append(a)
                return mock.Mock(returncode=0)
            l.ss = mock.Mock(side_effect=fake_ss)
            l.build_cmd = mock.Mock(return_value="fresh-cmd --port 8765")
            l.restart_service("voice")
        [call] = launched
        self.assertEqual(call[3], "fresh-cmd --port 8765")
        l.build_cmd.assert_called_once_with("voice")

    def test_preview_flag_selects_preview_command(self):
        l = launcher()
        self.assertIn("npm run dev", l.build_cmd("client"))
        l.client_web = "preview"
        self.assertIn("npm run preview", l.build_cmd("client"))

    def test_web_server_caddy_selects_caddy_command(self):
        l = launcher()
        l.client_web = "caddy"
        cmd = l.build_cmd("client")
        self.assertIn("caddy run --config ", cmd)
        self.assertIn("docker/release/Caddyfile", cmd)
        self.assertIn("BLUE_WEB_CLIENT_PORT=5177", cmd)
        self.assertIn("BLUE_WEB_CLIENT_BIND='127.0.0.1'", cmd)
        self.assertIn(f"BLUE_WEB_CLIENT_DIST='{l.root}/blueclient/dist'",
                      cmd)
        # The container lane widens the bind via BLUE_WEB_CLIENT_BIND.
        l.environ["BLUE_WEB_CLIENT_BIND"] = "0.0.0.0"
        self.assertIn("BLUE_WEB_CLIENT_BIND='0.0.0.0'",
                      l.build_cmd("client"))


if __name__ == "__main__":
    unittest.main()
