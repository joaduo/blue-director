# Agent orchestration — dispatch, queues, worktrees, repo ops

How plans reach coding agents: the secretary dispatches work to the
`blue-agent` sidecar (`blue-agent serve`, :8767), which spawns agent CLI
sessions as dedicated OS users. Agent-user isolation design is canonical
in `docs/reference/devin-acp-second-user.md`; dockerized workers are in
`docs/project-features/docker-runtime.md` +
`docs/operations/docker-director.md`.

## Dispatch pipeline

- `bluedirector/sidecar_client.py` `BlueClient` (sync httpx REST+SSE) →
  `bluedirector/dispatcher.py` (`BlueRunner` + `AgentDispatch` +
  `SessionRegistry`): each dispatch creates a blue-agent session
  (`<agent>-<slug>-<rand>`) in the target project.
- A per-session watcher forwards journal frames as `agent_event`/
  `agent_permission` bus events; a reaper polls status
  (`runner.poll_s`) as the finalization authority. `runner.max_sessions`
  caps in-flight turns (default 4).
- Terminals emit `agent_finished`/`agent_interrupted` and
  `Secretary.notify_dispatch` runs the note as an automated turn
  (`source: "task"`) in the server-current conversation; a muted session
  (`notify_secretary`, default on) only records + emits a `notice`.
- Abnormal endings also get a spoken notice independent of
  `notify_secretary` — the agent never just goes quiet. The watcher
  folds journal frames into per-turn outcome fields
  (`turn_messages`, `loop_guard_hit`, `error_reason`, reset at every
  turn boundary); `_finalize` composes the reason and fires
  `runner.on_agent_notice`, wired in `server.py` to
  `publish_spontaneous` so the notice is announced as an "agent"
  turn in the dispatch's conversation: a silent `turn_result` →
  "finished its turn without sending a message", a guard interrupt →
  "was interrupted after repeating the same no-op command N times in
  M seconds", a plain interrupt → "was interrupted", an `error`
  terminal → "failed: <reason>" (`_ERROR_REASON_MAP` translates a few
  known patterns — quota/auth — to friendlier phrasing).
- A successful worker ends its final message with a `__FINISH_PLAN__`
  marker — a `branch`/`status`/`head` yaml block (the contract in
  `blue-utils/prompts/rules/plans-management-rule.md`). `_finalize`
  parses the journal's message frames into `AgentDispatch.finish`;
  `notify_dispatch` then publishes the declared branch to the
  canonical store (`runner.repo_publish`, ff-only — the branch lands
  as `refs/heads/<agent_user>/<branch>`) and tags the pushed head
  `session/<blue_id>` via the gitserver's `blue-gitserver-tag`
  verb — the session -> branch -> commits link `repo_refs` lists.
  The tag annotation records the producing agent, model, dispatch id
  and plan. No marker (old contract, error, interrupt) or a refused
  publish/tag degrades to a sentence in the note; nothing raises.
- Boot adoption (`adopt_running`) re-attaches sessions still running; a
  turn started outside `runner.send` revives the dispatch like a
  follow-up (`agent_resumed` + `on_resume`).
- The sidecar's agent-user config lives in RAM: bluedirector pushes the
  resolved `agent.runner` block via `PUT /config` on boot and before
  every dispatch — config edits hot-apply, never need a sidecar restart.
- `blue-agent/blue_agent/loop_guard.py` — per-session no-op `tool_call` loop
  detection (`loop_guard_max_noops` inside `loop_guard_window_s`)
  recording a `loop_guard` journal frame (re-emitted as
  `agent_loop_guard`, and kept on the dispatch so the turn-end
  notice can name the streak) and scheduling a session interrupt.
- `blue-agent/blue_agent/proc_sweep.py` — post-turn leftover-process
  sweep (vendored devservers heuristics: dev-server cmdline patterns
  or a dev-runtime binary holding a LISTEN port). Two passes per
  terminal frame: after `process_sweep_settle_s` the session's
  backend-proc tree (the pooled conn pid / claude transport) is
  scanned — exact attribution — and, when that was the agent_user's
  last live session, a `process_sweep_user_delay_s`-deferred uid-wide
  `ps` scan catches setid/double-fork escapes minus pooled conns.
  Hits journal `leftover_processes` (pid, kind, ports, truncated cmd,
  start-time) — the watcher forwards live frames while the reaper's
  deferred REST pull (`GET /sessions/{id}/events?kinds=`) covers the
  normal post-stream-close arrival — as `agent_leftover_processes` on
  the bus, into the client's notifications drawer; nothing is killed
  automatically. The drawer's kill button calls
  `POST /agents/processes/kill` → sidecar `POST /processes/kill`,
  which re-verifies each reported pid's start-time before signalling
  (same-uid `os.kill`, cross-uid `sudo -n kill`). The per-user pass
  is agent-user-mode only — under host-single the uid is the human's
  and its dev servers are intentional.
