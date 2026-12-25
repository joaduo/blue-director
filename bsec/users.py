"""Agent OS-user management — `bsec user add|list|doctor|runas`.

One-time, interactive-sudo operations that prepare a dedicated,
unprivileged account for `devin acp` sessions:

  1. OS user (hidden, nologin shell, random password, blueagents
     as primary group — never `staff`)
  2. shared `blueagents` group (caller + agent user)
  3. libexec: devin+claude wrappers, the claude runas shim + auth
     probe, check-permissions probe, git safe.directory helper,
     agent-env-check toolchain probe and one shared claude binary
     under /usr/local/libexec/blue-agent/
  4. args-pinned sudoers fragment /etc/sudoers.d/blue-agent-<name>
  5. node toolchain (macOS): brew node + pnpm as the brew-prefix
     owner, group-shared pnpm store, per-user pnpm rc + shell
     PATH backstops via the home-setup script
  6. verification (sudo -n -u <name> wrapper <devin> --version,
     <claude> -v, claude auth probe, agent-env-check probe)
  7. caller-home isolation audit (probe run as the agent)

`bsec user runas <name> CMD...` runs an arbitrary command as the
agent via interactive sudo — the operator's escape hatch; the
pinned `check-permissions` probe covers the programmatic case.

Platform adapters are isolated here: macOS (sysadminctl/dscl/
dsmemberutil) vs Linux (useradd/groupadd/usermod). Everything the
broker needs at runtime is POSIX — only creation differs.
"""
import grp
import json
import os
import pwd
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

from blue_agent.session_env import ENV_SCRUB_SH, sudoers_env_keep

AGENT_GROUP = "blueagents"
WRAPPER_DIR = "/usr/local/libexec/blue-agent"
WRAPPER_PATH = f"{WRAPPER_DIR}/devin-acp"
PROBE_PATH = f"{WRAPPER_DIR}/check-permissions"
SAFE_DIR_PATH = f"{WRAPPER_DIR}/git-safe-directory"
# Claude spawn chain (see blue_agent.agent_users): the claude-agent-sdk
# spawns `cli_path` directly — the runas shim re-execs the real binary
# under the agent user via sudo; the wrapper normalizes env the same
# way devin-acp does; the probe reports the agent user's claude auth;
# and one SHARED binary serves every agent user (the SDK bundles the
# CLI — no per-user install needed).
CLAUDE_WRAPPER_PATH = f"{WRAPPER_DIR}/claude-acp"
CLAUDE_SHIM_PATH = f"{WRAPPER_DIR}/claude-sdk-runas"
CLAUDE_AUTH_PROBE_PATH = f"{WRAPPER_DIR}/claude-auth-check"
CLAUDE_BIN_PATH = f"{WRAPPER_DIR}/claude"
OPENCODE_BIN_PATH = f"{WRAPPER_DIR}/opencode"
ENV_PROBE_PATH = f"{WRAPPER_DIR}/agent-env-check"
SUDOERS_DIR = "/etc/sudoers.d"
# Shared pnpm store: one copy of every package on the machine,
# hard-linked into each project's node_modules (same-volume
# requirement — /Users and /usr/local share the system APFS volume).
# root:blueagents 2775 — every agent user writes via the group.
PNPM_STORE_DIR = "/usr/local/share/blue-agent/pnpm-store"
# macOS toolchain provisioning: one machine-level Homebrew install
# (the caller owns the brew prefix) shared by every agent user.
BREW_PREFIXES = ("/opt/homebrew", "/usr/local")
NODE_FORMULAE = ("node", "pnpm")
DARWIN_DEVIN_PATH = (
    "/Applications/Devin.app/Contents/Resources/app/extensions/"
    "windsurf/devin/bin/devin"
)
CALLER = os.environ.get("USER") or os.environ.get("LOGNAME") or ""

IS_MACOS = sys.platform == "darwin"
# Root's group for root-owned installs — `wheel` on macOS, `root` on
# Linux (no wheel group there; host-multi is a Linux story).
ROOT_GROUP = "wheel" if IS_MACOS else "root"


class BsecError(RuntimeError):
    pass


