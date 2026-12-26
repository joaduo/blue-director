# blueclient — web client

`blueclient/` — Vue 3 + Vite + Pinia + Tailwind SPA. Chats with the
secretary over the bus (text + voice), manages conversations, plans,
dispatched agents and projects, and renders assigned speech with
`speechSynthesis`. The bus contract it implements is canonical in
`docs/reference/event-bus.md`.

## Plumbing

- Vite dev/preview proxies `/agent/*` → agent port and `/voice/*` →
  voice port (`BLUEBUTTON_AGENT_PORT`/`BLUEBUTTON_VOICE_PORT` env,
  defaults 8766/8765, surfaced via `envPrefix`; `ui/EnvBadge.vue`,
  `HealthDots.vue`, `ui/VersionBadge.vue` pins `GET /version`). The
  release image keeps the same contract via Caddy
  (`docker/release/Caddyfile`, `blauncher --web-server caddy`) — dist/
  static + `/agent`,`/voice` reverse proxy, no Node at runtime.
- `services/ws.ts` — socket + `busSend` (fire-and-forget `prompt`),
  `idAge` (ages from event ids via the `server_time` offset), dev-only
  `window.__busDrop()`.
- `stores/live.ts` — `hello` (`webclient-<id>` presence, optional
  `focus`), all bus routing: takes, `voice.*` controls, `speech_assign`,
  `conversation_*`, focus directives, `plan_queue_changed`,
  `checkout_claim_changed`, agent lifecycle. Buffered live events replay
  after REST catch-up merges.
- `stores/chat.ts` — bubbles from stored events (dedup by `id`),
  `agent_chunk`s extend live turns, `message_end` closes each message,
  `before=` paging on scroll-up, queue/unqueue, `interrupted` markers,
  `quiet` dimming.
- `stores/conversations.ts` — per-tab pinned ref, `turnRefs`/`queued`
  snapshots, MRU ordering.