- Pooled `devin acp`/`opencode acp`/`echo-acp` procs (one per agent_user+conversation,
  multiplexing that pair's sessions) die when unused:
  `AcpConnection.last_activity` stamps every JSON-RPC frame in both
  directions, a broker sweep (`acp_idle_timeout_s`, default 1800s —
  0 disables) shuts down conns idle past it with no busy session bound,
  and `delete_session` kills the conn when the purged session was its
  last live binding. Next use respawns lazily (`ensure_started` +
  `session/load` re-attach), so reaping is invisible to callers.
- Journal reads are windowed (`GET /sessions/{id}/events?since&limit&
  kinds&before_seq`, 100-frame RAM tail cache) and summarized
  (`GET /sessions/{id}/history?view=turns|messages`); bluedirector
  proxies both under `/agents/sessions/{ref}/…`.
- Journals are the source of truth; `~/.blue_agent/index.json` is a
  rebuildable locator. A session whose index entry went missing (index
  wiped, journal kept — an "orphaned" session) still resolves by id:
  broker lookups scan `*/sessions/<blue_id>.jsonl` under the declared
  projects + worktrees and re-register the entry, and `list_sessions`
  heals every journal it reports — so `agent_sessions` rows always stay
  deletable via `agent_delete`.
- Session/plan deletion cascades both ways (`runner.on_purge` →
  `Secretary._on_agent_purged`; `DELETE /plans/{name}` →
  `Secretary.delete_plan_draft`): purging a session (`agent_delete`,
  conversation delete, any `purge_session` path) also deletes its plan
  draft inside `agent.plans_dir` — the work already lives on the
  session's branch, so the draft is disposable (no archive;
  `archive-general/<slug>/` remains only for never-implemented drafts
  on conversation delete). Deleting a draft purges every agent session
  bound to it. A session with a turn in flight refuses
  (`session_busy`/`plan_busy` 409); a draft shared with surviving
  sessions, a path outside `plans_dir` or an unresolvable one is a
  safe no-op. `agent_delete` reports `plan_deleted`; the route reports
  `sessions_purged`/`sessions_skipped`/`queue_entries_dropped`.
- Session forking: `GET /sessions/{id}/steps` lists history steps
  carrying `fork_target_node_id` anchors and
  `POST /sessions/{id}/fork {target_node_id}` forks the CLI
  conversation at that step into a NEW sidecar session (journal header
  records `forked_from` provenance; `409 session_busy` while a turn is
  in flight). The anchor is backend-specific — an int node id for
  devin (`_cognition.ai/revert/*` extension negotiated at `initialize`
  via `clientCapabilities._meta`), a transcript message uuid for
  claude (`claude_agent_sdk.fork_session`; `null` forks the full
  transcript). The claude fork is disk-only: it rewinds the
  conversation, not the checkout — no undo/file-history snapshots
  carry over.
- The shared sidecar screen session is managed by `bagent`
  (`blue-agent/scripts/bagent`): start/`-x` attach/`-s` status/`-k` stop,
  wedged-session detection, `PUT /config` probe.

## Dispatch setup — branch modes and the clean-checkout gate

- `dispatch_plan` accepts `branch_mode` (`new` default / `from` /
  `current`), `branch_base`, `branch_name`, `branch_fetch`, `pre_setup` —
  carried REST → `SessionCreate` → `BRANCH_*` env into
  `blue-agent/scripts/setup_plan.sh`, recorded on the journal header.
- `new` branches off the freshest shared default: a local-path `repo:`
  source's own checked-out tip is fetched into `refs/blue-agent/source/*`
  (a missing source or failed fetch aborts — never a silent origin
  fallback); a remote URL resolves `origin/HEAD` → `main`/`master`.
