"""`bsec gitserver` — the shared canonical git store's own lifecycle.

blue-gitserver is shared infrastructure — a peer of port-keeper and
the shared STT server, not a child of any env. Whoever owns shared
infra starts it ONCE (``bsec gitserver up``); env launches
(``bsec docker up``) probe-and-reuse it, never create it. The
gitserver is ALWAYS treated as external: detection is the keeper
port + an ssh reachability probe (:func:`probe`), never
``docker inspect`` on the local daemon. That is what makes one
canonical instance reachable from EVERY docker daemon on the host
(each user's own Colima VM): sshd publishes on
``0.0.0.0:<keeper port>``, so containers in ANY daemon use
``host.docker.internal:<port>`` — the canonical docker ``repo:``
form — host processes use ``127.0.0.1:<port>``, and LAN peers use
the host's LAN address — a local GitHub with LAN bandwidth. The old
same-daemon ``gitserver`` network alias is retired. Auth stays
key-only.

State under ~/.config/blue-secretary/docker/gitserver/:

  repos/            the bare store — bind-mounted at /srv/git, so
                    repos are first-class host files (inspectable,
                    backed up, repairable with plain host git; the
                    old ``blue-gitserver-repos`` named volume exports
                    here on first ``up``)
  authorized_keys   the enrollment file — ``bsec gitserver grant``
                    appends keys pinned to the git-serve forced
                    command; ``bsec docker up`` registers its env
                    keypair the same way (never a wholesale regen)
  remotes.yaml      per-project upstream URLs for ``mirror``
  mirrors/          host-side --mirror clones (named-volume mode only)

Wire security: the store only accepts fast-forward updates and never
loses refs — ``receive.denyNonFastForwards`` + ``receive.denyDeletes``
are set on every bare repo (at ``seed``/``up``; ``doctor`` reports
any that miss them). The one destructive-shaped operation allowed
over the wire is deleting a MERGED branch — the commits live on in
the default branch — via the guarded ``blue-gitserver-delete-merged``
verb whose precondition is checked inside the container. Everything
else destructive (repo deletion, history rewrites, key revocation)
stays a manual host-side action on the bind-mounted store.

Repo-layer boundary — the director-side siblings (deliberately
separate; the map lives in
``docs/project-features/bluedirector.md``):
``bluedirector.git_workspace`` is the in-container twin of the
wire-verb callers below (``bsec`` isn't staged in the director
image, so ``secretary/tools.py`` picks by importability);
``bluedirector.repo_manager`` runs blue-repo ops on the mounted
worker volumes; ``bluedirector.repo_refs`` is read-only probes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import tempfile
import time
from pathlib import Path

from . import docker, keeper
from .users import (
    BsecError,
    _load_agent_config,
    _repo_root,
    _resolve_config_path,
    ok,
    say,
    sh,
    warn,
)

FORCED_CMD = "/usr/local/bin/git-serve"
FORCED_CMD_RO = "/usr/local/bin/git-serve --read-only"
KEY_OPTS = (
    'command="%s",no-port-forwarding,no-agent-forwarding,no-pty,'
    "no-X11-forwarding "
)
# The guarded wire verb — its precondition (branch merged into the
# repo's default) is enforced inside the container.
DELETE_MERGED_VERB = "blue-gitserver-delete-merged"
# The store-provisioning wire verb — creates the bare repo and
# asserts the append-only receive matrix inside the container (the
# host path uses docker exec instead).
INIT_VERB = "blue-gitserver-init"
# The metadata wire verb — creates an annotated `session/<id>` tag on
# a commit already pushed to the store (dispatch traceability). The
# server enforces the namespace and tag immutability.
TAG_VERB = "blue-gitserver-tag"
# The fast-forward-only merge verb — moves refs/heads/<target> onto
# refs/heads/<branch>'s tip via a compare-and-swap update-ref inside
# the container (no worktree, no merge commit).
MERGE_VERB = "blue-gitserver-merge"


class MergeRefused(BsecError):
    """A wire-verb merge refusal carrying the verb's first-word
    stdout code (``non_fast_forward``, ``target_moved``,
    ``missing_ref``…) so API callers can relay it."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
# Receive-side matrix asserted on every store repo — the canonical
# store is append-only: no force-pushes, no ref deletes over the wire.
STORE_DENY_CONFIG = {
    "receive.denyNonFastForwards": "true",
    "receive.denyDeletes": "true",
}
_STORE_PATH = "/srv/git"
_SSH_URL_RE = re.compile(
    r"^ssh://[^/@\s]+@(?P<host>[A-Za-z0-9.-]+)"
    r"(?::(?P<port>[0-9]+))?/(?P<path>\S+)$"
)
_SEED_KEY = Path("/run/blue-seed/gitserver_key")


# -- paths -----------------------------------------------------------------------


def _gs_dir() -> Path:
    return docker._docker_dir() / "gitserver"


def _store_dir() -> Path:
    return _gs_dir() / "repos"


def _keys_file() -> Path:
    return _gs_dir() / "authorized_keys"


def _remotes_file() -> Path:
    return _gs_dir() / "remotes.yaml"


def _mirrors_dir() -> Path:
    return _gs_dir() / "mirrors"


def store_dir() -> Path:
    """The canonical store root — inside the director container it's
    the read-only bind mount of the same host dir."""
    return _store_dir()


def ensure_mount_state() -> tuple[Path, Path]:
    """(remotes.yaml, repos dir) — the state the director container
    bind-mounts, created when absent so the mounts never arrive as
    stray directories."""
    remotes = _remotes_file()
    if not remotes.exists():
        _save_remotes({})
    store = _store_dir()
    store.mkdir(parents=True, exist_ok=True)
    return remotes, store


# -- reachability probe --------------------------------------------------------------


def _resolve_keeper_port() -> tuple[int | None, str | None]:
    """The shared gitserver's keeper port + failure detail, read-only
    (never registers: read paths must not create state). The detail
    names the real cause — the daemon unreachable, the `pkeeper` CLI
    failing (rc + stderr), or the role missing its registration."""
    pk = keeper.client()
    if pk is None:
        return None, "no Port Keeper client available"
    mod = keeper.client_module()
    try:
        return (
            pk.resolve(docker.GROUP, "shared", "blue-gitserver").port,
            None,
        )
    except mod.ServiceNotFoundError:
        return (
            None,
            f"no registration for "
            f"{docker.GROUP}/shared/blue-gitserver",
        )
    except mod.PortKeeperError as e:
        return None, str(e)


def probe(*, timeout: float = 2.0) -> tuple[str, int | None, str | None]:
    """The gitserver reachability contract — identical in every
    context and every docker daemon: resolve the keeper role, then
    TCP-connect to 127.0.0.1:<port> and read the sshd banner.
    Never ``docker inspect`` — the service may live in a foreign
    daemon (or on another host's LAN address) and still be ours.
    Returns ("ok" | "closed" | "unresolved", port, detail) — detail
    carries the unresolved cause for error reports."""
    port, err = _resolve_keeper_port()
    if port is None:
        return "unresolved", None, err
    try:
        with socket.create_connection(
            ("127.0.0.1", port), timeout=timeout
        ) as conn:
            conn.settimeout(timeout)
            banner = conn.recv(255).splitlines()[0]
    except (OSError, IndexError):
        return "closed", port, None
    return (
        ("ok" if banner.startswith(b"SSH-") else "closed"),
        port,
        None,
    )


