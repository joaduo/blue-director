import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from typer.testing import CliRunner

from bsec import docker, gitserver
from bsec.cli import app
from bsec.users import BsecError

ROOT = Path(__file__).resolve().parents[1]


class GitserverEnrollmentTest(unittest.TestCase):
    """`bsec gitserver` enrollment — the append-only authorized_keys
    file that replaced the per-`up` wholesale regen."""

    def _home(self, tmp):
        home = Path(tmp)
        (home / '.ssh').mkdir()
        return home

    def _patches(self, home):
        import contextlib
        stack = contextlib.ExitStack()
        stack.enter_context(
            patch.dict(os.environ, {'HOME': str(home)})
        )
        stack.enter_context(
            patch.object(docker, '_docker_dir', return_value=home)
        )
        stack.enter_context(
            patch.object(gitserver, '_mount_source', return_value=None)
        )
        return stack

    def test_appledouble_files_are_skipped_before_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            ssh = home / '.ssh'
            generated = home / 'gitserver.pub'
            generated.write_text('ssh-ed25519 Z2VuZXJhdGVk generated\n', encoding='utf-8')
            (ssh / '._binary.pub').write_bytes(b'\xb0')
            (ssh / '._text.pub').write_text('ssh-ed25519 bWV0YWRhdGE= metadata\n', encoding='utf-8')
            with self._patches(home), \
                 patch.object(gitserver, 'warn') as warn:
                gitserver.ensure_granted(generated)
                granted = gitserver.enroll_host_pubs()
                lines = gitserver._keys_file().read_text(
                    encoding='utf-8'
                ).splitlines()
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].endswith('ssh-ed25519 Z2VuZXJhdGVk generated'))
            self.assertEqual(granted, [])
            warn.assert_not_called()

    def test_non_utf8_public_key_is_skipped_without_changing_valid_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            ssh = home / '.ssh'
            generated = home / 'gitserver.pub'
            generated.write_text('ssh-ed25519 Z2VuZXJhdGVk generated\n', encoding='utf-8')
            (ssh / 'valid.pub').write_text('ecdsa-sha2-nistp256 dmFsaWQ= valid\n', encoding='utf-8')
            (ssh / 'binary.pub').write_bytes(b'ssh-ed25519 aW52YWxpZA== invalid\xb0\n')
            with self._patches(home), \
                 patch.object(gitserver, 'warn') as warn:
                gitserver.ensure_granted(generated)
                granted = gitserver.enroll_host_pubs()
                lines = gitserver._keys_file().read_text(
                    encoding='utf-8'
                ).splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].endswith('ssh-ed25519 Z2VuZXJhdGVk generated'))
            self.assertTrue(lines[1].endswith('ecdsa-sha2-nistp256 dmFsaWQ= valid'))
            self.assertEqual(granted, [ssh / 'valid.pub'])
            for line in lines:
                self.assertTrue(line.startswith('command="/usr/local/bin/git-serve",'))
                for restriction in ('no-port-forwarding', 'no-agent-forwarding', 'no-pty', 'no-X11-forwarding'):
                    self.assertIn(restriction, line)
            warn.assert_called_once()
            self.assertNotIn('aW52YWxpZA==', str(warn.call_args))

    def test_grant_is_idempotent_and_appends_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            pub = home / 'gitserver.pub'
            pub.write_text('ssh-ed25519 Z2VuZXJhdGVk generated\n', encoding='utf-8')
            with self._patches(home):
                self.assertTrue(gitserver.ensure_granted(pub))
                # Re-granting the same key blob is a no-op — and the
                # file keeps its inode for the ro bind mount.
                inode = gitserver._keys_file().stat().st_ino
                self.assertFalse(gitserver.ensure_granted(pub))
                self.assertEqual(gitserver._keys_file().stat().st_ino, inode)
                n_lines = len(
                    gitserver._keys_file().read_text().splitlines()
                )
            self.assertEqual(n_lines, 1)

    def test_read_only_grant_pins_the_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            pub = home / 'k.pub'
            pub.write_text('ssh-ed25519 S0VZ k\n', encoding='utf-8')
            with self._patches(home):
                gitserver.ensure_granted(pub, read_only=True)
                line = gitserver._keys_file().read_text().strip()
            self.assertTrue(
                line.startswith(
                    'command="/usr/local/bin/git-serve --read-only",'
                )
            )

    def test_comment_is_appended(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            pub = home / 'k.pub'
            pub.write_text('ssh-ed25519 S0VZ k\n', encoding='utf-8')
            with self._patches(home):
                gitserver.ensure_granted(pub, comment='myuser laptop')
                line = gitserver._keys_file().read_text().strip()
            self.assertTrue(
                line.endswith('ssh-ed25519 S0VZ k myuser laptop')
            )

    def test_legacy_authorized_keys_are_absorbed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            legacy = home / 'authorized_keys'
            legacy.write_text(
                'command="/usr/local/bin/git-serve" ssh-ed25519 T0xE one\n'
                'ssh-ed25519 VFdP two\n',  # bare lines get re-pinned
                encoding='utf-8',
            )
            with self._patches(home):
                gitserver._migrate_legacy_keys()
                lines = gitserver._keys_file().read_text().splitlines()
            self.assertFalse(legacy.exists())
            self.assertEqual(len(lines), 2)
            self.assertTrue(all(
                line.startswith('command="/usr/local/bin/git-serve",')
                for line in lines
            ))
            self.assertTrue(lines[0].endswith('ssh-ed25519 T0xE one'))
            self.assertTrue(lines[1].endswith('ssh-ed25519 VFdP two'))


class AgentDockerBuildTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ctx = self.root / 'context'
        for name in (
            'blue-agent', 'devin-acp', 'claude-acp', 'echo-acp',
            'opencode-acp', 'blue-utils',
        ):
            (self.root / name).mkdir()
        for name, value in (('_repo_root', self.root), ('_ctx_dir', self.ctx)):
            mock = patch.object(docker, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.enterContext(patch.object(docker, '_require_docker'))
        self.buildkit = self.enterContext(
            patch.object(docker, '_buildkit_available', return_value=True)
        )
        self.sh = self.enterContext(patch.object(docker, 'sh'))

    def test_buildkit_builds_repo_dockerfile(self):
        docker.cmd_build()
        argv = self.sh.call_args_list[-1].args[0]
        self.assertEqual(
            argv[argv.index('-f') + 1],
            str(self.root / 'docker' / 'agent' / 'Dockerfile'),
        )

    def test_legacy_builder_strips_cache_mounts(self):
        self.buildkit.return_value = False
        (self.root / 'docker' / 'agent').mkdir(parents=True)
        (self.root / 'docker' / 'agent' / 'Dockerfile').write_text(
            'FROM x\nRUN --mount=type=cache,target=/root/.npm \\\n'
            '    npm install -g pkg\n'
        )
        with patch.object(docker, 'warn') as warn:
            docker.cmd_build()
        warn.assert_called_once()
        argv = self.sh.call_args_list[-1].args[0]
        stripped = Path(argv[argv.index('-f') + 1])
        self.assertEqual(stripped.parent, self.ctx)
        text = stripped.read_text()
        self.assertNotIn('--mount', text)
        self.assertIn('RUN \\\n    npm install -g pkg', text)

    def test_repo_dockerfiles_order_sources_after_heavy_layers(self):
        agent = (ROOT / 'docker/agent/Dockerfile').read_text()
        src = agent.index('COPY .context/blue')
        for heavy in ('npm install -g', 'install_devin.sh', 'COPY .context/libexec'):
            self.assertLess(agent.index(heavy), src, heavy)
        director = (ROOT / 'docker/director/Dockerfile').read_text()
        self.assertLess(
            director.index('--no-install-project'),
            director.index('COPY .context/blue'),
        )
        for text in (agent, director):
            self.assertNotIn('uv:latest', text)

    def test_director_stages_manifests_tree(self):
        sec_ctx = self.root / 'sec-context'
        for f in ('pyproject.toml', 'uv.lock'):
            (self.root / f).write_text(f)
        (self.root / 'bluedirector').mkdir()
        (self.root / 'bluedirector' / 'server.py').write_text('')
        (self.root / 'bsec').mkdir()
        (self.root / 'scripts' / 'repo').mkdir(parents=True)
        (self.root / 'scripts' / 'repo' / 'blue-repo').write_text('')
        (self.root / 'port-keeper' / 'src' / 'port_keeper').mkdir(parents=True)
        (self.root / 'port-keeper' / 'src' / 'port_keeper' / 'client.py').write_text('')
        (self.root / 'blue-agent' / 'pyproject.toml').write_text('ba')
        (self.root / 'blue-agent' / 'mod.py').write_text('')
        with patch.object(docker, '_sec_ctx_dir', return_value=sec_ctx):
            docker.cmd_build(secretary=True)
        manifests = sorted(
            str(p.relative_to(sec_ctx / 'manifests'))
            for p in (sec_ctx / 'manifests').rglob('*') if p.is_file()
        )
        self.assertEqual(
            manifests,
            ['blue-agent/pyproject.toml', 'pyproject.toml', 'uv.lock'],
        )
        self.assertTrue((sec_ctx / 'blue' / 'blue-agent' / 'mod.py').is_file())
        self.assertTrue((sec_ctx / 'blue' / 'bluedirector' / 'server.py').is_file())

    def test_default_build_installs_pinned_devin(self):
        docker.cmd_build()
        argv = self.sh.call_args_list[-1].args[0]
        self.assertIn('DEVIN_VERSION=3000.13.4', argv)
        self.assertIn('DEVIN_LOCAL_BINARY=0', argv)

    def test_override_skips_download(self):
        binary = self.root / 'devin'
        binary.write_bytes(b'\x7fELF' + bytes(60))
        docker.cmd_build(devin_bin=str(binary))
        argv = self.sh.call_args_list[-1].args[0]
        self.assertIn('DEVIN_LOCAL_BINARY=1', argv)
        self.assertEqual((self.ctx / 'bin/devin').read_bytes(), binary.read_bytes())

    def test_missing_override_fails_before_staging(self):
        with self.assertRaisesRegex(BsecError, 'not a file'):
            docker.cmd_build(devin_bin=str(self.root / 'absent'))
        self.sh.assert_not_called()
        self.assertFalse(self.ctx.exists())

    def test_invalid_version_fails_before_staging(self):
        with self.assertRaisesRegex(BsecError, 'version'):
            docker.cmd_build(devin_version='../current')
        self.assertFalse(self.ctx.exists())

    def test_build_failure_propagates(self):
        self.sh.side_effect = BsecError('build failed')
        with self.assertRaisesRegex(BsecError, 'build failed'):
            docker.cmd_build()

    def test_cli_build_forwards_version(self):
        with patch.object(docker, 'cmd_build') as build:
            result = CliRunner().invoke(app, ['docker', 'build', '--devin-version', '3000.13.4'])
        self.assertEqual(result.exit_code, 0, result.output)
        build.assert_called_once_with(
            devin_bin=None, devin_version='3000.13.4', secretary=False
        )

    def test_cli_build_forwards_secretary(self):
        with patch.object(docker, 'cmd_build') as build:
            result = CliRunner().invoke(
                app, ['docker', 'build', '--secretary']
            )
        self.assertEqual(result.exit_code, 0, result.output)
        build.assert_called_once_with(
            devin_bin=None,
            devin_version=docker.DEFAULT_DEVIN_VERSION,
            secretary=True,
        )

    def test_cli_up_forwards_build(self):
        with patch.object(docker, 'cmd_up') as up:
            result = CliRunner().invoke(app, ['docker', 'up', '--env', 'dev', '--build'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(up.call_args.kwargs['build'])


class AgentDockerUpTest(unittest.TestCase):
    """`cmd_up` compose flow — image presence decides rebuild; the
    compose seam itself is stubbed (no daemon). The shared
    gitserver is probed-and-reused, never created by env `up`."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (
            ('_docker_dir', root),
            ('_require_docker', None), ('_resolve_env', 'dev'),
            ('_load_agent_config', {'agent': {'runner': {'agent_users': {
                'worker': {'runtime': 'docker', 'projects': {}}
            }}}}),
            ('_keypair', (Path('/fake/key'), Path('/fake/key.pub'))),
            # Shared infra probes — `up` registers its key into the
            # enrollment file and reuses the running gitserver.
            ('_container_running', True),
            ('_seed_dir', Path('/fake/seed')),
            ('_reserve_port', 8901), ('_write_credentials', None),
            ('_pk_grant', None), ('_sweep_legacy', []),
            ('_agent_image_stale', False),
        ):
            mock = patch.object(docker, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.enterContext(patch.object(gitserver, 'ensure_granted'))
        self.enterContext(
            patch.object(gitserver, 'probe', return_value=('ok', 8901, None))
        )
        self.image_ids = self.enterContext(
            patch.object(docker, '_image_id', return_value='img-x')
        )
        self.compose = self.enterContext(patch.object(docker, '_compose'))
        self.write = self.enterContext(
            patch.object(
                docker, '_write_project',
                return_value=(Path('/fake/compose.yaml'),
                              Path('/fake/.env')),
            )
        )
        self.build = self.enterContext(patch.object(docker, 'cmd_build'))

    def test_existing_images_reused(self):
        docker.cmd_up(env='dev')
        self.build.assert_not_called()
        # env project only — the shared gitserver is owned by
        # `bsec gitserver up`, not re-rendered by legacy-mode `up`.
        self.assertEqual(self.compose.call_count, 1)

    def test_env_up_fails_without_running_gitserver(self):
        with patch.object(
            gitserver, 'probe', return_value=('closed', 8901, None)
        ):
            with self.assertRaisesRegex(BsecError, 'gitserver up'):
                docker.cmd_up(env='dev')
        self.compose.assert_not_called()

    def test_env_up_fails_when_keeper_port_unresolved(self):
        with patch.object(
            gitserver, 'probe', return_value=('unresolved', None,
                                       'no registration for '
                                       'blue-director/shared/blue-gitserver')
        ):
            with self.assertRaisesRegex(BsecError, 'keeper role'):
                docker.cmd_up(env='dev')
        self.compose.assert_not_called()

    def test_no_docker_users_only_requires_gitserver_image(self):
        with patch.object(docker, '_load_agent_config', return_value={}):
            docker.cmd_up(env='dev')
        self.build.assert_not_called()
        self.image_ids.assert_called_once_with(docker.GIT_IMAGE)

    def test_missing_image_triggers_build(self):
        self.image_ids.return_value = ''
        docker.cmd_up(env='dev')
        self.build.assert_called_once()

    def test_explicit_build_even_with_images(self):
        docker.cmd_up(env='dev', build=True)
        self.build.assert_called_once()

    def test_failed_build_prevents_runtime_side_effects(self):
        self.image_ids.return_value = ''
        self.build.side_effect = BsecError('install failed')
        with patch.object(docker, '_keypair') as keypair:
            with self.assertRaisesRegex(BsecError, 'install failed'):
                docker.cmd_up(env='dev')
            keypair.assert_not_called()

    def test_agent_image_ids_come_from_built_image(self):
        # _image_id feeds the rendered env, not docker inspect calls —
        # compose renders it into each service's BLUE_IMAGE_ID.
        docker.cmd_up(env='dev')
        doc = self.write.call_args_list[-1].args[1]
        self.assertEqual(
            doc['services']['agent-worker']['environment'][
                'BLUE_IMAGE_ID'
            ],
            'img-x',
        )


class AgentDockerWrapperTest(unittest.TestCase):
    def test_wrapper_forwards_options_from_other_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts/setup').mkdir(parents=True)
            (root / '.venv/bin').mkdir(parents=True)
            wrapper = root / 'scripts/setup/build_agent_docker.sh'
            wrapper.write_text((ROOT / 'scripts/setup/build_agent_docker.sh').read_text())
            cli = root / '.venv/bin/python'
            cli.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
            cli.chmod(0o755)
            result = subprocess.run(
                ['bash', str(wrapper), '--devin-version', '3000.13.4'], cwd='/',
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['-m', 'bsec', 'docker', 'build', '--devin-version', '3000.13.4'])

    def test_missing_daemon_fails_without_build(self):
        with patch.object(docker.shutil, 'which', return_value='/fake/docker'), \
             patch.object(docker, '_docker', return_value=CompletedProcess([], 1, '', '')):
            with self.assertRaisesRegex(BsecError, 'daemon unreachable'):
                docker._require_docker()


class ColimaAutostartTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(docker, '_docker_dir', return_value=root))
        self.enterContext(patch.object(docker, '_load_agent_config', return_value={}))
        self.enterContext(patch.dict(os.environ, {'DOCKER_HOST': ''}))
        self.enterContext(patch.object(docker.sys, 'platform', 'darwin'))
        self.enterContext(patch.object(docker.shutil, 'which', side_effect=lambda name: f'/fake/{name}'))
        self.run = self.enterContext(patch.object(docker, '_docker'))
        self.run.side_effect = [
            CompletedProcess([], 1, '', ''),
            CompletedProcess([], 0, 'colima\n', ''),
            CompletedProcess([], 0, '', ''),
        ]
        self.sh = self.enterContext(patch.object(docker, 'sh'))
        self.sh.return_value = CompletedProcess([], 0, '{"name":"default","status":"Stopped","runtime":"docker"}\n', '')

    def test_up_opts_into_autostart(self):
        with patch.object(docker, '_require_docker', side_effect=BsecError('probe')) as require:
            with self.assertRaises(BsecError):
                docker.cmd_up()
        require.assert_called_once_with(start_colima=True)

    def test_stopped_default_profile_starts_without_switching_context(self):
        docker._require_docker(start_colima=True)
        self.sh.assert_any_call(['colima', 'start', '--activate=false', 'default'], capture=False)
        self.assertEqual(self.run.call_args.args, ('info',))

    def test_named_profile(self):
        self.run.side_effect = [CompletedProcess([], 1, '', ''), CompletedProcess([], 0, 'colima-blue\n', ''), CompletedProcess([], 0, '', '')]
        self.sh.return_value = CompletedProcess([], 0, '{"name":"blue","status":"Stopped","runtime":"docker"}\n', '')
        docker._require_docker(start_colima=True)
        self.sh.assert_any_call(['colima', 'start', '--activate=false', 'blue'], capture=False)

    def test_healthy_daemon_does_not_probe_colima(self):
        self.run.side_effect = None
        self.run.return_value = CompletedProcess([], 0, '', '')
        docker._require_docker(start_colima=True)
        self.sh.assert_not_called()

    def test_missing_colima_does_not_start_anything(self):
        with patch.object(docker.shutil, 'which', side_effect=lambda name: '/fake/docker' if name == 'docker' else None):
            with self.assertRaises(BsecError):
                docker._require_docker(start_colima=True)
        self.sh.assert_not_called()

    def test_no_autostart_for_build_only(self):
        with self.assertRaises(BsecError):
            docker._require_docker()
        self.sh.assert_not_called()

    def test_no_autostart_on_linux(self):
        with patch.object(docker.sys, 'platform', 'linux'):
            with self.assertRaises(BsecError):
                docker._require_docker(start_colima=True)
        self.sh.assert_not_called()

    def test_no_autostart_with_explicit_docker_host(self):
        with patch.dict(os.environ, {'DOCKER_HOST': 'ssh://remote'}):
            with self.assertRaises(BsecError):
                docker._require_docker(start_colima=True)
        self.sh.assert_not_called()

    def test_other_context_untouched(self):
        self.run.side_effect = [CompletedProcess([], 1, '', ''), CompletedProcess([], 0, 'desktop-linux\n', '')]
        with self.assertRaises(BsecError):
            docker._require_docker(start_colima=True)
        self.sh.assert_not_called()

    def test_running_missing_or_non_docker_profile_not_started(self):
        for listing in ('{"name":"default","status":"Running","runtime":"docker"}', '{}', 'not json', '{"name":"default","status":"Stopped","runtime":"containerd"}'):
            with self.subTest(listing=listing):
                self.run.side_effect = [CompletedProcess([], 1, '', ''), CompletedProcess([], 0, 'colima\n', '')]
                self.sh.reset_mock()
                self.sh.return_value = CompletedProcess([], 0, listing, '')
                with self.assertRaises(BsecError):
                    docker._require_docker(start_colima=True)
                self.assertEqual(self.sh.call_count, 1)

    def test_docker_rechecked_after_start(self):
        self.run.side_effect = [CompletedProcess([], 1, '', ''), CompletedProcess([], 0, 'colima\n', ''), CompletedProcess([], 1, '', '')]
        with self.assertRaisesRegex(BsecError, 'daemon unreachable'):
            docker._require_docker(start_colima=True)
        self.sh.assert_any_call(['colima', 'start', '--activate=false', 'default'], capture=False)

    def test_start_failure_propagates(self):
        self.sh.side_effect = [self.sh.return_value, BsecError('colima start failed')]
        with self.assertRaisesRegex(BsecError, 'colima start failed'):
            docker._require_docker(start_colima=True)


class DevinImageInstallerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='devin image ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'tools'
        self.bin.mkdir()
        self.env = {
            **os.environ,
            'PATH': f'{self.bin}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
            'DEVIN_INSTALL_ROOT': str(self.root / 'shared'),
            'DEVIN_BIN_DIR': str(self.root / 'bin'),
            'INSTALL_LOG': str(self.root / 'install.log'),
        }
        self.write_tool('gosu', '#!/bin/bash\necho "$*" >> "$INSTALL_LOG"\nshift\nexec "$@"\n')
        self.bundle = self.root / 'bundle.tar.gz'
        with tarfile.open(self.bundle, 'w:gz') as archive:
            for name, data, mode in (
                ('bin/devin', b'#!/bin/bash\nif [ "${1:-}" = setup ]; then echo "Error: Login canceled" >&2; exit 1; fi\necho fake-devin\n', 0o755),
                ('bin/resource', b'resource', 0o644),
            ):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                member.mode = mode
                archive.addfile(member, io.BytesIO(data))
        entry = {
            'url': 'https://static.devin.ai/cli/3000.13.4/bundle.tar.gz',
            'sha256': hashlib.sha256(self.bundle.read_bytes()).hexdigest(),
        }
        self.manifest = self.root / 'manifest.json'
        self.manifest.write_text(json.dumps({
            'version': '3000.13.4',
            'platforms': {f'{arch}-unknown-linux': entry for arch in ('x86_64', 'aarch64')},
        }))
        self.env.update(FAKE_MANIFEST=str(self.manifest), FAKE_BUNDLE=str(self.bundle))
        self.write_tool('curl', '''#!/bin/bash
set -eu
echo "$*" >> "$INSTALL_LOG"
case "$2" in
    */manifest.json) cp "$FAKE_MANIFEST" "$4" ;;
    */bundle.tar.gz) cp "$FAKE_BUNDLE" "$4" ;;
    *) echo "Unexpected installer or setup download" >&2; exit 1 ;;
esac
''')

    def write_tool(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def install(self, *args):
        return subprocess.run(
            ['bash', str(ROOT / 'docker/agent/install_devin.sh'), *args],
            env=self.env, capture_output=True, text=True, check=False,
        )

    def test_versioned_bundle_installs_without_login_and_smoke_checks(self):
        result = self.install('3000.13.4')
        self.assertEqual(result.returncode, 0, result.stderr)
        log = Path(self.env['INSTALL_LOG']).read_text()
        self.assertIn('https://static.devin.ai/cli/3000.13.4/manifest.json', log)
        self.assertNotIn('setup', log)
        self.assertEqual(log.count('nobody env'), 4)
        binary = (self.root / 'bin/devin').resolve()
        self.assertTrue(binary.is_file())
        self.assertTrue((binary.parent / 'resource').is_file())
        self.assertTrue(binary.is_relative_to((self.root / 'shared').resolve()))

    def test_download_failure_is_not_hidden(self):
        self.write_tool('curl', '#!/bin/bash\nexit 22\n')
        result = self.install('3000.13.4')
        self.assertEqual(result.returncode, 22)
        self.assertFalse((self.root / 'bin/devin').exists())

    def test_bundle_checksum_failure_is_not_hidden(self):
        self.bundle.write_bytes(b'corrupt bundle')
        result = self.install('3000.13.4')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stderr)
        self.assertFalse((self.root / 'bin/devin').exists())

    def test_manifest_version_mismatch_is_rejected(self):
        manifest = json.loads(self.manifest.read_text())
        manifest['version'] = 'wrong-version'
        self.manifest.write_text(json.dumps(manifest))
        result = self.install('3000.13.4')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('version or architecture mismatch', result.stderr)

    def test_macos_override_rejected_without_download(self):
        binary = self.root / 'macos'
        binary.write_bytes(b'\xcf\xfa\xed\xfe' + bytes(60))
        result = self.install('3000.13.4', '1', str(binary))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Linux ELF64', result.stderr)
        self.assertFalse(Path(self.env['INSTALL_LOG']).exists())

    def test_foreign_architecture_override_rejected(self):
        binary = self.root / 'foreign'
        binary.write_bytes(b'\x7fELF\x02\x01' + bytes(12) + b'\xff\xff')
        result = self.install('3000.13.4', '1', str(binary))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('architecture', result.stderr)

    def test_override_bypasses_network(self):
        binary = self.root / 'devin'
        binary.write_text('#!/bin/bash\necho custom-devin\n')
        self.write_tool('python3', '#!/bin/bash\nexit 0\n')
        result = self.install('3000.13.4', '1', str(binary))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('https://', Path(self.env['INSTALL_LOG']).read_text())

    def test_smoke_failure_aborts_installation(self):
        self.write_tool('gosu', '#!/bin/bash\nexit 19\n')
        result = self.install('3000.13.4')
        self.assertEqual(result.returncode, 19)


class DockerUsersUrlsTest(unittest.TestCase):
    """`bsec docker users|urls` — the launcher's detection surface:
    names for the log-tail windows, keeper-published URLs for
    BLUEDIRECTOR_DOCKER_SIDECARS."""

    def _config(self, tmp) -> str:
        path = Path(tmp) / 'dev.agent_config.yaml'
        path.write_text(
            'agent:\n'
            '  runner:\n'
            '    agent_users:\n'
            '      worker: {runtime: docker}\n'
            '      host: {}\n',
            encoding='utf-8',
        )
        return str(path)

    def test_users_lists_only_docker_runtimes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                docker.cmd_users(
                    config_path=self._config(tmp), env='dev'
                ),
                ['worker'],
            )

    def test_users_empty_without_docker_runtimes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'dev.agent_config.yaml'
            path.write_text('agent: {}\n', encoding='utf-8')
            self.assertEqual(
                docker.cmd_users(config_path=str(path), env='dev'), []
            )

    def test_urls_maps_users_to_keeper_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                docker, '_reserve_port', return_value=8027
            ) as reserve:
                urls = docker.cmd_urls(
                    config_path=self._config(tmp), env='dev'
                )
        self.assertEqual(
            urls, {'worker': 'http://127.0.0.1:8027'}
        )
        reserve.assert_called_once_with(
            'blue-director', 'dev', 'blue-agent-worker', quiet=True
        )


if __name__ == '__main__':
    unittest.main()
