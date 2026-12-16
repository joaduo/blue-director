"""bdockerlib — the Docker-first install/lifecycle implementation behind
``scripts/bdocker/bdocker`` and ``scripts/bdocker/install``.

Modules:

- ``paths``     — repo/config/state/bin locations (stdlib only)
- ``services``  — the one declarative service table + group expansion
- ``envs``      — fixed (dev/beta), custom and ephemeral env model
- ``config``    — Docker-first config seeding + reading (seeding is stdlib)
- ``runner``    — subprocess seam (dry-run + test recording)
- ``keeper``    — Port Keeper over HTTP (the vendored stdlib client)
- ``probe``     — health probes, port occupancy, listener ownership
- ``doctor``    — config validation + drift detection
- ``lifecycle`` — up/start/stop/restart/build/status/logs orchestration
- ``ephemeral`` — keeper-allocated throwaway envs
- ``cli``       — the Typer CLI
- ``installer`` — ``scripts/bdocker/install`` (stdlib only)
"""