def reachable() -> bool:
    """The shared gitserver answers on its keeper port."""
    return probe()[0] == "ok"


# -- key enrollment ---------------------------------------------------------------


def _pub_body(src: Path) -> str | None:
    """First line of a pubkey file, or None when unreadable,
    non-UTF-8 or not an ssh key — the old ``_authorized_keys`` rules."""
    if src.name.startswith("._"):
        return None  # macOS resource-fork files
    try:
        body = src.read_text(encoding="utf-8").strip().splitlines()[0]
    except UnicodeDecodeError:
        warn(f"skipping non-UTF-8 public key file: {src}")
        return None
    except (OSError, IndexError):
        return None
    if body.startswith(("ssh-", "ecdsa-")):
        return body
    return None


def _key_blob(body: str) -> str:
    """``<type> <base64>`` — the unique part of a pubkey line
    (comments stripped) for idempotent enrollment."""
    return " ".join(body.split()[:2])


def _mount_source(dest: str) -> Path | None:
    """Host path the live gitserver mounts at ``dest`` — None when
    the container/daemon isn't inspectable (grants stay a pure file
    op)."""
    try:
        proc = docker._docker(
            "inspect", "-f",
            "{{range .Mounts}}{{if eq .Destination \"" + dest +
            "\"}}{{.Source}}{{end}}{{end}}",
            docker.GITSERVER, check=False,
        )
    except OSError:
        return None
    src = proc.stdout.strip()
    return Path(src) if src else None


def ensure_granted(pub: Path, *, comment: str | None = None,
                   read_only: bool = False) -> bool:
    """Append ``pub`` to the enrollment file pinned to the git-serve
    forced command — in-place append so the ro bind mount keeps its
    inode (sshd re-reads the file per connection, so grants take
    effect immediately). False when the key is already enrolled."""
    body = _pub_body(Path(pub))
    if body is None:
        raise BsecError(f"not a readable public key: {pub}")
    keys = _keys_file()
    keys.parent.mkdir(parents=True, exist_ok=True)
    blob = _key_blob(body)
    if keys.exists() and any(
        blob in line
        for line in keys.read_text(encoding="utf-8").splitlines()
    ):
        return False
    cmd = FORCED_CMD_RO if read_only else FORCED_CMD
    tail = f" {comment}" if comment else ""
    line = f"{KEY_OPTS % cmd}{body}{tail}\n"
    with keys.open("a", encoding="utf-8") as f:
        f.write(line)
    mounted = _mount_source("/etc/blue/authorized_keys")
    if mounted is not None and mounted != keys and mounted.is_file():
        # The live container still serves a legacy mount — keep it
        # in sync so the grant takes effect before `bsec gitserver
        # up` re-renders the mount to the enrollment file.
        try:
            existing = mounted.read_text(encoding="utf-8")
        except OSError:
            existing = ""
        if blob not in existing:
            with mounted.open("a", encoding="utf-8") as f:
                f.write(line)
    return True


def enroll_host_pubs() -> list[Path]:
    """Enroll the invoking user's ``~/.ssh/*.pub`` — the first-run
    convenience that keeps the host pull path working with default
    ssh keys (``IdentitiesOnly=no`` pushes, e.g. ``bsec docker
    seed``)."""
    granted = []
    for src in sorted(Path("~/.ssh").expanduser().glob("*.pub")):
        if _pub_body(src) is None:
            continue
        if ensure_granted(src):
            granted.append(src)
    return granted


def _migrate_legacy_keys() -> None:
    """Absorb the pre-enrollment authorized_keys generated by old
    ``bsec docker up`` runs into the enrollment file (re-wrapped in
    the current forced-command options)."""
    old = docker._docker_dir() / "authorized_keys"
    new = _keys_file()
    if not old.is_file():
        return
    moved = 0
    for line in old.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        idx = max(line.find("ssh-"), line.find("ecdsa-"))
        if idx < 0:
            continue
        body = line[idx:]
        new.parent.mkdir(parents=True, exist_ok=True)
        blob = _key_blob(body)
        if new.exists() and blob in new.read_text(encoding="utf-8"):
            continue
        with new.open("a", encoding="utf-8") as f:
            f.write(f"{KEY_OPTS % FORCED_CMD}{body}\n")
        moved += 1
    old.unlink()
    if moved:
        ok(f"migrated {moved} authorized_keys entr{'y' if moved == 1 else 'ies'} "
           "into the enrollment file")


# -- store -------------------------------------------------------------------------


def _repos_in(store: Path) -> list[Path]:
    return sorted(
        p for p in store.glob("*.git") if p.is_dir()
    ) if store.is_dir() else []


def store_mode() -> str:
    """``bind`` | ``volume`` — the live container's /srv/git mount
    type (``bind`` when the container is absent — the new default)."""
    try:
        proc = docker._docker(
            "inspect", "-f",
            "{{range .Mounts}}{{if eq .Destination \"" + _STORE_PATH +
            "\"}}{{.Type}}{{end}}{{end}}",
            docker.GITSERVER, check=False,
        )
    except OSError:
        return "bind"
    mode = proc.stdout.strip()
    return mode if mode in ("bind", "volume") else "bind"


def harden_repo(repo: Path) -> None:
    """Set the receive.deny* matrix on a store repo (idempotent)."""
    for key, value in STORE_DENY_CONFIG.items():
        sh(["git", "-C", str(repo), "config", key, value])


def harden_store(store: Path | None = None) -> list[Path]:
    """Apply the deny matrix to every ``*.git`` under the store."""
    repos = _repos_in(store or _store_dir())
    for repo in repos:
        harden_repo(repo)
    return repos


def _migrate_volume_store(store: Path) -> None:
    """Export the legacy ``blue-gitserver-repos`` named volume into
    the bind-mounted store — once, only into an EMPTY store dir (a
    populated store is authoritative). The volume is left in place
    for rollback (``bsec gitserver up --volume``)."""
    if not store.is_dir() or any(store.iterdir()):
        return
    if docker._docker(
        "volume", "inspect", docker.GIT_VOLUME, check=False
    ).returncode != 0:
        return
    say(f"migrating {docker.GIT_VOLUME} volume -> {store}")
    proc = docker._docker(
        "run", "--rm", "--entrypoint", "sh",
        "-v", f"{docker.GIT_VOLUME}:/from:ro",
        "-v", f"{store}:/to",
        docker.GIT_IMAGE, "-c", "cp -a /from/. /to/",
        check=False,
    )
    if proc.returncode != 0:
        raise BsecError(
            f"store migration failed: "
            f"{(proc.stderr or proc.stdout or '').strip()[-300:]}"
        )
    ok(f"migrated {docker.GIT_VOLUME} -> {store} (volume kept for rollback)")


