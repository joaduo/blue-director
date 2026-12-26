"""bsec CLI — blue-director agent-user management.

    bsec user add <name>      create agent OS user (one-time, sudo)
    bsec user add <name> --is-secretary   create the secretary user
    bsec user setup <name>    re-run the home-setup script (update phase)
    bsec user list            list configured agent_users + OS status
    bsec user doctor <name>   re-run health checks for one agent user
    bsec user runas <name> CMD...  run CMD as the agent user (sudo)
    bsec project add <name>   mint/adopt a repo + register it for dispatch
    bsec project rm <name> [-D]  unregister a project (+ delete repo)
    bsec project list         list registered agent_users projects
    bsec gitserver up         start shared git infra once (all envs reuse it)
    bsec gitserver grant KEY  enroll a pubkey on the shared store
    bsec gitserver remote P URL  record a project's GitHub upstream
    bsec gitserver mirror     push the store to recorded upstreams
    bsec config [--for TARGET]  export runner JSON for `serve --config`
    bsec init [--env NAME]      seed ~/.config/blue-director/ configs
    bsec telegram up|status     per-env Blue Telegram Client (bot leg)
    bsec smsclient up|status    per-env Blue SMS Client (SMS leg)
    bsec android up|status      adb reverse supervisor for the SMS phone
"""
import json

import typer

from . import (
    android, docker, gitserver, projects, smsclient, telegramclient,
    users,
)

app = typer.Typer(
    help="bsec — blue-director agent-user management",
    epilog="Every noun is also reachable via `blue` — `blue user list` "
    "runs `bsec user list` (the shim forwards unrecognized commands "
    "verbatim). `blue` itself owns the lifecycle verbs "
    "(up/down/status/test/env/…); use `blue bsec <noun>` when one "
    "shadows a noun — `blue init` is bdocker's, `blue bsec init` is "
    "this one.",
)
user_app = typer.Typer(help="Agent OS users (devin acp isolation)")
app.add_typer(user_app, name="user")
project_app = typer.Typer(help="Dispatchable projects (repo + config registration)")
app.add_typer(project_app, name="project")
docker_app = typer.Typer(
    help="runtime: docker stack — per-env agent containers"
)
app.add_typer(docker_app, name="docker")
gitserver_app = typer.Typer(
    help="shared gitserver — the canonical local GitHub every env reuses"
)
app.add_typer(gitserver_app, name="gitserver")
smsclient_app = typer.Typer(
    help="per-env Blue SMS Client — localhost-published SMS service"
)
app.add_typer(smsclient_app, name="smsclient")
app.add_typer(smsclient_app, name="sms", hidden=True)
telegram_app = typer.Typer(
    help="per-env Blue Telegram Client — the Telegram bot leg"
)
app.add_typer(telegram_app, name="telegram")
app.add_typer(telegram_app, name="tg", hidden=True)
android_app = typer.Typer(
    help="adb reverse supervisor for the Blue SMS phone"
)
app.add_typer(android_app, name="android")
app.add_typer(android_app, name="and", hidden=True)

FIX_OPTION = typer.Option(
    False, "--fix", help="Apply repairs (home chmod, primary group, sudoers; doctor also reinstalls libexec, installs brew node/pnpm + the shared pnpm store, registers git safe.directory and repairs checkout group perms)"
)
CONFIG_OPTION = typer.Option(
    None, "--config", "-c", help="agent_config.yaml path"
)
ENV_OPTION = typer.Option(
    None,
    "--env",
    "-e",
    help="Env name — selects <env>.agent_config.yaml in "
    "~/.config/blue-director (default: $BLUEDIRECTOR_ENV)",
)
SETUP_SCRIPT_OPTION = typer.Option(
    None, "--setup-script", help="Override the per-type home-setup script"
)


