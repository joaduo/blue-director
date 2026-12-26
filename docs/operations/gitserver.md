# blue-gitserver — the shared canonical store

> **Purpose/ownership** — canonical doc for the shared gitserver:
> reachability per daemon, key enrollment, append-only store, GitHub
> mirroring, ops recipes. Audience: anyone operating the store or
> publishing projects to it. Does not own: docker runtime internals
> (`docs/operations/docker-director.md`).

`blue-gitserver` is **shared infrastructure**: a peer of Port Keeper
(`:3000`) and the shared STT server, not a child of any env. It is the
**canonical repo store** for every env and every Docker daemon on the
host — bare repos over ssh, one instance for all of them. Normal
projects register their `repo:` as a store URL; `canonical=host`
(local dirs under `repos_root`) survives only as the explicit escape
hatch for tests and local-only fixtures, and third-party remotes
(GitHub et al.) are downstream mirrors or import sources — never the
canonical `repo:`. `bsec docker up` **probe-and-reuses** it (like the
shared keeper/stt) and never creates it; whoever owns shared infra
starts it once:

```bash
bsec gitserver up                    # build image if missing + start
bsec gitserver status                # container, store, repos, keys, remotes
bsec gitserver down                  # stop (env projects keep running)
bsec gitserver doctor [--fix]        # baseline check / repair
```

All state lives under `~/.config/blue-director/docker/gitserver/`:

```
repos/            the bare store — a host BIND MOUNT at /srv/git:
                  repos are first-class files (inspect, back up,
                  repair with plain host git)
authorized_keys   the enrollment file (see "Keys" below)
remotes.yaml      per-project upstream URLs for `mirror`
mirrors/          host-side --mirror clones (named-volume mode only)
```

## Reachability — one store, every daemon

sshd publishes on **`0.0.0.0:<keeper port>`** (the keeper role
`blue-director/shared/blue-gitserver`, fallback 8011). `bsec
gitserver url <project>` prints all the URL forms; the store answers
each client kind differently:

| Client | URL |
|---|---|
| host process | `ssh://git@127.0.0.1:<port>/<p>.git` |
| container (any daemon) | `ssh://git@host.docker.internal:<port>/<p>.git` |
| LAN peer | `ssh://git@<host-lan-ip>:<port>/<p>.git` |

`host.docker.internal` resolves to the docker VM's host gateway in
every container — the `0.0.0.0` publish is reachable through it from
any daemon on the host, so there is exactly ONE container form (the
retired `ssh://git@gitserver/<p>.git` `blue-agent`-net alias was
same-daemon only; `bsec gitserver migrate` rewrites entries still
carrying it). Auth stays key-only either way.

In `agent_config.yaml`, a dockerized project's `repo:` is the
host-gateway form `ssh://git@host.docker.internal:<port>/<p>.git`.
Every provisioned checkout —
host or container — gets `origin` = its store URL: clone sets it,
`setup_project` pins it, and an existing host checkout is fixed with
`git remote set-url origin ssh://git@127.0.0.1:<port>/<p>.git`.
There is no second canonical remote — `origin` IS the store, and
GitHub is mirror-only via `gitserver mirror` (the operator's own
checkouts pick whatever remote names they like).
`bsec docker seed <project>` publishes a host repo onto the store.

### Creating and importing projects on the store

`bsec project add <name> [--template T] [--github]` (and the
secretary's `project_create` — `canonical=gitserver` is the default
for both) skips the host dir entirely: the skeleton
(`agent.projects.skeleton`, or its `<template>/` subdir) is minted
into a temp dir by the usual `setup_new_project` script, pushed to a
fresh `/srv/git/<name>.git` with the deny matrix applied (the same
helper `docker seed` uses), and the temp dir is removed. `repo:` is
registered in the form the agent user reaches — the
`host.docker.internal:<port>` URL for `runtime: docker`, the
`127.0.0.1:<port>` form for host users. `--github` creates the remote with the secretary's identity
and records it in `remotes.yaml`; nothing is pushed to GitHub until
`bsec gitserver mirror <name>` (or the secretary's `gitserver_mirror`
tool) runs — the publish bridge that feeds GitHub Actions / Pages
deploys, with credentials that never leave the secretary's config.