# -- compose render / lifecycle -----------------------------------------------------


def render_shared_compose(*, volume_mode: bool = False) -> dict:
    """The shared compose project — just the gitserver. sshd
    publishes on ``0.0.0.0`` so containers in EVERY docker daemon
    reach it through the host gateway (``host.docker.internal``) —
    no shared ``blue-agent`` network and no ``gitserver`` DNS alias
    anymore; those were same-daemon-only and envs no longer join
    foreign networks. The store is a host bind mount (``--volume``
    keeps the legacy named volume for rollback)."""
    svc = {
        "image": docker.GIT_IMAGE,
        "container_name": docker.GITSERVER,
        "restart": "unless-stopped",
        "sysctls": {
            "net.ipv4.ip_forward": "0",
            "net.ipv6.conf.all.forwarding": "0",
        },
        "volumes": [
            (
                "repos:/srv/git" if volume_mode
                else "${GITSERVER_STORE}:/srv/git"
            ),
            "${AUTHORIZED_KEYS}:/etc/blue/authorized_keys:ro",
        ],
        "ports": ["0.0.0.0:${GITSERVER_PORT}:22"],
    }
    doc = {"services": {"gitserver": svc}}
    if volume_mode:
        doc["volumes"] = {"repos": {"name": docker.GIT_VOLUME}}
    return doc


def _compose_shared(volume_mode: bool, gport: int) -> None:
    """Render the shared project and reconcile it — just the
    gitserver; env networks are declared by the env projects that
    own them, and nothing attaches to a shared net anymore."""
    doc = render_shared_compose(volume_mode=volume_mode)
    dotenv = {
        "GITSERVER_PORT": gport,
        "AUTHORIZED_KEYS": _keys_file(),
    }
    if not volume_mode:
        dotenv["GITSERVER_STORE"] = _store_dir()
    scompose, senv = docker._write_project(
        docker._project_dir(None), doc, dotenv
    )
    docker._compose(
        docker.SHARED_PROJECT, "-f", str(scompose), "up", "-d",
        env_file=senv,
    )


def cmd_up(*, volume: bool = False) -> None:
    """Start shared git infra once — render the shared project
    (gitserver only — it is external to every env network), migrate
    the legacy store/authorized_keys, enroll this user's keys,
    harden the store."""
    docker._require_docker(start_colima=True)
    if not docker._image_id(docker.GIT_IMAGE):
        say("building blue-gitserver …")
        sh(
            [
                "docker", "build", "-t", docker.GIT_IMAGE,
                str(_repo_root() / "docker" / "gitserver"),
            ],
            capture=False,
        )
        ok("image built: blue-gitserver")
    _migrate_legacy_keys()
    _priv, pub = docker._keypair()
    added = enroll_host_pubs()
    if ensure_granted(pub):
        added.append(pub)
    for p in added:
        ok(f"granted {p}")
    store = _store_dir()
    if not volume:
        store.mkdir(parents=True, exist_ok=True)
        _migrate_volume_store(store)
    gport = docker._reserve_port(
        docker.GROUP, "shared", "blue-gitserver"
    )
    _compose_shared(volume, gport)
    if volume:
        warn(
            "named-volume store (rollback mode) — the repos are not "
            "host files; mirror needs the bind-mounted store"
        )
    else:
        harden_store(store)
    ok(f"shared gitserver up on 0.0.0.0:{gport} "
       f"(store: {'volume ' + docker.GIT_VOLUME if volume else store})")
    cmd_url()


def cmd_down() -> None:
    """Compose down the shared project — env projects keep running
    (their git ops fail until `gitserver up`)."""
    docker._require_docker()
    removed = []
    pdir = docker._project_dir(None)
    if (pdir / "compose.yaml").exists():
        docker._compose(
            docker.SHARED_PROJECT,
            "-f", str(pdir / "compose.yaml"),
            "--env-file", str(pdir / ".env"),
            "down",
        )
    if docker._container_exists(docker.GITSERVER):
        docker._docker("rm", "-f", docker.GITSERVER)
        removed.append(docker.GITSERVER)
    if not removed:
        say("nothing to stop")
        return
    ok(f"removed: {', '.join(sorted(set(removed)))}")


def cmd_status() -> None:
    """Probe, store, repos, enrollment and remotes at a glance."""
    state, port, detail = probe()
    if state == "ok":
        say(f"reachability: ok — sshd answers on 127.0.0.1:{port}")
    elif state == "closed":
        say(f"reachability: keeper port {port} registered but closed")
    else:
        say(f"reachability: unresolved — {detail}")
    running = False
    try:
        running = docker._container_running(docker.GITSERVER)
        say(f"local container: {'running' if running else 'down/absent'} "
            f"({docker.GITSERVER} — may live in another daemon)")
    except OSError:
        say("local container: no docker daemon here")
    if port is not None:
        say(f"ssh port:  0.0.0.0:{port} (host: 127.0.0.1:{port})")
    store = _store_dir()
    mode = store_mode() if running else (
        "volume" if not store.is_dir() else "bind"
    )
    if mode == "volume":
        say(f"store:     named volume {docker.GIT_VOLUME} (rollback mode)")
    else:
        say(f"store:     {store} (bind mount)")
    repos = _repos_in(store)
    say(f"repos:     {len(repos)}")
    for repo in repos:
        say(f"  {repo.name}")
    keys = _keys_file()
    n_keys = (
        sum(1 for line in keys.read_text().splitlines() if line.strip())
        if keys.is_file() else 0
    )
    say(f"enrolled keys: {n_keys} ({keys})")
    remotes = _load_remotes()
    say(f"remotes:   {len(remotes)} ({_remotes_file()})")
    for name, url in sorted(remotes.items()):
        say(f"  {name} -> {url}")


# -- grant ---------------------------------------------------------------------------


def cmd_grant(
    pubkey: str, *, comment: str | None = None, read_only: bool = False
) -> None:
    """Enroll a pubkey — a pure file operation (no daemon needed);
    sshd reads the bind-mounted file per connection."""
    src = Path(pubkey).expanduser()
    if not src.is_file():
        raise BsecError(f"public key not found: {src}")
    if ensure_granted(src, comment=comment, read_only=read_only):
        kind = "read-only " if read_only else ""
        ok(f"{kind}granted {src} -> {_keys_file()}")
    else:
        say(f"key already enrolled: {src}")
    say(
        "  revocation is a manual owner action — remove the line "
        f"from {_keys_file()} (effective on the next connection)"
    )


# -- remotes / mirror ------------------------------------------------------------------


def _load_remotes() -> dict[str, str]:
    path = _remotes_file()
    if not path.is_file():
        return {}
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise BsecError(f"invalid remotes file: {path}")
    return {
        str(k): str(v)
        for k, v in (data.get("projects") or {}).items()
    }


def _save_remotes(remotes: dict[str, str]) -> None:
    import yaml

    path = _remotes_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# per-project upstream remotes — `bsec gitserver remote`\n"
        + yaml.safe_dump({"projects": remotes}, sort_keys=True),
        encoding="utf-8",
    )