@user_app.command("add")
def user_add(
    name: str = typer.Argument(..., help="Agent user name (e.g. work)"),
    full_name: str = typer.Option(None, "--full-name", "-f"),
    home: str = typer.Option(None, "--home", "-H"),
    fix: bool = FIX_OPTION,
    is_secretary: bool = typer.Option(
        False,
        "--is-secretary",
        help="Required when <name> is the configured secretary user",
    ),
    setup_script: str = SETUP_SCRIPT_OPTION,
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Create a dedicated agent OS user (interactive sudo, one-time)."""
    try:
        users.cmd_user_add(
            name,
            full_name,
            home,
            fix,
            is_secretary=is_secretary,
            setup_script=setup_script,
            config_path=config,
            env=env,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@user_app.command("setup")
def user_setup(
    name: str = typer.Argument(..., help="Agent user name"),
    setup_script: str = SETUP_SCRIPT_OPTION,
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Re-run the home-setup script for an existing user (update phase)."""
    try:
        users.cmd_user_setup(name, config, setup_script, env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@user_app.command("list")
def user_list(config: str = CONFIG_OPTION, env: str = ENV_OPTION):
    """List configured agent_users and their OS-user status."""
    users.cmd_user_list(config, env)


@user_app.command("doctor")
def user_doctor(
    name: str = typer.Argument(..., help="Agent user name"),
    config: str = CONFIG_OPTION,
    fix: bool = FIX_OPTION,
    env: str = ENV_OPTION,
):
    """Re-run health checks for an agent user."""
    users.cmd_user_doctor(name, config, fix, env)


@user_app.command(
    "runas",
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
    },
)
def user_runas(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Agent user name"),
    cwd: str = typer.Option(
        None, "--cwd", help="Working dir (default: agent's home)"
    ),
):
    """Run CMD as the agent user (interactive sudo).

    Goes through the libexec wrapper so env matches a real spawned
    session. Pass CMD after the name; wrap in `sh -c` for expansion:

        bsec user runas work ls -la /Users/myuser
        bsec user runas work find /Users/myuser -maxdepth 2 -readable
    """
    try:
        code = users.cmd_user_runas(name, ctx.args, cwd)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e
    raise typer.Exit(code)


@project_app.command("add")
def project_add(
    name: str = typer.Argument(
        ..., help="Project name (also the default repo dir basename)"
    ),
    user: str = typer.Option(
        None,
        "--user",
        "-u",
        help="Agent user to register under (default: personal, or the "
        "sole configured user)",
    ),
    repo_path: str = typer.Option(
        None,
        "--repo-path",
        help="Host-canonical repo location (--canonical host only; "
        "default: agent.projects.repos_root, else ~/src/<name>)",
    ),
    repo_url: str = typer.Option(
        None,
        "--repo-url",
        help="Import flow: clone this git remote into the canonical "
        "repo instead of minting one (a GitHub URL is recorded as "
        "the store's mirror upstream under --canonical gitserver)",
    ),
    github: bool = typer.Option(
        False,
        "--github/--no-github",
        help="Create a remote with the secretary's GitHub identity "
        "(new-project flow only) and push the initial commit",
    ),
    visibility: str = typer.Option(
        "private",
        "--visibility",
        help="Remote visibility for --github: private | public",
    ),
    canonical: str = typer.Option(
        "gitserver",
        "--canonical",
        help="Where the canonical repo lives: gitserver (default — "
        "the shared blue-gitserver store; --github records the "
        "remote for `bsec gitserver mirror`) | host "
        "(repos_root/<name>, the local-only escape hatch)",
    ),
    template: str = typer.Option(
        None,
        "--template",
        help="Skeleton template: a subdir of agent.projects.skeleton "
        "(default: the skeleton root itself)",
    ),
    adopt: bool = typer.Option(
        False,
        "--adopt/--no-adopt",
        help="Register a repo already on the gitserver store without "
        "minting it (gitserver canonical only; incompatible with "
        "--repo-url/--template/--github)",
    ),
    empty: bool = typer.Option(
        False,
        "--empty/--no-empty",
        help="Create the store repo with NO seed commit so real "
        "history can be pushed into it later without an "
        "unrelated-history merge (gitserver canonical only; "
        "incompatible with --repo-url/--template/--adopt; --github "
        "still creates the upstream remote — also empty). Then "
        "re-run `project add --repo-url <url>` to import while the "
        "repo stays empty",
    ),
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Create a brand-new project repo and register it for dispatch."""
    try:
        projects.cmd_project_add(
            name,
            user=user,
            repo_path=repo_path,
            repo_url=repo_url,
            github=github,
            visibility=visibility,
            config_path=config,
            env=env,
            canonical=canonical,
            template=template,
            adopt=adopt,
            empty=empty,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@project_app.command("rm")
def project_rm(
    name: str = typer.Argument(..., help="Project name to unregister"),
    delete_files: bool = typer.Option(
        False,
        "-D",
        "--delete-files",
        help="Also delete the canonical repo dir (only when it still "
        "looks like a repo — has .git; never $HOME or /)",
    ),
    user: str = typer.Option(
        None,
        "--user",
        "-u",
        help="Agent user the project is registered under (required "
        "when the name exists under several users)",
    ),
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Remove a project's config registration; -D also deletes the
    canonical repo dir. Agent-user clones are not touched."""
    try:
        projects.cmd_project_rm(
            name,
            delete_files=delete_files,
            user=user,
            config_path=config,
            env=env,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@project_app.command("list")
def project_list(config: str = CONFIG_OPTION, env: str = ENV_OPTION):
    """List registered agent_users projects."""
    projects.cmd_project_list(config, env)


@app.command("config")
def config_export(
    output: str = typer.Option(
        None, "--output", "-o", help="Write JSON here (default: stdout)"
    ),
    config: str = CONFIG_OPTION,
    for_target: str = typer.Option(
        "runner",
        "--for",
        help="Export target: runner (coding sidecar) | secagent "
        "(secretary sidecar — resolves agent.secretary.user)",
    ),
    env: str = ENV_OPTION,
    single_user: bool = typer.Option(
        False, "--single-user",
        help="Export the host-single (current-user) form; "
        "reject isolated-account configuration",
    ),
):
    """Export the resolved runner config as JSON for
    `blue-agent serve --config`."""
    if for_target not in ("runner", "secagent"):
        typer.echo(
            f"error: unknown --for target {for_target!r} "
            "(expected runner|secagent)",
            err=True,
        )
        raise typer.Exit(1)
    try:
        users.cmd_config_export(config, output, for_target, env, single_user=single_user)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@app.command("env-services")
def env_services(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Print the env's `env_services` tokens (agent_config.yaml root
    key), one per line — consumed by blauncher to resolve
    the `env` service group. Empty output = built-in default set."""
    try:
        for token in users.env_services_tokens(config, env):
            typer.echo(token)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@app.command("env-mode")
def env_mode(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Print the env's `agent.env_mode` (`docker-single` today) — empty
    output = auto-detection. The host launcher probes this to refuse
    envs bdocker owns wholesale."""
    typer.echo(users.env_mode(config, env))


@docker_app.command("build")
def docker_build(
    devin_bin: str = typer.Option(
        None,
        "--devin-bin",
        help="Stage a Linux devin CLI binary into the agent image "
        "(the host's macOS binary cannot run inside)",
    ),
    devin_version: str = typer.Option(
        docker.DEFAULT_DEVIN_VERSION, "--devin-version", help="Pinned official Devin CLI release"
    ),
    secretary: bool = typer.Option(
        False,
        "--secretary",
        help="Also build the blue-director image "
        "(agent.secretary.runtime: docker)",
    ),
):
    """Build the blue-gitserver and blue-agent images."""
    try:
        docker.cmd_build(
            devin_bin=devin_bin, devin_version=devin_version,
            secretary=secretary,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@docker_app.command("up")
def docker_up(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
    build: bool = typer.Option(
        False, "--build", help="Build images first; replace changed agent containers"
    ),
    home: str = typer.Option(
        None,
        "--home",
        help="Secretary home bind-mounted into a dockerized secagent "
        "(default: agent.secretary.user.path — --home and "
        "$BLUE_DIRECTOR_<ENV>_HOME must resolve to the same "
        "directory; the keeper launch profile's home_dir is a "
        "legacy fallback)",
    ),
    no_secagent: bool = typer.Option(
        False,
        "--no-secagent",
        help="Skip the dockerized secagent "
        "(agent.secretary.user.runtime: docker)",
    ),
    echo: bool = typer.Option(
        False,
        "--echo",
        help="Run the dockerized director with the deterministic "
        "echo backend (smoke tests)",
    ),
    no_auth: bool = typer.Option(
        False,
        "--no-auth",
        help="BLUEDIRECTOR_NO_AUTH=1 for the dockerized director "
        "(LAN-less but unauthenticated — testing only)",
    ),
):
    """Render + start the compose stack — gitserver, a container per
    runtime:docker user, the dockerized secagent and director
    server when configured."""
    try:
        docker.cmd_up(
            config_path=config,
            env=env,
            build=build,
            home=home,
            secagent=not no_secagent,
            echo=echo,
            no_auth=no_auth,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@docker_app.command("down")
def docker_down(
    env: str = ENV_OPTION,
    gitserver: bool = typer.Option(
        False,
        "--gitserver",
        help="Also stop+remove the shared git server",
    ),
):
    """Tear down the env's compose project (director + secagent +
    agent containers); --gitserver also downs the shared project."""
    try:
        docker.cmd_down(env=env, gitserver=gitserver)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@docker_app.command("status")
def docker_status(env: str = ENV_OPTION):
    """Compose project view + container/volume state for the stack."""
    try:
        docker.cmd_status(env=env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@docker_app.command("users")
def docker_users_list(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
    no_secagent: bool = typer.Option(
        False, "--no-secagent", help="Omit the dockerized secagent"
    ),
):
    """Names of runtime:docker agent_users (+ the dockerized
    secagent), one per line."""
    for name in docker.cmd_users(
        config_path=config, env=env, secagent=not no_secagent
    ):
        typer.echo(name)


@docker_app.command("secagent")
def docker_secagent(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Print the dockerized secagent's user name — exit 1 when
    agent.secretary.user.runtime isn't docker."""
    name = docker.cmd_secagent(config_path=config, env=env)
    if name is None:
        raise typer.Exit(1)
    typer.echo(name)


@docker_app.command("secretary")
def docker_secretary(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Exit 0 when agent.secretary.runtime is docker — the
    bdirector launcher's probe swapping the host servers for the
    director container."""
    if not docker.cmd_secretary_enabled(config_path=config, env=env):
        raise typer.Exit(1)


@docker_app.command("home")
def docker_home(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Print the resolved secretary home for dockerized runtimes —
    empty output when neither agent.secretary.user.runtime nor
    agent.secretary.runtime is docker. The bdirector launcher
    probes this to align --home with the container bind mount."""
    try:
        home = docker.cmd_home(config_path=config, env=env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e
    if home is not None:
        typer.echo(home)


@docker_app.command("urls")
def docker_urls(
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """JSON {user: sidecar URL} for runtime:docker agent_users —
    keeper-published ports, consumed by the bdirector launcher."""
    typer.echo(json.dumps(docker.cmd_urls(config_path=config, env=env)))


@docker_app.command("seed")
def docker_seed(
    project: str = typer.Argument(
        ..., help="Project name — bare repo <project>.git on the server"
    ),
    from_path: str = typer.Option(
        None,
        "--from",
        help="Host repo to publish (default: "
        "agent.projects.repos_root/<project>, else ~/src/<project>)",
    ),
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Publish a host repo onto the gitserver (the migration step)."""
    try:
        docker.cmd_seed(
            project, from_path=from_path, config_path=config, env=env
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@docker_app.command("reset")
def docker_reset(
    user: str = typer.Argument(..., help="Docker agent user name"),
    env: str = ENV_OPTION,
):
    """Remove a user's container + both volumes — a clean slate."""
    try:
        docker.cmd_reset(user, env=env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("up")
def gitserver_up(
    volume: bool = typer.Option(
        False,
        "--volume",
        help="Keep the legacy blue-gitserver-repos named volume "
        "instead of the bind-mounted store (rollback)",
    ),
):
    """Start shared git infra once — the gitserver + blue-agent
    network. Env launches (`bsec docker up`) probe-and-reuse it."""
    try:
        gitserver.cmd_up(volume=volume)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@smsclient_app.command("up")
def smsclient_up(
    env: str = ENV_OPTION,
    build: bool = typer.Option(
        False, "--build", help="Rebuild the blue-sms-client image"
    ),
):
    """Start the env's Blue SMS Client — the opt-in: seeds
    <env>.sms-client.yaml, registers the env's keeper port, resolves
    the director wiring from Port Keeper and composes
    blue-sms-<env> up."""
    try:
        smsclient.cmd_up(env, build=build)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@smsclient_app.command("down")
def smsclient_down(env: str = ENV_OPTION):
    """Stop the env's Blue SMS Client."""
    try:
        smsclient.cmd_down(env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@smsclient_app.command("status")
def smsclient_status(env: str = ENV_OPTION):
    """Container, localhost port and config file at a glance."""
    try:
        smsclient.cmd_status(env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@telegram_app.command("up")
def telegram_up(
    env: str = ENV_OPTION,
    build: bool = typer.Option(
        False, "--build", help="Rebuild the blue-telegram-client image"
    ),
):
    """Start the env's Blue Telegram Client — idempotent reconcile:
    seeds <env>.telegram-client.yaml, resolves the whole wiring from
    Port Keeper (bot token, director + STT URLs and tokens) and
    composes blue-telegram-<env> up."""
    try:
        telegramclient.cmd_up(env, build=build)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@telegram_app.command("down")
def telegram_down(env: str = ENV_OPTION):
    """Stop the env's Blue Telegram Client."""
    try:
        telegramclient.cmd_down(env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@telegram_app.command("status")
def telegram_status(env: str = ENV_OPTION):
    """Container, config file and bot-token presence at a glance."""
    try:
        telegramclient.cmd_status(env)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@android_app.command("up")
def android_up():
    """Ensure the adb reverse + the detached supervisor keeping it."""
    try:
        android.cmd_up()
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@android_app.command("down")
def android_down():
    """Stop the supervisor and remove the reverse it owned."""
    try:
        android.cmd_down()
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@android_app.command("status")
def android_status():
    """Supervisor, target device, binding + the phone app settings."""
    try:
        android.cmd_status()
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@android_app.command("devices")
def android_devices():
    """List `adb devices` with state — the serial-pinning debug aid."""
    try:
        android.cmd_devices()
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@android_app.command("run", hidden=True)
def android_run(
    poll: float = typer.Option(
        None,
        "--poll-s",
        help="Seconds between reconciles — overrides "
        "$BSEC_ANDROID_POLL_S / android.yaml poll_interval_s",
    ),
):
    """The supervisor loop in the foreground (what `up` spawns detached)."""
    android.supervise(poll=poll)


@gitserver_app.command("down")
def gitserver_down():
    """Stop the shared gitserver + blue-agent network (env projects
    keep running; their git ops fail until `up`)."""
    try:
        gitserver.cmd_down()
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("status")
def gitserver_status():
    """Container, store, repos, enrollment and remotes at a glance."""
    try:
        gitserver.cmd_status()
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("grant")
def gitserver_grant(
    pubkey: str = typer.Argument(
        ..., help="Public key file to enroll (~/.ssh/id_*.pub)"
    ),
    comment: str = typer.Option(
        None, "--comment", "-m", help="Annotation appended to the line"
    ),
    read_only: bool = typer.Option(
        False,
        "--read-only",
        help="Pull-only key — git-serve --read-only (no pushes, no "
        "delete-merged)",
    ),
):
    """Enroll a pubkey on the shared store — pinned to the git-serve
    forced command; effective on the next ssh connection. Revocation
    is manual: delete the line from the enrollment file."""
    try:
        gitserver.cmd_grant(
            pubkey, comment=comment, read_only=read_only
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("remote")
def gitserver_remote(
    project: str = typer.Argument(
        None, help="Project name (omit to list all remotes)"
    ),
    url: str = typer.Argument(
        None, help="Upstream URL the project mirrors to"
    ),
    delete: bool = typer.Option(
        False, "-D", "--delete", help="Remove the project's remote"
    ),
):
    """Record/list the GitHub upstream a project mirrors to —
    data in ~/.config/blue-director/docker/gitserver/remotes.yaml,
    next to the store it describes."""
    try:
        gitserver.cmd_remote(project, url, delete=delete)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("mirror")
def gitserver_mirror(
    project: str = typer.Argument(
        None, help="Mirror one project (default: all recorded remotes)"
    ),
    interval: float = typer.Option(
        None,
        "--interval",
        help="Repeat every N seconds (on-demand when unset)",
    ),
    config: str = CONFIG_OPTION,
    env: str = ENV_OPTION,
):
    """Push the canonical store to recorded upstreams — GitHub stays
    a downstream mirror, never in the read path."""
    try:
        gitserver.cmd_mirror(
            project, interval=interval,
            config_path=config, env=env,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("doctor")
def gitserver_doctor(
    fix: bool = typer.Option(
        False, "--fix", help="Repair the deny-flags matrix on store repos"
    ),
):
    """Report the shared-store baseline — container, enrollment
    file, append-only deny flags, upstream creds."""
    try:
        gitserver.cmd_doctor(fix=fix)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("delete-branch")
def gitserver_delete_branch(
    project: str = typer.Argument(..., help="Project name"),
    branch: str = typer.Argument(..., help="Branch to delete"),
):
    """Delete a MERGED branch on the canonical store — the one
    destructive-shaped op: the branch tip must be an ancestor of the
    repo's default branch. Unmerged branches fail; everything else
    destructive stays a manual owner action."""
    try:
        gitserver.cmd_delete_branch(project, branch)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("tag")
def gitserver_tag(
    project: str = typer.Argument(..., help="Project name"),
    tag: str = typer.Argument(..., help="session/<id> tag name"),
    target: str = typer.Argument(
        ..., help="Commit or ref to tag (must exist on the store)"
    ),
    message: str = typer.Option(
        None, "--message", "-m", help="Tag annotation"
    ),
):
    """Create an annotated session/<id> tag on the store repo —
    immutable (same-target re-runs report `exists`; conflicts
    refuse). The director tags each published worker head this way
    for session -> branch -> commits traceability."""
    try:
        gitserver.cmd_tag(project, tag, target, message)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("refs")
def gitserver_refs(
    project: str = typer.Argument(..., help="Project name"),
):
    """List the store repo's branches + session/* tags (json)."""
    try:
        gitserver.cmd_refs(project)
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("migrate")
def gitserver_migrate(
    projects: list[str] = typer.Argument(
        None,
        help="Projects to migrate (default: every repo: that is a "
        "local path or a non-store remote URL)",
    ),
    config_path: str | None = typer.Option(
        None, "--config", "-c", help="agent_config.yaml path"
    ),
    env: str | None = typer.Option(
        None, "--env", "-e", help="Named env (resolves [<env>.]agent_config.yaml)"
    ),
):
    """Move local-path and non-store remote-URL `repo:` projects onto
    the canonical store — seeds <project>.git from the existing
    checkout or a clone of the remote, rewrites each `repo:` to the
    ssh URL its user's runtime speaks, and repoints surviving host
    checkouts' origin (including checkouts whose `repo:` was already
    a store URL). Idempotent."""
    try:
        gitserver.cmd_migrate(
            projects=list(projects) if projects else None,
            config_path=config_path,
            env=env,
        )
    except users.BsecError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@gitserver_app.command("url")
def gitserver_url(
    project: str = typer.Argument(
        "<project>", help="Project name (the <p>.git in each URL)"
    ),
):
    """Print the ssh URL per client kind — host, same-VM container,
    foreign-VM container, LAN peer."""
    gitserver.cmd_url(project)


@app.command("init")
def init(
    env: str = ENV_OPTION,
    single_user: bool = typer.Option(
        False, "--single-user",
        help="Seed a current-user (host-single) configuration without "
        "OS account provisioning",
    ),
):
    """Seed ~/.config/blue-director/ config files for the current
    user ([<env>.]config.yaml + [<env>.]agent_config.yaml)."""
    users.cmd_init(env, single_user=single_user)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