def sh(
    cmd: list[str],
    *,
    sudo: bool = False,
    check: bool = True,
    capture: bool = True,
    cwd: str | None = None,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    argv = (["sudo"] + cmd) if sudo else cmd
    proc = subprocess.run(
        argv,
        capture_output=capture,
        text=True,
        cwd=cwd,
        env={**os.environ, **env} if env else None,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise BsecError(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{err}")
    return proc


def say(msg: str) -> None:
    # Flush so headers stay ordered ahead of inherited-stdio
    # subprocess output (e.g. setup scripts run with capture=False).
    print(msg, flush=True)


def ok(msg: str) -> None:
    print(f"  ✓ {msg}")


def warn(msg: str) -> None:
    print(f"  ! {msg}")


# -- lookups --------------------------------------------------------------------


def user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def user_home(name: str) -> str | None:
    try:
        return pwd.getpwnam(name).pw_dir
    except KeyError:
        return None


def devin_path_for(name: str) -> str:
    """Real devin binary pinned in sudoers/wrapper args."""
    if IS_MACOS:
        if not Path(DARWIN_DEVIN_PATH).exists():
            raise BsecError(f"devin binary not found: {DARWIN_DEVIN_PATH}")
        return DARWIN_DEVIN_PATH
    home = user_home(name)
    candidate = Path(home or "") / ".local" / "bin" / "devin"
    return str(candidate)


def claude_path_for(name: str, cfg: dict | None = None) -> str:
    """Real claude binary pinned in sudoers — mirrors
    ``blue_agent.agent_users.default_claude_path``: configured
    ``agent.runner.claude_path`` > shared libexec install > per-user
    ``~/.local/bin/claude``. Defaults to the libexec path even before
    the binary lands so the pin stays stable."""
    runner = (((cfg or {}).get("agent") or {}).get("runner")) or {}
    custom = runner.get("claude_path") or os.environ.get(
        "BLUE_CLAUDE_PATH"
    )
    if custom:
        return os.path.expanduser(custom)
    if Path(CLAUDE_BIN_PATH).exists():
        return CLAUDE_BIN_PATH
    home = user_home(name)
    candidate = Path(home or "") / ".local" / "bin" / "claude"
    if candidate.exists():
        return str(candidate)
    return CLAUDE_BIN_PATH


def opencode_path_for(name: str, cfg: dict | None = None) -> str:
    """Real opencode binary pinned in sudoers — mirrors
    ``blue_agent.agent_users.default_opencode_path``: configured
    ``agent.runner.opencode_path`` > the agent user's own install
    (``~/.opencode/bin`` then ``~/.local/bin``) > shared libexec.
    Defaults to the canonical ``~/.opencode/bin`` landing spot even
    before the binary lands so the pin stays stable."""
    runner = (((cfg or {}).get("agent") or {}).get("runner")) or {}
    custom = runner.get("opencode_path") or os.environ.get(
        "BLUE_OPENCODE_PATH"
    )
    if custom:
        return os.path.expanduser(custom)
    home = user_home(name)
    for rel in (".opencode/bin/opencode", ".local/bin/opencode"):
        candidate = Path(home or "") / rel
        if candidate.exists():
            return str(candidate)
    if Path(OPENCODE_BIN_PATH).exists():
        return OPENCODE_BIN_PATH
    return str(Path(home or "") / ".opencode" / "bin" / "opencode")


def opencode_auth_state_for(name: str) -> tuple[bool, str]:
    """Auth store check for an agent user's opencode — `auth.json`
    (pre-2.6) or active `credential` rows in `opencode.db` (2.6.x —
    where `/connect`/`auth login` write), statted/read directly
    (unreadable home degrades to a soft unknown, never a hard failure:
    opencode ships provider-free models and auth stays optional)."""
    data_dir = Path(user_home(name) or "") / ".local/share/opencode"
    store = data_dir / "auth.json"
    try:
        if store.is_file() and store.stat().st_size > 0:
            return True, str(store)
    except OSError as e:
        return False, f"cannot inspect {store}: {e}"
    db_path = data_dir / "opencode.db"
    try:
        if db_path.is_file():
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                rows = db.execute(
                    "select integration_id from credential where active=1"
                ).fetchall()
            finally:
                db.close()
            if rows:
                providers = sorted({str(r[0]) for r in rows if r[0]})
                return True, (
                    f"{db_path} credentials: {', '.join(providers)}"
                )
            return False, f"no active credentials in {db_path}"
    except (OSError, sqlite3.Error) as e:
        return False, f"cannot inspect {db_path}: {e}"
    if store.is_file():
        return False, f"empty auth store: {store}"
    return False, f"no {store}"


def claude_source_binary() -> Path | None:
    """A claude binary to seed the shared libexec install — the
    claude-agent-sdk bundles the CLI (no separate install needed);
    BLUE_CLAUDE_PATH/PATH cover custom builds."""
    custom = os.environ.get("BLUE_CLAUDE_PATH")
    if custom and Path(custom).is_file():
        return Path(custom)
    try:
        import claude_agent_sdk

        bundled = (
            Path(claude_agent_sdk.__file__).resolve().parent
            / "_bundled"
            / "claude"
        )
        if bundled.is_file():
            return bundled
    except ImportError:
        pass
    found = shutil.which("claude")
    return Path(found) if found else None


def install_claude_binary(src: Path | None = None) -> Path | None:
    """Copy the resolved claude binary into shared libexec —
    root-owned, one install for every agent user. Returns the
    installed path, or None when no source binary was found."""
    src = src or claude_source_binary()
    if src is None:
        return None
    sh(
        ["install", "-m", "755", "-o", "root", "-g", ROOT_GROUP,
         str(src), CLAUDE_BIN_PATH],
        sudo=True,
    )
    return Path(CLAUDE_BIN_PATH)


def opencode_source_binary() -> Path | None:
    """An opencode binary to seed the shared libexec install —
    BLUE_OPENCODE_PATH, the caller's own ~/.opencode/bin install,
    then PATH. Unlike claude there is no bundled SDK binary; the
    canonical install is per-user (`curl -fsSL
    https://opencode.ai/install | bash`)."""
    custom = os.environ.get("BLUE_OPENCODE_PATH")
    if custom and Path(custom).is_file():
        return Path(custom)
    for cand in (
        Path.home() / ".opencode" / "bin" / "opencode",
        Path.home() / ".local" / "bin" / "opencode",
    ):
        if cand.is_file():
            return cand.resolve()
    found = shutil.which("opencode")
    return Path(found).resolve() if found else None


def install_opencode_binary(src: Path | None = None) -> Path | None:
    """Copy the resolved opencode binary into shared libexec —
    root-owned, one install for every agent user. Returns the
    installed path, or None when no source binary was found."""
    src = src or opencode_source_binary()
    if src is None:
        return None
    sh(
        ["install", "-m", "755", "-o", "root", "-g", ROOT_GROUP,
         str(src), OPENCODE_BIN_PATH],
        sudo=True,
    )
    return Path(OPENCODE_BIN_PATH)


# -- group ----------------------------------------------------------------------


def _group_exists() -> bool:
    if IS_MACOS:
        return sh(["dscl", ".", "-read", f"/Groups/{AGENT_GROUP}"], check=False).returncode == 0
    return sh(["getent", "group", AGENT_GROUP], check=False).returncode == 0


def _free_gid() -> int:
    proc = sh(["dscl", ".", "-list", "/Groups", "PrimaryGroupID"], sudo=True)
    used = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].isdigit():
            used.add(int(parts[-1]))
    gid = 400
    while gid in used:
        gid += 1
    return gid


def ensure_group() -> None:
    """Create `blueagents` if missing; ensure CALLER + target member."""
    if not _group_exists():
        say(f"creating group {AGENT_GROUP}")
        if IS_MACOS:
            gid = _free_gid()
            for args in (
                ["dscl", ".", "-create", f"/Groups/{AGENT_GROUP}"],
                ["dscl", ".", "-create", f"/Groups/{AGENT_GROUP}", "PrimaryGroupID", str(gid)],
                ["dscl", ".", "-create", f"/Groups/{AGENT_GROUP}", "RealName", "Blue Agents"],
                ["dscl", ".", "-create", f"/Groups/{AGENT_GROUP}", "Password", "*"],
            ):
                sh(args, sudo=True)
        else:
            sh(["groupadd", AGENT_GROUP], sudo=True)
    else:
        say(f"group {AGENT_GROUP} exists")


def ensure_projects_dir(name: str) -> None:
    """Pre-create ``<home>/projects`` — the orchestrator can't mkdir
    inside the agent home (home is 750: group traverse-only by
    design), so the dir must exist before setup_project clones into
    it. owner=agent, group=blueagents, mode 2770 (setgid): the agent
    owns it, the orchestrator writes via group, children inherit the
    group."""
    home = user_home(name)
    if not home:
        raise BsecError(f"cannot resolve home for {name}")
    target = Path(home) / "projects"
    sh(
        [
            "install", "-d", "-o", name, "-g", AGENT_GROUP,
            "-m", "770", str(target),
        ],
        sudo=True,
    )
    sh(["chmod", "g+s", str(target)], sudo=True)


def add_group_member(user: str) -> None:
    if is_member(user):
        return
    if IS_MACOS:
        sh(
            ["dscl", ".", "-append", f"/Groups/{AGENT_GROUP}", "GroupMembership", user],
            sudo=True,
        )
    else:
        sh(["usermod", "-aG", AGENT_GROUP, user], sudo=True)


def is_member(user: str) -> bool:
    if IS_MACOS:
        proc = sh(
            ["dsmemberutil", "checkmembership", "-U", user, "-G", AGENT_GROUP],
            check=False,
        )
        return "is a member" in (proc.stdout + proc.stderr)
    proc = sh(["id", "-nG", user], check=False)
    return AGENT_GROUP in (proc.stdout or "").split()


def group_gid() -> int:
    """Numeric gid of `blueagents` — needed to pin it as an agent
    user's primary group (so macOS doesn't default them to `staff`,
    which every local user shares)."""
    if IS_MACOS:
        proc = sh(
            ["dscl", ".", "-read", f"/Groups/{AGENT_GROUP}", "PrimaryGroupID"],
            check=False,
        )
        for token in (proc.stdout or "").split():
            if token.isdigit():
                return int(token)
    else:
        proc = sh(["getent", "group", AGENT_GROUP], check=False)
        parts = (proc.stdout or "").strip().split(":")
        if len(parts) >= 3 and parts[2].isdigit():
            return int(parts[2])
    raise BsecError(f"cannot resolve gid for group {AGENT_GROUP}")


def primary_group(user: str) -> tuple[int, str] | None:
    proc = sh(["id", "-g", user], check=False)
    if proc.returncode != 0 or not proc.stdout.strip().isdigit():
        return None
    gid = int(proc.stdout.strip())
    try:
        return gid, grp.getgrgid(gid).gr_name
    except KeyError:
        return gid, str(gid)


def ensure_primary_group(name: str, fix: bool = False) -> None:
    """Agent users must not keep a shared primary group like `staff`
    (macOS default for sysadminctl-created users) — it grants them
    whatever that group can reach system-wide, e.g. a `750` caller
    home owned by `staff`."""
    want = group_gid()
    cur = primary_group(name)
    if cur is None:
        warn(f"cannot read primary group of {name}")
        return
    gid, gname = cur
    if gid == want:
        ok(f"{name} primary group = {AGENT_GROUP}")
        return
    if fix:
        if IS_MACOS:
            sh(
                ["dscl", ".", "-create", f"/Users/{name}", "PrimaryGroupID", str(want)],
                sudo=True,
            )
        else:
            sh(["usermod", "-g", AGENT_GROUP, name], sudo=True)
        ok(f"{name} primary group → {AGENT_GROUP} (was {gname})")
    else:
        warn(
            f"{name} primary group is {gname} (gid {gid}), not {AGENT_GROUP}"
            " — re-run with --fix to repair"
        )


# -- user creation ---------------------------------------------------------------


def create_user(name: str, fullname: str, home: str) -> None:
    password = secrets.token_hex(16)  # random, unknown — account can't log in
    gid = group_gid()  # primary group: blueagents, never staff/users
    if IS_MACOS:
        sh(
            [
                "sysadminctl", "-addUser", name,
                "-fullName", fullname,
                "-password", password,
                "-shell", "/usr/bin/false",
                "-home", home,
                "-GID", str(gid),
            ],
            sudo=True,
        )
        # Hide from the login window.
        sh(["dscl", ".", "-create", f"/Users/{name}", "IsHidden", "1"], sudo=True)
        if not Path(home).is_dir():
            sh(["createhomedir", "-c", "-u", name], sudo=True)
    else:
        shell = "/usr/sbin/nologin" if Path("/usr/sbin/nologin").exists() else "/bin/false"
        sh(
            ["useradd", "-m", "-s", shell, "-d", home, "-g", AGENT_GROUP, name],
            sudo=True,
        )
    # Home root: owner rwx, group r-x (orchestrator traverses), others none.
    sh(["chmod", "750", home], sudo=True)
    sh(["chgrp", AGENT_GROUP, home], sudo=True)


# -- wrapper + sudoers ------------------------------------------------------------

# ~/.local/bin + Homebrew bin dirs prepended to PATH — sudo's
# secure_path drops all of them, so per-user tooling (devin, pkeeper,
# the git-* helpers) and brew toolchains (node, pnpm) would be
# invisible to spawned agent sessions and to the non-login shells
# they spawn. Shared verbatim by the ACP wrappers and the
# agent-env-check probe so the probe reports exactly what a spawned
# session sees.
_BREW_PATH = """\
# ~/.local/bin + Homebrew bin dirs on PATH — sudo drops them
# (secure_path). Reverse-declared: each existing dir is prepended, so
# the last one listed lands first ($HOME/.local/bin:…/opt/homebrew/…).
for _d in /usr/local/bin /opt/homebrew/sbin /opt/homebrew/bin "$HOME/.local/bin"; do
    if [ -d "$_d" ]; then
        case ":$PATH:" in *":$_d:"*) ;; *) PATH="$_d:$PATH" ;; esac
    fi
done
export PATH
"""


WRAPPER_TEMPLATE = """#!/bin/sh
# blue-agent ACP wrapper — installed by `bsec user add`, managed by
# sudoers args-pinning. Scrubs the env down to the session allowlist,
# normalizes HOME/USER/LOGNAME/SHELL/umask for the invoking OS user,
# then execs the command it was given (`<devin> acp` or
# `<devin> --version`).
set -eu
""" + ENV_SCRUB_SH + """\
_user="$(id -un)"
case "$(uname -s)" in
    Darwin) _home="$(dscl . -read "/Users/$_user" NFSHomeDirectory | awk '{print $2}')" ;;
    *)      _home="$(getent passwd "$_user" | cut -d: -f6)" ;;
esac
[ -n "$_home" ] || { echo "blue-agent-acp: no home for $_user" >&2; exit 1; }
export HOME="$_home" USER="$_user" LOGNAME="$_user"
""" + _BREW_PATH + """\
if [ -x /bin/bash ]; then export SHELL=/bin/bash; else export SHELL=/bin/sh; fi
umask 002
exec "$@"
"""


PROBE_TEMPLATE = """#!/bin/sh
# blue-agent permission probe — runs AS an agent user via the
# args-pinned sudoers entry. Prints paths under the given home that
# the invoking user can read; empty output = isolated.
set -eu
""" + ENV_SCRUB_SH + """\
[ $# -eq 1 ] || { echo "usage: check-permissions <home>" >&2; exit 64; }
exec find "$1" -maxdepth 2 -readable 2>/dev/null
"""

SAFE_DIR_TEMPLATE = r"""#!/bin/sh
# blue-agent git safe.directory helper — runs AS an agent user via the
# sudoers pin `<helper> *`. Checkouts are orchestrator-owned, so git
# refuses them as the agent ("dubious ownership"); safe.directory is
# only honored from global/system config, so entries go into the
# AGENT's ~/.gitconfig. HOME is re-derived from the passwd database
# (never trusted from the caller) — the entry can't land elsewhere.
#
#   add <path|*>...   idempotent: existing entries are not duplicated
#   check <path>...   `git status` as the agent; rc 1 if any fails
#   list              print the current safe.directory entries
set -eu
""" + ENV_SCRUB_SH + r"""\
_user="$(id -un)"
case "$(uname -s)" in
    Darwin) _home="$(dscl . -read "/Users/$_user" NFSHomeDirectory | awk '{print $2}')" ;;
    *)      _home="$(getent passwd "$_user" | cut -d: -f6)" ;;
esac
[ -n "$_home" ] || { echo "git-safe-directory: no home for $_user" >&2; exit 1; }
export HOME="$_home" USER="$_user" LOGNAME="$_user"
unset GIT_CONFIG_GLOBAL GIT_CONFIG_SYSTEM GIT_CONFIG_COUNT GIT_DIR GIT_WORK_TREE
# 022, not the wrappers' 002: ~/.gitconfig must never be group-writable
# (other blueagents members could plant config that runs as this user).
umask 022

_nl='
'
_resolve() {  # absolute, existing dir -> physical path
    case "$1" in
        *"$_nl"*) echo "git-safe-directory: newline in path" >&2; return 1 ;;
        /*) ;;
        *) echo "git-safe-directory: not absolute: $1" >&2; return 1 ;;
    esac
    [ -d "$1" ] || { echo "git-safe-directory: not a directory: $1" >&2; return 1; }
    (cd -P -- "$1" && pwd -P)
}

[ $# -ge 1 ] || { echo "usage: git-safe-directory add|check|list [PATH...]" >&2; exit 64; }
_cmd="$1"; shift
case "$_cmd" in
    list)
        git config --global --get-all safe.directory || true
        ;;
    add)
        [ $# -ge 1 ] || { echo "usage: git-safe-directory add PATH..." >&2; exit 64; }
        for _p in "$@"; do
            if [ "$_p" = "*" ]; then _e="*"; else _e="$(_resolve "$_p")"; fi
            if git config --global --get-all safe.directory 2>/dev/null \
                | grep -Fxq -- "$_e"; then
                echo "present $_e"
                continue
            fi
            _n=0
            until git config --global --add safe.directory "$_e"; do
                _n=$((_n + 1))
                [ "$_n" -lt 5 ] || exit 1
                sleep 1   # concurrent writer holds ~/.gitconfig.lock
            done
            echo "added $_e"
        done
        # git 2.54+ creates a fresh ~/.gitconfig 0664 ignoring
        # umask — enforce the no-group-write invariant ourselves.
        chmod go-w "$_home/.gitconfig" 2>/dev/null || true
        ;;
    check)
        [ $# -ge 1 ] || { echo "usage: git-safe-directory check PATH..." >&2; exit 64; }
        _rc=0
        for _p in "$@"; do
            _e="$(_resolve "$_p")" || { _rc=1; continue; }
            if _err="$(git -C "$_e" status --porcelain 2>&1 >/dev/null)"; then
                echo "ok $_e"
            else
                echo "FAIL $_e: $(printf '%s' "$_err" | head -n 1)"
                _rc=1
            fi
        done
        exit "$_rc"
        ;;
    *)
        echo "git-safe-directory: unknown command: $_cmd" >&2; exit 64 ;;
esac
"""


CLAUDE_WRAPPER_TEMPLATE = """#!/bin/sh
# blue-agent claude wrapper — installed by `bsec user add`, managed by
# sudoers args-pinning (`<wrapper> <claude> *`). Scrubs the env down to
# the session allowlist, then same normalization as devin-acp:
# re-derives HOME/USER/LOGNAME, forces a real SHELL (agent users are
# nologin), umask 002 — claude transcripts and ~/.claude state then
# land in the AGENT's home. Execs the real binary with the SDK's argv
# (`-v` version probes included).
set -eu
""" + ENV_SCRUB_SH + """\
_user="$(id -un)"
case "$(uname -s)" in
    Darwin) _home="$(dscl . -read "/Users/$_user" NFSHomeDirectory | awk '{print $2}')" ;;
    *)      _home="$(getent passwd "$_user" | cut -d: -f6)" ;;
esac
[ -n "$_home" ] || { echo "blue-agent-claude: no home for $_user" >&2; exit 1; }
export HOME="$_home" USER="$_user" LOGNAME="$_user"
""" + _BREW_PATH + """\
if [ -x /bin/bash ]; then export SHELL=/bin/bash; else export SHELL=/bin/sh; fi
umask 002
exec "$@"
"""


CLAUDE_SHIM_TEMPLATE = """#!/bin/sh
# blue-agent claude runas shim — installed by `bsec user add`.
# Spawned by the claude-agent-sdk as `cli_path`, AS THE ORCHESTRATOR:
# the SDK execs `<shim> -v` (version probe) or `<shim> <stream-json
# argv>` per session. BLUE_AGENT_RUN_AS names the agent OS user and
# BLUE_AGENT_CLAUDE_PATH the real claude binary — both travel in the
# process env, never on argv, so the sudoers pin stays
# `<wrapper> <claude> *`. Self-user spawns skip sudo (break-glass
# parity with the devin path).
set -eu
""" + ENV_SCRUB_SH + """\
_run_as="${BLUE_AGENT_RUN_AS:?claude-sdk-runas: BLUE_AGENT_RUN_AS unset}"
_claude="${BLUE_AGENT_CLAUDE_PATH:-/usr/local/libexec/blue-agent/claude}"
# Self-user — literally, or root inside a dockerized runtime whose
# share maps the workspace to uid 0 (root IS the agent there).
if [ "$_run_as" = "$(id -un)" ] \
   || { [ "${BLUE_AGENT_DOCKER:-}" = "1" ] && [ "$(id -u)" = "0" ]; }; then
    exec /usr/local/libexec/blue-agent/claude-acp "$_claude" "$@"
fi
exec sudo -n -u "$_run_as" /usr/local/libexec/blue-agent/claude-acp "$_claude" "$@"
"""


CLAUDE_AUTH_PROBE_TEMPLATE = """#!/bin/sh
# blue-agent claude auth probe — runs AS an agent user via the
# args-pinned sudoers entry. Reports the claude auth sources the
# spawned CLI will see: env keys forwarded via the sudoers env_keep,
# OAuth credentials and apiKeyHelper settings under the agent's
# ~/.claude. Exit 0 = at least one source; 1 = none. HOME is
# re-derived (sudo -u may preserve the caller's HOME). The env scrub
# mirrors what a spawned session sees, so env-key findings are honest.
set -eu
""" + ENV_SCRUB_SH + """\
_user="$(id -un)"
case "$(uname -s)" in
    Darwin) _home="$(dscl . -read "/Users/$_user" NFSHomeDirectory | awk '{print $2}')" ;;
    *)      _home="$(getent passwd "$_user" | cut -d: -f6)" ;;
esac
[ -n "$_home" ] || { echo "claude-auth-check: no home for $_user" >&2; exit 1; }
export HOME="$_home"
_found=""
for _v in ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN; do
    eval "_val=\\${$_v:-}"
    if [ -n "$_val" ]; then
        echo "env:$_v"
        _found=1
    fi
done
if [ -f "$HOME/.claude/.credentials.json" ]; then
    echo "file:$HOME/.claude/.credentials.json"
    _found=1
fi
if [ -f "$HOME/.claude.json" ] && grep -q '"oauthAccount"' "$HOME/.claude.json" 2>/dev/null; then
    echo "file:$HOME/.claude.json (oauthAccount)"
    _found=1
fi
for _s in "$HOME/.claude/settings.json" "$HOME/.claude/settings.local.json"; do
    if [ -f "$_s" ] && grep -q '"apiKeyHelper"' "$_s" 2>/dev/null; then
        echo "settings:apiKeyHelper ($_s)"
        _found=1
    fi
done
[ -n "$_found" ] && exit 0
echo "no claude auth for $(id -un) — run claude as this user and log in," >&2
echo "or export ANTHROPIC_API_KEY in the broker env" >&2
exit 1
"""


ENV_PROBE_TEMPLATE = (
    """#!/bin/sh
# blue-agent env probe — runs AS an agent user via the args-pinned
# sudoers entry. Replays the wrappers' env scrub + normalization so
# the report matches what a spawned session sees, then prints one
# line per tool (`<tool> <version>` or `FAIL <tool> ...`) plus `store
# <dir>` for the resolved pnpm store. Exit 0 = node + npm + pnpm
# reachable and the store resolves to the shared dir.
set -eu
"""
    + ENV_SCRUB_SH
    + """\
_user="$(id -un)"
case "$(uname -s)" in
    Darwin) _home="$(dscl . -read "/Users/$_user" NFSHomeDirectory | awk '{print $2}')" ;;
    *)      _home="$(getent passwd "$_user" | cut -d: -f6)" ;;
esac
[ -n "$_home" ] || { echo "agent-env-check: no home for $_user" >&2; exit 1; }
export HOME="$_home" USER="$_user" LOGNAME="$_user"
"""
    + _BREW_PATH
    + """\
_rc=0
for _t in node npm pnpm; do
    if command -v "$_t" >/dev/null 2>&1; then
        echo "$_t $($_t --version 2>&1 | head -n 1)"
    else
        _hit=""
        for _d in /opt/homebrew/bin /usr/local/bin; do
            if [ -x "$_d/$_t" ]; then _hit="$_d/$_t"; break; fi
        done
        if [ -n "$_hit" ]; then
            echo "FAIL $_t at $_hit but not on PATH"
        else
            echo "FAIL $_t not installed"
        fi
        _rc=1
    fi
done
if command -v pnpm >/dev/null 2>&1; then
    _store="$(pnpm store path 2>/dev/null || true)"
    if [ "$_store" = "@PNPM_STORE_DIR@" ]; then
        echo "store $_store"
    else
        echo "FAIL store ${_store:-unresolved} — expected @PNPM_STORE_DIR@"
        _rc=1
    fi
fi
exit "$_rc"
"""
).replace("@PNPM_STORE_DIR@", PNPM_STORE_DIR)


LIBEXEC_FILES = {
    "devin-acp": WRAPPER_TEMPLATE,
    "check-permissions": PROBE_TEMPLATE,
    "git-safe-directory": SAFE_DIR_TEMPLATE,
    "claude-acp": CLAUDE_WRAPPER_TEMPLATE,
    "claude-sdk-runas": CLAUDE_SHIM_TEMPLATE,
    "claude-auth-check": CLAUDE_AUTH_PROBE_TEMPLATE,
    "agent-env-check": ENV_PROBE_TEMPLATE,
}


def install_libexec() -> None:
    sh(["install", "-d", "-m", "755", "-o", "root", "-g", ROOT_GROUP, WRAPPER_DIR], sudo=True)
    for fname, template in LIBEXEC_FILES.items():
        tmp = Path(f"/tmp/blue-agent-{fname}.{os.getpid()}")
        tmp.write_text(template)
        tmp.chmod(0o755)
        try:
            sh(
                ["install", "-m", "755", "-o", "root", "-g", ROOT_GROUP,
                 str(tmp), f"{WRAPPER_DIR}/{fname}"],
                sudo=True,
            )
        finally:
            tmp.unlink(missing_ok=True)


def caller_home() -> str:
    return user_home(CALLER) or os.path.expanduser("~")


def sudoers_fragment(
    name: str,
    devin: str,
    claude: str | None = None,
    opencode: str | None = None,
) -> str:
    frag = (
        f"# blue-agent: {CALLER} may run the agent CLI wrappers as {name}\n"
        f"# only, pinned to the devin binary + `acp`/`--version` args,\n"
        f"# the read-only permission probe on {CALLER}'s home, the git\n"
        f"# safe.directory helper (writes only {name}'s ~/.gitconfig)\n"
        f"# and the agent-env-check toolchain probe (no args).\n"
    )
    # env_keep: the session env allowlist generated from
    # blue_agent.session_env (single source — the broker's spawn
    # filter and the libexec wrappers' defensive scrub use the same
    # names). vars like HOME/PATH/TMPDIR stay out on purpose: env_reset
    # supplies the target user's values, and the libexec scrub
    # re-applies the allowlist anyway.
    frag += (
        f"Defaults:{CALLER} env_keep += \"{sudoers_env_keep()}\"\n"
    )
    if claude:
        frag += (
            "# claude: the wrapper may run the resolved binary with\n"
            "# arbitrary args (SDK stream-json + `-v`) plus the auth\n"
            "# probe.\n"
        )
    if opencode:
        frag += (
            "# opencode: same pinned-args contract as devin — the\n"
            "# shared acp wrapper runs `acp`/`--version` on the\n"
            "# resolved binary only (auth is out of band, no probe).\n"
        )
    rules = (
        f"{WRAPPER_PATH} {devin} acp, "
        f"{WRAPPER_PATH} {devin} --version, "
        f"{PROBE_PATH} {caller_home()}, "
        f"{SAFE_DIR_PATH} *, "
        f"{ENV_PROBE_PATH}"
    )
    if claude:
        rules += f", {CLAUDE_WRAPPER_PATH} {claude} *, {CLAUDE_AUTH_PROBE_PATH}"
    if opencode:
        rules += (
            f", {WRAPPER_PATH} {opencode} acp, "
            f"{WRAPPER_PATH} {opencode} --version"
        )
    frag += f"{CALLER} ALL=({name}) NOPASSWD: {rules}\n"
    return frag


def install_sudoers(
    name: str,
    devin: str,
    claude: str | None = None,
    opencode: str | None = None,
) -> None:
    target = f"{SUDOERS_DIR}/blue-agent-{name}"
    tmp = Path(f"/tmp/blue-agent-sudoers.{os.getpid()}")
    tmp.write_text(sudoers_fragment(name, devin, claude, opencode))
    try:
        sh(["visudo", "-cf", str(tmp)], sudo=True)
        sh(
            ["install", "-m", "440", "-o", "root", "-g", ROOT_GROUP, str(tmp), target],
            sudo=True,
        )
    finally:
        tmp.unlink(missing_ok=True)


def remove_sudoers(name: str) -> None:
    sh(["rm", "-f", f"{SUDOERS_DIR}/blue-agent-{name}"], sudo=True, check=False)


# -- node toolchain (macOS) --------------------------------------------------------


def brew_bin() -> str | None:
    """The caller's brew binary — machine-level installs run as the
    brew prefix owner (the caller), never root and never the agent."""
    found = shutil.which("brew")
    if found:
        return found
    for prefix in BREW_PREFIXES:
        cand = Path(prefix) / "bin" / "brew"
        if cand.is_file():
            return str(cand)
    return None


def brew_prefix(brew: str | None) -> Path | None:
    """The Homebrew prefix owning ``brew`` (``<prefix>/bin/brew``),
    falling back to ``BREW_PREFIXES``. Derived from the path, never via
    ``brew --prefix`` — any brew call by a non-owner tries to refresh
    the owner-locked API cache and fails."""
    cands: list[Path] = []
    if brew:
        p = Path(brew).absolute()
        cands.append(p.parent.parent)
        # Intel installs symlink /usr/local/bin/brew into
        # /usr/local/Homebrew; the unresolved parent is the prefix, but
        # try the resolved one too for odd PATH symlinks.
        cands.append(p.resolve().parent.parent)
    cands.extend(Path(x) for x in BREW_PREFIXES)
    for cand in cands:
        if (cand / "Cellar").is_dir():
            return cand
    return None


def brew_formula_installed(brew: str | None, formula: str) -> bool:
    """Probe ``<prefix>/Cellar/<formula>/<version>`` directly instead
    of `brew list` — that only works for the prefix owner (non-owners
    hit Permission denied on var/homebrew/locks and brew exits 1).
    Keg-only and versioned formulae land in the Cellar too."""
    prefix = brew_prefix(brew)
    if prefix is None:
        return False
    keg = prefix / "Cellar" / formula
    try:
        return any(child.is_dir() for child in keg.iterdir())
    except OSError:
        return False


def brew_prefix_owner(prefix: Path) -> str:
    """Owner of the brew prefix — the Cellar's owner (``/usr/local``
    itself is root-owned on Intel installs)."""
    for path in (prefix / "Cellar", prefix):
        try:
            return pwd.getpwuid(path.stat().st_uid).pw_name
        except (OSError, KeyError):
            continue
    return "?"


def brew_prefix_writable(prefix: Path) -> bool:
    """Whether the caller can run `brew install` into ``prefix`` — it
    needs to write the Cellar and the install locks."""
    paths = [prefix / "Cellar"]
    locks = prefix / "var" / "homebrew" / "locks"
    if locks.exists():
        paths.append(locks)
    return all(os.access(p, os.W_OK) for p in paths)


def ensure_node_stack() -> None:
    """Machine-level Node toolchain: one Homebrew install shared by
    every agent user. Runs as the caller — it must stay outside the
    root-only home-setup scripts (brew refuses to run as root).
    Idempotent; macOS only."""
    if not IS_MACOS:
        return
    say("ensuring node toolchain (brew node + pnpm)")
    brew = brew_bin()
    if not brew:
        warn("brew not found — install Homebrew to provision node/pnpm")
        return
    prefix = brew_prefix(brew)
    writable = prefix is None or brew_prefix_writable(prefix)
    for formula in NODE_FORMULAE:
        if brew_formula_installed(brew, formula):
            ok(f"brew: {formula} installed")
            continue
        if not writable:
            owner = brew_prefix_owner(prefix)
            warn(
                f"brew: {formula} missing and {prefix} is not writable by"
                f" {CALLER} — re-run `bsec user setup`/`doctor --fix` as"
                f" {owner}, the brew prefix owner"
            )
            continue
        say(f"brew install {formula} (as {CALLER}, brew prefix owner)")
        proc = sh([brew, "install", formula], check=False, capture=False)
        if proc.returncode == 0:
            ok(f"brew: {formula} installed")
        else:
            warn(
                f"brew install {formula} failed (rc={proc.returncode})"
                " — re-run it as the brew prefix owner"
            )


def ensure_pnpm_store() -> None:
    """Create the group-shared pnpm store dir — root-owned, blueagents
    group, mode 2775 (setgid keeps new dirs in the group). Store files
    land read-only, so sharing it across agent users is safe.
    Idempotent."""
    sh(
        [
            "install", "-d", "-o", "root", "-g", AGENT_GROUP,
            "-m", "2775", PNPM_STORE_DIR,
        ],
        sudo=True,
    )


# -- verification -----------------------------------------------------------------


def _env_probe(name: str) -> subprocess.CompletedProcess:
    """The args-pinned agent-env-check probe — node/npm/pnpm plus the
    resolved pnpm store, under the same env a spawned session gets."""
    return sh(
        ["sudo", "-n", "-u", name, ENV_PROBE_PATH],
        check=False,
        cwd=agent_cwd(name),
    )


def report_env_probe(out: str) -> int:
    """Print one ok/warn line per probe output line. Returns the
    number of FAIL findings."""
    findings = 0
    for line in out.splitlines():
        if line.startswith("FAIL"):
            warn(f"node stack: {line}")
            findings += 1
        elif line.strip():
            ok(f"node stack: {line}")
    return findings


def verify_spawn(name: str, devin: str) -> tuple[bool, str]:
    """End-to-end check of the whole chain: sudo NOPASSWD -> runas ->
    wrapper -> HOME derivation -> devin binary. This is exactly what
    AcpConnection's spawn-check runs."""
    proc = sh(
        ["sudo", "-n", "-u", name, WRAPPER_PATH, devin, "--version"],
        check=False,
        cwd=agent_cwd(name),
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, out


def verify_spawn_claude(name: str, claude: str) -> tuple[bool, str]:
    """Same end-to-end check as devin's: sudo NOPASSWD -> runas ->
    wrapper -> HOME derivation -> `claude -v` (the SDK's own probe)."""
    proc = sh(
        ["sudo", "-n", "-u", name, CLAUDE_WRAPPER_PATH, claude, "-v"],
        check=False,
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, out


def verify_spawn_opencode(name: str, opencode: str) -> tuple[bool, str]:
    """Same end-to-end check as devin's — opencode spawns through the
    same shared acp wrapper with pinned `acp`/`--version` args."""
    proc = sh(
        ["sudo", "-n", "-u", name, WRAPPER_PATH, opencode, "--version"],
        check=False,
        cwd=agent_cwd(name),
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, out


def verify_claude_auth(name: str) -> tuple[bool, str]:
    """The pinned claude-auth-check probe — env keys (env_keep) +
    ~/.claude credentials inside the agent's home."""
    if not Path(CLAUDE_AUTH_PROBE_PATH).exists():
        return False, f"probe missing: {CLAUDE_AUTH_PROBE_PATH}"
    proc = sh(
        ["sudo", "-n", "-u", name, CLAUDE_AUTH_PROBE_PATH],
        check=False,
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, out


def ssh_dir_status(home: str) -> str:
    ssh = Path(home) / ".ssh"
    if not ssh.is_dir():
        return "missing (agent can create on first use)"
    mode = oct(ssh.stat().st_mode & 0o777)
    return f"present mode={mode} (should be 700)"


# -- runas + isolation audit --------------------------------------------------------


def runas_argv(name: str, argv: list[str]) -> list[str]:
    """`sudo -u <name> [wrapper] argv` — through the libexec wrapper
    when installed so HOME/USER/LOGNAME/SHELL/umask match a real
    spawned-agent session."""
    cmd = ["sudo", "-u", name]
    if Path(WRAPPER_PATH).exists():
        cmd.append(WRAPPER_PATH)
    return cmd + argv


# (name, dir) pairs already announced this run — one note per command
# invocation even when several run-as spawns happen (doctor runs the
# safe.directory helper up to three times).
_AGENT_CWD_NOTED: set[tuple[str, str]] = set()


def agent_cwd(name: str) -> str | None:
    """Neutral cwd for `sudo -u <name>` spawns.

    Without it the child inherits the caller's cwd — when that's a
    private dir the agent can't traverse (e.g. a 0700 caller home),
    anything that calls getcwd (git does unconditionally) dies before
    doing any work. Run-as-agent commands never depend on the
    caller's cwd, so always move: the agent's home first (also the
    `runas` default), then /tmp, then /. Announces the move once per
    (name, dir) so the operator sees where the command really ran.
    """
    run_cwd = next(
        (
            cand
            for cand in (user_home(name), "/tmp", "/")
            if cand and os.path.isdir(cand) and os.access(cand, os.X_OK)
        ),
        None,
    )
    if run_cwd is None:
        return None
    try:
        same = os.path.realpath(run_cwd) == os.path.realpath(os.getcwd())
    except OSError:
        same = False
    key = (name, run_cwd)
    if not same and key not in _AGENT_CWD_NOTED:
        _AGENT_CWD_NOTED.add(key)
        say(
            f"note: running as {name} from {run_cwd}"
            f" (caller's cwd may be unreadable by {name})"
        )
    return run_cwd


def cmd_user_runas(name: str, argv: list[str], cwd: str | None) -> int:
    """Interactive-sudo escape hatch: run CMD as the agent user.
    stdio is inherited (unlike the audit's captured probe call) so
    interactive programs work."""
    if not argv:
        raise BsecError("usage: bsec user runas <name> CMD [ARGS...]")
    if not user_exists(name):
        raise BsecError(f"OS user {name} does not exist")
    if not Path(WRAPPER_PATH).exists():
        warn(f"wrapper missing ({WRAPPER_PATH}) — env won't be normalized")
    run_cwd = cwd or agent_cwd(name)
    if run_cwd and not os.access(run_cwd, os.X_OK):
        warn(f"cannot chdir to {run_cwd} — running from current directory")
        run_cwd = None
    proc = subprocess.run(runas_argv(name, argv), cwd=run_cwd)
    return proc.returncode


# Groups whose members are (potentially many) regular local users —
# an agent user in any of these inherits their access system-wide.
BROAD_GROUPS = {"staff", "admin", "wheel", "sudo", "users"}


def audit_caller_isolation(name: str, fix: bool = False, home: str | None = None) -> int:
    """Warn (and with `fix`, repair) anything that lets the agent user
    read the caller's home. Returns the number of open findings."""
    home = home or caller_home()
    say(f"auditing {CALLER} home isolation vs {name}")
    findings = 0

    try:
        st = os.stat(home)
        loose = st.st_mode & 0o077
        try:
            gname = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            gname = str(st.st_gid)
        if loose:
            if fix:
                os.chmod(home, st.st_mode & 0o700)
                ok(f"chmod go-rwx {home} (was {oct(st.st_mode & 0o777)} group {gname})")
            else:
                warn(
                    f"{home} mode {oct(st.st_mode & 0o777)} group {gname} —"
                    " group/other have access; --fix runs chmod go-rwx"
                )
                findings += 1
        else:
            ok(f"{home} mode {oct(st.st_mode & 0o777)} — owner-only")
    except OSError as e:
        warn(f"cannot stat {home}: {e}")

    proc = sh(["id", "-nG", name], check=False)
    shared = sorted(set((proc.stdout or "").split()) & BROAD_GROUPS)
    if shared:
        warn(
            f"{name} belongs to broad group(s): {', '.join(shared)}"
            " — inherits their access across the system"
        )
        findings += 1
    else:
        ok(f"{name} has no broad group memberships")

    if not Path(PROBE_PATH).exists():
        warn(f"probe missing ({PROBE_PATH}) — re-run `bsec user add {name}`")
    else:
        proc = sh(
            ["-n", "-u", name, PROBE_PATH, home],
            sudo=True,
            check=False,
            cwd=agent_cwd(name),
        )
        if "password is required" in (proc.stderr or ""):
            warn(
                f"probe not authorized for {name} — regenerate sudoers"
                f" (`bsec user doctor {name} --fix` or re-run `bsec user add {name}`)"
            )
        else:
            leaks = [l for l in (proc.stdout or "").splitlines() if l.strip()]
            if leaks:
                warn(f"{name} can read {len(leaks)} path(s) under {home}:")
                for line in leaks[:10]:
                    say(f"      {line}")
                if len(leaks) > 10:
                    say(f"      … and {len(leaks) - 10} more")
                findings += 1
            else:
                ok(f"probe: {name} cannot read anything under {home}")

    if IS_MACOS:
        proc = sh(["ls", "-lde", home], check=False)
        acls = [
            l.strip()
            for l in (proc.stdout or "").splitlines()
            if l.strip().split(":", 1)[0].isdigit()
        ]
        if [a for a in acls if "everyone deny delete" not in a]:
            warn(f"{home} has extra ACLs — review with `ls -lde {home}`")
            findings += 1

    if findings:
        say("remediation:")
        say(f"  chmod go-rwx {home}")
        say(f"  bsec user add {name} --fix   # repairs + regenerates sudoers")
        say(f"  bsec user runas {name} ls -la {home}   # hands-on check")
    return findings


# -- user types + home-setup scripts -----------------------------------------------

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
USER_TYPES = ("agent", "secretary")


def secretary_block(cfg: dict | None) -> dict | None:
    """The ``agent.secretary.user`` block, or None."""
    sec = (
        ((cfg or {}).get("agent") or {}).get("secretary") or {}
    ).get("user")
    return sec if isinstance(sec, dict) else None


def user_type_for(name: str, cfg: dict | None) -> str:
    sec = secretary_block(cfg)
    return "secretary" if sec and sec.get("name") == name else "agent"


def _require_config(
    config_path: str | None, env: str | None = None
) -> dict:
    """Load agent_config.yaml — hard error when unresolvable. The
    --is-secretary name check must never run blind."""
    cfg = _load_agent_config(config_path, env)
    if cfg is None:
        p = _resolve_config_path(config_path, env)
        raise BsecError(
            f"cannot resolve agent_config.yaml — not found: {p} "
            "(set --config or $BSEC_AGENT_CONFIG to override)"
        )
    return cfg


def _agent_rel(home: str, path: str) -> str:
    """Resolve a config `path` where ``~`` means the AGENT's home."""
    if Path(path).is_absolute():
        return path
    rel = path[2:] if path.startswith("~/") else path
    return str(Path(home) / rel)


def secretary_spec(cfg: dict, *, resolve_home: bool = True) -> dict:
    """``agent.secretary.user`` resolved into concrete fields:
    name, home, projects_root (dir under ~), project_name,
    project_path (absolute, ~ = agent home), repo, branch."""
    sec = secretary_block(cfg)
    if not sec:
        raise BsecError(
            "config declares no `agent.secretary.user` — add the block "
            "to agent_config.yaml first"
        )
    name = sec.get("name")
    path = sec.get("path")
    if not name or not path:
        raise BsecError("agent.secretary.user needs `name` and `path`")
    if resolve_home:
        home = user_home(name) or (
            f"/Users/{name}" if IS_MACOS else f"/home/{name}"
        )
    else:
        home = f"/Users/{name}" if IS_MACOS else f"/home/{name}"
    trimmed = path.rstrip("/")
    parent = str(Path(trimmed).parent)
    projects_root = parent if parent not in (".", "/") else "~/projects"
    return {
        "name": name,
        "home": home,
        "path": path,
        "projects_root": projects_root,
        "project_name": Path(trimmed).name,
        "project_path": _agent_rel(home, trimmed),
        "repo": sec.get("repo") or "",
        "branch": sec.get("branch") or "",
        "setup_scripts": sec.get("setup_scripts") or {},
    }


def _resolve_script_arg(value: str) -> Path:
    """Script path convention (same as lifecycle scripts): abs as-is,
    ``~/`` caller-home-relative, bare → bsec package dir."""
    p = Path(value).expanduser()
    if p.is_absolute():
        return p
    if value.startswith("~/"):
        return Path.home() / value[2:]
    return Path(__file__).resolve().parent / value


def _setup_script_path(
    kind: str, cfg: dict | None, override: str | None
) -> Path:
    if override:
        return _resolve_script_arg(override)
    custom = (
        ((cfg or {}).get("agent") or {}).get("user_setup_scripts") or {}
    ).get(kind)
    if custom:
        return _resolve_script_arg(custom)
    return SCRIPTS_DIR / f"setup_home_{kind}.sh"


def _run_home_setup(
    name: str,
    cfg: dict,
    phase: str,
    script_override: str | None = None,
) -> None:
    """Run the per-type home-setup script under interactive sudo — the
    only path allowed to write into agent-private space."""
    kind = user_type_for(name, cfg)
    script = _setup_script_path(kind, cfg, script_override)
    if not script.is_file():
        raise BsecError(f"home-setup script not found: {script}")
    home = user_home(name)
    if not home:
        raise BsecError(f"cannot resolve home for {name}")
    env = [
        f"AGENT_USER={name}",
        f"AGENT_HOME={home}",
        f"USER_TYPE={kind}",
        f"SETUP_PHASE={phase}",
        f"CALLER={CALLER}",
        f"AGENT_GROUP={AGENT_GROUP}",
        f"PNPM_STORE_DIR={PNPM_STORE_DIR}",
    ]
    if kind == "secretary":
        spec = secretary_spec(cfg)
        env += [
            f"PROJECT_PATH={spec['project_path']}",
            f"PROJECT_NAME={spec['project_name']}",
            f"REPO_SOURCE={spec['repo']}",
            f"BRANCH={spec['branch']}",
        ]
    say(f"running {script.name} (type={kind}, phase={phase})")
    sh(["env", *env, "bash", str(script)], sudo=True, capture=False)


def _check_secretary_flag(name: str, cfg: dict, is_secretary: bool) -> None:
    """Fail-closed type confirmation: the configured secretary name
    requires --is-secretary, and --is-secretary requires the name."""
    declared = (secretary_block(cfg) or {}).get("name")
    if is_secretary:
        if declared != name:
            raise BsecError(
                f"--is-secretary given but {name!r} is not the declared "
                f"secretary user (declared: {declared or 'none'}) — set "
                "agent.secretary.user.name in the config first"
            )
    elif declared == name:
        raise BsecError(
            f"{name!r} is the configured secretary user — re-run with "
            "--is-secretary to apply secretary provisioning"
        )


# -- commands ---------------------------------------------------------------------


def cmd_user_add(
    name: str,
    fullname: str | None,
    home: str | None,
    fix: bool = False,
    *,
    is_secretary: bool = False,
    setup_script: str | None = None,
    config_path: str | None = None,
    env: str | None = None,
) -> None:
    if not name or not name.replace("_", "").replace("-", "").isalnum():
        raise BsecError(f"invalid user name: {name!r}")
    if not CALLER:
        raise BsecError("cannot determine caller user ($USER unset)")
    cfg = _require_config(config_path, env)
    _check_secretary_flag(name, cfg, is_secretary)
    exists = user_exists(name)
    if not home:
        home = f"/Users/{name}" if IS_MACOS else f"/home/{name}"
    fullname = fullname or name.replace("-", " ").replace("_", " ").title()
    devin = devin_path_for(name)

    ensure_group()
    if exists:
        say(f"user {name} already exists — ensuring provisioning")
    else:
        say(f"user add {name} (home={home}, caller={CALLER})")
        say("creating OS user")
        create_user(name, fullname, home)
        ok(f"user {name} created (shell=nologin, hidden)")
    add_group_member(name)
    add_group_member(CALLER)
    ok(f"{name} + {CALLER} in group {AGENT_GROUP}")
    ensure_primary_group(name, fix=fix)
    say("installing libexec (wrappers + probes + safe.directory helper)")
    install_libexec()
    ok(f"{WRAPPER_DIR} (devin-acp, claude-acp, claude-sdk-runas, git-safe-directory, probes)")
    claude_src = claude_source_binary()
    if claude_src:
        install_claude_binary(claude_src)
        ok(f"shared claude binary → {CLAUDE_BIN_PATH} (from {claude_src})")
    else:
        warn(
            "no claude binary found (sdk bundle/PATH) — claude spawn "
            "stays unprovisioned until one lands at "
            f"{CLAUDE_BIN_PATH} or claude_path is configured"
        )
    opencode_src = opencode_source_binary()
    if opencode_src and not Path(OPENCODE_BIN_PATH).exists():
        install_opencode_binary(opencode_src)
        ok(f"shared opencode binary → {OPENCODE_BIN_PATH} (from {opencode_src})")
    elif not Path(OPENCODE_BIN_PATH).exists():
        warn(
            "no opencode binary found (caller ~/.opencode/bin/PATH) — "
            "opencode spawn stays unprovisioned until one lands at "
            f"{OPENCODE_BIN_PATH}, the agent's own install, or "
            "opencode_path is configured"
        )
    claude = claude_path_for(name, cfg)
    opencode = opencode_path_for(name, cfg)
    say("installing sudoers fragment")
    install_sudoers(name, devin, claude, opencode)
    ok(f"/etc/sudoers.d/blue-agent-{name} (wrapper + probe + helper args pinned)")

    ensure_node_stack()

    _run_home_setup(name, cfg, "create", setup_script)

    say("verifying")
    good, out = verify_spawn(name, devin)
    if good:
        ok(f"sudo -n -u {name} wrapper {Path(devin).name} --version → {out.splitlines()[0] if out else 'ok'}")
    else:
        warn(f"spawn check failed: {out}")
    good, out = verify_spawn_claude(name, claude)
    if good:
        ok(f"sudo -n -u {name} claude-acp {Path(claude).name} -v → {out.splitlines()[0] if out else 'ok'}")
    else:
        warn(f"claude spawn check failed: {out}")
    good, out = verify_claude_auth(name)
    if good:
        ok(f"claude auth for {name}: {out.splitlines()[0] if out else 'ok'}")
    else:
        warn(
            f"claude auth missing for {name}: {out} — log in via "
            f"`bsec user runas {name} <claude>` or export "
            "ANTHROPIC_API_KEY in the broker env"
        )
    if Path(opencode).exists() or Path(OPENCODE_BIN_PATH).exists():
        good, out = verify_spawn_opencode(name, opencode)
        if good:
            ok(f"sudo -n -u {name} wrapper {Path(opencode).name} --version → {out.splitlines()[0] if out else 'ok'}")
        else:
            warn(f"opencode spawn check failed: {out}")
        good, out = opencode_auth_state_for(name)
        if good:
            ok(f"opencode auth for {name}: {out.splitlines()[0] if out else 'ok'}")
        else:
            warn(
                f"opencode auth missing for {name}: {out} — run "
                f"`opencode auth login` as {name} to enable configured "
                "providers (provider-free models work without it)"
            )
    else:
        warn(
            f"no opencode binary for {name} — install per-user "
            f"(`curl -fsSL https://opencode.ai/install | bash` as "
            f"{name}) or set agent.runner.opencode_path"
        )
    proc = _env_probe(name)
    if "password is required" in (proc.stderr or ""):
        warn(f"env probe not authorized for {name} — re-run `bsec user add {name}`")
    else:
        report_env_probe(proc.stdout or "")
        if proc.returncode != 0 and "FAIL" not in (proc.stdout or ""):
            warn(f"env probe failed: {(proc.stderr or '').strip()}")
    warn(f"~/.ssh: {ssh_dir_status(home)}")
    audit_caller_isolation(name, fix=fix)

    say("done. next steps:")
    if user_type_for(name, cfg) == "secretary":
        say("  1. generate the secagent runner config:")
        say("     bsec config --for secagent -o <home>/temp/secagent-config.json")
        say("  2. boot the stack — the secagent window picks it up")
    else:
        say(f"  1. add to agent_config.yaml → agent_users.{name} (see docs/agent_config.example.yaml)")
        say("  2. SSH creds for the agent user are YOUR job if remote git is needed")
    if not IS_MACOS:
        say(f"  3. install devin CLI for {name}: expected at {home}/.local/bin/devin")


def cmd_user_setup(
    name: str,
    config_path: str | None,
    setup_script: str | None = None,
    env: str | None = None,
) -> None:
    """Re-run the home-setup script for an existing user
    (SETUP_PHASE=update) — idempotent perms + new provisioning bits."""
    if not user_exists(name):
        raise BsecError(
            f"OS user {name} does not exist — run `bsec user add {name}`"
        )
    cfg = _require_config(config_path, env)
    ensure_node_stack()
    _run_home_setup(name, cfg, "update", setup_script)
    ok(f"home setup re-applied for {name}")


def cmd_user_list(
    config_path: str | None, env: str | None = None
) -> None:
    cfg = _load_agent_config(config_path, env)
    agent = (cfg or {}).get("agent") or {}
    runner = agent.get("runner") or {}
    # agent_users may live under agent.runner (draft schema) or agent.
    users = runner.get("agent_users") or agent.get("agent_users") or {}
    if not users:
        say("no agent_users configured")
        return
    for name, spec in users.items():
        exists = user_exists(name)
        home = user_home(name) if exists else None
        state = "ok" if exists else "MISSING OS USER"
        path = (spec or {}).get("path", "?")
        nproj = len((spec or {}).get("projects") or {})
        say(f"{name:16} {state:16} home={home or '-'} path={path} projects={nproj}")


def cmd_user_doctor(
    name: str,
    config_path: str | None,
    fix: bool = False,
    env: str | None = None,
) -> None:
    say(f"doctor {name}")
    if not user_exists(name):
        warn(f"OS user {name} does not exist — run `bsec user add {name}`")
        return
    ok(f"user exists (home={user_home(name)})")
    home = user_home(name) or ""
    proj_dir = Path(home) / "projects"
    if proj_dir.is_dir():
        ok(f"projects dir present ({proj_dir})")
    else:
        warn(f"projects dir missing: {proj_dir} — re-run `bsec user add {name}`")
    if IS_MACOS:
        hidden = sh(
            ["dscl", ".", "-read", f"/Users/{name}", "IsHidden"], check=False
        )
        if "IsHidden" in hidden.stdout:
            ok("hidden from login window")
    if fix:
        install_libexec()
        ok(f"libexec reinstalled ({WRAPPER_DIR})")
    for path in (
        WRAPPER_PATH,
        PROBE_PATH,
        SAFE_DIR_PATH,
        CLAUDE_WRAPPER_PATH,
        CLAUDE_SHIM_PATH,
        CLAUDE_AUTH_PROBE_PATH,
        ENV_PROBE_PATH,
    ):
        ok(f"libexec installed ({path})") if Path(path).exists() else warn(
            f"libexec missing: {path} — `bsec user doctor {name} --fix`"
        )
    if Path(CLAUDE_BIN_PATH).exists():
        ok(f"shared claude binary ({CLAUDE_BIN_PATH})")
    else:
        warn(
            f"shared claude binary missing: {CLAUDE_BIN_PATH} — "
            "re-run `bsec user add` or install via claude_path"
        )
    frag = Path(f"{SUDOERS_DIR}/blue-agent-{name}")
    if frag.exists():
        ok(f"sudoers fragment present ({frag})")
    else:
        warn(f"sudoers fragment missing: {frag}")
    for member in (name, CALLER):
        ok(f"{member} in {AGENT_GROUP}") if is_member(member) else warn(
            f"{member} NOT in {AGENT_GROUP}"
        )
    ensure_primary_group(name, fix=fix)
    devin = devin_path_for(name)
    cfg = _load_agent_config(config_path, env)
    claude = claude_path_for(name, cfg)
    opencode = opencode_path_for(name, cfg)
    if fix:
        claude_src = claude_source_binary()
        if claude_src and not Path(CLAUDE_BIN_PATH).exists():
            install_claude_binary(claude_src)
            ok(f"shared claude binary installed → {CLAUDE_BIN_PATH}")
        opencode_src = opencode_source_binary()
        if opencode_src and not Path(OPENCODE_BIN_PATH).exists():
            install_opencode_binary(opencode_src)
            ok(f"shared opencode binary installed → {OPENCODE_BIN_PATH}")
        install_sudoers(name, devin, claude, opencode)
        ok("sudoers fragment regenerated (wrapper + probe + safe.directory pins)")
        ensure_node_stack()
        ensure_pnpm_store()
        ok(f"shared pnpm store ({PNPM_STORE_DIR})")
    good, out = verify_spawn(name, devin)
    ok(f"spawn check: {out.splitlines()[0] if out else 'ok'}") if good else warn(
        f"spawn check FAILED: {out}"
    )
    good, out = verify_spawn_claude(name, claude)
    ok(f"claude spawn check: {out.splitlines()[0] if out else 'ok'}") if good else warn(
        f"claude spawn check FAILED: {out}"
    )
    good, out = verify_claude_auth(name)
    ok(f"claude auth: {out.splitlines()[0] if out else 'ok'}") if good else warn(
        f"claude auth missing for {name}: {out}"
    )
    if Path(opencode).exists():
        good, out = verify_spawn_opencode(name, opencode)
        ok(f"opencode spawn check: {out.splitlines()[0] if out else 'ok'}") if good else warn(
            f"opencode spawn check FAILED: {out}"
        )
    else:
        warn(
            f"opencode binary missing ({opencode}) — install per-user "
            "or set agent.runner.opencode_path"
        )
    good, out = opencode_auth_state_for(name)
    ok(f"opencode auth: {out.splitlines()[0] if out else 'ok'}") if good else say(
        f"opencode auth not configured for {name}: {out} "
        "(optional — provider-free models work)"
    )
    doctor_node_stack(name)
    warn(f"~/.ssh: {ssh_dir_status(home)}")
    audit_caller_isolation(name, fix=fix)
    if cfg is None:
        warn("agent config unresolvable — skipping per-type checks")
    elif user_type_for(name, cfg) == "secretary":
        _doctor_secretary(name, cfg)
    else:
        _doctor_agent(home)
    checkouts = agent_checkouts(name, home, cfg)
    doctor_safe_directories(name, checkouts, fix=fix)
    doctor_repo_perms(name, checkouts, cfg, fix=fix)


def doctor_node_stack(name: str) -> int:
    """Node/pnpm health for an agent user: brew formulas installed
    (the macOS provisioning path), the shared pnpm store dir with its
    group-write/setgid mode, and the sudoers-pinned agent-env-check
    probe run as the user — the same normalized env a spawned session
    gets. Repairs live in the caller's ``fix`` block + `bsec user
    setup`; returns the number of open findings."""
    findings = 0
    if IS_MACOS:
        brew = brew_bin()
        if not brew:
            warn("brew not found — node/pnpm cannot be provisioned")
            findings += 1
        else:
            for formula in NODE_FORMULAE:
                if brew_formula_installed(brew, formula):
                    ok(f"brew: {formula} installed")
                else:
                    warn(
                        f"brew formula missing: {formula} — "
                        f"`bsec user doctor {name} --fix` installs it"
                    )
                    findings += 1
    store = Path(PNPM_STORE_DIR)
    if store.is_dir():
        st = store.stat()
        try:
            gname = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            gname = str(st.st_gid)
        mode = st.st_mode & 0o7777
        if gname == AGENT_GROUP and mode & 0o2770 == 0o2770:
            ok(f"pnpm store {store} group={gname} mode={oct(mode)}")
        else:
            warn(
                f"pnpm store {store} group={gname} mode={oct(mode)} — "
                f"expected group={AGENT_GROUP} + group-write/setgid"
            )
            findings += 1
    else:
        warn(
            f"shared pnpm store missing: {store} — "
            f"`bsec user setup {name}` creates it"
        )
        findings += 1
    if not Path(ENV_PROBE_PATH).exists():
        warn(
            f"env probe missing: {ENV_PROBE_PATH} — "
            f"`bsec user doctor {name} --fix` reinstalls libexec"
        )
        return findings + 1
    proc = _env_probe(name)
    if "password is required" in (proc.stderr or ""):
        warn(
            f"env probe not authorized for {name} — "
            f"`bsec user doctor {name} --fix` regenerates sudoers"
        )
        return findings + 1
    findings += report_env_probe(proc.stdout or "")
    if proc.returncode != 0 and "FAIL" not in (proc.stdout or ""):
        warn(
            "env probe failed: "
            f"{(proc.stderr or '').strip() or f'rc={proc.returncode}'}"
        )
        findings += 1
    return findings


def _dir_mode(path: Path) -> int | None:
    try:
        return path.stat().st_mode & 0o7777
    except OSError:
        return None


def _check_mode(path: Path, want: int, label: str) -> None:
    got = _dir_mode(path)
    if got == want:
        ok(f"{label} {path} mode={oct(want)}")
    elif got is None:
        warn(f"{label} missing: {path}")
    else:
        warn(f"{label} {path} mode={oct(got)} — expected {oct(want)}")


def _doctor_agent(home: str) -> None:
    _check_mode(Path(home) / "projects", 0o2770, "projects dir")


def agent_checkouts(name: str, home: str, cfg: dict | None) -> list[Path]:
    """Git checkouts the agent works in: every direct child of its
    projects root(s) with a `.git` (main clones AND `<project>-N`
    worktrees). Roots come from the config (agent_users.<name>.path,
    or the secretary home clone's parent), default ``~/projects``."""
    roots: list[Path] = []
    if cfg and user_type_for(name, cfg) == "secretary":
        try:
            roots.append(Path(secretary_spec(cfg)["project_path"]).parent)
        except BsecError:
            pass
    agent = (cfg or {}).get("agent") or {}
    runner = agent.get("runner") or {}
    spec = (runner.get("agent_users") or agent.get("agent_users") or {}).get(name)
    if isinstance(spec, dict) and spec.get("path"):
        roots.append(Path(_agent_rel(home, spec["path"])))
    if not roots:
        roots.append(Path(home) / "projects")
    out: list[Path] = []
    for root in dict.fromkeys(roots):
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        out += [c for c in children if c.is_dir() and (c / ".git").exists()]
    return out


def _safe_dir_helper(name: str, args: list[str]) -> subprocess.CompletedProcess:
    return sh(
        ["sudo", "-n", "-u", name, SAFE_DIR_PATH, *args],
        check=False,
        cwd=agent_cwd(name),
    )


def doctor_safe_directories(
    name: str, checkouts: list[Path], fix: bool = False
) -> int:
    """`git status` in each checkout AS the agent — catches git's
    "dubious ownership" refusal. With ``fix``, registers the failing
    paths in the agent's ~/.gitconfig via the pinned helper. Returns
    the number of open findings."""
    if name == CALLER:
        ok("git safe.directory: self-user — caller owns its checkouts")
        return 0
    if not checkouts:
        say("git safe.directory: no checkouts yet — nothing to check")
        return 0
    if not Path(SAFE_DIR_PATH).exists():
        warn(
            f"git safe.directory: helper missing ({SAFE_DIR_PATH}) —"
            f" `bsec user doctor {name} --fix`"
        )
        return 1
    paths = [str(c) for c in checkouts]
    proc = _safe_dir_helper(name, ["check", *paths])
    if "password is required" in (proc.stderr or ""):
        warn(
            f"git safe.directory helper not authorized for {name} —"
            f" `bsec user doctor {name} --fix` regenerates sudoers"
        )
        return 1
    failed: list[str] = []
    for line in (proc.stdout or "").splitlines():
        if line.startswith("ok "):
            ok(f"git as {name}: {line[3:]}")
        elif line.startswith("FAIL "):
            failed.append(line[5:].split(": ", 1)[0])
            warn(f"git as {name}: {line[5:]}")
    if proc.returncode != 0 and not failed:
        warn(f"git safe.directory check failed: {(proc.stderr or '').strip()}")
        return 1
    if not failed:
        return 0
    if not fix:
        warn(f"  --fix registers {len(failed)} path(s) as safe.directory for {name}")
        return len(failed)
    proc = _safe_dir_helper(name, ["add", *failed])
    if proc.returncode != 0:
        warn(f"safe.directory registration failed: {(proc.stderr or '').strip()}")
        return len(failed)
    proc = _safe_dir_helper(name, ["check", *failed])
    still = [l[5:] for l in (proc.stdout or "").splitlines() if l.startswith("FAIL ")]
    for line in still:
        warn(f"git as {name} still failing: {line}")
    if not still:
        ok(f"registered {len(failed)} safe.directory path(s) for {name}")
    return len(still)


def _perm_roots(checkout: Path, *, worktree: bool = True) -> list[str]:
    """Directories the group-shared model covers: the worktree plus —
    for linked worktrees, whose `.git` is a FILE — the shared common
    dir (objects/refs) and the per-worktree admin dir when they live
    outside. `worktree=False` returns the git dirs only (secretary-home
    checkouts keep their stricter worktree matrix)."""
    real = os.path.realpath(checkout)
    git_roots: list[str] = []
    for arg in ("--git-common-dir", "--absolute-git-dir"):
        proc = sh(
            ["git", "-C", str(checkout), "rev-parse", arg], check=False
        )
        if proc.returncode != 0:
            continue
        p = (proc.stdout or "").strip()
        if not p:
            continue
        if not os.path.isabs(p):
            p = os.path.join(real, p)
        p = os.path.realpath(p)
        if not any(
            p == r or p.startswith(r + os.sep) for r in git_roots
        ):
            git_roots.append(p)
    if not worktree:
        return git_roots
    return [real] + [
        r
        for r in git_roots
        if r != real and not r.startswith(real + os.sep)
    ]


def _count_missing_group_write(roots: list[str]) -> int:
    """Non-symlink entries lacking the group-write bit — files caller
    side git ops (checkouts, fetches) and IDE writes recreated under a
    restrictive umask."""
    n = 0
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            for entry in (*dirnames, *filenames):
                p = os.path.join(dirpath, entry)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                if not st.st_mode & stat.S_IWGRP:
                    n += 1
    return n


def _fix_perm_roots(roots: list[str]) -> bool:
    """The fix_perms triplet — chgrp AGENT_GROUP + g+rwX + setgid dirs,
    scoped to caller-owned files (chgrp/chmod need ownership)."""
    me = pwd.getpwuid(os.getuid()).pw_name
    good = True
    for root in roots:
        for cmd in (
            ["find", root, "!", "-type", "l", "-user", me,
             "-exec", "chgrp", AGENT_GROUP, "{}", "+"],
            ["find", root, "!", "-type", "l", "-user", me,
             "-exec", "chmod", "g+rwX", "{}", "+"],
            ["find", root, "-type", "d", "-user", me,
             "-exec", "chmod", "g+s", "{}", "+"],
        ):
            proc = sh(cmd, check=False)
            if proc.returncode != 0:
                warn(
                    f"perm fixup failed: {' '.join(cmd)}: "
                    f"{(proc.stderr or '').strip()}"
                )
                good = False
    return good


def doctor_repo_perms(
    name: str, checkouts: list[Path], cfg: dict | None, fix: bool = False
) -> int:
    """Shared-model drift per checkout: count worktree/gitdir entries
    missing group-write (warning, never blocking); `--fix` re-asserts
    the matrix. The secretary home keeps its own matrix — only its
    gitdirs are scanned. Returns the pre-fix findings count."""
    if name == CALLER:
        ok("repo perms: self-user — caller owns its checkouts")
        return 0
    if not checkouts:
        say("repo perms: no checkouts yet — nothing to check")
        return 0
    secretary_home = ""
    if cfg and user_type_for(name, cfg) == "secretary":
        try:
            secretary_home = os.path.realpath(
                secretary_spec(cfg)["project_path"]
            )
        except BsecError:
            pass
    findings = 0
    for c in checkouts:
        roots = _perm_roots(
            c, worktree=os.path.realpath(c) != secretary_home
        )
        if not roots:
            continue
        n = _count_missing_group_write(roots)
        if n == 0:
            ok(f"repo perms: {c} group-shared")
            continue
        findings += n
        if not fix:
            warn(
                f"repo perms: {c}: {n} entr{'y' if n == 1 else 'ies'} "
                "lack group-write — "
                f"`bsec user doctor {name} --fix`"
            )
            continue
        _fix_perm_roots(roots)
        left = _count_missing_group_write(roots)
        if left:
            warn(
                f"repo perms: {c}: {left} still lack group-write "
                "(not caller-owned)"
            )
        else:
            ok(f"repo perms: {c}: repaired {n} entries")
    return findings


def _doctor_secretary(name: str, cfg: dict) -> None:
    try:
        spec = secretary_spec(cfg)
    except BsecError as e:
        warn(f"secretary spec broken: {e}")
        return
    proj = Path(spec["project_path"])
    if (proj / ".git").exists():
        ok(f"home clone present ({proj})")
    else:
        warn(
            f"home clone missing: {proj} — run `bsec user setup {name}`"
        )
    _check_mode(proj, 0o3775, "home root (setgid+sticky)")
    _check_mode(proj / ".storage", 0o700, ".storage")
    _check_mode(proj / ".blue_agent", 0o700, ".blue_agent")
    _check_mode(proj / "temp", 0o2775, "temp")
    home = Path(spec["home"])
    for rel, label in (
        (".config/port-keeper/port_keeper.yaml", "port-keeper config"),
        (".local/bin/pkeeper", "pkeeper shim"),
        (".gitconfig", "gitconfig"),
    ):
        target = home / rel
        if target.exists():
            ok(f"{label} seeded ({target})")
        else:
            warn(f"{label} missing: {target} — run `bsec user setup {name}`")


def _config_dir() -> Path:
    return Path("~/.config/blue-director").expanduser()


def _resolve_env(env: str | None) -> str:
    """--env flag > $BLUEDIRECTOR_ENV; '' = unprefixed config files."""
    return (env if env is not None else os.environ.get("BLUEDIRECTOR_ENV", "")).strip()


def _resolve_config_path(path: str | None, env: str | None = None) -> Path:
    """--config > $BSEC_AGENT_CONFIG >
    ~/.config/blue-director/[<env>.]agent_config.yaml."""
    if path:
        return Path(path).expanduser()
    if os.environ.get("BSEC_AGENT_CONFIG"):
        return Path(os.environ["BSEC_AGENT_CONFIG"]).expanduser()
    e = _resolve_env(env)
    name = f"{e}.agent_config.yaml" if e else "agent_config.yaml"
    return _config_dir() / name


def _load_agent_config(
    path: str | None, env: str | None = None
) -> dict | None:
    p = _resolve_config_path(path, env)
    if not p.is_file():
        return None
    try:
        import yaml

        return yaml.safe_load(p.read_text()) or {}
    except Exception as e:
        warn(f"could not parse {p}: {e}")
        return None


def env_mode(path: str | None, env: str | None = None) -> str:
    """The env's ``agent.env_mode`` — "" (absent) = auto-detection,
    ``docker-single`` = the whole env is a fat container owned by
    bdocker; the host launcher probes this to refuse those envs."""
    cfg = _load_agent_config(path, env)
    return str((((cfg or {}).get("agent") or {}).get("env_mode"))
               or "").strip()


def env_services_tokens(path: str | None, env: str | None = None) -> list[str]:
    """The env's ``env_services`` tokens — the root-level key of
    agent_config.yaml that redefines the `env` service group. Printed
    verbatim (one per line) for the host launcher; semantic
    resolution happens in bdocker's service table."""
    cfg = _load_agent_config(path, env)
    raw = (cfg or {}).get("env_services")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [t for t in raw.replace(",", " ").split() if t]
    if isinstance(raw, list) and all(isinstance(t, str) for t in raw):
        return list(raw)
    raise BsecError(
        "env_services must be a list of service names "
        f"(got {type(raw).__name__})")


# -- init (caller config bootstrap) ------------------------------------------------

_CONFIG_STUB = """\
# Voice + secretary base config (merged with agent_config.yaml).
# See docs/agent_config.example.yaml and the README for keys.
device: null                # mic name; null = system default
recordings_dir: .storage/recordings  # home-relative, or absolute
"""

_AGENT_STUB = """\
# Secretary agent config — merged over config.yaml.
# See docs/agent_config.example.yaml in the repo for the full schema.
agent: {}
"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def cmd_init(env: str | None = None, *, single_user: bool = False) -> None:
    """Seed ~/.config/blue-director/ for the current user —
    [<env>.]agent_config.yaml from the repo example + a minimal
    [<env>.]config.yaml. Existing files are never overwritten."""
    e = _resolve_env(env)
    prefix = f"{e}." if e else ""
    d = _config_dir()
    d.mkdir(parents=True, exist_ok=True)

    target = d / f"{prefix}agent_config.yaml"
    example = _repo_root() / "docs" / "agent_config.example.yaml"
    if target.exists():
        say(f"exists, untouched: {target}")
    elif single_user:
        import yaml

        cfg = {
            "agent": {
                "sessions": {"dir": ".storage/conversations-v2"},
                "secretary": {"backend": "blue-agent", "agent": "devin"},
                "runner": {"agents": ["devin", "claude"], "projects_paths": []},
            },
        }
        target.write_text(yaml.safe_dump(cfg, sort_keys=False))
        ok(f"seeded host-single config {target}")
    elif example.is_file():
        shutil.copyfile(example, target)
        ok(f"seeded {target} from docs/agent_config.example.yaml")
    else:
        target.write_text(_AGENT_STUB)
        ok(f"wrote minimal {target}")

    target = d / f"{prefix}config.yaml"
    if target.exists():
        say(f"exists, untouched: {target}")
    else:
        target.write_text(_CONFIG_STUB)
        ok(f"wrote minimal {target}")

    say(f"next: add API keys to {d}/local.env")


# -- serve config export ---------------------------------------------------------


def runner_config(cfg: dict | None) -> dict:
    """Extract the blue-agent runner config block from agent_config.yaml.

    Schema (docs/agent_config.example.yaml): agent.runner holds
    agent_users + agent_user_setup_scripts (+ optional
    devin_path/claude_path/opencode_path/loop_guard_*/
    acp_idle_timeout_s).
    """
    runner = (((cfg or {}).get("agent") or {}).get("runner")) or {}
    return {
        "agent_users": runner.get("agent_users") or {},
        "agent_user_setup_scripts": runner.get("agent_user_setup_scripts") or {},
        "devin_path": runner.get("devin_path"),
        "claude_path": runner.get("claude_path"),
        "opencode_path": runner.get("opencode_path"),
        "loop_guard_enabled": runner.get("loop_guard_enabled"),
        "loop_guard_max_noops": runner.get("loop_guard_max_noops"),
        "loop_guard_window_s": runner.get("loop_guard_window_s"),
        "acp_idle_timeout_s": runner.get("acp_idle_timeout_s"),
        "process_sweep_enabled": runner.get("process_sweep_enabled"),
        "process_sweep_settle_s": runner.get("process_sweep_settle_s"),
        "process_sweep_user_delay_s": runner.get(
            "process_sweep_user_delay_s"
        ),
        "process_sweep_ignore": runner.get("process_sweep_ignore"),
    }


def secagent_config(cfg: dict, *, check_user: bool = True) -> dict:
    """Resolve `agent.secretary.user` into the broker-facing JSON for
    the secagent sidecar (serve --config) — one user, one
    secretary-home project. ``check_user=False`` skips the host
    OS-user check (dockerized secagent — the container useradds its
    own)."""
    spec = secretary_spec(cfg)
    problems: list[str] = []
    if check_user and not user_exists(spec["name"]):
        problems.append(
            f"OS user {spec['name']} missing — run "
            f"`bsec user add {spec['name']} --is-secretary`"
        )
    repo = spec["repo"]
    repo_path = Path(repo).expanduser() if repo else None
    local_repo = repo.startswith(("/", "~", "."))
    if local_repo and not (repo_path and repo_path.is_dir()):
        problems.append(f"repo path not found: {repo}")
    if local_repo and spec["branch"] and repo_path and repo_path.is_dir():
        proc = sh(
            [
                "git", "-C", str(repo_path),
                "rev-parse", "--verify", "--quiet",
                f"refs/heads/{spec['branch']}",
            ],
            check=False,
        )
        if proc.returncode != 0:
            problems.append(
                f"branch {spec['branch']!r} not found in {repo}"
            )
    if problems:
        raise BsecError(
            "secagent config invalid:\n  " + "\n  ".join(problems)
        )
    project: dict = {"repo": repo, "kind": "secretary-home"}
    if spec["branch"]:
        project["branch"] = spec["branch"]
    scripts = {
        "setup_user": "scripts/setup_user.sh",
        "setup_project": "scripts/setup_secretary_project.sh",
        "setup_plan": None,
        "teardown_plan": None,
    }
    scripts.update(spec["setup_scripts"])
    return {
        "agent_users": {
            spec["name"]: {
                "path": spec["projects_root"],
                "projects": {spec["project_name"]: project},
            }
        },
        "agent_user_setup_scripts": scripts,
        "devin_path": None,
        "claude_path": None,
        "opencode_path": None,
    }


def _self_user(name: str) -> bool:
    """True when `name` resolves to this process' euid — a self
    (break-glass) agent_users entry, not an isolated account. The
    release image's host-single lane seeds `blue` this way: sessions
    spawn as the invoking uid, confined to registered projects."""
    try:
        return pwd.getpwnam(name).pw_uid == os.geteuid()
    except KeyError:
        return False


def cmd_config_export(
    config_path: str | None,
    output: str | None,
    for_target: str = "runner",
    env: str | None = None,
    *,
    single_user: bool = False,
) -> None:
    """Write the resolved runner config as JSON for
    `blue-agent serve --config`."""
    if single_user:
        source = _load_agent_config(config_path, env)
        if source is None:
            raise BsecError("single-user config missing or invalid — run bsec init --single-user")
        # host-single refuses isolated-account config; self-uid
        # agent_users entries (the release image's `blue`) are not
        # isolation — sessions still spawn as the invoking uid.
        foreign = [
            name for name in runner_config(source)["agent_users"]
            if not _self_user(name)
        ]
        if foreign or secretary_block(source):
            raise BsecError(
                "host-single (--single-user) launch refuses isolated-account "
                f"configuration"
                + (f" (agent_users: {', '.join(sorted(foreign))})"
                   if foreign else "")
                + "; use a separate environment seeded with "
                "bsec init --single-user"
            )
        cfg = {"agent_users": {}}
    elif for_target == "secagent":
        cfg = secagent_config(_require_config(config_path, env))
    else:
        cfg = runner_config(_load_agent_config(config_path, env))
        if not cfg["agent_users"]:
            warn("no agent_users in config — serve will run in legacy "
                 "mode (host-single)")
    data = json.dumps(cfg, indent=2)
    if output:
        Path(output).expanduser().parent.mkdir(parents=True, exist_ok=True)
        Path(output).expanduser().write_text(data + "\n")
        say(f"wrote {output}")
    else:
        print(data)