def cmd_remote(
    project: str | None = None,
    url: str | None = None,
    *,
    delete: bool = False,
) -> None:
    """Record/read the GitHub upstream a project mirrors to —
    ``remote <p> <url>`` sets, ``remote`` lists, ``remote <p> -D``
    removes."""
    remotes = _load_remotes()
    if delete:
        if project is None or project not in remotes:
            raise BsecError(f"no remote recorded for {project!r}")
        remotes.pop(project)
        _save_remotes(remotes)
        ok(f"removed remote for {project}")
        return
    if url is not None:
        if project is None:
            raise BsecError("remote set needs a project name")
        remotes[project] = url
        _save_remotes(remotes)
        ok(f"{project} -> {url}")
        return
    if project is not None:
        existing = remotes.get(project)
        if existing is None:
            raise BsecError(f"no remote recorded for {project!r}")
        say(existing)
        return
    for name, remote in sorted(remotes.items()):
        say(f"{name}\t{remote}")


def _github_push_env(url: str, cfg: dict | None) -> dict:
    """Env for pushing to the recorded upstream under the secretary's
    GitHub identity — the same ``agent.projects.github`` block
    project_create uses (ssh key or https PAT, per the url form)."""
    from . import projects

    gh = projects._github_cfg(cfg)
    return {
        **projects._github_git_env(gh),
        **projects._github_auth_env(gh, url),
    }


def _mirror_ssh_env(port: int) -> dict:
    priv, _ = docker._keypair()
    return {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": (
            f"ssh -i {priv} -p {port} -o IdentitiesOnly=yes "
            "-o StrictHostKeyChecking=accept-new -o BatchMode=yes"
        ),
    }


def _mirror_one(project: str, url: str, port: int, cfg: dict | None) -> None:
    """Push the canonical repo's heads+tags to its recorded upstream
    — the gitserver is canonical; GitHub is a downstream mirror,
    never in the read path. ``--prune`` deletes upstream refs the
    store no longer has (refs/pull/* server-side refs are not in the
    pushed namespace and survive)."""
    store_repo = _store_dir() / f"{project}.git"
    push_env = _github_push_env(url, cfg)
    if store_repo.is_dir():
        repo = store_repo
    else:
        # Named-volume rollback mode — keep a host mirror clone fed
        # over ssh (the container holds no upstream creds by design).
        repo = _mirrors_dir() / f"{project}.git"
        src = f"ssh://git@127.0.0.1:{port}/{project}.git"
        fetch_env = _mirror_ssh_env(port)
        if not repo.exists():
            repo.parent.mkdir(parents=True, exist_ok=True)
            sh(["git", "clone", "--mirror", src, str(repo)],
               env=fetch_env)
        else:
            sh(["git", "-C", str(repo), "fetch", "--prune", "origin"],
               env=fetch_env)
    sh(
        [
            "git", "-C", str(repo),
            "push", "--prune", url,
            "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*",
        ],
        env=push_env,
        capture=False,
    )
    ok(f"mirrored {project} -> {url}")


def cmd_mirror(
    project: str | None = None,
    *,
    interval: float | None = None,
    config_path: str | None = None,
    env: str | None = None,
) -> None:
    """Push every recorded remote (or one project) to its upstream —
    once, or on a loop with ``--interval`` seconds."""
    remotes = _load_remotes()
    if not remotes:
        raise BsecError(
            "no remotes recorded — `bsec gitserver remote <project> "
            "<github-url>` first"
        )
    targets = remotes
    if project is not None:
        if project not in remotes:
            raise BsecError(f"no remote recorded for {project!r}")
        targets = {project: remotes[project]}
    cfg = _load_agent_config(config_path, env)
    port = docker._gitserver_port()
    while True:
        for name, url in sorted(targets.items()):
            _mirror_one(name, url, port, cfg)
        if not interval:
            return
        time.sleep(interval)


# -- doctor ----------------------------------------------------------------------------


def cmd_doctor(*, fix: bool = False) -> None:
    """Report (and with --fix repair) the shared-store baseline —
    receive.deny* flags, enrollment file, upstream creds."""
    issues = 0

    def note(problem: str) -> None:
        nonlocal issues
        issues += 1
        warn(problem)

    state, port, detail = probe()
    if state == "unresolved":
        if detail.startswith("no registration"):
            note("the shared gitserver keeper role has no port — "
                 "start it once as shared infra: `bsec gitserver up` "
                 "in the infra owner's checkout")
        else:
            note(f"cannot resolve the shared gitserver keeper port — "
                 f"{detail}")
    elif state != "ok":
        note(f"shared gitserver not reachable on keeper port {port} — "
             "start it once as shared infra: `bsec gitserver up` in "
             "the infra owner's checkout")
    else:
        ok(f"gitserver answers on keeper port {port}")

    # Local-daemon detail is informational only — the service may be
    # hosted by a foreign daemon while still being reachable.
    local = False
    try:
        docker._require_docker()
        local = docker._container_running(docker.GITSERVER)
        if not docker._image_id(docker.GIT_IMAGE):
            say("info: blue-gitserver image absent in this daemon")
        say(f"info: local blue-gitserver container "
            f"{'running' if local else 'absent'}")
    except (BsecError, OSError):
        say("info: no local docker daemon — gitserver is foreign here")

    # Owner-side baseline only applies where the store lives — a
    # foreign checkout holds none of it (no enrollment file, no
    # store dir, no remotes.yaml) and must not be faulted for it.
    keys = _keys_file()
    if not local and not keys.is_file() and not _store_dir().is_dir():
        say("info: no local store state — foreign gitserver; "
            "owner-side checks skipped")
        if issues:
            raise BsecError(f"{issues} issue(s) found")
        ok("shared gitserver healthy (foreign)")
        return
    if not keys.is_file():
        note(f"enrollment file missing: {keys}")
    else:
        bad = [
            line for line in keys.read_text().splitlines()
            if line.strip() and 'command="' not in line
        ]
        if bad:
            note(f"{len(bad)} authorized_keys line(s) without a "
                 "forced command")
        ok(f"{keys}: "
           f"{sum(1 for l in keys.read_text().splitlines() if l.strip())} "
           "key(s) enrolled")

    store = _store_dir()
    repos = _repos_in(store)
    if not store.is_dir():
        note(f"store dir missing: {store}")
    for repo in repos:
        missing = []
        for key, want in STORE_DENY_CONFIG.items():
            got = sh(
                ["git", "-C", str(repo), "config", "--get", key],
                check=False,
            ).stdout.strip()
            if got != want:
                missing.append(key)
        if missing:
            if fix:
                harden_repo(repo)
                ok(f"{repo.name}: deny flags repaired")
            else:
                note(f"{repo.name}: missing {', '.join(missing)} "
                     "— `bsec gitserver doctor --fix`")
        else:
            ok(f"{repo.name}: append-only deny flags set")
    if not repos and store.is_dir():
        say(f"store empty: {store}")

    remotes = _load_remotes()
    if remotes:
        from . import projects

        gh = projects._github_cfg(_load_agent_config(None, None))
        has_creds = (
            (gh.get("ssh_key") or "").strip()
            or (gh.get("token_file") or "").strip()
        )
        if not has_creds:
            note(
                f"{len(remotes)} remote(s) recorded but no "
                "agent.projects.github ssh_key/token_file — "
                "`bsec gitserver mirror` cannot authenticate"
            )
        else:
            ok(f"github identity configured for {len(remotes)} remote(s)")

    if issues:
        raise BsecError(f"{issues} issue(s) found")
    ok("shared gitserver healthy")