`--repo-url <url>` / `project_create repo_url=<url>` imports an
existing remote: it is cloned (under the secretary's GitHub identity
when needed), the imported refs are pushed to `/srv/git/<name>.git`,
and — when the URL is a GitHub remote — it is recorded in
`remotes.yaml` so `mirror` can publish later. The imported remote
stays a downstream mirror; the store is canonical from that point.
`--canonical host` keeps the old shape (a local repo under
`repos_root`) for tests and local-only fixtures.

`--empty` / `project_create empty=true` creates `<name>.git` through
the `init` wire verb and pushes **nothing** — no seed commit, no
README. That is the way to bring in an existing external repo whose
history must land verbatim: the store is append-only
(`denyNonFastForwards`), so a seeded repo can never be replaced —
every import would need an unrelated-history merge. `--empty`
combines with `--github` (the upstream remote is created empty too
and recorded for `mirror`) but refuses `--repo-url`, `--template`,
`--adopt` and `--canonical host`. An empty project registers like
any other, but it is **not dispatchable**: the agent clone lands on
an unborn HEAD and `setup_plan` refuses until the repo has commits —
land real history first (a `repo_url` import or a manual push).

The same `repo_url` argument doubles as the **late import** on an
already-registered project: `bsec project add <name> --repo-url
<url>` / `project_create repo_url=<url>` is accepted only while the
registered store repo still has no commits — exactly the window
`--empty` creates. Once any commit exists the call keeps refusing
"already exists", since an import past that point could only land
as an unrelated-history merge.

`--adopt` / `project_create adopt=true` registers a repo that is
**already on the store** — pushed by hand or created by another
environment — without minting, cloning, seeding or pushing anything.
Unlike `--repo-url` it is not an import: no remote is cloned and no
upstream is recorded; adoption only writes the `repo:` registration
(in the same runtime-specific URL form) after the `init` wire verb
re-asserts the append-only matrix on the existing repo. It fails
closed when `<name>.git` does not exist (adoption never creates it)
or when the repo has no `main` branch — dispatch's branch of record.
It combines with nothing: `--repo-url`, `--template`, `--github` and
`--canonical host` all refuse alongside it. Without `--adopt`, an
existing `<name>.git` stays a hard collision — that refusal is what
protects minting from clobbering a repo another env owns.

## Keys — enrollment, not regeneration

`authorized_keys` is an append-only file, no longer regenerated
wholesale by env `up`:

```bash
bsec gitserver grant ~/.ssh/id_ed25519.pub            # enroll a key
bsec gitserver grant k.pub --comment "myuser laptop"  # + annotation
bsec gitserver grant k.pub --read-only                # pull-only key
```

Every line is pinned to the `git-serve` forced command
(`command=...,no-port-forwarding,no-agent-forwarding,no-pty,no-X11-forwarding`),
which only ever runs `git-{upload,receive}-pack` /
`git-upload-archive` — plus the three guarded verbs below.
`--read-only`
pins `git-serve --read-only`: fetches work, pushes and all three
verbs refuse. Appends are in-place, so the read-only bind mount keeps
its inode and sshd picks a grant up on the **next connection** —
no restart.

`bsec gitserver up` enrolls the stack keypair
(`docker/gitserver_id_ed25519`) and the invoking user's `~/.ssh/*.pub`
on first run; `bsec docker up` registers its env keypair (and
isolated-mode secagent identities) the same way. **Revocation is a
manual owner action** — delete the line; it takes effect on the next
connection.

Upgrades absorb the old setup automatically: a legacy
`docker/authorized_keys` (generated by old `bsec docker up` runs) is
merged into the enrollment file on first `gitserver up`, and grants
also sync into a live container still mounting the old file until
the next re-render.

## The store — bind mount + append-only

`/srv/git` is a host bind mount (`docker/gitserver/repos/`). `bsec
gitserver up --volume` keeps the legacy `blue-gitserver-repos` named
volume for rollback; on the first bind-mode `up` after upgrading,
the volume exports into the store **only when the store dir is
empty** (a populated store is authoritative; the volume is left in
place).