- `from` + `branch_base` continues an existing branch. Resolution tries
  the local `refs/heads/<base>`, then `origin/<base>`, then the
  namespaced store form `origin/<agent_user>/<base>` — finish-publish
  writes `<user>/<name>` on the store, so re-dispatching "from" a
  finished plan's branch finds it there (the error names everything
  tried). The same probe order resolves the target `branch_name`: an
  existing store branch — plain or namespaced — is checked out WITH
  upstream tracking (`git checkout -b <name> origin/<…>`); tracking a
  namespaced upstream is safe because `push.default=simple` refuses a
  bare push whose upstream name differs. `branch_fetch` (default on)
  fetches before resolving — the fetch is what makes the `origin/*`
  probes current; chain links pass `branch_fetch=false` because their
  base is a local ref on purpose.
- Clean-checkout gate (`_checkout_gate`): dirty = anything uncommitted
  outside `.plans/` + `.plans-history/` + `.blue_agent/` (pre-`.plans/`
  root `plans/` tolerated). Dirty + branch-switching mode → 409
  `dirty_checkout`; the secretary offers `wipe` or `preserve` (WIP commit
  on `<slug>--pre-setup`) and re-dispatches with `pre_setup`.
- Divergence guard: a "fresh off the default" request fails with
  `divergent_branches` when the repo holds local branches whose tip is
  not an ancestor of the main line (`bluedirector/repo_refs.py`; parked
  `archive/*`/`DELETEME--*` excluded; `divergence="allow"` opts out;
  unverifiable repos fail open).
- `project_busy` when the project already has a running session;
  `project_status` exposes branch/dirty/agents per project.
- Backend + model: `agent` on `dispatch_plan`/`POST /dispatch` overrides
  per dispatch (`runner.agents` allowlist, `runner.default_agent`,
  `agent_backend` tool); `model` is validated up front
  (`BlueRunner.check_model`, structured `invalid_model`), listed from the
  sidecar's `GET /models?agent=` (devin + opencode: ACP config select;
  claude: static aliases + `claude-*`), and switchable mid-session
  (`agent_model` tool → devin applies hot, claude reconnects;
  `agent_model_changed` bus event).
- `agent="claude"` runs the same agent-user lifecycle: the SDK's
  `cli_path` repoints to the `claude-sdk-runas` shim → `sudo -n -u
  <agent_user>` → `claude-acp` wrapper; readiness probes fail with
  `agent_not_ready`/`agent_auth_missing`.
- `agent="opencode"` runs OpenCode's native ACP (`opencode-acp`, a
  `devin-acp` subclass): one pooled `opencode acp` proc per
  (agent_user, conversation) through the same shared sudoers-pinned
  wrapper; modes are `build`/`plan` (every bypass-ish alias maps onto
  `build`); no fork/revert. Auth is out of band — `opencode auth
  login` / `/connect` as the agent user writes its own credential
  store (`~/.local/share/opencode/` — `auth.json` pre-2.6,
  `opencode.db` `credential` rows on 2.6.x); provider-free models
  work without it, so readiness reports auth as a diagnostic, never a
  spawn gate.

## Session env isolation

- `blue-agent/blue_agent/session_env.py` is the single allowlist: spawned sessions
  never inherit the sidecar env; libexec wrappers re-apply it post-sudo;
  the sudoers `env_keep` line is generated from the same source.
  `PKEEPER_*`, master keys and off-allowlist secrets never reach a
  session.

## blue-utils rules delivery

- `blue-utils/scripts/agent-skel` + lifecycle scripts: `setup_project.sh`/
  `setup_plan.sh` run `agent-skel inject` — each rule in
  `blue-utils/prompts/rules/*.md` is a shared content file rendered once
  per agent backend: header template (`prompts/headers/<backend>/<name>.md`,
  `@NAME@` expands to the rule stem) + content, written to the backend's
  target — `.devin/rules/<name>.md` for devin, `.claude/skills/<name>/
  SKILL.md` for claude. Both backends are injected on every checkout
  (project files win, injected files never overwrite); a new backend is
  a new header dir plus a `target_path`/`BACKENDS` entry in agent-skel.
  Inject records a `.blue-utils.manifest`, hides injected paths behind a
  managed `.git/info/exclude` block, creates `.plans/` +
  `.plans-history/`; `teardown_plan.sh` runs `agent-skel eject`.
