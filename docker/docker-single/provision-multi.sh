#!/usr/bin/env bash
# provision-multi.sh — in-container provisioning for the docker-single
# host-multi lane (inner_users: multi). Runs as root on top of
# provision.sh (toolchain + file-mode keeper + port pins + git lane);
# stack.sh runs it on `up`/`reset` with DS_INNER_USERS=multi.
#
# Everything goes through the REAL host-multi provisioning path —
# `bsec user add` (useradd, the blueagents group, libexec wrappers,
# args-pinned sudoers, the per-type home-setup scripts) — the lane
# exists to prove that path end-to-end on Linux, not to re-implement
# it.
#
# The seed is the outer agent_config.yaml's agent.docker_single block
# (mounted read-only at /outer-config/ by stack.sh) — `secretary` +
# `users` — falling back to docker/docker-single/users.yaml. `{env}`
# placeholders in seed values substitute the env name, so one seed
# serves every env (the e2e `leg` lane included).
#
# Git lanes (DS_GIT, same as provision.sh):
#   gitserver — repos land in the in-container store via the
#     blue-gitserver-init wire verb; repo: URLs are
#     ssh://git@127.0.0.1:<port>/<name>.git
#   shared    — repo: URLs point at the host store
#     ssh://git@host.docker.internal:<port>/<name>.git; repos must
#     already exist there (the lane never seeds a shared store)
#   local     — canonical repos are plain paths under /root/src,
#     seeded with git init (no store involved)
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"

SRC=/src
DS_ENV="${DS_ENV:-leg}"
DS_GIT="${DS_GIT:-gitserver}"
DS_GIT_PORT="${DS_GIT_PORT:-8011}"
DS_GIT_HOST="${DS_GIT_HOST:-127.0.0.1}"
# The orchestrator account — docker-single's root, the release image's
# `blue`. `bsec user add` pins the sudoers fragment + blueagents
# membership to CALLER ($USER/$LOGNAME), and its config resolves under
# $HOME — both must name the service account, not the invoking root.
DS_SVC_USER="${DS_SVC_USER:-root}"
DS_SVC_HOME="${DS_SVC_HOME:-/root}"
export USER="$DS_SVC_USER" LOGNAME="$DS_SVC_USER" HOME="$DS_SVC_HOME"
CONF="$DS_SVC_HOME/.config/blue-director"
SEED="$SRC/docker/docker-single/users.yaml"
OUTER=/outer-config/agent_config.yaml    # stack.sh mounts when present
VENV_PY="$SRC/.venv/bin/python"
BSEC="$SRC/scripts/bsec"
RECORDS="$(mktemp /tmp/multi-seed.XXXXXX)"
trap 'rm -f "$RECORDS"' EXIT

[ "$(id -u)" = 0 ] \
  || { echo "provision-multi: must run as root" >&2; exit 1; }
[ -x "$VENV_PY" ] \
  || { echo "provision-multi: $VENV_PY missing — run provision.sh first" >&2; exit 1; }
[ "$DS_GIT" != gitserver ] || timeout 2 bash -c \
  "exec 3<>/dev/tcp/127.0.0.1/$DS_GIT_PORT" 2>/dev/null \
  || { echo "provision-multi: gitserver lane needs sshd up first" \
         "(provision-gitserver.sh)" >&2; exit 1; }

# -- render the seed ----------------------------------------------------
# One python pass emits both artifacts:
#   <env>.agent_config.yaml  host-multi shape — agent.secretary.user +
#                            runner agent_users (host runtimes; every
#                            `runtime:` key is stripped — no DinD
#                            inside the sandbox)
#   records file             tab-separated rows bash consumes below:
#     repo <TAB> path <TAB> branch         local lane: init+commit
#     repo-store <TAB> name.git <TAB> branch   gitserver lane: store verb
#     user <TAB> name <TAB> agent|secretary  `bsec user add` calls
#     home <TAB> project_path              the secretary workspace —
#                                          becomes the lane's --home
"$VENV_PY" - "$SEED" "$OUTER" "$CONF" "$DS_ENV" "$DS_GIT" \
    "$DS_GIT_HOST" "$DS_GIT_PORT" > "$RECORDS" <<'PY'
import sys
from pathlib import Path, PurePosixPath

import yaml