Bind-mounted files can arrive foreign-owned inside the container
(root:root through virtiofs), which trips git's dubious-ownership
guard for the `git` user — seed execs and ssh pushes fail `fatal:
not in a git directory`. The entrypoint re-asserts `safe.directory
'*'` in the git user's **global** config (`/srv/git/.gitconfig` —
git's HOME is the store itself) on every boot, so a remount can't
lose the trust; repo config can't hold the key by design.

The canonical store is **append-only**: every repo gets

```
receive.denyNonFastForwards = true
receive.denyDeletes         = true
```

at `seed`/`up` time (`doctor` reports any that miss them) — no
force-pushes, no ref deletions over `git push`. History is never
lost through the wire.

The **one** destructive-shaped operation allowed is deleting a
*merged* branch — the commits live on in the default branch, only
the ref label dies:

```bash
bsec gitserver delete-branch <project> <branch>
```

It issues the `blue-gitserver-delete-merged` verb whose precondition
(`merge-base --is-ancestor <branch> <default>`) is checked inside the
container. Unmerged branches refuse — the user deletes those by hand
if they truly mean it. The same guard backs the secretary's
`repo_delete_merged_branch` tool (post-merge plan-branch cleanup) —
host secretary goes through `bsec`, the director container through
the verb over its seeded key.

Repo provisioning over the wire uses the second verb,
`blue-gitserver-init <repo>.git <branch>` — creates the bare repo as
the `git` user and asserts the deny matrix, idempotently. It's what
lets `project_create --canonical gitserver` run inside the
dockerized director, which has no docker CLI: the compose render
also bind-mounts `remotes.yaml` read-write (so `gitserver remote`
records real upstreams) and the store read-only (so probes and the
mirror read canonical repos — writes stay on the wire).

## Session tags — dispatch traceability on the store

The third verb, `blue-gitserver-tag <repo>.git session/<id>
<target> [msg]`, creates an **annotated** `session/<id>` tag on a
commit already in the store. It's the metadata half of the worker
finish flow: a dispatched agent ends a successful turn with a
`__FINISH_PLAN__` marker (`branch`/`status`/`head` yaml — the
contract in `blue-utils/prompts/rules/plans-management-rule.md`),
the director publishes the declared branch (`repo_publish` →
`blue-repo publish`, ff-only), then tags the pushed head
`session/<blue_id>` over this verb. The annotation message records
the producing agent, model, dispatch id and plan
(`dispatch <id> on <project>: agent=… model=… plan=…`) — readable via
`git for-each-ref`/`tag -l --format='%(contents)'`. Tags are
immutable — a re-tag to the same commit reports `exists`
(idempotent), a conflicting one refuses; the namespace is `session/*`
only, so it can't be abused as a general tag-writing surface.

```bash
bsec gitserver tag <project> session/<id> <commit> [-m msg]
bsec gitserver refs <project>      # branches + session/* tags, json
```

`refs` is a read-only `ls-remote` — the same call behind the
secretary's `repo_refs` tool (host secretary via `bsec`, director
container via the seeded key over `host.docker.internal:<port>`).
It's how
the secretary maps session -> branch -> commits without touching a
checkout. Session tags are ephemeral metadata — safe to
garbage-collect later since sessions themselves are deleted.

## Store-side merge — ff-only ref moves

The fourth verb, `blue-gitserver-merge <repo>.git <branch>
[<target>]`, fast-forwards `refs/heads/<target>` (the repo's default
branch when omitted) onto `refs/heads/<branch>`'s tip — a
compare-and-swap `update-ref` inside the container, so no worktree
is involved anywhere. It is the merge the secretary's
merge/finalize/session-merge actions run on ssh-backed `repo:`s:
the published `<agent>/<branch>` ref lands on the store's default
branch without touching the checkout — a busy or dirty lane still
merges (it gets whatever head was last pushed). A non-fast-forward
refuses `non_fast_forward` (rc 3) — the branch needs a real merge or
rebase, done by hand; a raced target retries once then reports
`target_moved` (rc 5); `already_merged` is the idempotent no-op;
`<branch>` equal to `<target>` refuses outright. There is no `bsec
gitserver merge` subcommand — the director calls the verb over its
seeded key (`blue-repo merge` for managed projects, the
bsec/git_workspace `merge_branch` helper otherwise); the same ssh
URL-shape allowlist as `delete-merged`/`tag` applies.

