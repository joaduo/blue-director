"""Dockerized secagent — `agent.secretary.user.runtime: docker`.

Config resolution (which user/home the container is for), the
`bsec docker up` container spec (identity role, config mount, state
volume, port mapping), the seed's generated broker config, and the
launcher's docker mapping. All docker CLI calls are mocked — the
daemon is user-owned on real installs.

Run: uv run python -m unittest tests.test_secagent_docker -v
"""

import contextlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from typer.testing import CliRunner

from bsec import docker, gitserver, users
from bsec.cli import app

ROOT = Path(__file__).resolve().parents[1]


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


def _cfg(repo="/tmp/sec-home", runtime="docker", path="~/projects/dev"):
    return {
        "agent": {
            "secretary": {
                "user": {
                    "name": "secretary",
                    "path": path,
                    "repo": repo,
                    "runtime": runtime,
                }
            }
        }
    }


class DirectorIdentityTest(unittest.TestCase):
    def _identity(self, uid, gid, taken=False, exists=False):
        script = (ROOT / "docker/director/entrypoint.sh").read_text()
        identity = script.split('mkdir -p "$SECRETARY_HOME"', 1)[0]
        stubs = r'''
useradd() { printf 'useradd %s\n' "$*"; }
usermod() { printf 'usermod %s\n' "$*"; }
groupadd() { printf 'groupadd %s\n' "$*"; }
id() { test "$MOCK_EXISTS" = 1; }
getent() {
    if [ "$1" = group ]; then printf 'staff:x:%s:\n' "$2";
    elif [ "$MOCK_TAKEN" = 1 ]; then printf 'ubuntu:x:%s:1000::/home/ubuntu:/bin/bash\n' "$2";
    else return 2; fi
}
'''
        result = subprocess.run(
            ["bash", "-c", stubs + identity + '\nprintf "run-as=%s\\n" "$RUN_AS"'],
            env={**os.environ, "SECRETARY_HOME": "/unused", "SECRETARY_UID": str(uid),
                 "SECRETARY_GID": str(gid), "MOCK_TAKEN": str(int(taken)),
                 "MOCK_EXISTS": str(int(exists))},
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_root_mapped_share(self):
        out = self._identity(0, 0)
        self.assertIn("run-as=root", out)
        self.assertNotIn("-u 0", out)
        self.assertIn("useradd --no-create-home --shell /bin/bash secretary", out)

    def test_unused_uid(self):
        out = self._identity(501, 20)
        self.assertIn("-u 501 -g 20 secretary", out)
        self.assertIn("run-as=secretary", out)

    def test_existing_uid_is_adopted(self):
        out = self._identity(1000, 1000, taken=True)
        self.assertIn("usermod -l secretary -g 1000 -d /home/secretary ubuntu", out)
        self.assertNotIn("useradd", out)

    def test_existing_secretary_is_reused(self):
        for uid, gid in ((0, 0), (501, 20)):
            with self.subTest(uid=uid):
                self.assertNotIn("useradd", self._identity(uid, gid, exists=True))


class AgentSessionHomeTest(unittest.TestCase):
    def test_passwd_update_preserves_other_accounts(self):
        import sys

        script = (ROOT / "docker/agent/entrypoint.sh").read_text()
        update = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        update = update.replace('pathlib.Path("/etc/passwd")', 'pathlib.Path(sys.argv[2])')
        with tempfile.TemporaryDirectory() as tmp:
            passwd = Path(tmp) / "passwd"
            other = "secretary-dev:x:1001:1001::/home/secretary-dev:/bin/bash\n"
            passwd.write_text("root:x:0:0:root:/root:/bin/bash\n" + other)
            for _ in range(2):
                result = subprocess.run(
                    [sys.executable, "-c", update, "/home/secretary-dev", str(passwd)],
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(passwd.read_text(),
                                 "root:x:0:0:root:/home/secretary-dev:/bin/bash\n" + other)

    def test_root_passwd_home_matches_seeded_home(self):
        script = (ROOT / "docker/agent/entrypoint.sh").read_text()
        setup = script.split("# The named projects volume", 1)[0]
        stubs = r'''
ROOT_HOME=/root
id() { if [ "${1:-}" = -gn ]; then echo root; fi; }
getent() {
    if [ "$2" = root ]; then printf 'root:x:0:0::%s:/bin/bash\n' "$ROOT_HOME";
    else printf 'secretary-dev:x:1001:1001::/home/secretary-dev:/bin/bash\n'; fi
}
python3() { ROOT_HOME="$AGENT_HOME"; }
mkdir() { :; }
chown() { :; }
'''
        result = subprocess.run(
            ["bash", "-c", stubs + setup + '\ntest "$ROOT_HOME" = "$AGENT_HOME"'],
            env={**os.environ, "AGENT_USER": "secretary-dev", "AGENT_UID": "0", "AGENT_GID": "0"},
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class SecagentFlagTest(unittest.TestCase):
    def test_absent_block_means_host(self):
        self.assertIsNone(docker._secagent_user({}))
        self.assertIsNone(
            docker._secagent_user({"agent": {"secretary": {}}})
        )

    def test_host_runtime_means_host(self):
        self.assertIsNone(docker._secagent_user(_cfg(runtime="host")))

    def test_docker_runtime_yields_name(self):
        self.assertEqual(docker._secagent_user(_cfg()), "secretary")

    def test_nameless_block_yields_none(self):
        cfg = _cfg()
        del cfg["agent"]["secretary"]["user"]["name"]
        self.assertIsNone(docker._secagent_user(cfg))

    def test_cmd_secagent_probe(self):
        with mock.patch.object(
            docker, "_load_agent_config", lambda p, e=None: _cfg()
        ):
            self.assertEqual(docker.cmd_secagent(env="dev"), "secretary")
        with mock.patch.object(
            docker, "_load_agent_config", lambda p, e=None: {}
        ):
            self.assertIsNone(docker.cmd_secagent(env="dev"))


class SecagentCliTest(unittest.TestCase):
    def test_probe_prints_name(self):
        with mock.patch.object(
            docker, "cmd_secagent", return_value="secretary"
        ):
            result = CliRunner().invoke(app, ["docker", "secagent"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.strip(), "secretary")

    def test_probe_exits_1_when_host(self):
        with mock.patch.object(docker, "cmd_secagent", return_value=None):
            result = CliRunner().invoke(app, ["docker", "secagent"])
        self.assertEqual(result.exit_code, 1)

    def test_up_forwards_home_and_no_secagent(self):
        with mock.patch.object(docker, "cmd_up") as up:
            result = CliRunner().invoke(
                app,
                ["docker", "up", "--home", "/h", "--no-secagent"],
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(up.call_args.kwargs["home"], "/h")
        self.assertFalse(up.call_args.kwargs["secagent"])

    def test_users_omits_secagent_with_flag(self):
        with mock.patch.object(
            docker, "cmd_users", return_value=["work"]
        ) as users_cmd:
            result = CliRunner().invoke(
                app, ["docker", "users", "--no-secagent"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse(users_cmd.call_args.kwargs["secagent"])
        self.assertEqual(result.output.strip(), "work")


class SecretaryHomeTest(unittest.TestCase):
    """Home resolution for a dockerized secagent: config path is
    authoritative; explicit --home/env must agree; keeper profile is
    a legacy fallback. The resolved home must live inside the
    invoking user's home (mocked to / here)."""

    def setUp(self):
        patcher = mock.patch.object(
            docker, "_invoking_home", return_value=Path("/")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_flag_wins_when_config_absent(self):
        with mock.patch.dict(
            os.environ, {"BLUE_SECRETARY_DEV_HOME": "/env/home"}
        ):
            home = docker._secretary_home("dev", "/flag/home", None)
        self.assertEqual(str(home), "/flag/home")

    def test_env_var_second(self):
        with mock.patch.dict(
            os.environ, {"BLUE_SECRETARY_DEV_HOME": "/env/home"}
        ):
            home = docker._secretary_home("dev", None, None)
        self.assertEqual(str(home), "/env/home")

    def test_keeper_launch_last(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("BLUE_SECRETARY_")}
        pk = mock.Mock()
        pk.launch.return_value = {"home_dir": "/keeper/home"}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(docker, "_keeper", return_value=pk):
            home = docker._secretary_home("dev", None, None)
        self.assertEqual(str(home), "/keeper/home")
        pk.launch.assert_called_once_with("blue-secretary", "dev")

    def test_unresolvable_errors(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("BLUE_SECRETARY_")}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(docker, "_keeper",
                               return_value=None):
            with self.assertRaisesRegex(
                users.BsecError, "secretary home unknown"
            ):
                docker._secretary_home("dev", None, None)

    def test_config_path_is_authoritative(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/cfg/home/dev"
        home = docker._secretary_home("dev", None, cfg)
        self.assertEqual(str(home), "/cfg/home/dev")

    def test_tilde_path_resolves_under_agent_home(self):
        home = docker._secretary_home("dev", None, _cfg())
        self.assertTrue(str(home).endswith("/projects/dev"))

    def test_explicit_override_conflict_errors(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/cfg/home/dev"
        with self.assertRaisesRegex(users.BsecError, "conflict"):
            docker._secretary_home("dev", "/other/home", cfg)
        with mock.patch.dict(
            os.environ, {"BLUE_SECRETARY_DEV_HOME": "/other/home"}
        ):
            with self.assertRaisesRegex(users.BsecError, "conflict"):
                docker._secretary_home("dev", None, cfg)

    def test_agreeing_override_is_fine(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/cfg/home/dev"
        home = docker._secretary_home("dev", "/cfg/home/dev", cfg)
        self.assertEqual(str(home), "/cfg/home/dev")

    def test_profile_warns_and_loses_to_config(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/cfg/home/dev"
        pk = mock.Mock()
        pk.launch.return_value = {"home_dir": "/keeper/home"}
        with mock.patch.object(docker, "_keeper", return_value=pk):
            home = docker._secretary_home("dev", None, cfg)
        self.assertEqual(str(home), "/cfg/home/dev")


class HomeBoundaryTest(unittest.TestCase):
    """The resolved dockerized-secagent home must live inside the
    invoking user's home — the Docker VM only shares that tree."""

    def test_outside_home_rejected(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/other/dev"
        with mock.patch.object(
            docker, "_invoking_home", return_value=Path("/invoker")
        ):
            with self.assertRaisesRegex(
                users.BsecError, "outside the invoking user"
            ):
                docker._secretary_home("dev", None, cfg)

    def test_tilde_path_outside_home_rejected(self):
        # ~/projects/dev resolves under the AGENT's home — outside
        # the invoking user's home.
        with mock.patch.object(
            docker, "_invoking_home", return_value=Path("/invoker")
        ):
            with self.assertRaisesRegex(
                users.BsecError, "outside the invoking user"
            ):
                docker._secretary_home("dev", None, _cfg())

    def test_nested_home_accepted(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/invoker/sec/dev"
        with mock.patch.object(
            docker, "_invoking_home", return_value=Path("/invoker")
        ):
            home = docker._secretary_home("dev", None, cfg)
        self.assertEqual(str(home), "/invoker/sec/dev")

    def test_prefix_sibling_is_not_inside(self):
        cfg = _cfg()
        cfg["agent"]["secretary"]["user"]["path"] = "/invoker2/dev"
        with mock.patch.object(
            docker, "_invoking_home", return_value=Path("/invoker")
        ):
            with self.assertRaisesRegex(users.BsecError, "outside"):
                docker._secretary_home("dev", None, cfg)


class ShareProbeTest(unittest.TestCase):
    """The sentinel probe — proves the daemon sees the real dir."""

    def test_missing_sentinel_reports_unshared(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            with mock.patch.object(
                docker, "_docker", return_value=_proc(3, "", "share-miss")
            ):
                with self.assertRaisesRegex(
                    users.BsecError, "does not see"
                ):
                    docker._share_probe(home)
        self.assertFalse(list(Path(td).glob(".blue-share-probe-*")))

    def test_unwritable_reports(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(
                docker, "_docker", return_value=_proc(4, "", "")
            ):
                with self.assertRaisesRegex(
                    users.BsecError, "not writable"
                ):
                    docker._share_probe(Path(td))

    def test_ids_parsed_from_probe(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(
                docker, "_docker", return_value=_proc(0, "501:20\n")
            ):
                self.assertEqual(
                    docker._share_probe(Path(td)), ("501", "20")
                )

    def test_host_stat_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(
                docker, "_docker", return_value=_proc(0, "")
            ):
                uid, gid = docker._share_probe(Path(td))
            st = Path(td).stat()
            self.assertEqual((uid, gid), (str(st.st_uid), str(st.st_gid)))


class SecagentSeedTest(unittest.TestCase):
    """`_secagent_seed` — the broker config, secretary_url file and
    frozen credentials that land on the seed's /run/blue-seed mount."""

    def test_config_and_secretary_url_written(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "sec-home"
            repo.mkdir()
            home = tmp / "projects" / "dev"
            home.mkdir(parents=True)
            home = home.resolve()
            docker_dir = tmp / "docker-cfg"
            with mock.patch.object(
                docker, "_docker_dir", return_value=docker_dir
            ), mock.patch.object(
                docker, "_seed_home_files"
            ), mock.patch.object(
                docker, "_write_credentials", return_value=None
            ) as creds:
                out = docker._secagent_seed(
                    "dev", "secretary", _cfg(repo=str(repo)),
                    home, "http://blue-director-dev:8766",
                )
            self.assertEqual(out, docker_dir / "seed-secagent-dev")
            conf = json.loads(
                (out / docker.SECAGENT_CONFIG).read_text()
            )
            url_text = (
                out / "home/.config/blue-secretary/secretary_url"
            ).read_text()
        block = conf["agent_users"]["secretary"]
        # `~`-relative projects root rewritten to the mounted home's
        # absolute parent — inside the container ~ is /home/<user>.
        self.assertEqual(block["path"], str(home.parent))
        self.assertEqual(
            block["projects"]["dev"]["kind"], "secretary-home",
        )
        self.assertEqual(
            url_text.strip(),
            "http://blue-director-dev:8766",
        )
        creds.assert_called_once()
        kw = creds.call_args.kwargs
        self.assertEqual(
            kw["identity"],
            f"{docker.GROUP}/dev/{docker.SECAGENT_ROLE}",
        )
        self.assertEqual(kw["peers"], [docker.DIRECTOR_ROLE])
        self.assertEqual(kw["shared_role"], "blue-agent")
        # The push PAT is secagent-only — never the worker tuple.
        self.assertEqual(kw["secrets"], docker.SECAGENT_SECRETS)
        self.assertIn("GH_TOKEN", kw["secrets"])
        self.assertNotIn("GH_TOKEN", docker.AGENT_SECRETS)

    def test_missing_block_errors(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with mock.patch.object(
                docker, "_docker_dir", return_value=tmp / "d"
            ), mock.patch.object(
                docker, "_seed_home_files"
            ), mock.patch.object(
                docker, "_write_credentials", return_value=None
            ):
                with self.assertRaises(users.BsecError):
                    docker._secagent_seed(
                        "dev", "secretary", {}, tmp, "http://x"
                    )


class SecagentUpTest(unittest.TestCase):
    """`cmd_up` secagent branch — the rendered compose service,
    keeper port and provisioning seam. All docker calls stubbed:
    the daemon is user-owned on real installs."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(docker, "_docker_dir", return_value=root))

    def _run(self, home=None, cfg=None, uid_gid=("501", "20"), **kw):
        """cmd_up with every external seam stubbed — returns
        (env_doc, env_dotenv, seed, home, calls) where calls has
        the interesting mock objects."""
        projects = {}

        def fake_write(dir_, doc, dotenv):
            projects[dir_] = (doc, dotenv)
            return dir_ / "compose.yaml", dir_ / ".env"

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "sec-home"
            repo.mkdir()
            home = home or tmp / "projects" / "dev"
            home.mkdir(parents=True, exist_ok=True)
            home = home.resolve()
            seed = tmp / "seed"
            seed.mkdir()
            cfg = _cfg(repo=str(repo), path=str(home)) \
                if cfg is None else cfg

            calls = {}
            stack = contextlib.ExitStack()
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object( docker, "_image_id", return_value="imgid"))
            enter(mock.patch.object( docker, "_agent_image_stale", return_value=False))
            enter(mock.patch.object( docker, "_invoking_home", return_value=Path("/")))
            enter(mock.patch.object( docker, "_load_agent_config", return_value=cfg))
            enter(mock.patch.object( docker, "_keypair", return_value=(tmp / "k", tmp / "k.pub")))
            enter(mock.patch.object(gitserver, "ensure_granted"))
            # Shared infra is probe-and-reused — env `up` requires
            # a reachable gitserver but never creates it.
            enter(mock.patch.object(
                gitserver, "probe", return_value=("ok", 8901, None)
            ))
            enter(mock.patch.object( docker, "_container_running", return_value=True))
            enter(mock.patch.object( docker, "_reserve_port", side_effect=lambda g, e, r, **k: { "blue-agent-secretary": 8771, }.get(r, 8900)))
            enter(mock.patch.object(docker, "_pk_grant"))
            enter(mock.patch.object( docker, "_keeper", return_value=None))
            enter(mock.patch.object( docker, "_keeper_available", return_value=False))
            enter(mock.patch.object( docker, "_host_gateway", return_value=("host.docker.internal", [])))
            enter(mock.patch.object( docker, "_share_probe", return_value=uid_gid))
            sec_seed = enter(mock.patch.object( docker, "_secagent_seed", return_value=seed))
            enter(mock.patch.object( docker, "_project_dir", side_effect=lambda e: Path("/pd") / (e or "shared")))
            enter(mock.patch.object( docker, "_write_project", side_effect=fake_write))
            enter(mock.patch.object(docker, "_sweep_legacy"))
            compose = enter(mock.patch.object(docker, "_compose"))
            clone = enter(mock.patch.object( docker, "_clone_sec_home"))
            enter(mock.patch.object( docker, "_wait_for_user"))
            provision = enter(mock.patch.object( docker, "_provision_sec_home"))
            enter(mock.patch.object( docker, "sh", return_value=_proc(0)))
            enter(mock.patch.dict(os.environ, {"PORT_KEEPER_PORT": "3000"}))
            with stack:
                docker.cmd_up(env="dev", home=str(home), **kw)
            calls.update(
                sec_seed=sec_seed, compose=compose,
                clone=clone, provision=provision,
            )
        doc, dotenv = projects.get(
            Path("/pd/dev"), ({"services": {}}, {})
        )
        return doc, dotenv, seed, home, calls

    def _secagent_svc(self, doc):
        return doc["services"]["secagent"]

    def test_mounts_ports_and_identity(self):
        doc, dotenv, seed, home, _ = self._run()
        svc = self._secagent_svc(doc)
        self.assertEqual(svc["image"], docker.AGENT_IMAGE)
        self.assertEqual(
            svc["container_name"], "blue-secagent-dev"
        )
        # The secagent only joins the private env net — the shared
        # blue-agent net belongs to the secretary service.
        self.assertEqual(
            set(svc["networks"]), {"director"}
        )
        vols = svc["volumes"]
        self.assertIn(f"{home}:{home}", vols)
        self.assertIn(
            f"secagent-state:{home}/.blue_agent/state", vols
        )
        self.assertIn("secagent-home:/home/secretary", vols)
        self.assertIn(f"{seed}:/run/blue-seed:ro", vols)
        self.assertEqual(
            svc["ports"], ["127.0.0.1:${SECAGENT_PORT}:8767"]
        )
        self.assertEqual(dotenv["SECAGENT_PORT"], 8771)
        env = svc["environment"]
        self.assertEqual(env["AGENT_USER"], "secretary")
        # The container user takes the mounted home's identity so it
        # can write the workspace.
        self.assertEqual(env["AGENT_UID"], "501")
        self.assertEqual(env["AGENT_GID"], "20")
        self.assertEqual(env["BLUE_AGENT_DOCKER"], "1")
        self.assertEqual(
            env["BLUE_AGENT_CONFIG"],
            f"/run/blue-seed/{docker.SECAGENT_CONFIG}",
        )
        self.assertEqual(
            env["BLUE_AGENT_STATE_DIR"],
            f"{home}/.blue_agent/state",
        )
        # No live keeper identity envs — the seeded credentials.json
        # answers first; the gateway URL is fallback wiring only.
        self.assertNotIn("PKEEPER_IDENTITY", env)
        self.assertEqual(
            env["PKEEPER_SERVER_URL"],
            "http://host.docker.internal:3000",
        )
        self.assertEqual(env["PKEEPER_GROUP"], "blue-secretary")
        self.assertEqual(env["PKEEPER_ENV"], "dev")

    def test_root_mapped_share_runs_as_root(self):
        """A share that maps to uid/gid 0 inside the container
        (Colima virtiofs) leaves only root able to write the mount —
        the entrypoint runs the stack as root, and provisioning
        execs as root too."""
        doc, _, _, _, calls = self._run(uid_gid=("0", "0"))
        env = doc["services"]["secagent"]["environment"]
        self.assertEqual(env["AGENT_UID"], "0")
        self.assertEqual(env["AGENT_GID"], "0")
        self.assertEqual(
            calls["provision"].call_args.args[4], "root"
        )

    def test_seed_carries_container_secretary_url(self):
        """No dockerized director — the seeded secretary_url
        points at the published host port via the gateway."""
        _, _, _, _, calls = self._run()
        args = calls["sec_seed"].call_args.args
        self.assertEqual(args[:2], ("dev", "secretary"))
        self.assertEqual(
            args[4], "http://host.docker.internal:8900"
        )

    def test_no_secagent_flag_skips_container(self):
        projects = []

        def fake_write(dir_, doc, dotenv):
            projects.append((dir_, doc))
            return dir_ / "compose.yaml", dir_ / ".env"

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stack = contextlib.ExitStack()
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object( docker, "_image_id", return_value="imgid"))
            enter(mock.patch.object( docker, "_agent_image_stale", return_value=False))
            enter(mock.patch.object( docker, "_load_agent_config", return_value=_cfg(repo="/tmp")))
            enter(mock.patch.object( docker, "_keypair", return_value=(tmp / "k", tmp / "k.pub")))
            enter(mock.patch.object(gitserver, "ensure_granted"))
            enter(mock.patch.object( docker, "_reserve_port", return_value=8900))
            enter(mock.patch.object(docker, "_pk_grant"))
            enter(mock.patch.object( docker, "_keeper", return_value=None))
            enter(mock.patch.object( docker, "_keeper_available", return_value=False))
            enter(mock.patch.object( docker, "_host_gateway", return_value=("gw", [])))
            enter(mock.patch.object( docker, "_write_project", side_effect=fake_write))
            enter(mock.patch.object(docker, "_sweep_legacy"))
            compose = enter(mock.patch.object(docker, "_compose"))
            sec_seed = enter(mock.patch.object( docker, "_secagent_seed"))
            enter(mock.patch.object( docker, "sh", return_value=_proc(0)))
            with stack:
                docker.cmd_up(env="dev", secagent=False)
        sec_seed.assert_not_called()
        # No env services AND no shared render — env `up` only
        # probe-and-reuses shared infra; `bsec gitserver up` owns it.
        self.assertEqual(len(projects), 0)
        compose.assert_not_called()

    def test_secagent_triggers_agent_image_build(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = (tmp / "dev").resolve()
            home.mkdir()
            stack = contextlib.ExitStack()
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object( docker, "_image_id", return_value=""))
            enter(mock.patch.object( docker, "_invoking_home", return_value=Path("/")))
            enter(mock.patch.object( docker, "_load_agent_config", return_value=_cfg(repo="/tmp", path=str(home))))
            build = enter(mock.patch.object(docker, "cmd_build"))
            enter(mock.patch.object( docker, "_keypair", return_value=(tmp / "k", tmp / "k.pub")))
            enter(mock.patch.object(gitserver, "ensure_granted"))
            enter(mock.patch.object(
                gitserver, "probe", return_value=("ok", 8901, None)
            ))
            enter(mock.patch.object( docker, "_container_running", return_value=True))
            enter(mock.patch.object( docker, "_reserve_port", return_value=8900))
            enter(mock.patch.object(docker, "_pk_grant"))
            enter(mock.patch.object( docker, "_keeper", return_value=None))
            enter(mock.patch.object( docker, "_keeper_available", return_value=False))
            enter(mock.patch.object( docker, "_host_gateway", return_value=("gw", [])))
            enter(mock.patch.object( docker, "_share_probe", return_value=("501", "20")))
            enter(mock.patch.object( docker, "_write_project", return_value=(tmp / "c.yaml", tmp / ".env")))
            enter(mock.patch.object(docker, "_sweep_legacy"))
            enter(mock.patch.object(docker, "_compose"))
            enter(mock.patch.object( docker, "_secagent_seed", return_value=tmp / "seed"))
            enter(mock.patch.object(docker, "_clone_sec_home"))
            enter(mock.patch.object(docker, "_wait_for_user"))
            enter(mock.patch.object(docker, "_provision_sec_home"))
            enter(mock.patch.object( docker, "sh", return_value=_proc(0)))
            with stack:
                docker.cmd_up(env="dev", home=str(home))
        build.assert_called_once()

    def test_missing_home_is_created(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "absent" / "dev"
            seed = tmp / "seed"
            seed.mkdir()
            (tmp / "sec-home").mkdir()
            stack = contextlib.ExitStack()
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object( docker, "_image_id", return_value="imgid"))
            enter(mock.patch.object( docker, "_agent_image_stale", return_value=False))
            enter(mock.patch.object( docker, "_invoking_home", return_value=Path("/")))
            enter(mock.patch.object( docker, "_load_agent_config", return_value=_cfg( repo=str(tmp / "sec-home"), path=str(home))))
            enter(mock.patch.object( docker, "_keypair", return_value=(tmp / "k", tmp / "k.pub")))
            enter(mock.patch.object(gitserver, "ensure_granted"))
            enter(mock.patch.object(
                gitserver, "probe", return_value=("ok", 8901, None)
            ))
            enter(mock.patch.object( docker, "_container_running", return_value=True))
            enter(mock.patch.object( docker, "_reserve_port", return_value=8900))
            enter(mock.patch.object(docker, "_pk_grant"))
            enter(mock.patch.object( docker, "_keeper", return_value=None))
            enter(mock.patch.object( docker, "_keeper_available", return_value=False))
            enter(mock.patch.object( docker, "_host_gateway", return_value=("gw", [])))
            enter(mock.patch.object( docker, "_share_probe", return_value=("501", "20")))
            enter(mock.patch.object( docker, "_secagent_seed", return_value=seed))
            enter(mock.patch.object( docker, "_write_project", return_value=(tmp / "c.yaml", tmp / ".env")))
            enter(mock.patch.object(docker, "_sweep_legacy"))
            enter(mock.patch.object(docker, "_compose"))
            enter(mock.patch.object(docker, "_clone_sec_home"))
            enter(mock.patch.object(docker, "_wait_for_user"))
            enter(mock.patch.object(docker, "_provision_sec_home"))
            enter(mock.patch.object( docker, "sh", return_value=_proc(0)))
            with stack:
                docker.cmd_up(env="dev")
            self.assertTrue(home.is_dir())

    def test_home_not_a_directory_errors(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = (tmp / "dev").resolve()
            home.write_text("not a dir")
            with mock.patch.object(docker, "_require_docker"), \
                mock.patch.object(
                    docker, "_image_id", return_value="imgid"), \
                mock.patch.object(
                    docker, "_agent_image_stale",
                    return_value=False), \
                mock.patch.object(
                    docker, "_invoking_home",
                    return_value=Path("/")), \
                mock.patch.object(
                    docker, "_load_agent_config",
                    return_value=_cfg(repo="/tmp", path=str(home))), \
                mock.patch.object(
                    docker, "_pk_grant"), \
                mock.patch.object(
                    docker, "_keeper", return_value=None), \
                mock.patch.object(
                    docker, "_keeper_available", return_value=False):
                with self.assertRaisesRegex(
                    users.BsecError, "not a directory"
                ):
                    docker.cmd_up(env="dev", home=str(home))


class LegacySweepTest(unittest.TestCase):
    """`_sweep_legacy` removes pre-compose containers for the env
    (the imperative `docker run` stack — no compose project label)
    so the rendered container_name can't collide. Compose-managed
    containers belong to `compose up/down`."""

    def _docker_with(self, names, labels=None):
        labels = labels or {}
        removed = []

        def fake_docker(*args, check=True):
            if args[:2] == ("ps", "-a"):
                return _proc(0, names)
            if args[0] == "inspect":
                cname = args[-1]
                out = labels.get(cname, "")
                return _proc(0, f"{out}\n")
            if args[0] == "rm":
                removed.append(args[-1])
                return _proc(0)
            return _proc(0)

        return fake_docker, removed

    def test_removes_unlabeled_env_containers(self):
        fake, removed = self._docker_with(
            "blue-agent-dev-work\nblue-secagent-dev\n"
            "blue-director-dev\nblue-agent-beta-x\nunrelated\n"
        )
        with mock.patch.object(docker, "_docker", fake):
            out = docker._sweep_legacy("dev")
        self.assertEqual(
            removed,
            [
                "blue-agent-dev-work",
                "blue-secagent-dev",
                "blue-director-dev",
            ],
        )
        self.assertEqual(out, removed)

    def test_keeps_compose_managed(self):
        fake, removed = self._docker_with(
            "blue-secagent-dev\n",
            labels={"blue-secagent-dev": "dev"},
        )
        with mock.patch.object(docker, "_docker", fake):
            self.assertEqual(docker._sweep_legacy("dev"), [])
        self.assertEqual(removed, [])

    def test_docker_failure_is_a_noop(self):
        with mock.patch.object(
            docker, "_docker", return_value=_proc(1)
        ):
            self.assertEqual(docker._sweep_legacy("dev"), [])


class DockerRootSelfTest(unittest.TestCase):
    """euid-0 dockerized runtime — the container's only write-capable
    identity is root, so runas decisions treat it as self."""

    def test_runas_argv_skips_sudo_as_root(self):
        from blue_agent import broker
        with mock.patch.dict(
            os.environ, {"BLUE_AGENT_DOCKER": "1"}
        ), mock.patch.object(broker.os, "geteuid", return_value=0):
            self.assertEqual(
                broker.BlueBroker._runas_argv(
                    "secretary-dev", ["wrapper", "cmd"]
                ),
                ["wrapper", "cmd"],
            )

    def test_runas_argv_keeps_sudo_nonroot(self):
        from blue_agent import broker
        with mock.patch.dict(
            os.environ, {"BLUE_AGENT_DOCKER": "1"}
        ), mock.patch.object(broker.os, "geteuid", return_value=501):
            self.assertEqual(
                broker.BlueBroker._runas_argv("other", ["cmd"])[0],
                "sudo",
            )


class SecagentHomeCliTest(unittest.TestCase):
    def test_home_prints_resolved_path(self):
        with mock.patch.object(
            docker, "cmd_home",
            return_value="/inv/sec/dev",
        ):
            result = CliRunner().invoke(app, ["docker", "home"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.strip(), "/inv/sec/dev")

    def test_home_empty_when_host_mode(self):
        with mock.patch.object(
            docker, "cmd_home", return_value=None
        ):
            result = CliRunner().invoke(app, ["docker", "home"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.strip(), "")


class UsersAndResetTest(unittest.TestCase):
    def test_users_includes_secagent(self):
        cfg = _cfg()
        cfg["agent"]["runner"] = {
            "agent_users": {"work": {"runtime": "docker"}}
        }
        with mock.patch.object(
            docker, "_load_agent_config", return_value=cfg
        ):
            self.assertEqual(
                docker.cmd_users(env="dev"), ["secretary", "work"]
            )
            self.assertEqual(
                docker.cmd_users(env="dev", secagent=False), ["work"]
            )

    def test_urls_stay_agent_users_only(self):
        cfg = _cfg()
        cfg["agent"]["runner"] = {
            "agent_users": {"work": {"runtime": "docker"}}
        }
        with mock.patch.object(
            docker, "_load_agent_config", return_value=cfg
        ), mock.patch.object(
            docker, "_resolve_env", return_value="dev"
        ), mock.patch.object(
            docker, "_reserve_port", return_value=8901
        ):
            urls = docker.cmd_urls(env="dev")
        self.assertEqual(list(urls), ["work"])

    def test_reset_removes_state_volume(self):
        removed = []

        def fake_docker(*args, check=True):
            if args[:2] == ("volume", "rm"):
                removed.append(args[2])
            return _proc(0)

        with mock.patch.object(docker, "_require_docker"), \
            mock.patch.object(docker, "_docker", fake_docker), \
            mock.patch.object(
                docker, "_resolve_env", return_value="dev"
            ), \
            mock.patch.object(docker, "sh", return_value=_proc(0)):
            docker.cmd_reset("secretary", env="dev")
        self.assertIn("blue-agent-dev-secretary-state", removed)


class LauncherMappingTest(unittest.TestCase):
    """`run_blue_director.sh` docker plumbing — source the script
    (main call stripped) with a fake `bsec`/`docker` on PATH and
    exercise docker_detect/bring-up/svc_restart mapping."""

    def _harness(self, tmp: Path) -> Path:
        """run_blue_director.sh with the trailing `main "$@"` removed,
        plus a fake bsec recording invocations to $TMP/bsec.log."""
        script = ROOT / "scripts" / "run_blue_director.sh"
        stripped = tmp / "rbb.sh"
        stripped.write_text(
            script.read_text().replace('main "$@"\n', "")
        )
        (tmp / "bsec.log").touch()
        fake = tmp / "bsec"
        fake.write_text(
            "#!/bin/bash\n"
            'echo "$*" >> "$BSEC_LOG"\n'
            'case "$1 $2" in\n'
            '  "docker secagent") echo secretary ;;\n'
            '  "docker secretary") exit 1 ;;\n'
            '  "docker home") exit 1 ;;\n'
            '  "docker users")\n'
            '    case " $* " in *" --no-secagent "*) echo work ;;'
            " *) printf 'work\\nsecretary\\n' ;; esac ;;\n"
            "esac\n"
        )
        fake.chmod(0o755)
        docker_fake = tmp / "docker"
        docker_fake.write_text(
            '#!/bin/bash\necho "$*" >> "$DOCKER_LOG"\n'
        )
        docker_fake.chmod(0o755)
        (tmp / "docker.log").touch()
        return stripped

    def _bash(self, tmp: Path, body: str) -> str:
        stripped = self._harness(tmp)
        env = {
            **os.environ,
            "BSEC_LOG": str(tmp / "bsec.log"),
            "DOCKER_LOG": str(tmp / "docker.log"),
            "PATH": f"{tmp}:{os.environ['PATH']}",
            # The fake docker restart leaves the port unanswered —
            # don't sit out the real relaunch wait.
            "RESTART_WAIT": "1",
            # Ambient auth/echo flags must not leak extra `up` args.
            "BLUEDIRECTOR_NO_AUTH": "",
        }
        proc = subprocess.run(
            [
                "bash", "-c",
                f'. "{stripped}"\n'
                f"BSEC='{tmp}/bsec'\n"
                + body,
            ],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(
            proc.returncode, 0,
            f"stdout={proc.stdout}\nstderr={proc.stderr}",
        )
        return proc.stdout + (tmp / "bsec.log").read_text() \
            + (tmp / "docker.log").read_text()

    def test_detect_picks_up_secagent(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._bash(
                Path(td),
                'ENV=dev\n'
                'docker_detect\n'
                'echo "SEC=$DOCKER_SECAGENT RS=$RUN_SECAGENT '
                'USERS=$DOCKER_USERS"\n',
            )
        self.assertIn("SEC=secretary RS=0 USERS=work secretary", out)

    def test_no_secagent_excludes_container(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._bash(
                Path(td),
                'ENV=dev\n'
                'NO_SECAGENT=1 RUN_SECAGENT=0\n'
                'docker_detect\n'
                'echo "SEC=$DOCKER_SECAGENT RS=$RUN_SECAGENT '
                'USERS=$DOCKER_USERS"\n',
            )
        # Probed (for teardown coverage) but filtered from the
        # bring-up set.
        self.assertIn("SEC=secretary RS=0 USERS=work", out)

    def test_bringup_passes_home(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._bash(
                Path(td),
                'ENV=dev HOME_DIR=/sec/home\n'
                'docker_detect\n'
                'docker_bringup\n',
            )
        self.assertIn(
            "docker up --env dev --home /sec/home", out
        )

    def test_bringup_no_secagent_flag(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._bash(
                Path(td),
                'ENV=dev HOME_DIR=/sec/home NO_SECAGENT=1\n'
                'docker_detect\n'
                'docker_bringup\n',
            )
        self.assertIn(
            "docker up --env dev --no-secagent", out
        )
        self.assertNotIn("--home", out)

    def test_restart_secagent_bounces_container(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._bash(
                Path(td),
                'ENV=dev\n'
                'docker_detect\n'
                'svc_restart secagent\n',
            )
        self.assertIn(
            "restart blue-secagent-dev", out
        )

    def test_host_secagent_keeps_window_path(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stripped = tmp / "rbb.sh"
            script = ROOT / "scripts" / "run_blue_director.sh"
            stripped.write_text(
                script.read_text().replace('main "$@"\n', "")
            )
            fake = tmp / "bsec"
            fake.write_text("#!/bin/bash\nexit 0\n")
            fake.chmod(0o755)
            proc = subprocess.run(
                [
                    "bash", "-c",
                    f'. "{stripped}"\n'
                    f"BSEC='{tmp}/bsec'\n"
                    "ENV=dev\n"
                    "docker_detect\n"
                    'echo "SEC=${DOCKER_SECAGENT:-none} '
                    'RS=$RUN_SECAGENT"\n',
                ],
                capture_output=True, text=True,
                env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"},
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("SEC=none RS=1", proc.stdout)

    def test_start_always_builds_fresh_command_ignoring_hist(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = self._bash(
                tmp,
                'ENV=dev\n'
                'SESSION=bluebutton-dev\n'
                f'PORTS_DIR={tmp}/ports\n'
                'VOICE_PORT=8028\n'
                'SCREEN_STACK_BACKEND_RESOLVED=daemon\n'
                'svc_env_state() { echo down; }\n'
                'svc_foreign_port() { return 1; }\n'
                'win_session_pgid() { :; }\n'
                'screen_stack_session_kind() { echo daemon; }\n'
                'screen_stack_session_exists() { return 1; }\n'
                'restart_wait_up() { return 0; }\n'
                f'screen_stack_new_window() {{ printf "%s\\n" "$3" > "{tmp}/launched"; }}\n'
                'mkdir -p "$PORTS_DIR"\n'
                'hist="$(win_hist "$SESSION" "$PORTS_DIR" "$(svc_title voice)")"\n'
                'printf "%s\\n" "cd /x && pnpm dev -- --port 8028 --strictPort" > "$hist"\n'
                'svc_start voice >/dev/null\n'
                f'cat "{tmp}/launched"\n',
            )
        self.assertIn("--port 8028", out)
        self.assertNotIn("-- --port", out)

    def test_restart_rebuilds_fresh_command_ignoring_hist(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = self._bash(
                tmp,
                'ENV=dev\n'
                'SESSION=bluebutton-dev\n'
                f'PORTS_DIR={tmp}/ports\n'
                'VOICE_PORT=8028\n'
                'screen_stack_session_kind() { echo daemon; }\n'
                'screen_stack_port_listeners() { echo 111; }\n'
                'screen_stack_port_open() { return 0; }\n'
                'ps() { echo " 4242"; }\n'
                f'screen_stack_daemon_pidfile() {{ echo "{tmp}/pidfile"; }}\n'
                'restart_kill_group() { :; }\n'
                'restart_wait_up() { return 0; }\n'
                f'screen_stack_new_window() {{ printf "%s\n" "$3" > "{tmp}/launched"; }}\n'
                'mkdir -p "$PORTS_DIR"\n'
                'printf "4242\n"' f' > "{tmp}/pidfile"\n'
                'hist="$(win_hist "$SESSION" "$PORTS_DIR" "$(svc_title voice)")"\n'
                'printf "%s\n" "cd /x && pnpm dev -- --port 5178 --strictPort" > "$hist"\n'
                'restart_service voice >/dev/null\n'
                f'cat "{tmp}/launched"\n',
            )
        self.assertIn("--port 8028", out)
        self.assertNotIn("-- --port", out)
        self.assertNotIn("cd /x", out)

    def test_preview_flag_selects_preview_command(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = self._bash(
                tmp,
                'ENV=dev\n'
                'SESSION=bluebutton-dev\n'
                f'PORTS_DIR={tmp}/ports\n'
                'CLIENT_PORT=8022\n'
                'build_cmd client\n'
                'CLIENT_PREVIEW=1\n'
                'build_cmd client\n',
            )
        lines = [l for l in out.splitlines() if "npm run" in l]
        self.assertIn("npm run dev", lines[0])
        self.assertIn("npm run preview", lines[1])


if __name__ == "__main__":
    unittest.main()