(seed_path, outer_path, conf_dir, env, git_mode,
 git_host, git_port) = (Path(sys.argv[1]), Path(sys.argv[2]),
                        Path(sys.argv[3]), *sys.argv[4:8])

seed = yaml.safe_load(seed_path.read_text(encoding="utf-8")) or {}
# The outer config is the seed carrier: agent.docker_single.{secretary,
# users} overrides the file seed wholesale when present.
if outer_path.is_file():
    outer = yaml.safe_load(outer_path.read_text(encoding="utf-8")) or {}
    ds = (outer.get("agent") or {}).get("docker_single") or {}
    if ds.get("secretary"):
        seed["secretary"] = ds["secretary"]
    if ds.get("users"):
        seed["users"] = ds["users"]


def subst(v):
    # {env} placeholders make one seed reusable across envs.
    if isinstance(v, str):
        return v.replace("{env}", env)
    if isinstance(v, dict):
        return {k: subst(x) for k, x in v.items()}
    if isinstance(v, list):
        return [subst(x) for x in v]
    return v


seed = subst(seed)
sec = seed.get("secretary") or {}
users = seed.get("users") or []
if not sec or not users:
    raise SystemExit("docker-single seed: need a `secretary` block and `users`")


def repo_ref(path):
    """The repo: URL for a seed path under this git lane."""
    name = PurePosixPath(str(path)).name
    if not name.endswith(".git"):
        name += ".git"
    if git_mode in ("gitserver", "shared"):
        return f"ssh://git@{git_host}:{git_port}/{name}"
    return str(path)            # local — the path is the canonical repo


sec_path = sec["path"]
project_path = (
    sec_path if sec_path.startswith("/")
    else f"/home/{sec['name']}/"
         f"{sec_path[2:] if sec_path.startswith('~/') else sec_path}"
)

agent_config = {
    "agent": {
        "sessions": {"dir": ".storage/conversations-v2"},
        "secretary": {
            "backend": "blue-agent",
            "agent": "echo",
            "url": "http://127.0.0.1:8771",
            "permission": {"mode": "bypass"},
            "user": {
                # runtime: never — host-multi accounts, no DinD.
                "name": sec["name"],
                "path": sec["path"],
                "repo": repo_ref(sec["repo"]),
                **({"branch": sec["branch"]} if sec.get("branch") else {}),
            },
        },
        "runner": {
            "agents": ["devin", "claude"],
            "projects_paths": [],
            # Same defaults docs/agent_config.example.yaml ships —
            # blue-agent repo-relative lifecycle scripts.
            "agent_user_setup_scripts": {
                "setup_user": "scripts/setup_user.sh",
                "setup_project": "scripts/setup_project.sh",
                "setup_plan": "scripts/setup_plan.sh",
                "teardown_plan": "scripts/teardown_plan.sh",
            },
            "agent_users": {
                u["name"]: {
                    "path": u.get("path") or "~/projects",
                    "projects": {
                        pname: {"repo": repo_ref((pspec or {}).get("repo", ""))}
                        for pname, pspec in (u.get("projects") or {}).items()
                    },
                }
                for u in users
            },
        },
    },
    "env_services": ["sec", "dr", "wk", "web"],
}
header = (
    "# docker-single host-multi lane — GENERATED by provision-multi.sh\n"
    "# from the outer agent.docker_single seed (or\n"
    "# docker/docker-single/users.yaml) — edit the seed, not this file:\n"
    "# agent.secretary.user is the secagent uid, runner agent_users are\n"
    "# host agent users (runtime: keys stripped — no DinD in the\n"
    "# sandbox) — sessions spawn through the sudoers-pinned libexec\n"
    "# wrappers.\n"
)
(conf_dir / f"{env}.agent_config.yaml").write_text(
    header + yaml.safe_dump(agent_config, sort_keys=False),
    encoding="utf-8",
)

repos = []
for u in users:
    for _pname, pspec in (u.get("projects") or {}).items():
        repo = (pspec or {}).get("repo") or ""
        if repo:
            repos.append((repo, ""))
repos.append((sec["repo"], sec.get("branch") or ""))
for path, branch in repos:
    if git_mode == "gitserver":
        name = PurePosixPath(str(path)).name
        print(f"repo-store\t{name if name.endswith('.git') else name + '.git'}\t{branch}")
    elif git_mode == "local":
        print(f"repo\t{path}\t{branch}")
    # shared — the host store owns the repos; never seed it.