# -- merged-branch delete (the one wire-destructive op) ---------------------------------


def _default_branch(repo: Path) -> str:
    proc = sh(
        ["git", "-C", str(repo), "symbolic-ref", "--quiet", "--short", "HEAD"],
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _check_branch_name(repo: Path, branch: str) -> None:
    if not branch or ".." in branch:
        raise BsecError(f"invalid branch name: {branch!r}")
    proc = sh(
        ["git", "-C", str(repo), "check-ref-format",
         f"refs/heads/{branch}"],
        check=False,
    )
    if proc.returncode != 0:
        raise BsecError(f"invalid branch name: {branch!r}")


def delete_merged_local(repo: Path, branch: str) -> dict:
    """Delete ``branch`` in a bare/local repo — hard precondition:
    its tip is an ancestor of the repo's default branch (the commits
    live on; only the ref label dies). Unmerged branches fail — the
    user deletes them by hand if they truly mean it."""
    repo = Path(repo)
    if not repo.is_dir():
        raise BsecError(f"repo not found: {repo}")
    _check_branch_name(repo, branch)
    default = _default_branch(repo)
    if not default:
        raise BsecError(f"{repo} has no default branch (unborn HEAD)")
    if branch == default:
        raise BsecError(
            f"refusing to delete the default branch {default!r}"
        )
    proc = sh(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
         f"refs/heads/{branch}"],
        check=False,
    )
    if proc.returncode != 0:
        raise BsecError(f"no such branch: {branch!r} in {repo.name}")
    proc = sh(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor",
         f"refs/heads/{branch}", f"refs/heads/{default}"],
        check=False,
    )
    if proc.returncode != 0:
        raise BsecError(
            f"{branch!r} is not merged into {default!r} — refusing "
            "(unmerged branch deletes are a manual owner action)"
        )
    sh(["git", "-C", str(repo), "update-ref", "-d", f"refs/heads/{branch}"])
    return {
        "repo": repo.name,
        "deleted": branch,
        "default": default,
        "via": "local",
    }


def _gitserver_ssh_target(host: str, port: int | None) -> tuple[Path, str, int]:
    """(key, ssh host, port) for the wire verbs — the director
    container uses its seeded key against ``host.docker.internal``
    (the gitserver is external to every docker daemon); the host
    translates the same forms to the published loopback port.
    ``BLUE_GITSERVER_PORT`` (seeded at ``up``) supplies the port
    inside containers when the URL doesn't carry it."""
    seed = Path(os.environ.get("BLUE_GITSERVER_KEY") or _SEED_KEY)
    if seed.is_file() and os.environ.get("BLUEDIRECTOR_DOCKER"):
        if host in (
            "gitserver", "host.docker.internal", "127.0.0.1",
            "localhost",
        ):
            return (
                seed, "host.docker.internal",
                port or docker._gitserver_port(),
            )
        return seed, host, port or 22
    priv, _ = docker._keypair()
    if host in ("gitserver", "host.docker.internal"):
        return priv, "127.0.0.1", port or docker._gitserver_port()
    return priv, host, port or 22


def _wire_ssh(command: str, *, check: bool = True):
    """Run a git-serve wire command over ssh — the director container
    presents its seeded key against ``host.docker.internal:<port>``;
    the host uses the enrolled keypair + published loopback port."""
    key, ssh_host, ssh_port = _gitserver_ssh_target("gitserver", None)
    return sh(
        [
            "ssh", "-i", str(key),
            "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
            "-p", str(ssh_port),
            f"git@{ssh_host}",
            command,
        ],
        check=check,
    )


def store_reachable() -> bool:
    """Cheap wire probe — any command is refused (rc 1) once sshd
    answers; 255 means transport/auth failure."""
    return _wire_ssh("true", check=False).returncode != 255


def init_store_repo(project: str, branch: str) -> str:
    """Provision ``<project>.git`` on the store over ssh — creates it
    bare when missing and (re)asserts the receive matrix either way,
    so callers can invoke it unconditionally. Returns "created" or
    "exists"."""
    proc = _wire_ssh(
        f"{INIT_VERB} {project}.git {branch}", check=False
    )
    if proc.returncode != 0:
        raise BsecError(
            f"gitserver init refused: "
            f"{(proc.stderr or proc.stdout or '').strip()[-300:]}"
        )
    return (proc.stdout or "exists").split()[0]


def wire_git_env() -> dict:
    """env for pushing/fetching the store over the wire — the seeded
    key against ``host.docker.internal`` inside containers, the
    enrolled keypair + published loopback port on the host."""
    key, ssh_host, ssh_port = _gitserver_ssh_target("gitserver", None)
    return {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": (
            f"ssh -i {key} -p {ssh_port} -o IdentitiesOnly=yes "
            "-o StrictHostKeyChecking=accept-new -o BatchMode=yes"
        ),
    }


def delete_merged_branch(repo: str, branch: str) -> dict:
    """The secretary-tool entry — route the guarded delete by
    ``repo:`` form: a local path deletes in place; an ssh URL issues
    the ``blue-gitserver-delete-merged`` wire verb (the precondition
    is enforced server-side either way)."""
    repo = (repo or "").strip()
    if not repo:
        raise BsecError("project has no configured repo")
    if repo.startswith(("/", "~", ".")):
        return delete_merged_local(Path(repo).expanduser(), branch)
    m = _SSH_URL_RE.match(repo)
    if m is None:
        raise BsecError(
            f"merged-branch delete supports ssh:// and local repos "
            f"only: {repo!r}"
        )
    host, port, path = (
        m.group("host"),
        int(m.group("port")) if m.group("port") else None,
        m.group("path"),
    )
    name = Path(path).name
    if not name.endswith(".git"):
        raise BsecError(f"repo URL path is not a bare repo: {path!r}")
    key, ssh_host, ssh_port = _gitserver_ssh_target(host, port)
    argv = [
        "ssh", "-i", str(key),
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "BatchMode=yes",
        "-p", str(ssh_port),
        f"git@{ssh_host}",
        f"{DELETE_MERGED_VERB} {name} {branch}",
    ]
    proc = sh(argv, check=False)
    if proc.returncode != 0:
        raise BsecError(
            f"delete-merged refused: "
            f"{(proc.stderr or proc.stdout or '').strip()[-300:]}"
        )
    return {
        "repo": name,
        "deleted": branch,
        "via": f"ssh://git@{ssh_host}:{ssh_port}",
        "output": (proc.stdout or "").strip(),
    }