- Plan contract: the dispatched plan drops into `.plans/<name>`;
  `git branch-commit` never stages `.plans/`; `git branch-close` archives
  plans into `.plans-history/` then deletes them. The injected rules make
  the agent itself commit + close at end of turn.
- `bsec user add`/`user setup` copies each `blue-utils/scripts/git-*`
  executable into the agent's `~/.local/bin`.

## safe.directory and permissions

- Checkouts are owned by the main user: the broker registers every
  checkout it hands out in the agent's `~/.gitconfig` via the
  sudoers-pinned `git-safe-directory` helper
  (`BLUE_AGENT_GIT_SAFE_DIRECTORY=paths|all|off`).
- Every orchestrator-side mutation re-asserts the group-shared perm
  model (`lib_perms.sh` `fix_perms`/`fix_repo_perms` — chgrp + `g+rwX` +
  setgid on worktree and real gitdir) so a umask-022 checkout can't
  strand the agent.

## Concurrent dispatches via worktrees

- `worktree="auto"` (agent-user mode only): the broker allocates the
  first non-busy checkout — the main project dir, else the lowest
  `<project>-N` sibling created via `git worktree add --detach` off the
  same local-vs-remote base rule; `git worktree list`-verified idle
  worktrees are reused.
- `branch_mode=current` on a sibling remaps to `from` + main's HEAD sha.
- `agent.runner.worktree_auto` (default off) retries a busy dispatch
  automatically; off = the secretary offers the parallel checkout.
- `GET /sessions?cwd=&include_worktrees`, `POST /sessions` `cwd`/
  `worktree`, `project_status.checkouts[]`, sidecar `capabilities`
  (`["worktree"]`) advertised via `GET/PUT /config`.

## Privileged repository administration

- Sidecar `repo_admin`/`repo_commit` capabilities; six REST routes +
  four secretary tools (`repo_status`, `repo_sync`, `repo_branch`,
  `repo_archive_dirty`), broker-side so the caller never touches the
  filesystem.
- On every provisioned checkout `origin` IS the canonical gitserver
  store URL — `setup_project` clones it and pins it explicitly; there
  is no second canonical remote and GitHub is mirror-only via
  `gitserver_mirror`. Repo-admin ops still address `repo:` as an
  explicit URL; `origin` is touched only by `repo_sync`'s opt-in
  `publish_origin` (a publish to the canonical store).
- `POST /repo/status` — canonical `repo:` remote + per-checkout
  branch/dirty/remotes/sessions/perms drift, remote tips mirrored into
  `refs/blue-agent/source/*`; `unborn` repos are bootstrapped by
  `setup_project`.
- `POST /repo/sync` — `source_to_agent` fetch+ff, `agent_to_source`
  push under a namespaced `target_ref` (append-only;
  `non_fast_forward` refusal; `receive.deny*` lazily asserted on
  local-path repos). A push that lands on the source's DEFAULT branch
  additionally runs post-merge cleanup on the checkout (the
  `post_merge` result field): land on the default branch
  fast-forwarded to the store tip and `git branch -d` the pushed
  branch locally — the store keeps `<agent>/<branch>` + its
  `session/*` tag as the record; only the local label dies. Every
  skip carries a reason (dirty checkout, live session, ref not
  merged); never `-D`, never a default/`archive/*`/`DELETEME--*` ref.
- `POST /repo/branch` — list/checkout/create + `unmerged` probe +
  `archive` (rename to `archive/<n>`, never delete) + `cleanup`
  (`branches=[…]` candidates) — the standalone form of the post-merge
  housekeeping above; `keep_branch` skips the land-on-default switch
  and deletes merged candidates with `-D` (store-side ancestry is the
  verdict — the checked-out branch and worktree-occupied ones are
  skipped).
- `POST /repo/commit` (`git branch-commit` — the plan-queue chain step),
  `POST /repo/archive-dirty` (shelve uncommitted work onto
  `archive-dirty/<branch>/<n>`), `POST /projects/provision`.
- `worker_exec` tool (`POST /exec {project, command, checkout?, cwd?,
  timeout_s?}`) runs `bash -lc` on the project's own sidecar in the
  resolved checkout — privileged like `repo_admin`, journaled, 60 s
  default/600 s cap, head+tail stream windows.

## Plan dispatch queues

- `bluedirector/plan_queue.py` `PlanQueue` + `plan_queue` tool +
  `/plan-queues*` REST: several plans run in series on one checkout.