## Mirror — GitHub is downstream, never in the read path

```bash
bsec gitserver remote <project> <github-url>   # record upstream
bsec gitserver remote                          # list
bsec gitserver remote <project> -D             # remove
bsec gitserver mirror                          # push all recorded
bsec gitserver mirror <project>                # one
bsec gitserver mirror --interval 300           # periodic loop
```

`remote` writes `remotes.yaml` next to the store. `mirror` pushes
`refs/heads/*` + `refs/tags/*` with `--prune` from the bind-mounted
store directly (a `--prune` upstream-side delete drops upstream-only
refs like release branches the store doesn't carry — this is
intentional mirroring, so prefer fetching them into the store or
recording a second remote for GitHub-initiated work; `refs/pull/*`
server-side refs are not in the pushed namespace and survive). Push
credentials come from the secretary's `agent.projects.github` block
(the same identity `project add --github` uses): an `ssh_key` pairs
with `git@` remotes, a PAT (`token_file` or the `$GITHUB_TOKEN`
keeper secret) pairs with `https://` remotes and rides a Basic
`Authorization` header carried in `GIT_CONFIG_*` env — never in
argv, so failures can't print it. The gitserver container holds **no**
upstream creds by design; in `--volume` mode the mirror keeps a
host-side `git clone --mirror` in `mirrors/` fed over ssh.

## Ops recipes

- **Move a project in**: `bsec gitserver migrate [project...]` —
  seeds each configured non-store `repo:` onto the store: local
  paths from their existing checkout, remote URLs (`https://`,
  `git@`, non-store `ssh://`) from a temp clone (a GitHub source is
  recorded in `remotes.yaml` for `mirror`). Each `repo:` line is
  rewritten to the ssh URL its agent user's runtime speaks
  (`ssh://git@host.docker.internal:<port>/` for docker users —
  including entries still carrying the retired `gitserver` alias —
  `ssh://git@127.0.0.1:<port>/` for host users) and surviving host
  checkouts' `origin` is repointed — including host checkouts whose
  `repo:` was already a store URL (the repoint pass runs even when
  no `repo:` needs rewriting, converging checkouts left behind by
  older two-remote migrations). Idempotent — re-runs converge.
  The manual single-project form is
  `bsec docker seed <project>` + a `repo:` edit.
- **Inspect/repair a repo**: it's a dir under `repos/` — host `git
  -C …` works directly; `bsec gitserver doctor` re-asserts the deny
  flags.
- **Restart**: `bsec gitserver down && bsec gitserver up` (or the
  launcher's `-r git`); the store survives either way.
- **Rollback to the named volume**: `bsec gitserver down` then
  `bsec gitserver up --volume`.
- **Per-user separate daemons**: every daemon's containers read the
  same `ssh://git@host.docker.internal:<port>/<p>.git` form — the
  gateway resolves per-VM, the `0.0.0.0` publish answers them all.

## Inside the container

Debian slim + `openssh-server` + `git`; one `git` user
(`/srv/git` home); `git-serve` is the `authorized_keys` forced
command — it whitelists the git wire verbs (rewriting scp-style
paths onto `/srv/git`, refusing `..`) plus the guarded
`blue-gitserver-delete-merged` / `blue-gitserver-init` /
`blue-gitserver-tag` / `blue-gitserver-merge` scripts, then hands off
to `git-shell`. The
entrypoint refuses to boot without a non-empty mounted
`authorized_keys` — run `bsec gitserver up`.

## Escape hatch — the gitserver layer is a URL, not a component

Every consumer addresses the store through the project's configured
`repo:` URL: clones/pushes use the plain git wire protocol; the
guarded verbs, `tag_session`, `remote_refs`, `seed_store_repo` and
`migrate` all route on that URL's form (ssh host/port/path). Nothing
in the director, sidecar, or secretary hardcodes the container —
a single-container "all-in-one" deployment can run the same sshd+
`git-serve` inside its one image (the compose project is optional
infra, like the keeper grants it registers), or point `repo:` at any
other ssh-served bare store and lose only the container-local
conveniences (bind-mount ops recipes, `bsec gitserver status`).