def merge_branch(
    repo: str, branch: str, target: Optional[str] = None
) -> dict:
    """Merge ``<branch>`` onto ``<target>`` (the repo's default
    branch when omitted) ON the canonical store — issues the
    ``blue-gitserver-merge`` wire verb: a fast-forward-only
    compare-and-swap ``update-ref`` inside the container, so a merge
    never touches an agent worktree and can run while the worker is
    still busy (it merges whatever head was last pushed).
    Local-path repos are refused — the worktree merge path serves
    those; ``MergeRefused.code`` carries the verb's refusal word."""
    repo = (repo or "").strip()
    if not repo:
        raise BsecError("project has no configured repo")
    branch = (branch or "").strip()
    if not branch or any(c in branch for c in " \t\n"):
        raise BsecError(f"bad branch name: {branch!r}")
    target = (target or "").strip()
    if any(c in target for c in " \t\n"):
        raise BsecError(f"bad merge target: {target!r}")
    if repo.startswith(("/", "~", ".")):
        raise BsecError(
            "gitserver merge serves ssh:// store repos only — "
            "local-path repos keep the worktree merge path"
        )
    m = _SSH_URL_RE.match(repo)
    if m is None:
        raise BsecError(
            f"gitserver merge supports ssh:// repos only: {repo!r}"
        )
    host, port, path = (
        m.group("host"),
        int(m.group("port")) if m.group("port") else None,
        m.group("path"),
    )
    name = Path(path).name
    if not name.endswith(".git"):
        raise BsecError(f"repo URL path is not a bare repo: {path!r}")
    key, ssh_host, ssh_port = _gitserver_ssh_target(host, port)
    wire = f"{MERGE_VERB} {name} {branch} {target}".strip()
    proc = sh(
        [
            "ssh", "-i", str(key),
            "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
            "-p", str(ssh_port),
            f"git@{ssh_host}",
            wire,
        ],
        check=False,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        words = out.split()
        code = words[0] if words else "merge_refused"
        detail = (proc.stderr or "").strip() or out
        raise MergeRefused(code, detail[-300:])
    words = out.split()
    return {
        "repo": name,
        "branch": branch,
        "target": target or None,
        "sha": words[-1] if words else "",
        "state": words[0] if words else "merged",
        "via": f"ssh://git@{ssh_host}:{ssh_port}",
        "output": out,
    }


def cmd_delete_branch(project: str, branch: str) -> None:
    """Delete a MERGED branch on the canonical store — the one
    destructive-shaped op routine use needs (post-merge plan-branch
    cleanup). Unmerged branches fail; nothing else destructive is
    offered."""
    mode = store_mode()
    if mode == "bind":
        result = delete_merged_local(
            _store_dir() / f"{project}.git", branch
        )
    else:
        if not docker._container_running(docker.GITSERVER):
            raise BsecError(
                f"{docker.GITSERVER} is not running — bsec gitserver up first"
            )
        proc = docker._docker(
            "exec", "-u", "git", docker.GITSERVER,
            DELETE_MERGED_VERB, f"{project}.git", branch,
            check=False,
        )
        if proc.returncode != 0:
            raise BsecError(
                f"delete-merged refused: "
                f"{(proc.stderr or proc.stdout or '').strip()[-300:]}"
            )
        result = {"repo": f"{project}.git", "deleted": branch,
                  "via": "docker exec"}
    ok(f"deleted {result['deleted']} in {result['repo']} "
       f"({result['via']})")


# -- session tags + refs listing ------------------------------------------------------


def _session_tag(tag: str) -> str:
    """Validated ``session/<id>`` — the tag verb exists for dispatch
    traceability only, so the namespace + word-form check happens
    client-side too (the server repeats it)."""
    tag = (tag or "").strip()
    if (
        not tag.startswith("session/")
        or len(tag) == len("session/")
        or any(c in tag for c in " \t\n")
    ):
        raise BsecError(f"tag must be session/<id>: {tag!r}")
    return tag


def _tag_local(
    repo: Path, tag: str, target: str, message: str
) -> dict:
    """Annotated ``session/<id>`` tag on a local-path bare repo — the
    same immutability rule as the wire verb: same-target re-runs
    report ``exists``, conflicting tags refuse."""
    if not repo.is_dir():
        raise BsecError(f"no such repo: {repo}")
    sha = sh(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
         f"{target}^{{commit}}"],
        check=False,
    ).stdout.strip()
    if not sha:
        raise BsecError(f"target is not a commit in {repo}: {target}")
    existing = sh(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
         f"refs/tags/{tag}^{{commit}}"],
        check=False,
    ).stdout.strip()
    if existing:
        if existing == sha:
            return {"repo": repo.name, "tag": tag, "sha": sha,
                    "state": "exists", "via": "local"}
        raise BsecError(
            f"tag {tag} already exists on {existing} — refusing "
            "(tags are immutable)"
        )
    sh([
        "git", "-C", str(repo),
        "-c", "user.name=blue-secretary",
        "-c", "user.email=blue-secretary@localhost",
        "tag", "-a", "-m", message or f"session tag {tag}", tag, sha,
    ])
    return {"repo": repo.name, "tag": tag, "sha": sha,
            "state": "tagged", "via": "local"}


