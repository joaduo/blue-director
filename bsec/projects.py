"""`bsec project` — mint + register brand-new dispatchable projects.

``create_project`` is the shared core behind `bsec project add` and
the secretary's ``project_create`` tool; both run as the secretary
(orchestrator) user only — no sudo, no OS-user creation:

  1. Provisions the canonical repo — ``canonical="gitserver"`` (the
     default) puts it on the shared blue-gitserver store,
     ``canonical="host"`` keeps it under
     ``agent.projects.repos_root`` (default ``~/src``) as the escape
     hatch for tests and local-only fixtures. Three flows:
     - new: mint by running the resolved ``setup_new_project`` script
       (default ``blue-agent/scripts/setup_new_project.sh``;
       overridable through the ``setup_scripts`` maps) seeded with
       the ``skeleton/`` files — the script must leave ≥1 commit
       because an EMPTY repo breaks dispatch: the clone works but
       setup_plan.sh can't ``checkout -b`` from an unborn HEAD. On
       the store the mint happens in a throwaway temp dir that is
       pushed to a fresh hardened ``/srv/git/<name>.git`` and
       removed; on the host it lands at ``<repos_root>/<name>``.
       The ``github`` flag additionally creates a private remote
       with the secretary's dedicated GitHub identity
       (``agent.projects.github``) — host flow pushes the initial
       commit; on the store the remote is only recorded in
       ``remotes.yaml`` for `bsec gitserver mirror` (or the
       secretary's ``gitserver_mirror`` tool).
       ``empty`` (gitserver only) instead creates ``<name>.git``
       through the ``init`` wire verb and pushes NOTHING — no seed
       commit — so real history can be pushed or imported later
       without an unrelated-history merge. Dispatch refuses on the
       unborn repo until it has commits. ``empty`` can't combine
       with ``template``/``repo_url``/``adopt``; ``github`` still
       creates the (also empty) upstream remote and records it for
       the mirror.
     - import: ``repo_url`` given — clone it (with the secretary's
       identity when the URL needs it). Host keeps the clone as the
       canonical repo, its origin the remote only the secretary may
       push to; gitserver pushes the imported refs to
       ``<name>.git`` on the store and — when the URL is a GitHub
       remote — records it in ``remotes.yaml`` so the mirror can
       publish later (nothing is pushed to GitHub during import).
       ``repo_url`` on an ALREADY-registered project still refuses
       — except the late-import case: the registered ``repo:`` is
       ``<name>.git`` on the store and it still has NO commits (a
       project created ``empty``), when the import lands the
       remote's refs in place. Once the store repo holds any
       commit the append-only matrix makes an import an
       unrelated-history merge, so it keeps refusing.
     - adopt: ``adopt`` — the repo is already on the store (pushed
       by the operator or created by another environment), so only
       the registration happens: the receive matrix is re-asserted
       through the ``init`` wire verb and ``refs/heads/main`` must
       already exist. Nothing is minted, cloned, seeded or pushed.
  2. Inserts ``projects.<name>.repo`` under
     ``agent[.runner].agent_users.<user>`` in the resolved
     ``[<env>.]agent_config.yaml``. The file is hand-edited
     documentation as much as config, so the insert is a surgical line
     edit that preserves comments and formatting — a ``yaml.dump``
     round-trip would strip them. Anchors that can't be located fail
     closed with an "edit manually" error; nothing is half-written.
  3. Hardens the canonical repo: agents only ever fast-forward into
     it — ``receive.denyNonFastForwards``/``denyDeletes``
     (``denyCurrentBranch`` on host repos too) keep history rewrites
     and branch deletes a manual secretary operation.

``repo:`` for gitserver-canonical projects is registered in the form
the agent user's runtime reaches
(``ssh://git@host.docker.internal:<port>/<name>.git`` for
``runtime: docker``, ``ssh://git@127.0.0.1:<port>/<name>.git``
for host users).

``template`` picks a subdirectory of the skeleton root
(``agent.projects.skeleton``) as the seed — a skeletons checkout can
hold ``pages-vue/``, ``python-cli/``, … side by side; without it the
skeleton root's own files are the seed.

Agent users still get their own clone via setup_project.sh on first
dispatch — the repo created here is only the canonical source.

`bsec project rm <name>` reverses the registration: it deletes the
``projects.<name>`` block with the same surgical line edit (comments
and sibling entries survive; an emptied ``projects:`` key is dropped
too). ``-D/--delete-files`` additionally removes the canonical repo
dir — guarded: only a dir that still looks like a repo (has ``.git``)
is touched, never $HOME or /. Agent-user clones are NOT removed —
they live under other homes and need their own cleanup.
"""
import base64
import json
import os
import re
import shlex
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from .users import (
    BsecError,
    _load_agent_config,
    _resolve_config_path,
    ok,
    say,
    sh,
    user_exists,
    warn,
)

# Project names become dir names under the agent's projects root —
# keep them boring (yaml keys are quoted on write regardless).
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")

# ``key:`` line — matches the key name and the colon followed by
# whitespace-or-EOL (so `key: value` and `key: # c` both match).
_KEY_RE = re.compile(r"^\s*([^\s:#][^:#]*?)\s*:(?:\s|$)")


# -- config subtree -------------------------------------------------------------


def _agent_users_subtree(cfg: dict) -> tuple[dict, tuple[str, ...]]:
    """Raw `agent_users` map + its yaml key path — `agent.runner`
    (canonical) wins over the legacy `agent`-level draft location,
    same precedence as cmd_user_list / AgentUsersConfig."""
    agent = (cfg or {}).get("agent") or {}
    runner_users = (agent.get("runner") or {}).get("agent_users")
    if runner_users:
        return (
            runner_users if isinstance(runner_users, dict) else {},
            ("agent", "runner", "agent_users"),
        )
    users = agent.get("agent_users")
    return (
        users if isinstance(users, dict) else {},
        ("agent", "agent_users"),
    )