- Speech: `services/speechChunker.ts` (TS port of the voice
  `SentenceChunker`) → `composables/useSpeech.ts` `speakQueued` (stall
  watchdog, `visibilitychange` resume). A speech gate holds TTS while a
  take records. `services/speechText.ts` `cleanForSpeech` strips markdown
  Chrome would read literally (same rules as Android's `SpeechText.kt`).

## Voice capture

- Browser mic → `POST /agent/transcribe` (the director's intake): AudioWorklet PCM path trims
  silences live and uploads 16 kHz WAV; `compressUpload` uploads the
  native MediaRecorder blob (Opus) at `uploadBitrateKbps` instead —
  `wasm-media-encoders` fallback when MediaRecorder is missing.
  `speech_detected: false` counts as a silence take.
- Send-path takes use `?forward=1&client_id=&conversation=&origin=web-mic`
  (accept-and-forget, `turn_id` in the 202, prompt pinned to the take's
  ref); dictation and hands-free keep the sync call.
- `stores/take.ts` — shared take lifecycle (one `useMicRecorder`), so
  bus `voice.button_press` presses act as remote taps; takes may record
  during a running turn — the transcript just queues. A take is
  app-global: it survives an input-mode switch, and the mode active
  when the take ENDS owns the transcript — `finish()` routes it (a
  voice-capable mode → send path; text → `pendingDictation` drained by
  Composer at the caret, or sent on the spot when `autoSendMic`). VAD
  callbacks armed at take start keep firing the same routed finish.
  The transcribe busy flag is per-conversation (`transcribingRefs`)
  and the upload is pinned to the take's ref — a slow transcribe in
  flight from another conversation never blocks this one's controls.
  The hands-free loop also lives here (silent-take streak, re-arm
  timers, the mode/hands-free watchers) so a mode switch can't kill
  a pending reopen.
- `chat/Composer.vue` — one input bar for the three input modes
  (`settings.inputMode`, persisted): `text` (field + dictation mic +
  send), `hybrid` (field + the PTT cluster + send) and `ptt` (the PTT
  cluster alone, `settings.pttSize` small/large). A single mode toggle
  cycles them; the gear menu (auto-send, hands-free, mute, last-only)
  is reachable in every mode; the row wrap-reverses so the controls
  stack on top when the width runs out.
- `chat/PttControls.vue` — speaker/mute, hands-free toggle, loop
  pause/resume, the secondary queue/cancel button and the primary
  push-to-talk button (pointerdown/up hold, tap toggles). Energy-VAD
  turn-taking with `stop`/`parar` stop-words; pause persists via
  `localStorage['blueclient.handsfree.paused']`. Only explicit cancel
  paths (the mic X, the secondary button, hands-free pause) discard a
  take.
- Composer `MicButton` dictation inserts the transcript at the caret;
  `autoSendMic` sends straight away. Its stop shares the store's
  `stopAndTranscribe`, so a voice-started take ended here dictates
  identically. Dictation is pinned like voice sends: the transcript
  carries the conversation ref captured before the upload, so a
  switch mid-transcribe lands it in the ORIGINAL conversation's
  stored draft (with a toast), never the newly shown one's — same
  for `autoSendMic`, which pins the prompt to that ref. Off-screen
  inserts splice at that conversation's stored caret: the drafts
  store keeps a per-key caret offset (`blueclient.draftCarets`,
  banked on conversation switch, tracked on selection, restored on
  switch-back) so the transcript lands where the cursor was, not at
  the end of the draft.
- `chat/QueueIndicator.vue` — one dot per waiting prompt; the viewer
  right-aligns to the dot and clamps into the viewport (flips below
  when there is no room above), rows show a truncated snippet, and
  each row has a pencil (unqueue + text back into the composer draft
  for fixing — editing drops the input mode to text, one-way) and a
  trash (bus `unqueue`).
- Settings drawer: `speechSynthesis` voice picker (`drawers/
  VoicePicker.vue`, per-language rows — a reply's detected `lang`
  selects that language's pick, "Automatic" prefers an offline voice;
  `settings.voiceMap`, a legacy `voiceURI` migrates under its voice's
  language), STT `?language=` hint select (`settings.sttLangHint`),
  `drawers/MicPicker.vue` input device, `drawers/ThresholdTester.vue`
  live mic meter, `drawers/CredentialsSection.vue` — the writable
  secrets list (status dot + name/target per row, write-only input,
  two-step delete) over `GET|PUT|DELETE /secrets`.

## Stage and drawers

- Edge-to-edge chat layout: `chat/AgentChatView.vue` + `AgentFrameList`
  for both the secretary and agent sessions — one journal frame list for
  every conversation (frames grouped into bubbles/tool rows/thought
  disclosures, `before_seq`/`since=` paging). Consecutive work-detail
  items (thoughts, tool calls, mid-turn system notes) fold into a
  compact chip via `collapseDetailRuns` (`chat/agentItems.ts`) — one
  letter per event in the BlueSmart work-line alphabet (T thought ·
  C command · E edit · W web · R read · P permission wait, capped at
  40), plus event count and the run's total elapsed as a
  `m:ss`/`h:mm:ss` clock duration. The chip chevron cycles three
  states on click — collapsed, tail (last 5 members behind a "… N
  earlier" marker), expanded — its rotation tracking openness
  (0°/45°/90°). While the run is the live tail of a streaming turn it
  defaults to tail mode so the journal does not grow downward; once a
  bubble or a turn-terminal row lands behind it, an untouched chip
  folds to collapsed, and the user's pick persists per section for the
  conversation. Row keys derive from the bus event id, not the
  journal `seq` — seqs restart when a conversation's agent session
  rebinds, so seq-derived keys would collide mid-history. The stage
  list is keyed by conversation — collapse overrides, thought
  expansion and scroll position reset on switch (journal seqs
  restart per session, so leaked state would collide).
  In-conversation search indexes the folded members and
  auto-expands the chip to reach a hit.
- Fork/quote: every user and assistant bubble carries a hover `GitFork`
  action (alongside bookmark/speak) that opens `chat/ForkPicker.vue`
  anchored at that bubble — back/forward sliders (cap 50) preview the
  quote range live over `GET /conversations/{ref}/fork/messages`, and
  the two mode buttons POST `/conversations/{ref}/fork`: "Quote into
  new conversation" copies the range with provenance, "Fork agent
  session" replays the session up to the anchor when the backend can
  map it (server-side fallback to quote otherwise). The response's new
  ref activates the forked conversation (`activate` flag lets the
  server switch current too).
- Secretary stage (`stores/secretaryFrames.ts`): stored `journal` events
  of the bound session interleaved with the secretary's own records
  (`user_message`/`agent_message`/`notice`/`event_message`/
  `merge_offer` + in-flight `turn_queued` rows) rendered through
  `AgentFrameList` — `records` items let agent-quiet `__QUIET__`
  markers and `source` labels show where plain journal frames can't.
- Drawers push instead of overlay (`DrawerShell`, `w-80`, edge-drag
  resizable via `useResizableWidth` + `settings.drawerWidths`, `sm`
  breakpoint falls back to scrim overlay; desktop keeps drawers open on
  select). `DrawerShell`'s `floating` prop overrides the push-in for a
  pinnable drawer — an overlay column at z-40 with no scrim; today only
  bookmarks uses it. Shared `ui/SearchRow.vue` + `ui/SortMenu.vue`
  (persisted criteria in `stores/settings.ts`).
- The agent chat is a column too: `agentChats.activeChat` renders
  `chat/AgentChatView.vue` beside the secretary stage by default
  (`mode="drawer"`) — a slim collapsed header bar deploys the full
  header controls on click, and the header's expand/dock buttons
  (`Maximize2`/`Minimize2`) toggle `settings.agentChatStage` to the old
  full-stage layout. A top-left `ArrowLeft` (slim bar in column mode,
  header start in stage mode — same spot as the plan detail's back
  arrow) minimizes to the rail via `activateSecretary()`. Same scrim
  overlay below `sm`; the column resizes under `drawerWidths.agentChat`.
- Conversations drawer: MRU list, busy dot + queued badge, two-step
  delete (`DELETE /conversations/{ref}` — server switches current first),
  per-row chevron expanding the conversation's plan-drafts branch
  (shared `drawers/PlanRow.vue`), new-conversation action. Filing:
  rows carry project (amber) and tag (sky) chips that filter the list
  on click, the SortMenu's "Group by project" sections the list (a
  multi-project row repeats, "No project" last — its header's
  MessageSquarePlus creates a conversation filed there from the
  start), and the context menu's "Organize…" opens
  `ui/OrganizePopover.vue` — registry-named project chips plus
  free-form tags, saved via `POST /conversations/organize`.
- Plans: `stores/plans.ts`, `drawers/PlanDetailDrawer.vue` (rendered
  markdown by default — `marked` + highlight.js + DOMPurify, lazily
  loaded; source toggle + third-column `PlanRenderDrawer.vue`), compact
  icon-first dispatch controls: the project `<select>` keeps the
  association readable while the rest are icon triggers — a Bot pill
  backend menu (`GET /agents/backends`), a Brain model menu (`GET
  /agents/models`), and icon-only enqueue/dispatch buttons whose
  tooltips carry the words. `PlanRow`
  hover preview (`plans.peek`). The drafts list filters plan groups to
  the shown conversation — matched by each group's owner `ref` (the
  server `current` flag is only a coupled fallback), so a decoupled tab
  lists its pinned conversation's drafts; the ListFilter toggle widens
  it to all groups. Dispatch is two-step (armed state shows the `?`
  badge + confirm tip); the ListPlus enqueue beside it posts the draft
  onto the selected project in one click —
  `queues.enqueueOnProject` (`POST /plan-queues` with the project plus
  the picked backend/model) lets the server resolve the lane
  (`<project>:main`), chaining behind a live head or auto-dispatching
  when idle — no running worker required. The detail's project `<select>`
  is the association — picking one posts `/plans/set-project`
  (`plans.setProject`), which also defaults the row's dispatch. On
  `PlanRow` itself an associated project arms the same two icon buttons —
  ListPlus enqueues onto `<project>:main`, Play dispatches two-step —
  and the project chip filters the list;
  the plans drawer's own "Group by project" toggle sections drafts by
  association instead of by conversation. Queued drafts carry one shared
  status marker everywhere (`ui/PlanStatusMarker.vue` — a pending entry
  paints the grey circled `ListOrdered` badge whose tip names the lane
  position, `Queued — position N on project · checkout`; other entries
  and dispatches keep their existing dots). `planQueues.entryForPlan`
  matches the server's absolute `plan_path` onto the base-relative
  `PlanInfo.path`, so the badge shows on draft rows in the
  Conversations and Plans drawers and on the plan detail column's
  title, not only on queue/project views — and a pending entry
  outranks a stale terminal dispatch dot. Both actions hold with a spinner
  in flight and report success/failure inline under the controls —
  never a detached toast. One toggle rule covers every drawer
  surface (plans, conversations, agents, projects, search): re-clicking
  an open plan row closes its detail column (`plans.open` returns early
  on the same path; `projectTree.detail?.entry.id` does the same on the
  projects tree), and every `SquareTerminal` console opener goes through
  `agentChats.toggleChat` — a second click on the active chat's opener
  hides it back to the secretary stage (`activateSecretary`, never
  `closeChat`: the chat stays in the rail, unread badges keep working).
  On desktop the chat always stacks as a column beside the drawer that
  spawned it (the active session paints its button `:active` with a
  hide-state tip); below `sm` the drawer still collapses to reveal the
  chat, and a hide-click keeps browsing.
- Agents drawer (`drawers/AgentsDrawer.vue` + `stores/agents.ts`):
  `/agents/sessions` with state dots, follow-up input, two-step
  interrupt + delete (`agent_delete` — also removes the session's plan
  draft), notify bell, per-session plan
  link; rows pair with plans by journal `plan_path` basename. The row's
  first line (dot, badge, title, time) is itself a console opener with
  the same toggle contract.
- Projects drawer (`drawers/ProjectsDrawer.vue` + `stores/projectTree.ts`):
  Project → checkouts → queue → plan tree over `GET
  /projects/overview/stream` (skeleton shimmer first); plan rows toggle
  their detail column (resizable under `drawerWidths.queuePlanDetail`,
  back arrow on the left of its header, rendered markdown with the same
  raw-source toggle as the plan preview), checkout/queue-entry/detail
  console buttons
  toggle the agent chat; per-checkout
  `ui/CheckoutActionsMenu.vue` — Sync to main repo, Merge to main, Merge
  and Sync, Return to main, Archive dirty work — gated server-side by
  the checkout claim
  (`bluedirector/claims.py`) and live-git match.
- `drawers/GlobalSearchDrawer.vue` — one debounced query over plans,
  projects, conversations and sessions; opt-in pills arm `GET
  /search/conversations` and `GET /search/agent-sessions` deep scans.
- `drawers/BookmarksDrawer.vue` + `stores/bookmarks.ts` — saved
  message bubbles across conversations (`/bookmarks` REST). Every
  user/agent bubble on the secretary stage carries a hover bookmark
  toggle (`AgentFrameList` — the stored bus event id is the anchor; a
  set bookmark stays tinted off-hover). The drawer greps
  text/prompting-question/note/title server-side (`?q=`), sorts
  (persisted `settings.bookmarkSort` + direction flipper) and toggles
  scope between every conversation and the one on stage
  (`settings.bookmarkScope`). A header pin toggle picks the drawer's
  home (`settings.bookmarksPinned`, persisted; desktop-only — below
  `sm` it overlays either way): unpinned (the default) it floats as an
  overlay above the docked columns (`ui.bookmarksFloatOpen`, mounted
  outside the `ui.drawer` chain so other drawers open beneath it) and
  a successful jump auto-hides it; pinned it docks inline pushing the
  stage and stays open on jump. A row click deep-links:
  `GET /bookmarks/{id}/target` resolves `{ref, event_id}`, the
  conversation switches when needed, the journal pages back until the
  event is loaded (`secretaryFrames.ensureEvent`), and
  `AgentFrameList` scrolls the `data-search-key` row to center with a
  brief amber flash. Bookmarks survive conversation archival and
  deletion — a dead source greys the row (`gone`) and clicking
  explains instead of jumping; a live 404 marks it dead in place.
  Per-row pencil edits the optional note, two-step trash deletes;
  `bookmarks_changed` on the bus keeps every client's listing and
  bubble markers in sync.
- `ui/ChatSearchBar.vue` + `composables/useTextSearch.ts` —
  in-conversation find (highlights, doesn't filter).
- File mentions (`stores/mentions.ts` + `drawers/MentionsDrawer.vue` +
  `chat/MentionPopup.vue`): structured `@file` references attached to a
  prompt — the server expands them into a `[System note: file mentions
  …]` add-on with the resolved content (see `docs/reference/event-bus.md`
  §File mentions). Two surfaces edit the same per-conversation scope
  (project + dir/file + pin toggles, persisted in
  `localStorage['blueclient.mentions.scopes']`): the mentions drawer
  (rail `@` button — three stacked fields: project, dir/file scope,
  filter; a file scope swaps the body to its content with a
  click-line range picker) and the composer's `@` flow (type `@` →
  floating panel above the textarea; the query filters the active
  field, Tab/arrows+Enter drive it, a space or caret hop leaves a
  literal `@` for emails). Every scope field is an editable combobox
  — typing filters the candidate rows live, Enter/Tab/click commits
  and moves focus to the next field, and a first click into a field
  selects its text wholesale. Directories are mentionable: a
  double-click on a dir row (or the pinned `mention dir/` row) chips
  it (`path` keeps the trailing `/`) and the server expands it to a
  bounded path listing, not file bodies. Chips and the expansion
  block's `@` lines carry the compressed label `@<project> <parent>
  <basename>` (`mentionLabel` in `types.ts`, `mention_label` in
  `bluedirector/mentions.py`); the `---` sections still show the full
  resolved path. A pick inserts a chip above the textarea
  (removable ×, `localStorage['blueclient.mentions.chips']`); sends
  ride the bus `prompt`'s `mentions` field and come back on
  `user_message`/`turn_queued`/journal frames — bubbles and the
  queued-row render the same chip labels. Plans are mentionable
  under the `#plans` pseudo-project (drafts of `plans_dir`, not a
  checkout). The file listings/content come from
  `GET /projects/{p}/files` and `/projects/{p}/file`
  (`services/api/projects.ts`); a dropped send restores the chips to
  the draft.