def tag_session(
    repo: str, tag: str, target: str, message: str = ""
) -> dict:
    """Create the annotated ``session/<id>`` tag — route by ``repo:``
    form like `delete_merged_branch`: a local path tags in place; an
    ssh URL issues the ``blue-gitserver-tag`` wire verb (namespace +
    immutability enforced server-side either way)."""
    tag = _session_tag(tag)
    repo = (repo or "").strip()
    if not repo:
        raise BsecError("project has no configured repo")
    if repo.startswith(("/", "~", ".")):
        return _tag_local(
            Path(repo).expanduser(), tag, target, message
        )
    m = _SSH_URL_RE.match(repo)
    if m is None:
        raise BsecError(
            f"session tagging supports ssh:// and local repos only: "
            f"{repo!r}"
        )
    host, port, path = (
        m.group("host"),
        int(m.group("port")) if m.group("port") else None,
        m.group("path"),
    )
    name = Path(path).name
    if not name.endswith(".git"):
        raise BsecError(f"repo URL path is not a bare repo: {path!r}")
    if any(c in (target or "") for c in " \t\n"):
        raise BsecError(f"bad tag target: {target!r}")
    key, ssh_host, ssh_port = _gitserver_ssh_target(host, port)
    wire_msg = " ".join((message or "").split())
    proc = sh(
        [
            "ssh", "-i", str(key),
            "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
            "-p", str(ssh_port),
            f"git@{ssh_host}",
            f"{TAG_VERB} {name} {tag} {target} {wire_msg}".strip(),
        ],
        check=False,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise BsecError(
            f"session tag refused: "
            f"{(proc.stderr or out or '').strip()[-300:]}"
        )
    words = out.split()
    return {
        "repo": name,
        "tag": tag,
        "sha": words[-1] if words else "",
        "state": words[0] if words else "tagged",
        "via": f"ssh://git@{ssh_host}:{ssh_port}",
    }


def remote_refs(repo: str) -> dict:
    """HEAD + heads + ``session/*`` tags on a repo — read-only
    ``git ls-remote``. Local paths list in place; ssh URLs present
    the enrolled keypair / seeded key per client kind (the
    ``gitserver`` alias translates to the published loopback port on
    the host)."""
    repo = (repo or "").strip()
    if not repo:
        raise BsecError("project has no configured repo")
    url = repo
    env = {"GIT_TERMINAL_PROMPT": "0"}
    if not repo.startswith(("/", "~", ".")):
        m = _SSH_URL_RE.match(repo)
        if m is None:
            raise BsecError(
                f"refs listing supports ssh:// and local repos only: "
                f"{repo!r}"
            )
        key, ssh_host, ssh_port = _gitserver_ssh_target(
            m.group("host"),
            int(m.group("port")) if m.group("port") else None,
        )
        url = f"ssh://git@{ssh_host}:{ssh_port}/{m.group('path')}"
        env["GIT_SSH_COMMAND"] = (
            f"ssh -i {key} -o IdentitiesOnly=yes "
            "-o StrictHostKeyChecking=accept-new -o BatchMode=yes"
        )
    proc = sh(
        ["git", "ls-remote", url,
         "HEAD", "refs/heads/*", "refs/tags/session/*"],
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise BsecError(
            f"ls-remote failed: "
            f"{(proc.stderr or '').strip()[-300:]}"
        )
    head = None
    heads: dict[str, str] = {}
    session_tags: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        sha, _, ref = line.partition("\t")
        if ref == "HEAD":
            head = sha
        elif ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/"):]] = sha
        elif ref.startswith("refs/tags/session/"):
            name = ref[len("refs/tags/"):]
            if name.endswith("^{}"):
                session_tags[name[:-3]] = sha   # annotated → peeled commit
            elif name not in session_tags:
                session_tags[name] = sha        # lightweight → tip commit
    return {
        "repo": repo,
        "head": head,
        "heads": heads,
        "session_tags": session_tags,
    }


def cmd_tag(
    project: str, tag: str, target: str, message: str | None = None
) -> None:
    """Create the annotated ``session/<id>`` tag on the store repo —
    bind mode tags the mount in place; otherwise the wire verb does
    it inside the container."""
    if store_mode() == "bind":
        result = tag_session(
            str(_store_dir() / f"{project}.git"), tag, target,
            message or "",
        )
    else:
        result = tag_session(
            f"ssh://git@gitserver/{project}.git", tag, target,
            message or "",
        )
    ok(f"{result['state']} {result['tag']} -> "
       f"{result['sha'][:12]} in {result['repo']} ({result['via']})")


def cmd_refs(project: str) -> None:
    """List the store repo's branches + ``session/*`` tags — the
    session -> branch -> commits view the secretary's repo_refs tool
    serves."""
    if store_mode() == "bind":
        out = remote_refs(str(_store_dir() / f"{project}.git"))
    else:
        out = remote_refs(f"ssh://git@gitserver/{project}.git")
    say(json.dumps(out, indent=2))


# -- migrate --------------------------------------------------------------------------

# A non-store transport — ``scheme://…`` or scp-style
# ``user@host:path``. Bare names/relative specs match neither and
# stay unmigrated (they resolve under the agent user's home, which
# the secretary can't seed).
_REMOTE_URL_RE = re.compile(
    r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*://|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:)"
)


def _is_store_url(repo: str, gport: int) -> bool:
    """``repo:`` already points at the canonical store — the retired
    ``gitserver`` net alias (port-free), or a loopback/host-gateway
    form on the published ssh port."""
    m = _SSH_URL_RE.match(repo)
    if m is None:
        return False
    host = m.group("host")
    if host == "gitserver":
        return True
    if host not in ("127.0.0.1", "localhost", "host.docker.internal"):
        return False
    port = m.group("port")
    return port is not None and int(port) == gport


def _is_alias_url(repo: str) -> bool:
    """The retired ``ssh://git@gitserver/<p>.git`` net-alias form —
    docker-runtime entries still carrying it get rewritten to the
    canonical host-gateway URL."""
    m = _SSH_URL_RE.match(repo)
    return m is not None and m.group("host") == "gitserver"


def _seed_remote(project: str, url: str, gh: dict) -> None:
    """Clone a remote ``repo:`` into a temp dir and push its refs to
    ``<project>.git`` on the store — the remote-URL half of
    ``cmd_migrate`` (the secretary's github env covers private
    sources)."""
    from . import projects as _projects

    tmp = Path(tempfile.mkdtemp(prefix=f"bsec-migrate-{project}-"))
    try:
        work = tmp / project
        sh(
            ["git", "clone", "--quiet", url, str(work)],
            env={
                **_projects._github_git_env(gh),
                **_projects._github_auth_env(gh, url),
            },
        )
        docker.seed_store_repo(project, work)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _update_repo_line(
    text: str, key_path: tuple[str, ...], user: str, name: str,
    repo: str,
) -> str:
    """``repo:`` line rewritten in place under
    ``<user>.projects.<name>`` — same anchor-walk + verify discipline
    as projects.py's insert/remove (raises before disk when an anchor
    is missing)."""
    from . import projects as _projects

    lines = text.splitlines(keepends=True)
    idx, indent = -1, -1
    for key in key_path:
        idx = _projects._child_key(lines, idx + 1, indent, key)
        if idx is None:
            raise BsecError(
                f"cannot locate `{key}:` ({'.'.join(key_path)}) in "
                "the config text — update the repo entry manually"
            )
        indent = _projects._indent_of(lines[idx])
    uidx = _projects._child_key(lines, idx + 1, indent, user)
    if uidx is None:
        raise BsecError(
            f"`{user}:` not found under agent_users — update the "
            "repo entry manually"
        )
    pidx = _projects._child_key(
        lines, uidx + 1, _projects._indent_of(lines[uidx]), "projects"
    )
    if pidx is None:
        raise BsecError(
            f"`projects:` not found under `{user}:` — update the "
            "repo entry manually"
        )
    kidx = _projects._child_key(
        lines, pidx + 1, _projects._indent_of(lines[pidx]), name
    )
    if kidx is None:
        raise BsecError(
            f"`{name}:` not found under `{user}.projects` — update "
            "the repo entry manually"
        )
    ridx = _projects._child_key(
        lines, kidx + 1, _projects._indent_of(lines[kidx]), "repo"
    )
    if ridx is None:
        raise BsecError(
            f"`repo:` not found under `{user}.projects.{name}` — "
            "update the repo entry manually"
        )
    value, _, comment = lines[ridx].strip().partition("#")
    tail = f"  #{comment.rstrip()}" if comment.strip() else ""
    lines[ridx] = (
        f"{' ' * _projects._indent_of(lines[ridx])}"
        f"repo: {json.dumps(repo)}{tail}\n"
    )
    new_text = "".join(lines)
    _projects._verify_inserted(new_text, key_path, user, name, repo)
    return new_text


def _checkout_origin(checkout: Path) -> str | None:
    """The checkout's current ``origin`` URL — ``None`` when the
    checkout doesn't exist, ``""`` when it has no origin remote."""
    if not (checkout / ".git").exists():
        return None
    proc = sh(
        ["git", "-C", str(checkout), "remote", "get-url", "origin"],
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _host_checkout(uname: str, spec: dict, pname: str) -> Path | None:
    """A host-runtime agent user's checkout dir — `path` is
    agent-user-relative: `~` resolves against THEIR home, never the
    operator's."""
    p = spec.get("path") or "~/projects"
    if p.startswith("~/") or not Path(p).is_absolute():
        from blue_agent.agent_users import agent_home

        home = agent_home(uname)
        return (Path(home) / p.lstrip("~/") / pname) if home else None
    return Path(p) / pname


def cmd_migrate(
    projects: list[str] | None = None,
    config_path: str | None = None,
    env: str | None = None,
) -> None:
    """Move every configured project whose ``repo:`` is not already
    a store URL onto the canonical store: local checkouts seed
    ``<project>.git`` in place, remote URLs (``https://``, ``git@``,
    non-store ``ssh://``) are cloned into a temp dir and pushed —
    a GitHub source is also recorded in ``remotes.yaml`` so
    `bsec gitserver mirror` can publish it. Each ``repo:`` line is
    rewritten to the ssh URL its agent user's runtime speaks
    (``ssh://git@host.docker.internal:<port>`` for docker users —
    the gateway reaches the store from ANY daemon — the published
    loopback URL for host users). Docker entries still on the
    retired ``ssh://git@gitserver/`` alias are rewritten in place,
    and surviving host checkouts'
    ``origin`` is repointed — including host checkouts whose
    ``repo:`` was already a store URL but still point ``origin`` at
    a pre-migration remote (the old two-remote layout). Idempotent;
    re-runs converge."""
    from . import projects as _projects

    docker.require_gitserver()
    cfg_path = _resolve_config_path(config_path, env)
    cfg = _load_agent_config(config_path, env)
    users_map, key_path = _projects._agent_users_subtree(cfg or {})
    gh = _projects._github_cfg(cfg or {})
    gport = docker._gitserver_port()
    only = set(projects or [])
    targets = []
    rewrites: list[tuple[str, str]] = []
    repoints: list[tuple[Path, str]] = []
    for uname, spec in (users_map or {}).items():
        runtime = (spec or {}).get("runtime")
        for pname, pspec in ((spec or {}).get("projects") or {}).items():
            repo = ((pspec or {}).get("repo") or "").strip()
            if not repo or (only and pname not in only):
                continue          # unset, or filtered out
            if _is_store_url(repo, gport):
                # Already on the store. Docker-runtime entries still
                # on the retired `gitserver` net alias are rewritten
                # to the canonical host-gateway URL; a surviving host
                # checkout may still point origin at the
                # pre-migration remote — the repoint pass normalizes
                # it to the host store URL.
                if runtime == "docker":
                    if _is_alias_url(repo):
                        rewrites.append((uname, pname))
                else:
                    url = (
                        f"ssh://git@127.0.0.1:{gport}/{pname}.git"
                    )
                    checkout = _host_checkout(uname, spec or {}, pname)
                    origin = (
                        _checkout_origin(checkout)
                        if checkout is not None
                        else None
                    )
                    if origin is not None and origin != url:
                        repoints.append((checkout, url))
                continue
            if repo.startswith(("/", "~", ".")):
                kind = "local"
            elif _REMOTE_URL_RE.match(repo):
                kind = "remote"
            else:
                warn(f"{pname}: repo {repo!r} is not a path or URL "
                     "— left as-is")
                continue
            targets.append((uname, spec or {}, pname, kind, repo))
    if not targets and not repoints and not rewrites:
        extra = f" matching {sorted(only)}" if only else ""
        say(f"nothing to migrate — every configured `repo:` is "
            f"already a store URL{extra}")
        return

    seeded: dict[str, bool] = {}
    for _uname, _spec, pname, kind, repo in targets:
        if pname in seeded:
            continue
        if kind == "remote":
            try:
                _seed_remote(pname, repo, gh)
            except BsecError as e:
                warn(f"{pname}: import from {repo} failed "
                     f"({e}) — left as-is")
                seeded[pname] = False
                continue
            ok(f"seeded {pname} (from {repo})")
            if _projects._is_github_url(gh, repo):
                cmd_remote(pname, repo)
            seeded[pname] = True
            continue
        src = Path(repo).expanduser()
        if (src / ".git").exists():
            url = docker.seed_store_repo(pname, src)
            ok(f"seeded {pname} -> {url} (from {src})")
            seeded[pname] = True
        else:
            warn(f"{pname}: local repo {src} missing — left as-is")
            seeded[pname] = False

    if targets or rewrites:
        text = cfg_path.read_text()
        for uname, spec, pname, _kind, _repo in targets:
            if not seeded.get(pname):
                continue
            runtime = spec.get("runtime")
            new_repo = (
                f"ssh://git@host.docker.internal:{gport}/{pname}.git"
                if runtime == "docker"
                else f"ssh://git@127.0.0.1:{gport}/{pname}.git"
            )
            text = _update_repo_line(
                text, key_path, uname, pname, new_repo)
            ok(f"agent_users.{uname}.projects.{pname}.repo -> {new_repo}")
            if runtime != "docker":
                checkout = _host_checkout(uname, spec, pname)
                if checkout is not None:
                    repoints.append((checkout, new_repo))
        for uname, pname in rewrites:
            new_repo = (
                f"ssh://git@host.docker.internal:{gport}/{pname}.git"
            )
            text = _update_repo_line(
                text, key_path, uname, pname, new_repo)
            ok(f"agent_users.{uname}.projects.{pname}.repo -> {new_repo} "
               "(retired `gitserver` alias)")
        cfg_path.write_text(text)
        ok(f"rewrote {cfg_path}")
    for checkout, new_repo in repoints:
        origin = _checkout_origin(checkout)
        if origin is None or origin == new_repo:
            continue                # no surviving checkout / converged
        verb = "set-url" if origin else "add"
        sh(["git", "-C", str(checkout),
            "remote", verb, "origin", new_repo])
        ok(f"{checkout} origin -> {new_repo}")


# -- url forms -------------------------------------------------------------------------


def cmd_url(project: str = "<project>") -> None:
    """Print the ssh URL for each client kind — the publish-on-
    0.0.0.0 endpoint serves every daemon on the host and the LAN;
    the host-gateway form is THE container form (the `gitserver`
    net alias is retired)."""
    port = docker._gitserver_port()
    name = f"{project}.git"
    say("URL forms per client kind:")
    say(f"  host checkout:            "
        f"ssh://git@127.0.0.1:{port}/{name}")
    say(f"  container (any daemon):   "
        f"ssh://git@host.docker.internal:{port}/{name}")
    say(f"  LAN peer:                 "
        f"ssh://git@<host-lan-ip>:{port}/{name}")
