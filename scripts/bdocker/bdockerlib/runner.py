"""Subprocess seam — every external command goes through ``Runner`` so
tests can record argv (``RecordingRunner``) and operators can preview
(``--dry-run``)."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class Runner:
    dry_run: bool = False
    verbose: bool = False
    base_env: dict = field(default_factory=lambda: dict(os.environ))

    def env(self, extra: dict | None = None) -> dict:
        env = dict(self.base_env)
        if extra:
            env.update({k: v for k, v in extra.items() if v is not None})
        return env

    def run(self, argv, *, env: dict | None = None, capture: bool = True,
            mutating: bool = True, cwd: str | None = None) -> Result:
        """Run argv. ``capture=False`` streams to the terminal.
        ``mutating=False`` marks read-only probes that still run under
        --dry-run (status/doctor need real answers)."""
        argv = [str(a) for a in argv]
        if self.dry_run and mutating:
            print(f"+ {shlex.join(argv)}")
            return Result(0)
        if self.verbose:
            print(f"+ {shlex.join(argv)}", file=sys.stderr)
        try:
            proc = subprocess.run(
                argv, env=self.env(env), cwd=cwd, text=True,
                stdout=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE if capture else None,
            )
        except FileNotFoundError as e:
            return Result(127, "", str(e))
        return Result(proc.returncode, proc.stdout or "", proc.stderr or "")

    def out(self, argv, **kw) -> str | None:
        """stdout of a read-only command, None on failure."""
        r = self.run(argv, mutating=False, **kw)
        return r.stdout.strip() if r.returncode == 0 else None


class RecordingRunner(Runner):
    """Test double: records argv, answers from a ``responses`` map of
    argv-prefix tuple -> Result (longest prefix wins)."""

    def __init__(self, responses: dict | None = None):
        super().__init__(base_env={})
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []
        self.responses = dict(responses or {})

    def run(self, argv, *, env=None, capture=True, mutating=True, cwd=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        self.envs.append(dict(env or {}))
        best = None
        for prefix, res in self.responses.items():
            if tuple(argv[: len(prefix)]) == tuple(prefix):
                if best is None or len(prefix) > len(best[0]):
                    best = (prefix, res)
        if best is None:
            return Result(0)
        res = best[1]
        return res(argv) if callable(res) else res