for u in users:
    print(f"user\t{u['name']}\tagent")
print(f"user\t{sec['name']}\tsecretary")
print(f"home\t{project_path}")
PY

# -- consume ------------------------------------------------------------

seed_repo() {
  # Local canonical repos — one commit on the requested branch so
  # clones (bsec secretary setup / broker setup_project) get a HEAD.
  local repo="$1" branch="${2:-main}"
  [ -d "$repo/.git" ] || git init -q -b "$branch" "$repo"
  git -C "$repo" rev-parse --verify --quiet HEAD >/dev/null \
    || git -C "$repo" -c user.name=docker-single \
         -c user.email=docker-single@localhost \
         commit -q --allow-empty -m "docker-single multi-lane seed"
  echo ">> repo seeded: $repo @ $branch"
}

seed_store_repo() {
  # The in-container store — mint the bare repo through the same
  # blue-gitserver-init wire verb the shared store serves, then push a
  # seed commit so clones get a HEAD. Runs as the git user so store
  # ownership stays right.
  local repo="$1" branch="${2:-main}"
  su -s /bin/sh git -c "
    set -e
    blue-gitserver-init '$repo' '$branch' >/dev/null
    if ! git -C '/srv/git/$repo' rev-parse --verify --quiet 'refs/heads/$branch' >/dev/null 2>&1; then
      tmp=\$(mktemp -d /tmp/ds-seed.XXXXXX)
      git init -q -b '$branch' \"\$tmp/r\"
      git -C \"\$tmp/r\" -c user.name=docker-single \
        -c user.email=docker-single@localhost \
        commit -q --allow-empty -m 'docker-single multi-lane seed'
      git -C \"\$tmp/r\" push -q '/srv/git/$repo' '$branch'
      rm -rf \"\$tmp\"
    fi
  "
  echo ">> store repo seeded: /srv/git/$repo @ $branch"
}

SEC_HOME="" SEC_USER=""
while IFS=$'\t' read -r kind a b; do
  case "$kind" in
    repo)
      seed_repo "$a" "${b:-}"
      ;;
    repo-store)
      seed_store_repo "$a" "${b:-}"
      ;;
    home)
      SEC_HOME="$a"
      ;;
    user)
      if [ "$b" = "secretary" ]; then
        SEC_USER="$a"
        echo ">> bsec user add $a --is-secretary"
        "$BSEC" user add "$a" --is-secretary --env "$DS_ENV"
      else
        echo ">> bsec user add $a"
        "$BSEC" user add "$a" --env "$DS_ENV"
      fi
      ;;
  esac
done < "$RECORDS"

# Lane state — launch.sh sources this on every invocation so reload,
# status and teardown keep the provisioned lane's --home and
# --multi-user flag. lane-env.sh carries over keys provision doesn't
# own (setup-managed RELEASE_TS_PORT, operator extras).
"$SRC/docker/lane-env.sh" "$CONF/docker-single.env" \
  'DOCKER_SINGLE_ENV|DOCKER_SINGLE_MODE|DOCKER_SINGLE_HOME|DOCKER_SINGLE_SEC_USER|DOCKER_SINGLE_GIT|DOCKER_SINGLE_GIT_HOST|DOCKER_SINGLE_GIT_PORT' <<EOF
# docker-single lane state — written by provision*.sh, read by
# launch.sh so reload/status/teardown keep the provisioned lane.
# Keys provision doesn't own (e.g. RELEASE_TS_PORT) carry over.
DOCKER_SINGLE_ENV=$DS_ENV
DOCKER_SINGLE_MODE=multi
DOCKER_SINGLE_HOME=$SEC_HOME
DOCKER_SINGLE_SEC_USER=$SEC_USER
DOCKER_SINGLE_GIT=$DS_GIT
DOCKER_SINGLE_GIT_HOST=$DS_GIT_HOST
DOCKER_SINGLE_GIT_PORT=$DS_GIT_PORT
EOF

# Config files were written by root — hand them to the service account
# (docker-single's root-on-root chown is a no-op).
chown -R "$DS_SVC_USER:$DS_SVC_USER" "$CONF" 2>/dev/null || true

echo ">> host-multi lane provisioned (secretary workspace: $SEC_HOME)"
