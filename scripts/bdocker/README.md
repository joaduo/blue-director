# bdocker — Docker-first install + lifecycle

```sh
scripts/bdocker/install [--check] [--web] [--env NAME]
bdocker -e dev [--echo]            # up (default action; publishes on the tailnet)
bdocker -e dev -S | doctor | logs dr -f | -k env
bdocker -e dev --no-tailscale      # up without the tailnet publication
bdocker env up --ttl 24h | env status | env down
```

- `install`: a stdlib-only Python bootstrap. It never needs sudo and never
  creates OS users.
- `bdocker`: a Typer CLI that runs under the repo `.venv` and re-executes
  itself there when needed.
- `bdockerlib/`: the implementation. `services.py` holds the service table.

Full operator documentation is in `docs/operations/bdocker.md`. Tests are in
`tests/test_bdocker.py`.
