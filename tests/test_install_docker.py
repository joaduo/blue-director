import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/e2e/test_install_docker.sh"


class DockerHarnessTest(unittest.TestCase):
    """Host-runner behaviour with a fake docker executable; no daemon needed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="blue docker test ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.docker_log = self.home / "docker.log"
        # Fake docker: succeeds by default, records every invocation.
        self._write("docker", """#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
if [ "$1" = manifest ]; then
  echo '{"manifests":[{"digest":"sha256:aaa","platform":{"architecture":"amd64"}},{"digest":"sha256:bbb","platform":{"architecture":"arm64"}}]}'
  exit 0
fi
for a in "$@"; do
  case "$a" in
    info) echo "aarch64"; exit 0 ;;
    show) echo "colima"; exit 0 ;;
    inspect) echo "0"; exit 0 ;;
    wait|logs) exit 0 ;;
    build|run|rm|context) exit 0 ;;
  esac
done
exit 0
""")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin:/opt/homebrew/bin",
            "DOCKER_LOG": str(self.docker_log),
        }

    def _write(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)
        return path

    def run_runner(self, *args, cwd=ROOT):
        return subprocess.run(
            ["bash", str(RUNNER), *args], env=self.env, cwd=cwd,
            check=False, capture_output=True, text=True, timeout=60,
        )

    def calls(self):
        return self.docker_log.read_text() if self.docker_log.exists() else ""

    def test_daemon_unreachable_fails_before_build(self):
        self._write("docker", '#!/bin/bash\necho "docker $*" >> "$DOCKER_LOG"\n'
                              'if [ "$1" = info ] || [ "$2" = info ] 2>/dev/null; then exit 1; fi\nexit 0\n')
        result = self.run_runner("--tests", "install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("daemon unreachable", result.stderr)
        self.assertNotIn("docker build", self.calls())

    def test_default_is_arm64_core_head(self):
        result = self.run_runner()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("effective stages : install,repeat,unit,build,lifecycle", result.stdout)
        self.assertIn("platform       : linux/arm64 (expect aarch64)", result.stdout)
        self.assertIn("source         : committed-head", result.stdout)
        self.assertIn("docker build --platform linux/arm64", self.calls())
        self.assertIn("--expect-arch aarch64", self.calls())

    def test_explicit_amd64(self):
        result = self.run_runner("--platform", "linux/amd64", "--tests", "install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--platform linux/amd64", self.calls())
        self.assertIn("--expect-arch x86_64", self.calls())

    def test_stage_dependency_expansion(self):
        result = self.run_runner("--tests", "build")
        self.assertIn("effective stages : install,build", result.stdout)
        result = self.run_runner("--tests", "lifecycle")
        self.assertIn("effective stages : install,lifecycle", result.stdout)
        result = self.run_runner("--tests", "install")
        self.assertIn("effective stages : install", result.stdout)

    def test_ambiguous_flag_combo_rejected(self):
        result = self.run_runner("--tests", "install,build", "--e2e")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot be combined", result.stderr)

    def test_unknown_stage_rejected(self):
        result = self.run_runner("--tests", "install,party")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown stage: party", result.stderr)

    def test_android_requires_explicit_amd64(self):
        result = self.run_runner("--tests", "android")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("linux/amd64", result.stderr)
        result = self.run_runner("--android")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("explicit --platform", result.stderr)

    def test_android_runs_separate_container_on_amd64(self):
        result = self.run_runner("--platform", "linux/amd64", "--tests", "android")
        self.assertIn("effective stages : android", result.stdout)
        self.assertNotIn("--tests install", self.calls())
        self.assertIn("-android", self.calls())

    def test_include_uncommitted_opt_in(self):
        marker = ROOT / "docker-test-uncommitted-marker.txt"
        marker.write_text("probe\n")
        self.addCleanup(marker.unlink)
        result = self.run_runner("--include-uncommitted", "--tests", "install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("source mode    : worktree", result.stdout)

    def test_committed_head_excludes_dirty_tree(self):
        marker = ROOT / "docker-test-dirty-marker.txt"
        marker.write_text("probe\n")
        self.addCleanup(marker.unlink)
        result = self.run_runner("--tests", "install")
        self.assertIn("committed-head", result.stdout)
        self.assertIn("uncommitted/untracked changes — excluded", result.stdout)

    def test_snapshot_excludes_secrets_and_native(self):
        secret = ROOT / "local.env"
        secret.write_text("SECRET=1\n")
        self.addCleanup(secret.unlink)
        ctx_listing = self.home / "ctx.txt"
        manifest = '{"manifests":[{"digest":"sha256:aaa","platform":{"architecture":"amd64"}},{"digest":"sha256:bbb","platform":{"architecture":"arm64"}}]}'
        self._write("docker", f"""#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
if [ "$1" = manifest ]; then
  echo '{manifest}'
  exit 0
fi
if [ "$1" = build ]; then
  last="${{!#}}"
  (cd "$last" && find . -type f | sort) > "{ctx_listing}"
fi
for a in "$@"; do
  case "$a" in
    info) echo "aarch64"; exit 0 ;;
    show) echo "colima"; exit 0 ;;
    inspect) echo "0"; exit 0 ;;
    wait|logs) exit 0 ;;
    build|run|rm|context) exit 0 ;;
  esac
done
exit 0
""")
        result = self.run_runner("--include-uncommitted", "--tests", "install")
        self.assertEqual(result.returncode, 0, result.stderr)
        listing = ctx_listing.read_text()
        self.assertIn("./app/scripts/install", listing)
        self.assertNotIn("local.env", listing)
        self.assertNotIn(".venv", listing)
        self.assertNotIn("node_modules", listing)

    def test_cleanup_removes_owned_containers(self):
        result = self.run_runner("--tests", "install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker rm -f blue-install-", self.calls())
        self.assertNotIn("system prune", self.calls())

    def test_keep_retains_containers(self):
        result = self.run_runner("--tests", "install", "--keep")
        self.assertNotIn("docker rm -f", self.calls())
        self.assertIn("kept containers:", result.stdout)
        self.assertIn("cleanup:", result.stdout)

    def test_reports_exported(self):
        result = self.run_runner("--tests", "install")
        self.assertIn("reports:", result.stdout)
        report_dir = Path(result.stdout.split("reports: ")[-1].strip())
        self.assertTrue((report_dir / "run-summary.txt").exists())
        self.assertIn("platform", (report_dir / "run-summary.txt").read_text())

    def test_failing_stage_propagates_exit_code(self):
        self._write("docker", """#!/bin/bash
echo "docker $*" >> "$DOCKER_LOG"
if [ "$1" = manifest ]; then
  echo '{"manifests":[{"digest":"sha256:aaa","platform":{"architecture":"amd64"}},{"digest":"sha256:bbb","platform":{"architecture":"arm64"}}]}'
  exit 0
fi
prev=""
for a in "$@"; do
  if [ "$prev" = inspect ]; then echo "7"; exit 0; fi
  case "$a" in
    info) echo "aarch64"; exit 0 ;;
    show) echo "colima"; exit 0 ;;
    wait|logs) exit 0 ;;
  esac
  prev="$a"
done
exit 0
""")
        result = self.run_runner("--tests", "install")
        self.assertEqual(result.returncode, 1)
        self.assertIn("core stages exit: 7", result.stdout)


if __name__ == "__main__":
    unittest.main()
