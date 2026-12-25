"""tailscale.py — Tailscale Serve remote access to this env's stack.

`tail` is a control service, not a window: `tailscale serve --bg`
stores the mounts inside tailscaled, so there is nothing to attach to
and no port of its own. Ops are pure control:
  -s tail   publish this env's mounts (idempotent — re-mounts replace)
  -r tail   unpublish + republish
  -k tail   unpublish this env's :$TS_PORT mounts (other ports stay)
  -S tail   mounts, per-backend reachability and the public URL
The key joins the `env` group only while TS_PORT is set (svc_group).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile

from bdockerlib import tailscale as _ts


class TailscaleMixin:
    def ts_cli(self):
        # The canonical resolver — PATH (this launcher's captured
        # environ) first, the Tailscale.app bundle second.
        return _ts.cli(path=self.environ.get("PATH", "")) or ""

    def ts_run(self, *argv):
        """Run a tailscale command with a time limit — `serve` waits on
        a prompt when HTTPS certificates aren't enabled for the
        tailnet yet. Output goes to TS_LOG; rc 124 on timeout."""
        with open(self.ts_log, "w") as log:
            proc = subprocess.Popen(argv, stdout=log,
                                    stderr=subprocess.STDOUT,
                                    env=dict(self.environ))
            try:
                return proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return 124

    def _ts_log_lines(self):
        try:
            with open(self.ts_log) as fh:
                return fh.read().splitlines()
        except OSError:
            return []

    def _ts_mktemp(self):
        fd, path = tempfile.mkstemp(prefix="bluebutton-ts.")
        os.close(fd)
        self.ts_log = path

    # The machine's tailnet URL for this env's port, resolved from the
    # live serve config; TAILNET_NAME (the launcher's export) is the
    # fallback.
    def ts_url(self, ts):
        out = self.run([ts, "serve", "status"], capture=True)
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                m = re.match(r"^(https://\S+)", line)
                if not m:
                    continue
                host = m.group(1)[len("https://"):]
                p = host.rsplit(":", 1)[-1] if ":" in host else "443"
                if p == str(self.ts_port):
                    return m.group(1)
        if self.environ.get("TAILNET_NAME"):
            return f"https://{self.environ['TAILNET_NAME']}:{self.ts_port}"
        return f"https://<machine>.ts.net:{self.ts_port}"

    # The DNS name `serve status` binds to :$TS_PORT — '' when no block
    # matches (mounts not applied yet, or other ports only).
    def ts_serve_host(self, ts):
        out = self.run([ts, "serve", "status"], capture=True)
        if out.returncode != 0:
            return ""
        for line in out.stdout.splitlines():
            m = re.match(r"^https://(\S+)", line)
            if not m:
                continue
            netloc = m.group(1)
            p = netloc.rsplit(":", 1)[-1] if ":" in netloc else "443"
            if p == str(self.ts_port):
                return netloc.rsplit(":", 1)[0] if ":" in netloc else netloc
        return ""

    # The hostname this env is reachable at on the tailnet — the live
    # serve config once mounted, else the machine's own MagicDNS name
    # (`status --json` Self.DNSName): a first-boot client window builds
    # before `-s tail` applies, but the name is knowable the moment the
    # machine joins. '' without --ts-port, without the CLI, or before
    # the machine logs into a tailnet.
    def ts_client_host(self):
        if not self.ts_port:
            return ""
        ts = self.ts_cli()
        if not ts:
            return ""
        host = self.ts_serve_host(ts)
        if host:
            return host
        out = self.run([ts, "status", "--json"], capture=True)
        if out.returncode == 0:
            try:
                dns = (json.loads(out.stdout).get("Self") or {}) \
                    .get("DNSName", "")
            except ValueError:
                dns = ""
            if dns:
                return dns.rstrip(".")
        return ""

    # `path backend-port` pairs of this env's :$TS_PORT block — the
    # canonical bdockerlib `serve status` parser:
    #   https://<host>[:<port>] (tailnet only)
    #   |-- /agent proxy http://127.0.0.1:8766
    def ts_serve_mounts(self, ts):
        proc = self.run([ts, "serve", "status"], capture=True)
        if proc.returncode != 0:
            return []
        return [(path, str(_ts.target_port(target)))
                for path, target
                in _ts.mounts(proc.stdout, self.ts_port).items()]

    # Publish this env's mounts. A service mounts when this run
    # launches it (RUN_* window flag) OR its backend port already
    # answers — the second case covers docker runtimes. Secagent stays
    # internal (never mounted). Failures are loud.
    def ts_serve_apply(self):
        if not self.ts_port:
            return 0
        ts = self.ts_cli()
        if not ts:
            cli_hint = (
                "install tailscale or open Tailscale.app"
                if sys.platform == "darwin" else "install tailscale"
            )
            self.ts_warn = (f"tailscale CLI not found — {cli_hint}, "
                            "then republish: -s tail")
            print(f"tailscale → {self.ts_warn}", file=sys.stderr)
            return 1
        self._ts_mktemp()
        if self.ts_run(ts, "status") != 0:
            first = (self._ts_log_lines() or [""])[0]
            up_hint = (
                "open Tailscale.app"
                if sys.platform == "darwin" else "start tailscaled"
            )
            self.ts_warn = (f"tailscaled unreachable ({first}) — {up_hint}"
                            f", then republish: -s tail")
            print(f"tailscale → {self.ts_warn}", file=sys.stderr)
            os.unlink(self.ts_log)
            self.ts_log = "/dev/null"
            return 1
        url = self.ts_url(ts)
        skipped, failed = [], []
        specs = [("/", self.client_port, self.run_client),
                 ("/agent", self.agent_port, self.run_agent),
                 ("/voice", self.voice_port, self.run_voice)]
        for path, port, run in specs:
            if run != 1 and self.ss("port_open", port).returncode != 0:
                skipped.append(path)
                continue
            if path == "/":
                rc = self.ts_run(ts, "serve", "--bg",
                                 f"--https={self.ts_port}",
                                 f"http://127.0.0.1:{port}")
            else:
                rc = self.ts_run(ts, "serve", "--bg",
                                 f"--https={self.ts_port}",
                                 "--set-path", path,
                                 f"http://127.0.0.1:{port}")
            if rc == 0:
                continue
            print(f"tailscale → could not publish {path} on "
                  f":{self.ts_port}:", file=sys.stderr)
            for line in self._ts_log_lines():
                print(f"    {line}", file=sys.stderr)
            failed.append(path)
        try:
            os.unlink(self.ts_log)
        except OSError:
            pass
        self.ts_log = "/dev/null"
        if skipped:
            print(f"tailscale → skipped mount(s): {' '.join(skipped)} — "
                  f"no backend listening", file=sys.stderr)
        if failed:
            self.ts_warn = (f"tailscale mount(s) failed: {' '.join(failed)} "
                            f"— env not fully published on {url} "
                            f"(republish: -s tail)")
            print(f"tailscale → {self.ts_warn}", file=sys.stderr)
            return 1
        if skipped:
            self.ts_warn = (f"tailscale published on {url} — skipped "
                            f"mounts with no listener: {' '.join(skipped)} "
                            f"(republish: -s tail)")
        print(f"tailscale → published on {url}")
        return 0

    # Remove this env's mounts only — other ports' config stays.
    def ts_serve_remove(self):
        if not self.ts_port:
            return 0
        ts = self.ts_cli()
        if not ts:
            print(f"tailscale → CLI not found — :{self.ts_port} mounts "
                  f"(if any) stay in tailscaled; remove later with "
                  f"-k tail", file=sys.stderr)
            return 1
        self._ts_mktemp()
        rc = 0
        for path in ("/agent", "/voice"):
            if self.ts_run(ts, "serve", f"--https={self.ts_port}",
                           "--set-path", path, "off") != 0:
                rc = 1
        if self.ts_run(ts, "serve", f"--https={self.ts_port}", "off") != 0:
            rc = 1
        if rc == 0:
            print(f"tailscale → unpublished :{self.ts_port}")
        else:
            print(f"tailscale → could not remove :{self.ts_port} mounts:",
                  file=sys.stderr)
            for line in self._ts_log_lines():
                print(f"    {line}", file=sys.stderr)
        try:
            os.unlink(self.ts_log)
        except OSError:
            pass
        self.ts_log = "/dev/null"
        return rc

    # One status line in the whole-stack report ("published / not
    # published / CLI not found / backends down"), or — with
    # detail=True — the -S tail detail: the URL plus every mount's
    # backend reachability. rc=1 means the env is not in its declared
    # published state.
    def ts_serve_status(self, detail=""):
        if not self.ts_port:
            if detail:
                print(f"  {'tailnet':<10} {'-':<5}  not enabled — this "
                      f"env has no tailnet port (pass --ts-port, or "
                      f"launch via bdirector/bdocker defaults)")
            return 0
        ts = self.ts_cli()
        if not ts:
            hint = (
                "install tailscale or open Tailscale.app"
                if sys.platform == "darwin" else "install tailscale"
            )
            print(f"  {'tailnet':<10} :{self.ts_port:<5} FAIL — tailscale "
                  f"CLI not found ({hint})")
            return 1
        mounts = self.ts_serve_mounts(ts)
        if not mounts:
            print(f"  {'tailnet':<10} :{self.ts_port:<5} not published — "
                  f"republish with -s tail")
            return 1
        url = self.ts_url(ts)
        if detail:
            print(f"  {'tailnet':<10} :{self.ts_port:<5} published — {url}")
        rc = 0
        bad = []
        listed = []
        for path, tport in mounts:
            listed.append(path)
            if self.ss("port_open", tport).returncode == 0:
                if detail:
                    print(f"    {path:<8} → 127.0.0.1:{tport:<6} ok")
            else:
                if detail:
                    print(f"    {path:<8} → 127.0.0.1:{tport:<6} "
                          f"BACKEND DOWN")
                bad.append(path)
                rc = 1
        if not detail:
            if rc == 0:
                print(f"  {'tailnet':<10} :{self.ts_port:<5} published "
                      f"({' '.join(listed)}) — {url}")
            else:
                print(f"  {'tailnet':<10} :{self.ts_port:<5} published, "
                      f"backend(s) down: {' '.join(bad)} — {url}")
        return rc

    # The `tail` control service — no window, no port column, no
    # .hist; ops map straight onto this env's Tailscale Serve mount
    # set.
    def svc_tail_op(self, op):
        if op == "start":
            if not self.ts_port:
                print("tail: this env has no tailnet port (no --ts-port) "
                      "— nothing to publish")
                return 0
            return self.ts_serve_apply()
        if op == "restart":
            if not self.ts_port:
                print("tail: this env has no tailnet port (no --ts-port) "
                      "— nothing to republish")
                return 0
            self.ts_serve_remove()
            return self.ts_serve_apply()
        if op == "stop":
            if not self.ts_port:
                print("tail: this env has no tailnet port (no --ts-port) "
                      "— nothing to unpublish")
                return 0
            return self.ts_serve_remove()
        if op == "status":
            return self.ts_serve_status("detail")
        return 0