## Behavior details worth knowing

- A turn is spoken here iff `speech_assign.target` is this `client_id`
  and policy allows: client mute (`settings.muted`) silences everything;
  automated turns follow `settings.speakAutomated`; only the latest own
  turn; `speakLastOnly` (default on) holds the last eligible message for
  `turn_end`. Speech events that beat a late `speech_assign` are buffered
  for replay.
- Events of a turn bound to another ref are background — not rendered; an
  own background `turn_end` toasts "Reply ready in …".
- Foreign `ref` hints trigger the debounced `GET /session` revalidation
  (see event-bus contract).
- Per-chat composer drafts persist (`stores/drafts.ts`,
  `localStorage['blueclient.drafts']`, keyed `sec:<ref>`/`agent:<blue_id>`).
- `ui/FocusToggle.vue` + `stores/conversations.ts` — coupled/decoupled
  pin per tab; `followsToolSwitch` re-pins on tool-driven switches.
- Agent chat header: model dropdown (`POST
  /agents/sessions/{ref}/model`), origin link back to the owning
  conversation (`conversation: {ref, title}` on session rows — in
  drawer mode it stays docked while the origin resumes on stage).
- `ui/SecretaryModelPicker.vue` — per-conversation agent/model picker,
  pickable until the session is created, then a locked badge.
