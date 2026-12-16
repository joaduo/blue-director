# blauncher — the bluebutton stack launcher

The Python port of `scripts/run_blue_director.sh`: boots the
bluedirector stack (voice server, director, blue-agent sidecars, vite
client, optional BlueHUD, telegram/sms clients) into the windows of a
`bluebutton[-ENV]` session and runs its service ops.

```sh
scripts/blauncher/blauncher [-e ENV]          # boot the env's session
scripts/blauncher/blauncher -e dev -x         # attach (screen backend;
                                              # daemon backend tails the
                                              # session's logs)
scripts/blauncher/blauncher -e dev -x <svc>   # attach to the service's
                                              # window (screen -x -p) or
                                              # follow its log when it has
                                              # none — docker logs -f for
                                              # containers, tail -f for
                                              # file/daemon logs
scripts/blauncher/blauncher -e dev -s|-b|-r|-k|-S <svc[,svc...]>
scripts/blauncher/blauncher -ls               # the service table
```

A bare `-S` reports the env's services plus the shared probes
(`pkeeper`, `stt`, `gitserver`, `android` — the last two report-only:
a host without docker/adb doesn't fail the stack). `-S and` / `-S git`
echo `bsec android|gitserver status` verbatim.

- `blauncher`: a bash entry shim — resolves the repo root, re-execs the
  project `.venv` (or `uv run`) with a `BLAUNCHER_NO_REEXEC` guard, and
  hands off to `blauncherlib.cli`.
- `blauncherlib/`: the implementation, split like `scripts/bdocker/` —
  `state.py` (LauncherState + subprocess plumbing), `services.py` (the
  14-row service table + env_services resolution), `sessions.py` (the
  screen_stack shim client + window mechanics), `docker.py`,
  `keeper.py` (port-keeper/gitserver + identity minting), `builders.py`
  (the per-service window command strings), `ops.py` (the -s/-b/-r/-k
  engine), `tailscale.py` (the `tail` control service), `status.py`,
  `launch.py` (boot/teardown orchestration), `cli.py` (parsing +
  validation).
- The screen-stack boundary is `port-keeper/scripts/screen_stack.sh`,
  reached through `screen_stack_shim.sh` (argv dispatcher: one
  `screen_stack_<fn>` per call). `SCREEN_STACK_*` configuration rides
  the subprocess environment; window env is inlined into the command
  strings the builders emit.
- Tests live in `tests/test_run_blue_director.py`, including a parity
  harness that diffs the Python builders' shell strings against the
  same builders of the frozen bash script (pinned to the cutover
  commit).

## Fallback switch

`scripts/run_blue_director.sh` remains in the repo, frozen — the
manual fallback. `scripts/bdirector`, `scripts/bdev` and
`scripts/e2e/e2e-env-reset.sh` pick the implementation through one
`LAUNCHER` variable at each exec site; the commented line flips back
to bash. New lifecycle work lands here, in Python — the bash script
receives no further feature mirrors.