def _resolve_agent_user(user: str | None, users_map: dict) -> str:
    """--user > the `personal` user when configured > a sole configured
    user. Ambiguity refuses — registering under the wrong user is a
    silent misroute."""
    if user:
        if user not in users_map:
            raise BsecError(
                f"agent user {user!r} is not in agent_users "
                f"(configured: {', '.join(sorted(users_map)) or 'none'})"
                " — the agent_users entry itself is a `bsec user add`"
                " + config-edit step"
            )
        return user
    if "worker" in users_map:
        return "worker"
    if len(users_map) == 1:
        return next(iter(users_map))
    have = ", ".join(sorted(users_map))
    if have:
        raise BsecError(f"several agent_users configured ({have}) — pass --user")
    raise BsecError(
        "no agent_users configured — add one under "
        "agent.runner.agent_users (see docs/agent_config.example.yaml)"
    )


# -- surgical yaml editing -------------------------------------------------------


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _child_key(
    lines: list[str], start: int, parent_indent: int, key: str
) -> int | None:
    """Line index of `key:` among the immediate children of the mapping
    whose parent sits at `parent_indent`. Immediate children share the
    block's minimum indent; blank and comment lines are transparent
    (yaml ignores them). None when the block ends — a real line back at
    ``<= parent_indent`` — or the file does, without a match."""
    child_indent = None
    for i in range(start, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = _indent_of(lines[i])
        if indent <= parent_indent:
            return None
        if child_indent is None:
            child_indent = indent
        if indent == child_indent:
            m = _KEY_RE.match(lines[i])
            if m and m.group(1).strip().strip("'\"") == key:
                return i
    return None


def _block_insert_at(lines: list[str], key_idx: int, key_indent: int) -> int:
    """Index just past the last real (non-comment, non-blank) line of
    the block opened by `key_idx` — entries insert there so trailing
    comments stay at the tail."""
    last = key_idx
    for i in range(key_idx + 1, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _indent_of(lines[i]) <= key_indent:
            break
        last = i
    return last + 1


def _first_child_indent(
    lines: list[str], key_idx: int, key_indent: int
) -> int | None:
    """Indent of the block's first real line (immediate children share
    it), or None when the block has no children."""
    for i in range(key_idx + 1, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = _indent_of(lines[i])
        return indent if indent > key_indent else None
    return None


def _ensure_block_value(
    lines: list[str], idx: int, key: str, indent: int
) -> None:
    """The `key:` line at `idx` must open a block mapping. `key: {}` is
    rewritten to a bare `key:` (comment preserved); any other inline
    value refuses — flow-style maps are for humans to expand."""
    m = _KEY_RE.match(lines[idx])
    rest = lines[idx][m.end():]
    value, _, comment = rest.partition("#")
    value = value.strip()
    if not value:
        return
    if value != "{}":
        raise BsecError(
            f"`{key}:` has an inline value ({value}) — "
            "expand it to a mapping manually"
        )
    tail = f"  #{comment.rstrip()}" if comment.strip() else ""
    lines[idx] = f"{' ' * indent}{key}:{tail}\n"


def _insert_project_entry(
    text: str, key_path: tuple[str, ...], user: str, name: str, repo: str
) -> str:
    """Config text with ``<name>.repo`` nested under the agent user's
    `projects:` map — created when missing. Anchor failures raise
    before anything touches disk."""
    lines = text.splitlines(keepends=True)
    idx, indent = -1, -1
    for key in key_path:
        idx = _child_key(lines, idx + 1, indent, key)
        if idx is None:
            raise BsecError(
                f"cannot locate `{key}:` ({'.'.join(key_path)}) in the "
                "config text — add the project entry manually"
            )
        indent = _indent_of(lines[idx])
    uidx = _child_key(lines, idx + 1, indent, user)
    if uidx is None:
        raise BsecError(
            f"`{user}:` not found under agent_users in the config text "
            "— add the project entry manually"
        )
    uindent = _indent_of(lines[uidx])
    _ensure_block_value(lines, uidx, user, uindent)

    pidx = _child_key(lines, uidx + 1, uindent, "projects")
    # Keys are quoted too — a name like `yes` or `123` would otherwise
    # parse as a non-string yaml key.
    if pidx is None:
        child = _first_child_indent(lines, uidx, uindent) or uindent + 2
        at = _block_insert_at(lines, uidx, uindent)
        lines.insert(
            at,
            f"{' ' * child}projects:\n"
            f"{' ' * (child + 2)}{json.dumps(name)}:\n"
            f"{' ' * (child + 4)}repo: {json.dumps(repo)}\n",
        )
        return "".join(lines)

    pindent = _indent_of(lines[pidx])
    _ensure_block_value(lines, pidx, "projects", pindent)
    child = _first_child_indent(lines, pidx, pindent) or pindent + 2
    at = _block_insert_at(lines, pidx, pindent)
    lines.insert(
        at,
        f"{' ' * child}{json.dumps(name)}:\n"
        f"{' ' * (child + 2)}repo: {json.dumps(repo)}\n",
    )
    return "".join(lines)


def _entry_end(lines: list[str], key_idx: int) -> int:
    """Exclusive end of the block opened by `key_idx`: real children
    and deeper-indented comments belong to the entry. Trailing blank
    lines and comments back at ``<=`` the key's indent stay — they
    belong to siblings, not to the entry being removed."""
    key_indent = _indent_of(lines[key_idx])
    end = key_idx + 1
    for i in range(key_idx + 1, len(lines)):
        stripped = lines[i].strip()
        if not stripped:
            continue
        if _indent_of(lines[i]) <= key_indent:
            break
        end = i + 1
    return end


def _remove_project_entry(
    text: str, key_path: tuple[str, ...], user: str, name: str
) -> str:
    """Config text with ``<name>`` gone from the agent user's
    `projects:` map. A `projects:` key left with no children is
    removed too — unless comments still sit inside it (commented-out
    example entries are documentation). Anchor failures raise before
    anything touches disk."""
    lines = text.splitlines(keepends=True)
    idx, indent = -1, -1
    for key in key_path:
        idx = _child_key(lines, idx + 1, indent, key)
        if idx is None:
            raise BsecError(
                f"cannot locate `{key}:` ({'.'.join(key_path)}) in the "
                "config text — remove the project entry manually"
            )
        indent = _indent_of(lines[idx])
    uidx = _child_key(lines, idx + 1, indent, user)
    if uidx is None:
        raise BsecError(
            f"`{user}:` not found under agent_users in the config text "
            "— remove the project entry manually"
        )
    uindent = _indent_of(lines[uidx])
    pidx = _child_key(lines, uidx + 1, uindent, "projects")
    if pidx is None:
        raise BsecError(
            f"`projects:` not found under `{user}:` in the config text "
            "— remove the project entry manually"
        )
    pindent = _indent_of(lines[pidx])
    kidx = _child_key(lines, pidx + 1, pindent, name)
    if kidx is None:
        raise BsecError(
            f"`{name}:` not found under `{user}.projects` in the "
            "config text — remove the project entry manually"
        )
    del lines[kidx:_entry_end(lines, kidx)]
    if _first_child_indent(lines, pidx, pindent) is None:
        empty = True
        for i in range(pidx + 1, len(lines)):
            stripped = lines[i].strip()
            if not stripped:
                continue
            # a deeper-indented leftover can only be a comment — keep
            # `projects:` as its anchor; anything else ends the block
            empty = _indent_of(lines[i]) <= pindent
            break
        if empty:
            del lines[pidx]
    return "".join(lines)


def _verify_removed(
    new_text: str, key_path: tuple[str, ...], user: str, name: str
) -> None:
    """Re-parse the edited text and confirm the entry is gone — runs
    before the file is rewritten."""
    import yaml

    try:
        node = yaml.safe_load(new_text) or {}
    except Exception as e:
        raise BsecError(f"yaml edit produced unparseable config: {e}")
    for key in key_path:
        node = (node or {}).get(key) or {}
    projects_map = (node.get(user) or {}).get("projects") or {}
    if name in projects_map:
        raise BsecError(
            "yaml edit failed verification — config left untouched; "
            "remove the project entry manually"
        )


def _verify_inserted(
    new_text: str, key_path: tuple[str, ...], user: str, name: str, repo: str
) -> None:
    """Re-parse the edited text and confirm the entry landed — runs
    before the file is rewritten."""
    import yaml

    try:
        node = yaml.safe_load(new_text) or {}
    except Exception as e:
        raise BsecError(f"yaml edit produced unparseable config: {e}")
    for key in key_path:
        node = (node or {}).get(key) or {}
    entry = ((node.get(user) or {}).get("projects") or {}).get(name) or {}
    if not isinstance(entry, dict) or entry.get("repo") != repo:
        raise BsecError(
            "yaml edit failed verification — config left untouched; "
            "add the project entry manually"
        )


# -- repo ------------------------------------------------------------------------

# Bare-path default resolved against the blue-agent repo (same
# convention as LifecycleRunner): blue-agent/scripts/setup_new_project.sh
DEFAULT_NEW_PROJECT_SCRIPT = "scripts/setup_new_project.sh"


def _projects_cfg(cfg: dict) -> dict:
    """The ``agent.projects`` subtree — repos_root, skeleton and the
    secretary's GitHub identity for ``create_project``."""
    return (((cfg or {}).get("agent") or {}).get("projects")) or {}


def _resolve_repo_path(repo_path: str | None, name: str, cfg: dict) -> Path:
    """--repo-path > ``agent.projects.repos_root`` > ``~/src`` —
    the canonical-repo convention, then ``<root>/<name>``."""
    if repo_path:
        p = Path(repo_path).expanduser()
        return p if p.is_absolute() else (Path.cwd() / p).resolve()
    root = (_projects_cfg(cfg).get("repos_root") or "").strip()
    base = Path(root).expanduser() if root else Path.home() / "src"
    return base / name


# -- repo receive hardening -------------------------------------------------------
#
# The canonical source only accepts fast-forward updates and never
# loses branches: everything agents produce reaches it through
# repo_sync pushes — history rewrites and deletes stay a manual
# secretary operation (local access, not a receive).

SOURCE_DENY_CONFIG = {
    "receive.denyNonFastForwards": "true",
    "receive.denyDeletes": "true",
    "receive.denyCurrentBranch": "refuse",
}


def harden_repo(repo) -> None:
    """Set the receive.deny* matrix on a source repo (idempotent)."""
    for key, value in SOURCE_DENY_CONFIG.items():
        sh(["git", "-C", str(repo), "config", key, value])


# -- secretary GitHub identity -----------------------------------------------------
#
# `agent.projects.github` declares the dedicated account used to create
# remotes, clone URLs and push — never shared with agent checkouts
# (their clones come from the canonical repo). Two credential flavors:
# `token_file` (a PAT for the REST API + https transport) and/or
# `ssh_key` (git transport). With no token_file the PAT comes from
# `$GITHUB_TOKEN` (the blue-director Port Keeper named secret); with
# neither, the `gh` CLI — authed as the dedicated account — creates
# remotes instead.
#
# Every key is overridable per-environment via BLUE_GITHUB_* env vars —
# point the block at a scratch account (e.g. release-lane testing)
# without editing agent_config.yaml. A set-but-empty var does NOT
# clear the config value.


# env var -> `agent.projects.github` key it overrides.
GITHUB_ENV_OVERRIDES = {
    "BLUE_GITHUB_USER": "user",
    "BLUE_GITHUB_OWNER": "owner",
    "BLUE_GITHUB_SSH_KEY": "ssh_key",
    "BLUE_GITHUB_TOKEN_FILE": "token_file",
    "BLUE_GITHUB_HOST": "host",
}


def _github_cfg(cfg: dict) -> dict:
    gh = dict(_projects_cfg(cfg).get("github") or {})
    for env, key in GITHUB_ENV_OVERRIDES.items():
        value = os.environ.get(env, "").strip()
        if value:
            gh[key] = value
    return gh


def _github_host(gh: dict) -> str:
    return (gh.get("host") or "github.com").strip()


def _github_owner(gh: dict) -> str:
    return (gh.get("owner") or gh.get("user") or "").strip()


# Env fallback for the repo-creation PAT — the director's Port Keeper
# named secret (frozen into its credentials.json at seed time and
# exported at boot), so dockerized envs need no token file.
GITHUB_TOKEN_ENV = "GITHUB_TOKEN"


def _github_token(gh: dict) -> str:
    """The repo-creation PAT: ``token_file`` (host-mode path) >
    ``$GITHUB_TOKEN`` (keeper named secret) > "" (authed `gh`)."""
    tf = (gh.get("token_file") or "").strip()
    if not tf:
        return os.environ.get(GITHUB_TOKEN_ENV, "").strip()
    p = Path(tf).expanduser()
    try:
        token = p.read_text().strip()
    except OSError as e:
        raise BsecError(
            f"github token_file unreadable: {p} ({e.strerror or e})"
        )
    if not token:
        raise BsecError(f"github token_file is empty: {p}")
    return token


def _github_git_env(gh: dict) -> dict:
    """Env for git transport under the secretary identity — the
    configured ssh key (never prompts) when one is declared."""
    env = {"GIT_TERMINAL_PROMPT": "0"}
    key = (gh.get("ssh_key") or "").strip()
    if key:
        env["GIT_SSH_COMMAND"] = (
            f"ssh -i {shlex.quote(str(Path(key).expanduser()))} "
            "-o IdentitiesOnly=yes"
        )
    return env


def _github_ssh_url(gh: dict, owner: str, name: str) -> str:
    return f"git@{_github_host(gh)}:{owner}/{name}.git"


def _github_clone_url(gh: dict, owner: str, name: str) -> str:
    return f"https://{_github_host(gh)}/{owner}/{name}.git"


def _github_remote_url(
    gh: dict, owner: str, name: str, data: dict | None = None
) -> str:
    """The remote url recorded for pushes — ssh when an ``ssh_key``
    is configured, the https clone url otherwise: a PAT rides an
    Authorization header, which ssh transport can't carry."""
    data = data or {}
    if (gh.get("ssh_key") or "").strip():
        return data.get("ssh_url") or _github_ssh_url(gh, owner, name)
    return data.get("clone_url") or _github_clone_url(gh, owner, name)


def _github_create_via_api(
    gh: dict, owner: str, name: str, private: bool, token: str
) -> str:
    host = _github_host(gh)
    api = (
        "https://api.github.com"
        if host == "github.com"
        else f"https://{host}/api/v3"
    )
    url = (
        f"{api}/user/repos"
        if owner == gh.get("user")
        else f"{api}/orgs/{owner}/repos"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps({"name": name, "private": private}).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:400]
        raise BsecError(
            f"github repo create failed (http {e.code}): {detail}"
        ) from e
    except urllib.error.URLError as e:
        raise BsecError(f"github repo create failed: {e.reason}") from e
    return _github_remote_url(gh, owner, name, data)


def _github_probe(gh: dict) -> None:
    """Preflight for the github flow — the identity owner plus one
    repo-creation path (token_file, $GITHUB_TOKEN or an authed `gh`)
    must exist before anything is minted."""
    if not _github_owner(gh):
        raise BsecError(
            "github requested but no identity is configured — set "
            "agent.projects.github.user (+ token_file, $GITHUB_TOKEN "
            "or an authed `gh` CLI) in agent_config.yaml (or "
            "$BLUE_GITHUB_USER in the environment), or pass github=false "
            "for a local-only repo"
        )
    if _github_token(gh):  # token_file readability is preflighted too
        return
    if not shutil.which("gh"):
        raise BsecError(
            "no way to create the remote: set "
            "agent.projects.github.token_file (a PAT), provide "
            f"${GITHUB_TOKEN_ENV} (Port Keeper secret on the "
            "blue-director role) or install "
            "`gh` authenticated as the secretary's GitHub account"
        )


def _github_create_remote(gh: dict, name: str, visibility: str) -> str:
    """Create the remote repo with the secretary's identity → the ssh
    clone url origin gets. `gh` only runs when no PAT resolves —
    the API path is deterministic and never touches gh's own auth."""
    owner = _github_owner(gh)
    token = _github_token(gh)
    private = visibility != "public"
    if token:
        return _github_create_via_api(gh, owner, name, private, token)
    sh(
        ["gh", "repo", "create", f"{owner}/{name}", f"--{visibility}"],
        env=_github_git_env(gh),
    )
    return _github_remote_url(gh, owner, name)


def _github_auth_env(gh: dict, url: str) -> dict:
    """GIT_CONFIG_* env carrying the PAT as an Authorization header —
    github's git endpoint wants Basic (``x-access-token:<PAT>``), the
    REST Bearer form 401s and git falls back to prompting. Env config
    keeps the secret out of argv, so failures never print it; scoped
    to the configured host so it can't leak elsewhere."""
    if not url.startswith(f"https://{_github_host(gh)}/"):
        return {}
    token = _github_token(gh)
    if not token:
        return {}
    raw = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {raw}",
    }


# -- skeleton seeds -----------------------------------------------------------------


def _skeleton_root(cfg: dict) -> Path:
    """Skeleton root — `agent.projects.skeleton` overrides the
    packaged ``<repo>/skeleton``."""
    spec = (_projects_cfg(cfg).get("skeleton") or "").strip()
    if spec:
        p = Path(spec).expanduser()
        return p if p.is_absolute() else (Path.cwd() / p).resolve()
    return Path(__file__).resolve().parent.parent / "skeleton"


def _templates_in(root: Path) -> list[str]:
    """Per-template subdirs of a skeleton root (dot-dirs skipped)."""
    if not root.is_dir():
        return []
    return sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def _skeleton_dir(cfg: dict, template: str | None = None) -> Path:
    """Seed dir copied into new repos: the skeleton root itself, or
    its ``<template>/`` subdir when a template is named. An unknown
    template refuses (listing what exists) — a silent fallback to the
    root would seed every template at once."""
    root = _skeleton_root(cfg)
    if not template:
        return root
    if not _NAME_RE.match(template) or template.startswith("."):
        raise BsecError(f"invalid template name: {template!r}")
    skel = root / template
    if not skel.is_dir():
        have = ", ".join(_templates_in(root)) or "none"
        raise BsecError(
            f"template {template!r} not found under {root} "
            f"(available: {have})"
        )
    return skel


def _seed_files_arg(cfg: dict, template: str | None = None) -> str:
    """SEED_FILES contract value: colon-separated src:dest pairs for
    every file in the skeleton dir ("" when absent/empty)."""
    skel = _skeleton_dir(cfg, template)
    if not skel.is_dir():
        return ""
    pairs = []
    for src in sorted(p for p in skel.rglob("*") if p.is_file()):
        dest = src.relative_to(skel).as_posix()
        pairs += [str(src), dest]
    return ":".join(pairs)


def _new_project_script(cfg: dict, users_map: dict, user: str) -> Path:
    """Resolve the `setup_new_project` script that mints the repo:
    `agent.runner.agent_user_setup_scripts` → the agent user's own
    `setup_scripts:` map, same per-key override merge as dispatch
    (no project layer — the entry doesn't exist yet; a null therefore
    falls back to the packaged default rather than skipping minting).
    Lazy import keeps `bsec` usable without blue-agent installed."""
    from blue_agent.agent_users import (
        AgentUsersConfig,
        merge_scripts,
        resolve_script_path,
    )

    runner = ((cfg.get("agent") or {}).get("runner")) or {}
    parsed = AgentUsersConfig.from_mapping(
        users_map, runner.get("agent_user_setup_scripts")
    )
    layers = [parsed.scripts if parsed else None]
    if parsed and user in parsed.users:
        layers.append(parsed.users[user].setup_scripts)
    value = (
        merge_scripts(*layers).get("setup_new_project")
        or DEFAULT_NEW_PROJECT_SCRIPT
    )
    path = resolve_script_path(value)
    if not path.is_file():
        raise BsecError(f"setup_new_project script not found: {path}")
    return path


# -- commands ---------------------------------------------------------------------


def _ensure_seed_commit(repo: Path, name: str) -> None:
    """A cloned repo with an unborn HEAD can't be dispatched
    (setup_plan can't branch off nothing) — bootstrap the same lone
    .gitignore "Initialize repository" commit setup_project.sh makes
    for empty local sources."""
    if (
        sh(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
            check=False,
        ).returncode
        == 0
    ):
        return
    gi = repo / ".gitignore"
    if not gi.exists():
        gi.touch()
    sh(["git", "-C", str(repo), "add", "--", ".gitignore"])
    sh(
        [
            "git", "-C", str(repo),
            "-c", f"user.name={os.environ.get('USER', 'bsec')}",
            "-c", f"user.email={os.environ.get('USER', 'bsec')}@localhost",
            "commit", "-qm", "Initialize repository", "--", ".gitignore",
        ]
    )


CANONICAL_MODES = ("host", "gitserver")


# URL forms that point at a GitHub host — scp-style
# ``git@host:owner/repo.git``, ``ssh://git@host/…`` and
# ``https://host/…``.
_GITHUB_URL_RES = (
    re.compile(r"^git@(?P<host>[A-Za-z0-9.-]+):"),
    re.compile(r"^ssh://git@(?P<host>[A-Za-z0-9.-]+)(?::[0-9]+)?/"),
    re.compile(r"^https://(?P<host>[A-Za-z0-9.-]+)/"),
)


def _is_github_url(gh: dict, url: str) -> bool:
    """``url`` clones from the configured GitHub host — the remotes
    the secretary can mirror back to (``agent.projects.github.host``,
    default github.com)."""
    host = _github_host(gh)
    for rx in _GITHUB_URL_RES:
        m = rx.match(url or "")
        if m and m.group("host") == host:
            return True
    return False


def _import_on_store(name: str, repo_url: str, gh_cfg: dict) -> bool:
    """canonical=gitserver import: clone ``repo_url`` into a
    throwaway temp dir under the secretary's identity, seed
    ``<name>.git`` on the store from it, drop the temp dir, and — for
    GitHub sources — record the upstream in ``remotes.yaml`` for
    `bsec gitserver mirror`. Returns True when an upstream was
    recorded."""
    from . import docker, gitserver

    tmp = Path(tempfile.mkdtemp(prefix=f"bsec-project-{name}-"))
    try:
        work = tmp / name
        sh(
            ["git", "clone", "--quiet", repo_url, str(work)],
            env={
                **_github_git_env(gh_cfg),
                **_github_auth_env(gh_cfg, repo_url),
            },
        )
        _ensure_seed_commit(work, name)
        docker.seed_store_repo(name, work)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not _is_github_url(gh_cfg, repo_url):
        return False
    gitserver.cmd_remote(name, repo_url)
    return True


def _is_store_repo_url(url: str, name: str) -> bool:
    """``url`` addresses ``<name>.git`` on the shared store — the
    ssh:// form ``repo:`` registrations carry (loopback or
    host-gateway; the port is taken from the URL)."""
    m = re.match(
        r"^ssh://[^/@\s]+@[A-Za-z0-9.-]+(?::[0-9]+)?/(?P<path>\S+)$",
        url or "",
    )
    return bool(m) and m.group("path") == f"{name}.git"


def _late_import_on_store(
    name: str,
    repo_url: str,
    registered_repo: str,
    gh_cfg: dict,
    github: bool,
    log,
) -> tuple[str, bool, list[str]]:
    """Late import into an ``empty``-created registration: ``repo_url``
    on an ALREADY-registered project lands the remote's refs on the
    store — ONLY while ``<name>.git`` still has no commits. The store
    is append-only, so once a seed exists an import would need an
    unrelated-history merge and a seeded project keeps refusing.
    Returns (remote, upstream_recorded, warnings)."""
    from . import docker, gitserver

    docker.require_gitserver()
    if not docker.store_has_repo(name):
        raise BsecError(
            f"project {name!r} is registered but the store has no "
            f"{name}.git — drop the registration (`bsec project rm`) "
            "or re-create it"
        )
    if gitserver.remote_refs(registered_repo)["heads"]:
        raise BsecError(
            f"project {name!r} already exists and its store repo has "
            "commits — repo_url imports land only on a still-empty "
            "store repo (created with --empty / empty=true); a seeded "
            "project stays append-only"
        )
    log(
        f"project late-import {name} "
        f"(repo={registered_repo}, from {repo_url})"
    )
    upstream_recorded = _import_on_store(name, repo_url, gh_cfg)
    warnings = []
    if github:
        warnings.append(
            "github ignored — repo_url imports keep the imported URL "
            "as the upstream remote"
        )
    return repo_url, upstream_recorded, warnings


def _create_on_store(
    cfg: dict,
    users_map: dict,
    user: str,
    name: str,
    template: str | None,
    gh_cfg: dict | None,
    visibility: str,
    repo_ref: str,
    empty: bool = False,
) -> str | None:
    """canonical=gitserver body: mint into a temp dir, push it to a
    fresh hardened store repo, drop the temp dir; with ``gh_cfg``
    create the GitHub remote and record it for `mirror`. ``empty``
    instead creates the bare repo through the ``init`` wire verb
    and pushes NOTHING — no seed commit — so real history can land
    later without an unrelated-history merge. Returns the remote
    URL (None without github)."""
    from . import docker, gitserver

    if empty:
        status = gitserver.init_store_repo(name, "main")
        if status == "created":
            ok(f"created {docker._store_bare(name)} (ssh)")
    else:
        tmp = Path(tempfile.mkdtemp(prefix=f"bsec-project-{name}-"))
        try:
            work = tmp / name
            _mint(cfg, users_map, user, work, name, template)
            docker.seed_store_repo(name, work)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if gh_cfg is None:
        return None
    try:
        remote = _github_create_remote(gh_cfg, name, visibility)
        gitserver.cmd_remote(name, remote)
    except BsecError as e:
        raise BsecError(
            f"{e}\nleftover state: {name}.git seeded on the gitserver "
            f"store ({repo_ref}) but not registered — create the remote "
            f"and `bsec gitserver remote {name} <url>` by hand, or "
            "remove the store repo and retry"
        )
    return remote


def _adopt_on_store(name: str, repo_ref: str) -> None:
    """canonical=gitserver adopt body: re-assert the append-only
    receive matrix on the already-existing ``<name>.git`` through the
    ``init`` wire verb (idempotent on existing repos — it never
    rewrites refs or HEAD), then require ``refs/heads/main`` —
    dispatch's branch of record. Nothing is minted, cloned, seeded
    or pushed."""
    from . import gitserver

    status = gitserver.init_store_repo(name, "main")
    if status == "created":
        # The pre-check saw <name>.git, so "created" means it vanished
        # mid-flight and init just minted an empty replacement — never
        # silently adopt that.
        raise BsecError(
            f"{name}.git vanished from the store mid-adopt — init "
            "created an empty replacement; remove it by hand or retry"
        )
    refs = gitserver.remote_refs(repo_ref)
    if "main" not in refs.get("heads", {}):
        raise BsecError(
            f"{name}.git has no main branch — dispatch expects main "
            "as the branch of record; push one before adopting"
        )


def _gitserver_repo_url(spec: dict | None, name: str, port: int) -> str:
    """The store URL the agent user's runtime reaches — the
    host-gateway form for dockerized users (any daemon resolves
    ``host.docker.internal`` to the store's published port), the
    published loopback port for host users (see
    `bsec gitserver url`)."""
    if ((spec or {}).get("runtime") or "") == "docker":
        return f"ssh://git@host.docker.internal:{port}/{name}.git"
    return f"ssh://git@127.0.0.1:{port}/{name}.git"


def _mint(cfg: dict, users_map: dict, user: str, repo: Path, name: str,
          template: str | None) -> None:
    """Run the resolved setup_new_project script into ``repo``."""
    script = _new_project_script(cfg, users_map, user)
    env_args = [
        "env",
        f"REPO_PATH={repo}",
        f"PROJECT_NAME={name}",
        "SEED_BRANCH=main",
    ]
    seed = _seed_files_arg(cfg, template)
    if seed:
        env_args.append(f"SEED_FILES={seed}")
    sh([*env_args, "bash", str(script)], capture=False)


def create_project(
    name: str,
    *,
    user: str | None = None,
    repo_path: str | None = None,
    repo_url: str | None = None,
    github: bool = False,
    visibility: str = "private",
    canonical: str = "gitserver",
    template: str | None = None,
    adopt: bool = False,
    empty: bool = False,
    config_path: str | None = None,
    env: str | None = None,
    log=None,
) -> dict:
    """Mint or import the canonical git remote for ``name`` and
    register it under the agent user — the reusable core behind
    `bsec project add` and the secretary's ``project_create`` tool.

    ``repo_url`` selects the import flow (clone under the secretary's
    identity; ``github`` doesn't apply — the import URL already is the
    upstream). On an already-registered project ``repo_url`` is the
    late-import path and only lands while the registered store repo
    still has no commits (an ``empty``-created project) — once it is
    seeded the registration refuses as before. Otherwise the repo is
    minted from the skeleton and, when ``github``, a ``visibility``
    remote is created with the secretary's dedicated identity.

    ``canonical`` = ``gitserver`` (default: the shared blue-gitserver
    store — mint/clone in a temp dir, push to ``<name>.git``,
    register ``repo:`` as the store URL; ``github`` remotes and
    GitHub import URLs are recorded in ``remotes.yaml`` for
    `bsec gitserver mirror` — GitHub stays a downstream mirror,
    nothing is pushed during create/import) | ``host`` (escape hatch
    for tests and local-only fixtures: the repo lives under
    repos_root, ``github`` remotes are pushed immediately).
    ``template`` names a skeleton-root subdir to seed from.
    ``adopt`` (gitserver only) registers a repo already on the
    store — no minting, cloning, seeding or pushing; the repo must
    exist and have a ``main`` branch. It refuses to combine with
    ``repo_url``, ``template`` or ``github``.

    The yaml registration is built and verified before anything
    touches the filesystem — a missing anchor fails closed. Returns a
    result dict; raises BsecError on any refusal/failure (a partial
    repo may remain — the message says what exists)."""
    log = log or (lambda m: None)
    if not name or not _NAME_RE.match(name):
        raise BsecError(f"invalid project name: {name!r}")
    if visibility not in ("private", "public"):
        raise BsecError(
            f"invalid visibility {visibility!r} (expected private|public)"
        )
    canonical = (canonical or "gitserver").strip().lower()
    if canonical not in CANONICAL_MODES:
        raise BsecError(
            f"invalid canonical {canonical!r} (expected host|gitserver)"
        )
    on_store = canonical == "gitserver"
    if on_store and repo_path:
        raise BsecError(
            "repo_path does not apply to canonical=gitserver — the "
            "repo lives on the store"
        )
    if template and repo_url:
        raise BsecError("template does not apply to repo_url imports")
    if adopt:
        if not on_store:
            raise BsecError(
                "adopt only applies to canonical=gitserver — the "
                "shared store is what gets adopted"
            )
        if repo_url:
            raise BsecError(
                "adopt does not combine with repo_url — adoption "
                "registers a repo already on the store; repo_url "
                "imports a remote"
            )
        if template:
            raise BsecError(
                "adopt does not combine with template — adoption "
                "never seeds a skeleton"
            )
        if github:
            raise BsecError(
                "adopt does not combine with github — adoption "
                "creates no upstream remote"
            )
    if empty:
        if not on_store:
            raise BsecError(
                "empty only applies to canonical=gitserver — a "
                "host-canonical repo is born on first clone and has "
                "no late-import path"
            )
        if repo_url:
            raise BsecError(
                "empty does not apply to repo_url imports — the "
                "import IS the seed"
            )
        if template:
            raise BsecError(
                "empty does not combine with template — the template "
                "is the seed"
            )
        if adopt:
            raise BsecError(
                "empty does not combine with adopt — adoption "
                "registers a repo already on the store"
            )
    cfg_path = _resolve_config_path(config_path, env)
    if not cfg_path.is_file():
        raise BsecError(
            f"cannot resolve agent_config.yaml — not found: {cfg_path} "
            "(set --config or $BSEC_AGENT_CONFIG to override)"
        )
    import yaml

    try:
        cfg = yaml.safe_load(cfg_path.read_text()) or {}
    except Exception as e:
        raise BsecError(f"cannot parse {cfg_path}: {e}")
    users_map, key_path = _agent_users_subtree(cfg)
    user = _resolve_agent_user(user, users_map)
    projects = (users_map.get(user) or {}).get("projects") or {}
    if name in projects:
        existing = (projects[name] or {}).get("repo") or "?"
        if repo_url and on_store and _is_store_repo_url(existing, name):
            # Late import — the registration stands; the remote's refs
            # land on the still-empty store repo. A seeded repo (or a
            # non-store registration) keeps refusing below.
            remote, upstream_recorded, late_warnings = (
                _late_import_on_store(
                    name, repo_url, existing, _github_cfg(cfg),
                    bool(github), log,
                )
            )
            return {
                "name": name,
                "agent_user": user,
                "repo": existing,
                "canonical": canonical,
                "template": None,
                "imported": True,
                "adopted": False,
                "empty": False,
                "remote": remote,
                "upstream_recorded": upstream_recorded,
                "config": str(cfg_path),
                "registered": True,
                "warnings": late_warnings,
            }
        raise BsecError(
            f"project {name!r} already exists under {user!r} "
            f"(repo: {existing})"
        )

    if template:
        _skeleton_dir(cfg, template)  # unknown template fails first

    if on_store:
        from . import docker

        docker.require_gitserver()
        has_repo = docker.store_has_repo(name)
        if adopt and not has_repo:
            raise BsecError(
                f"nothing to adopt — the gitserver store has no "
                f"{name}.git (a plain `bsec project add` mints one)"
            )
        if has_repo and not adopt:
            raise BsecError(
                f"the gitserver store already has {name}.git — "
                "adopt it instead of minting over it (--adopt / "
                "adopt=true on project_create), or choose another "
                "name"
            )
        repo_ref = _gitserver_repo_url(
            users_map.get(user), name, docker._gitserver_port()
        )
    else:
        repo = _resolve_repo_path(repo_path, name, cfg)
        if repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
            raise BsecError(
                f"{repo} exists and is not empty — "
                "pass --repo-path or choose another name"
            )
        repo_ref = str(repo)

    warnings: list[str] = []
    gh_cfg = _github_cfg(cfg)
    want_github = bool(github)
    if repo_url and want_github:
        warnings.append(
            "github ignored — repo_url imports keep the imported URL "
            "as the upstream remote"
        )
        want_github = False
    if want_github:
        # Identity + a repo-creation path must exist before the yaml
        # edit or the filesystem are touched.
        _github_probe(gh_cfg)

    # Build + verify the yaml edit BEFORE minting the repo — a missing
    # anchor must fail before anything touches the filesystem.
    new_text = _insert_project_entry(
        cfg_path.read_text(), key_path, user, name, repo_ref
    )
    _verify_inserted(new_text, key_path, user, name, repo_ref)

    log(f"project create {name} (user={user}, repo={repo_ref})")
    remote = None
    upstream_recorded = False
    if on_store:
        if adopt:
            _adopt_on_store(name, repo_ref)
        elif repo_url:
            remote = repo_url
            upstream_recorded = _import_on_store(
                name, repo_url, gh_cfg
            )
        else:
            remote = _create_on_store(
                cfg, users_map, user, name, template,
                gh_cfg if want_github else None, visibility, repo_ref,
                empty=empty,
            )
            upstream_recorded = remote is not None
    elif repo_url:
        sh(
            [
                "git", "clone", "--quiet",
                repo_url, str(repo),
            ],
            env={
                **_github_git_env(gh_cfg),
                **_github_auth_env(gh_cfg, repo_url),
            },
        )
        _ensure_seed_commit(repo, name)
        remote = repo_url
    else:
        _mint(cfg, users_map, user, repo, name, template)
        if want_github:
            remote = _github_create_remote(gh_cfg, name, visibility)
            sh(["git", "-C", str(repo), "remote", "add", "origin", remote])
            try:
                sh(
                    ["git", "-C", str(repo), "push", "-u", "origin", "main"],
                    env={
                        **_github_git_env(gh_cfg),
                        **_github_auth_env(gh_cfg, remote),
                    },
                )
            except BsecError as e:
                raise BsecError(
                    f"{e}\nleftover state: repo minted at {repo} and "
                    f"remote {remote} created — push it by hand "
                    f"(git -C {repo} push -u origin main) or remove "
                    "the dir and retry"
                )
    if not on_store:
        harden_repo(repo)

    cfg_path.write_text(new_text)

    others = sorted(
        u
        for u, spec in users_map.items()
        if u != user and name in ((spec or {}).get("projects") or {})
    )
    if others:
        warnings.append(
            f"{name!r} is also registered under {', '.join(others)} — "
            f"dispatch refs need '<user>/{name}'"
        )

    return {
        "name": name,
        "agent_user": user,
        "repo": repo_ref,
        "canonical": canonical,
        "template": template or None,
        "imported": bool(repo_url),
        "adopted": bool(adopt),
        "empty": bool(empty),
        "remote": remote,
        "upstream_recorded": upstream_recorded,
        "config": str(cfg_path),
        "registered": True,
        "warnings": warnings,
    }


def cmd_project_add(
    name: str,
    user: str | None = None,
    repo_path: str | None = None,
    repo_url: str | None = None,
    github: bool = False,
    visibility: str = "private",
    config_path: str | None = None,
    env: str | None = None,
    canonical: str = "gitserver",
    template: str | None = None,
    adopt: bool = False,
    empty: bool = False,
) -> None:
    out = create_project(
        name,
        user=user,
        repo_path=repo_path,
        repo_url=repo_url,
        github=github,
        visibility=visibility,
        canonical=canonical,
        template=template,
        adopt=adopt,
        empty=empty,
        config_path=config_path,
        env=env,
        log=say,
    )
    user = out["agent_user"]
    repo = out["repo"]
    on_store = out["canonical"] == "gitserver"
    if out["imported"]:
        if on_store:
            ok(f"repo imported onto the store: {repo} "
               f"(from {out['remote']})")
            if out["upstream_recorded"]:
                ok("upstream recorded — "
                   f"`bsec gitserver mirror {name}` publishes it")
        else:
            ok(f"repo cloned: {repo} (from {out['remote']})")
    elif on_store:
        if out["adopted"]:
            ok(f"store repo adopted: {repo} "
               "(existing — nothing minted or pushed)")
        elif out["empty"]:
            ok(f"store repo ready: {repo} "
               "(empty — no seed commit)")
        else:
            ok(f"store repo ready: {repo} (branch main, seeded)")
        if out["remote"]:
            ok(
                f"remote created: {out['remote']} — recorded for "
                f"`bsec gitserver mirror {name}`"
            )
    else:
        ok(f"repo ready: {repo} (branch main, seeded — dispatch can branch)")
        if out["remote"]:
            ok(f"remote created and pushed: {out['remote']}")
    ok(f"{out['config']} → agent_users.{user}.projects.{name}")
    for w in out["warnings"]:
        warn(w)

    say("done. next steps:")
    step = 1
    if not user_exists(user):
        say(f"  {step}. create the OS user: bsec user add {user}")
        step += 1
    if out["empty"]:
        say(f"  {step}. land real history first — the repo is empty "
            f"(dispatch refuses): push to {repo} or import with "
            f"`bsec project add {name} --repo-url <url>`")
    else:
        say(f"  {step}. dispatch a plan to {name!r} — the agent's clone is provisioned on first dispatch")
    step += 1
    if on_store and out["upstream_recorded"]:
        say(f"  {step}. publish to GitHub: bsec gitserver mirror {name}")
    elif on_store:
        say(f"  {step}. (optional) publish it: bsec gitserver remote {name} <url>")
    elif not out["remote"]:
        say(f"  {step}. (optional) publish it: git -C {repo} remote add origin <url>")


def _project_owners(users_map: dict, name: str) -> list[str]:
    """Agent users whose `projects:` map registers `name`."""
    return sorted(
        u
        for u, spec in users_map.items()
        if name in ((spec or {}).get("projects") or {})
    )


def cmd_project_rm(
    name: str,
    delete_files: bool = False,
    user: str | None = None,
    config_path: str | None = None,
    env: str | None = None,
) -> None:
    if not name or not _NAME_RE.match(name):
        raise BsecError(f"invalid project name: {name!r}")
    cfg_path = _resolve_config_path(config_path, env)
    if not cfg_path.is_file():
        raise BsecError(
            f"cannot resolve agent_config.yaml — not found: {cfg_path} "
            "(set --config or $BSEC_AGENT_CONFIG to override)"
        )
    import yaml

    try:
        cfg = yaml.safe_load(cfg_path.read_text()) or {}
    except Exception as e:
        raise BsecError(f"cannot parse {cfg_path}: {e}")
    users_map, key_path = _agent_users_subtree(cfg)

    # The project itself picks the owner — defaulting to `personal`
    # would silently miss a registration living under another user.
    owners = _project_owners(users_map, name)
    if user:
        if user not in users_map:
            raise BsecError(
                f"agent user {user!r} is not in agent_users "
                f"(configured: {', '.join(sorted(users_map)) or 'none'})"
            )
        if user not in owners:
            hint = (
                f" — registered under: {', '.join(owners)}"
                if owners
                else ""
            )
            raise BsecError(
                f"project {name!r} is not registered under {user!r}{hint}"
            )
        owner = user
    elif not owners:
        raise BsecError(f"project {name!r} is not registered")
    elif len(owners) > 1:
        raise BsecError(
            f"project {name!r} is registered under several users "
            f"({', '.join(owners)}) — pass --user"
        )
    else:
        owner = owners[0]

    entry = (users_map[owner].get("projects") or {})[name] or {}
    repo_str = entry.get("repo")

    # Build + verify the yaml edit BEFORE touching the filesystem —
    # a missing anchor must fail before anything is deleted.
    new_text = _remove_project_entry(
        cfg_path.read_text(), key_path, owner, name
    )
    _verify_removed(new_text, key_path, owner, name)

    say(f"project rm {name} (user={owner}, repo={repo_str or '-'})")
    cfg_path.write_text(new_text)
    ok(f"{cfg_path} → removed agent_users.{owner}.projects.{name}")

    if not delete_files:
        return
    if not repo_str:
        warn("no repo recorded — nothing to delete")
        return
    repo = Path(repo_str).expanduser()
    if not repo.is_absolute():
        warn(f"repo path is relative ({repo_str}) — remove manually")
    elif not repo.is_dir():
        warn(f"repo dir not found: {repo} — nothing to delete")
    elif repo == Path.home() or repo.parent == repo:
        warn(f"refusing to delete {repo} — remove manually")
    elif not (repo / ".git").exists():
        warn(f"{repo} has no .git — refusing to delete; remove manually")
    else:
        try:
            shutil.rmtree(repo)
            ok(f"deleted {repo}")
        except OSError as e:
            warn(f"could not delete {repo}: {e} — remove manually")


def cmd_project_list(
    config_path: str | None, env: str | None = None
) -> None:
    cfg = _load_agent_config(config_path, env)
    users_map, _ = _agent_users_subtree(cfg)
    if not users_map:
        say("no agent_users configured")
        return
    for uname in sorted(users_map):
        exists = user_exists(uname)
        state = "ok" if exists else "MISSING OS USER"
        for pname, pspec in sorted(
            ((users_map[uname] or {}).get("projects") or {}).items()
        ):
            repo = (pspec or {}).get("repo") or "-"
            say(f"{pname:24} user={uname:12} {state:16} repo={repo}")