- Operation feedback is uniform: every awaited mutation runs through
  `ui.track(promise, {pending, ok, title, key})` (`stores/ui.ts`),
  which swaps the clicked control for a spinner, opens a `pending`
  toast, morphs it to success/error on settle (toasts stack
  top-center in `ui/ToastHost.vue`, kinds `success`/`error`/
  `pending`/info), records a keyed `ui.op(key)`
  (`{phase: 'pending'|'ok'|'error', text}` — `ok` auto-clears after
  ~3 s) that `ui/OpStatusLine.vue` renders as the row's amber/green/red
  status line, and pushes one `op_result` entry into the
  notifications drawer (`stores/notifications.ts` — carrying `kind`,
  `title`, `detail` plus `project`/`blue_id`/`plan_path` refs that
  link back to the agent chat or plan detail). Op keys are derived
  per entity: `convOpKey`, `agentOpKey`, `planOpKey`, `queueOpKey`,
  `laneOpKey`, `checkoutOpKey`. Routine conversation ops (resume,
  new, rename) pass `quiet: true` and surface nothing at all — no
  pending toast, no amber row state while in flight, and no success
  toast, green flash, or `op_result` entry on settle; the visible
  switch is the feedback. Failures stay loud (error toast, red row,
  drawer entry). Destructive ops never drop a row
  while in flight: the store holds the exiting item through the
  `pending` phase and the ~1 s `ok` flash so the green state is seen
  before the row leaves; on error the row stays and the red line
  persists until the next action on it.