- Lanes key on `<project>:<checkout>` and persist under `plan_queues` in
  `index.json`; actions `enqueue`/`list`/`reorder`/`remove`/`clear`/
  `fail`/`advance`/`drain`.
- A lane keeps the *current* chain's record, not a growing ledger —
  `drain` prunes `done` entries (`POST /plan-queues/{key}/drain`, the
  projects drawer's per-lane eraser icon): `enqueue`'s `drain=` option
  wraps the same prune around an append — `auto` (default) drains a
  fully finished lane (no `pending`/`dispatched`, no resumable
  `failed`), `always` drains up to the active head mid-chain, `never`
  keeps the whole record. Only `done` entries ever drain — `failed`
  entries are blocked work needing judgment (a resumable fail's
  session can revive; a non-resumable one already stopped the lane),
  `pending`/`dispatched` are live.
- Queued entries chain by default: an entry behind live work gets
  `branch_mode="chain"` stamped, dispatching as `from` + the
  predecessor's committed branch; explicit `branch_mode`/`branch_base`
  opts out; `effective_branch_base`/`chained_from` record what ran.
- A stored `plan_path` that went stale — the conversation's plans dir
  was renamed (`<title-slug>-<id>/` follows titles; the `-<id>` suffix
  is the conversation's meta id and survives) — resolves by that hash
  segment wherever the path is consumed (enqueue, reorder,
  advance/dispatch, the drawer's entry view):
  `bluedirector/plan_paths.py` `resolve_plan_path` searches the sibling
  `*-<id>/` dirs for the same basename; exactly one hit self-heals the
  stored path BEFORE the sidecar sees it (`setup_plan` never gets the
  stale path), zero or several fail naming the search.
- A `done` tip whose head already reached the main line
  (`merge-base --is-ancestor`, `merged` flag per entry) re-bases the next
  dispatch unchained.
- `advance` commits via `POST /repo/commit` then re-publishes the
  committed head (`advance` result `publish`) — the finish-time push
  predated the chain's branch-commit, so the namespaced store ref
  would lag; the re-tag `session/<blue_id>` refuses a moved target and
  reports it as a note. Then it dispatches the next pending plan; a
  commit failure or `failed` head stops the chain — the secretary
  judges (`fail`/`advance`), never auto-remedies.
- A drained lane runs cleanup on its checkout (`advance` result
  `cleanup`) in keep-branch mode: the checkout STAYS on the worker's
  committed branch (the claim gate needs live branch+HEAD to match
  for the merge offer to pass) and the chain's already-merged
  branches drop LOCALLY — store refs (`<agent>/<branch>`) and
  `session/*` tags are the permanent record and are never
  auto-deleted. Returning to the default branch is explicit: the
  drawer's Return to main (`checkout_cleanup`, full cleanup) or the
  merge action.
- Resumed sessions revive entries (`note_resumed`, `mark_finished`
  `turn_result`); a non-queue dispatch resets the lane to a queue of one.
- Derived `phase` per entry (`pending`/`running`/`awaiting_commit`/
  `done`/`failed`) + `plan_queue_changed` bus events drive the drawers.
  Entries carry `agent`/`model` so `list` shows who produced each
  branch.

## On-call secretary

- When a dispatch finishes with `notify_secretary` on and NO
  conversation can take the finish note (`Secretary.notify_dispatch`'s
  `ctx is None`), the note runs as a headless turn in the on-call
  conversation: the newest non-archived `oncall`-tagged conversation,
  minted lazily (`On-call secretary` title) on first need. The tag +
  archive flag are the whole identity contract — any conversation
  tagged `oncall` hosts judgments; archiving it retires it (the next
  finish mints a fresh one) and the in-flight turn still finishes in
  the old context.
- The turn goes through the conversation's normal `submit` FIFO — so
  a user who talks to the on-call conversation mid-judgment queues
  behind it — and the prompt the backend sees appends a decision
  prompt (the stored note stays the clean record):
  `bluedirector/secretary/oncall.md` shipped, overridable by an `oncall.md` in
  the conversations dir (`base_dir`). It judges: clear success →
  `plan_queue advance`; ambiguous or failed → stand down and say so.
- After the turn, the queue entry it judged is re-checked
  (`_oncall_after_turn`): still `awaiting_commit` → an `unresolved`
  pending verdict; `failed` → `failed`; a lane-less non-successful
  finish → `failed` too. Verdicts are durable records under the
  `verdicts` key of `index.json` (`SessionStore.save_verdict`,
  capped at 100) and go out as `pending_verdict` bus events.
- Held verdicts replay deliver-once to the first human client — the
  next `web`/`mobile` `hello` drains them (`take_pending_verdicts`);
  producer hellos (`voice`) never take them. Live `pending_verdict`
  events reach whichever clients are already connected.
- `notify_secretary` off keeps today's silent path — the note is a
  record + `notice` only, no on-call mint, no turn, no verdict.

## Agent-finish merge offers

- `POST /agent/agents/sessions/{ref}/merge` — the session-scoped
  "merge to main": the claim registry resolves the session's
  `<project>:<checkout>` first, then the session's recorded working
  dir falls back through the checkout-name resolver; the existing
  `checkout_merge` gate decides — same refusals as the drawer's
  checkout actions. On an ssh-backed `repo:` the merge runs ON the
  store instead: the `blue-gitserver-merge` wire verb
  compare-and-swaps the repo's default ref onto the published
  `<agent>/<branch>` tip (ff-only) — no worktree is touched, so the
  busy/dirty worktree refusals do not apply and an idle checkout
  just gets the same return-to-main cleanup afterwards.
- Successful finishes only (`done` + `state idle`, `exit_kind`
  `turn_result`): unknown sessions 404 (`unknown_session`),
  busy/failed/interrupted 409 (`session_busy`/`not_successful`) —
  except on ssh-backed repos, where a still-running session may
  merge (the store verb reads published refs only, so it lands
  whatever head was last pushed); gate refusals pass through as
  `{"detail": {"code", "reason", …}}`, and the verb's own refusals
  surface in the same shape (`non_fast_forward`/`target_moved` →
  409; missing refs and other refusals → `merge_refused`, 400).
- `agent_finished`/`agent_interrupted` carry the session's `checkout`
  dir when known; `GET /agent/agents/sessions/{ref}` adds
  `checkout_name` (best effort).
- A successful finish also emits the stored `merge_offer` bus record
  into the dispatch's own conversation (payload: `blue_id`,
  `dispatch_id`, `agent`, `project`, `plan_path`, `checkout`,
  `checkout_name?`). It is a record, not a turn — it lands regardless
  of the session's notify flag, and the event `id` encodes its age.
- `GET /agent/agents/sessions/{ref}/merge-status?offer_id=` — the
  offer's live status, derived on read (never stored):
  `pending`/`merged` (the session's recorded head already reached
  the main refs — the claim's head first, falling back to the
  session's plan-queue entry once a later dispatch supersedes the
  claim)/`gone` (session purged, checkout or project removed, the
  checkout claimed by newer work, or no record of the session's
  checkout state at all)/`error` with the gate's reason/`expired`
  past a ~7-day TTL (`offer_id` is the offer event's id — its
  timestamp is the age input). A superseded session's `POST …/merge`
  refuses with `checkout_superseded` (409) rather than merging the
  lane's new owner.
- Web client: the stored `merge_offer` renders a persistent inline
  chat bubble (MergeOfferBubble — two-step confirm, spinner,
  merged/gone/expired/error-with-retry states); the finish toast
  stays a plain notice. The agent chat keeps its end-pinned merge
  card (two-step confirm), now dismissible per session and hidden
  past the same expiry. The same two-step merge icon also rides every
  plan row — plans drawer drafts, the conversations drawer's plan
  branch, and the plan detail column — gated on the plan's dispatch
  finishing successfully (`done` + `idle`, queue entry not `merged`),
  and on queue rows wherever they render (plans drawer Queues tab,
  projects drawer plan rows and its plan detail column), including
  `done`-but-unmerged entries.
- Blue Smart: the same record renders the inline bubble in the
  hands-free chat (memory-only chat — history catch-up replays it;
  status via `merge-status`, merge via `SecretaryApi.mergeSession`).
  The pop-up `MergeOfferDialog` path is gone.

## Projects registry

- `bluedirector/projects.py` `AgentProjectsRegistry` — `agent.runner.
  agent_users` is the source of truth; each project resolves to
  `<agent home>/<user.path>/<project>` (`user/name` refs on collisions);
  projects are dispatchable before their checkout exists (lazy
  provisioning). The pre-`agent_users` `projects_paths` scanning is
  fallback only (host-single configs).
