# Secretary event bus

> **Purpose/ownership** — canonical contract for bus event ids, kinds,
> turn sources, speaker assignment, message directives, per-client
> focus and catch-up. Audience: anyone writing or debugging a bus
> client (web, mobile, voice). Does not own: feature-level
> capability summaries (`docs/project-features/*.md`), endpoint behavior
> outside the bus contract (`docs/reference/agent-usage-guide.md`).

The contract between the director and its clients: the web
client (`blueclient/`), the phone app (`blue-smart/`), the voice server
and anything new. Read this before writing a client.

In short: the **WebSocket carries only what happens from now on**. To
catch up (a conversation was just opened, or the socket dropped), ask
the **REST endpoint for a range**. Every event has an `id` built from
its UTC time, so one field orders events, deduplicates them and
expresses ranges. Every turn has a **source**; from it the server picks
**one speaker** per turn. Every turn is bound to **one conversation**:
switching conversations never stops it (§10). Each client either
follows the server-current conversation (*coupled*, the default) or
pins its own (*decoupled*, §11).

## 1. Event ids

- `id = utc_ms × 1000 + n`: `utc_ms` is the UTC time in milliseconds
  when the server emitted the event, `n` (0–999) counts events within
  that millisecond. `id // 1000` is the UTC time in ms.
- Strictly increasing, also across server restarts and when the clock
  steps back (the server then uses `last_id + 1`).
- Every WebSocket event has an `id`. Only stored kinds (§3) can be
  fetched again, so stored ids are not contiguous.

## 2. Turns, sources and who speaks

A **turn** is one prompt and everything the agent produces for it. Its
events carry `turn_id`, `source` and `source_kind`.

| `source_kind` | `source` | Started by |
|---|---|---|
| `user` | the client's `client_id` (`webclient-ab12`, `blue-smart-9f3c`) | A client: a typed prompt, a browser mic take, a phone take uploaded to the director's `/transcribe` (submitted on the phone's behalf) |
| `user` | `voice-server` | The Mac's physical button or mic |
| `user` | the caller's label | `POST /chat`, `POST /chat/stream` |
| `automation` | `task` | A dispatched agent finished (the note is the trigger) |
| `automation` | `agent` | The agent wrote something on its own, between turns — or the director announced an abnormal dispatch ending (silent finish, interrupt, failure reason) |

A user turn opens with a `user_message`; an automated turn opens with an
`event_message` (its trigger text).

### Who speaks: the server

When a turn starts the server emits `speech_assign {turn_id, target,
source, source_kind}`. `target` is a `client_id`, `voice-server` (the
Mac speaker) or `none`:

A client's **effective focus** is its pinned conversation, or the
server-current one when it is coupled (§11). A client *follows* a
conversation when its effective focus is that conversation.

1. Server muted (`speak_mute`) → `none`.
2. A client's own turn → that client, **in whatever conversation the
   turn runs** — server-current or not. It keeps the turn even if it
   disconnects (it catches up when it comes back) and when attention
   moves: the client itself stays silent while it shows another
   conversation (§7 step 6), and speaks the rest if it comes back
   while the turn is still open.
3. Mac button or mic (`voice-server`) → a connected web client that
   follows the turn's conversation, else the Mac speaker.
4. HTTP callers (`/chat`, `/chat/stream`) → `none`; they render their
   own response.
5. Automated turn → one connected web/mobile client that follows the
   turn's conversation: the one that most recently started a user turn
   *in that conversation*, then the most recently active one overall,
   then the first connected. When nobody follows it:
   `speech.automation_fallback` from `agent_config.yaml` (`none` by
   default, or `voice-server`) if the conversation is server-current,
   else `none`.

When attention moves — the server-current conversation switches, a
client changes its focus, or a speaker disconnects — open automated and
Mac-button turns whose speaker no longer follows their conversation are
re-resolved with the same rules; a new `speech_assign` goes out only
when the target actually changes. A client's own turn never moves.

### Who speaks: the client

A client speaks a reply when the server chose it (`target` is its own
`client_id`) **and** its own setting allows the turn's `source_kind`.
Every client has **"Speak automated replies"**, on by default. When it
is off the client shows automated replies without speaking them; no
other client takes over.

Of a client's own turns only the latest **started** one speaks: a
prompt still waiting in its conversation's queue (`turn_queued`, §10)
does not count. Queueing is not an interruption — the running turn's
speech plays to completion, and a turn that ran out of a queue never
preempts speech already playing; its own speech queues behind it.

### Message directives

The agent can start a reply message with a token. The director reads
the token before the message reaches the bus (`bluedirector/directives.py`).
Both tokens use the double-underscore shape, which does not occur in
normal text.

- **`__QUIET__ <body>`**: the message is for the text conversation
  only. `<body>` is emitted and stored, but no speaker ever voices it.
  It never streams: no `agent_chunk` and no `message_end`, only a
  single `agent_message` with `quiet: true`.
- **Bare `__QUIET__`**: the silent sentinel. The message is swallowed
  completely: nothing is emitted and nothing is stored. A turn whose
  only output is this sentinel stores no reply at all, not even
  `(no reply)`.
- **`__WAIT_ON__`**: the lines after the token are a YAML mapping that
  registers a wake condition. Registering it ends the turn cleanly,
  so the agent does not loop on filler tool calls while it waits. The
  message itself is quiet and kept verbatim, so the transcript shows
  the directive.

  ```
  __WAIT_ON__
  condition: plan_queue_empty
  project: blue-director
  checkout: main
  description: queue drained — report to the user
  ```

  The v1 conditions:
  - `plan_queue_empty {project, checkout?}`: the lane has no running
    dispatch and no pending entries. A lane stopped on a failure also
    fires, and the note says so.
  - `dispatch_finished {blue_id?}`: that session, or any dispatched
    session, reaches a terminal state.

  Waits are kept in memory, per conversation, until they fire or the
  server restarts. They are checked after each dispatch finishes. A
  wait satisfied by that finish, in the conversation the always-on
  dispatch note runs in, is resolved inside that note: the note ends
  with `Also resolved wait(s): <condition> ("<description>").` and no
  second turn is queued. Any other fire (a condition that already
  holds at registration, a wait in another conversation, or a finish
  whose note is not a turn because the session is being viewed)
  queues `[System note: wait fired — <description>]` as an automated
  turn in the conversation that registered it. Either way the wait is
  removed and `wait_fired` is emitted.

  Malformed YAML, an unknown condition, or an unknown queue or session
  is never ignored silently. The director queues `[System note:
  __WAIT_ON__ registration failed: <why>]`, which prompts the agent to
  fix the directive.

Speaker selection does not change. The turn still resolves a speaker,
and each speaker skips any `agent_message` that has `quiet: true`.
A turn whose only output is quiet is therefore never spoken: the same
result as `target: none`. Clients still render quiet messages, dimmed
and marked as never spoken. As a fallback for older servers, clients
also drop a raw `__QUIET__` literal.

## 3. Event kinds

Every event is `{id, type, ...}`. Conversation events also carry `ref`,
the conversation they belong to.

| Kind | Stored | Fields |
|---|---|---|
| `user_message` | yes | `turn_id`, `source`, `source_kind`, `text`, `mentions?` — the prompt's structured file mentions when it carried any (see "File mentions" below) |
| `event_message` | yes | same; the trigger of an automated turn |
| `agent_message` | yes | `turn_id`, `source`, `source_kind`, `text`, `interrupted`, `n`, `quiet?`, `lang?` — one complete reply message; a turn can have several. `n` is the message's index within the turn's reply sequence (0-based): it pairs the stored echo with the live `message_end` boundary of the same message. `quiet: true` marks a text-only message (§2 "Message directives"): render it, never speak it. `lang` — the reply's ISO 639-1 language, detected once server-side (lingua-py, `tts.language_detection`; `und` when uncertain, absent while disabled) — the TTS voice/locale for whoever speaks it |
| `turn_end` | yes | `turn_id`, `interrupted`, `error?`, `unqueued?`, `merged?`, `merged_into?`, `stt?` — stored in the turn's own conversation; `unqueued: true` closes a queued prompt that was dropped before running (no `user_message` precedes it, and the turn it waited behind is still running); `merged: true` + `merged_into: <turn_id>` closes a queued prompt that folded into another prompt's batch turn (§10) — it never starts a turn of its own; trackers treat it like `unqueued` for removal, then attach to `merged_into`. `stt` — `{engine, fallback_from?, primary_error?}` — is present only on turns born of a forwarded `/transcribe` take: which STT engine transcribed it (`stt-service`/`groq`), plus the fallback marks when the cloud engine served it |
| `tool_call`, `tool_result` | yes | tools the secretary's agent ran over REST `/tools/*` |
| `journal` | yes | `frame` — a frame of the secretary agent's journal (`{seq, ts, kind, data}`: user message, thoughts, tool calls/results, messages, the turn's terminal frame) for the detailed view; `frame.seq` is the sidecar's journal sequence, not a bus id. A `user_message` frame's `data` carries `mentions` when its turn had them — the same shape as `user_message`'s |
| `notice` | yes | `text`, `turn_id?`, `reason?`, `stt?` — e.g. a phone take with no speech (`reason: "no_transcript"`, or `"no_speech"` when the voice server's silence gate rejected it before STT); `stt` — same shape as `turn_end`'s — names the engine that judged/served a dropped take, when known |
| `merge_offer` | yes | `ref`, `blue_id`, `dispatch_id`, `agent`, `project`, `plan_path`, `checkout`, `checkout_name?` — a successful dispatch finish's inline merge-to-main offer, emitted by the secretary into the dispatch's own conversation (it is a record, not a turn: it lands regardless of the session's notify flag). Clients render a persistent chat bubble; the event `id` supplies the offer's age and `GET /agents/sessions/{ref}/merge-status` derives its live status (`pending`/`merged`/`gone`/`error`/`expired`) — never stored. `checkout` is a path; `checkout_name` is the `<project>-N`/`main` name when resolvable |
| `agent_chunk` | no | `turn_id`, `text`, `lang?` — streaming piece of the message being written; `lang` is the same server-detected ISO 639-1 reply language `agent_message` carries (emitted once per turn, on whichever chunk the detection landed) |
| `message_end` | no | `turn_id`, `n`, `text`, `source`, `source_kind`, `ref`, `lang?` — a complete agent message just ended (only backends that stream several messages per turn emit it). `lang` is the same server-detected ISO 639-1 reply language `agent_message` carries. Live-only boundary: emitted the moment the message finishes, while its stored `agent_message` echo — same `turn_id` and `n` — may lag until the next message or the turn's end. Clients may close the streaming bubble and speak `text` at once, then reconcile the later echo instead of re-rendering or re-speaking it |
| `speech_assign` | no | see §2; also `ref` — the conversation the turn is bound to — and `conversation_version` — the *active* conversation's version: for a coupled client a foreign `ref` at a newer version means a missed switch, at the client's version a background turn (§10); for a decoupled client a foreign `ref` is always just another conversation's turn (§11). `stt?` — same shape as `turn_end`'s — marks a forwarded-take turn's transcription engine |
| `turn_queued` | no | `ref`, `turn_id`, `text`, `source`, `source_kind`, `position`, `mentions?` — a prompt waits in `ref`'s queue behind a running turn (§10); it leaves the queue when its turn starts (`speech_assign` / `user_message` with that `turn_id`) — or when it folds into a batch (`turn_end` `merged`). The hello_ack `queued` snapshot carries the same fields |
| `turn_unqueued` | no | `ref`, `turn_id`, `source`, `source_kind` — a waiting prompt was taken out of `ref`'s queue (`unqueue`, §10); a `turn_end {unqueued: true}` for the same `turn_id` follows |
| `wait_registered` | no | `id`, `ref`, `condition`, plus the condition's `project`/`checkout`/`blue_id`/`description`: a `__WAIT_ON__` wake condition was registered (§2 "Message directives"). Clients may show a "waiting" indicator |
| `wait_fired` | no | `id`, `ref`, `condition`: the wait fired — either named in the always-on dispatch note or with its own system note queued in `ref` |
| `pending_verdict` | no | `verdict_id`, `verdict` (`unresolved`/`failed`), `note`, `key`, `dispatch_id`, `blue_id`, `ref`, `at` — the on-call secretary judged a dispatch finish and could not resolve it (docs/project-features/agent-orchestration.md §On-call secretary). The durable record lives in `index.json` `verdicts`; the first `web`/`mobile` hello after it replays every held verdict, deliver-once |
| `client_presence` | no | `web`, `voice`, `mobile` counts, `last_active` |
| `speak_mute` | no | `muted` |
| `conversation_changed` | no | `ref`, `title`, `backend`, `blue_id`, `agent`, `model`, `default_agent`, `default_model`, `conversation_version` — another conversation is now active, or the current (still unbound) one re-picked its agent/model (same `ref` and version) |
| `conversation_created` | no | `ref`, `title`, `agent`, `model`, `activate` — a conversation was created (`POST /conversations/new`, the `new_conversation` tool, a delete's replacement). `activate: true` is followed/preceded by the usual `conversation_changed`; `activate: false` changed nothing else. Clients refresh their lists |
| `conversation_identity` | no | `ref`, `title`, `backend`, `blue_id`, `agent`, `model` — that conversation's binding changed (agent/model re-pick, its agent session bound its `blue_id`), current or not. Clients apply it only when it names the conversation they show |
| `conversation_deleted` | no | `ref`, `current` — a conversation was deleted; `current` is the server-current one afterwards. Deleting the server-current one sends its `conversation_changed` first. A client pinned to `ref` falls back (§11) |
| `focus_refused` | no | `client_id`, `conversation`, `reason` (`unknown_conversation`) — a `hello`/`focus` named a conversation the server does not know; that client's previous focus is kept. Only the client with that `client_id` acts on it |
| `focus_directive` | no | `client_id`, `ref`, `title` — a `new_conversation`/`resume_conversation` tool call from a *decoupled* client's own turn ran isolated: the global conversation did not move, only the named client re-pins to `ref` (§11) |
| `conversation_titled` | no | `ref`, `title`, `conversation_version` — any conversation's title changed (`POST /conversations/rename`, the secretary's `rename_conversation` tool); clients patch the title in place, no switch — a foreign `ref` here is *not* a missed switch |
| `conversation_archived` | no | `ref`, `archived`, `conversation_version` — a conversation's archived flag changed (`POST /conversations/archive`, the secretary's `archive_conversation` tool); clients refilter their lists — no switch, the conversation stays resumable |
| `conversation_organized` | no | `ref`, `projects`, `tags`, `conversation_version` — a conversation's project/tag filing changed (`POST /conversations/organize`, the `organize_conversation` tool, filing passed at create); clients patch the row's chips/grouping in place — no switch |
| `music_mode` | no | `action` (`enter`/`interrupt`), `text?` — emitted by the secretary's `music_mode` tool. `enter`: Blue Smart yields the media role (call link and silent-loop session released, replies visible but silent, mic never reopens); `interrupt`: it reclaims the role and speaks `text` over the call link, which stays open for the whole conversation span — every later reply takes the same call channel until the next `enter` |
| `sms_session` | no | `action` (`end`) — emitted by the secretary's `sms_session_end` tool: the SMS client closes the mono-session (the phone holding it stops receiving replies and notifications until its next inbound SMS reopens it). Clients other than the SMS client ignore it |
| `agent_notify_changed` | no | `dispatch_id`, `blue_id`, `agent`, `project`, `notify` — the session's secretary-notification flag changed (`POST /agents/sessions/{ref}/notify`): while `notify` is false the turn-end note is recorded but no automated secretary turn runs. Agent session payloads (`GET /agents/sessions*`, the `agent_sessions` tool) carry the same `notify` field |
| `agent_finished`, `agent_interrupted` | no | `dispatch_id`, `blue_id`, `agent`, `project`, `state`, `exit_kind`, `checkout?` — a dispatched coding session ended; `exit_kind` is `turn_result`/`idle` (success), `error` or `interrupted`, `checkout` is the session's working dir when known. A successful finish also stores a `merge_offer` record in the dispatch's conversation and is mergeable via `POST /agents/sessions/{ref}/merge`; `GET /agents/sessions/{ref}/merge-status` reports the offer's live state |
| `agent_leftover_processes` | no | `dispatch_id`, `blue_id`, `agent`, `project`, `scope` (`agent`/`user`), `agent_user`, `processes[]` — the sidecar's post-turn sweep found dev-server-shaped strays (`{pid, ppid, user, start, kind, ports, cmd}` per process). Live-only: the durable record is the session journal's `leftover_processes` event, and it arrives via the reaper's deferred REST pull (the stream is already closed). Clients notify; `POST /agents/processes/kill` with the reported `{pid, start, user}` kills the exact pids after sidecar-side start-time re-verification |
| `bookmarks_changed` | no | a client's `/bookmarks` mutation landed (create, note edit, delete) — clients refetch their bookmark listings and bubble markers; a `conversation_deleted` means the same for dead-link flags |
| `config_*`, `draft_created`, `voice.*`, `agent_*`, `plan_queue_changed`, `checkout_claim_changed` | no | as named — the last two refresh the clients' queue/projects views |

`conversation_version` is an epoch of the server's current
conversation: it starts at 1 and bumps on every successful new/resume.
Clients use it to order snapshots — a snapshot naming a *different*
`ref` at an older version is stale and must not move the client back.

**Stored** means written to the conversation's history at the moment it
is emitted, with the same `id`, and returned by REST.

## 4. WebSocket `WS /events`

1. Connect (no query parameters). The server sends **`hello_ack`
   first**: a snapshot of the current state.
2. Send `hello {client, client_id, focus?}`. `client` is `web`, `mobile`,
   `voice` or `other`; `client_id` is stable for the client
   (`webclient-…`, `blue-smart-…`; a Blue Client tab keeps its id
   across a reload, two tabs have two ids). `focus: {conversation:
   <ref>|null}` is the client's restored focus (§11); omitted or `null`
   = coupled.
3. Live events follow. **Nothing is replayed** — except held
   `pending_verdict` records: a `web`/`mobile` hello drains the
   on-call verdicts the index is holding and re-emits them, once
   (`voice`/producer hellos never take them).

```json
{
  "id": 1794900000123000, "type": "hello_ack",
  "ref": "2026-11-17#001", "title": "Planning",
  "backend": "agent", "blue_id": "devin-003", "agent": "devin",
  "conversation_version": 3,
  "server_time": 1794900000123,
  "muted": false,
  "presence": {"web": 1, "voice": 1, "mobile": 1},
  "last_active": "blue-smart-9f3c",
  "open_turns": [
    {"turn_id": "e79e4389", "source": "blue-smart-9f3c",
     "source_kind": "user", "target": "blue-smart-9f3c",
     "started_id": 1794899990001000,
     "ref": "2026-11-17#001"}
  ],
  "queued": {
    "2026-11-17#001": [
      {"turn_id": "a1b2", "text": "and the other one?",
       "source": "webclient-ab12", "source_kind": "user",
       "queued_at": 1794900000100}
    ]
  }
}
```

`server_time` is the server's UTC clock in ms: `clock_offset =
server_time - client_now` turns an `id` into a client-side time.
`open_turns[].ref` is each turn's own conversation (it may be a
background one); `queued` lists the prompts waiting per conversation.

Client → server messages:

| Message | Meaning |
|---|---|
| `{type:"prompt", text, turn_id?, conversation?, mentions?}` | Start a user turn (fire and forget) in `conversation` (default: the active one) — queued when a turn runs there (§10). Its source is the client's identity. An unknown `conversation` ends the turn at once with `turn_end {error}`. `mentions` are structured file references (see "File mentions" below) |
| `{type:"system_note", text, turn_id?, conversation?}` | Producer kinds only (`sms-client`, `voice`, … — never `web`/`mobile`, never an unhello'd peer): an infrastructure event, not a user prompt. Starts a normal automated turn (`source_kind:"automation"`, `source` = the stamped producer — never claimable) in `conversation` (default: the active one), riding the same per-conversation queue as `prompt` (§10). Stored as `event_message`; an unknown `conversation` ends it with `turn_end {error}`; empty notes are ignored |
| `{type:"interrupt", conversation?}` | Stop the running turn (of the active conversation, or of `conversation`) |
| `{type:"unqueue", turn_id, conversation?}` | Drop a prompt still waiting in the queue of `conversation` (default: the active one) — `turn_unqueued` + `turn_end {interrupted, unqueued}` go out. A prompt that already started (or an unknown `turn_id`) is a silent no-op: interrupt it instead |
| `{type:"focus", conversation}` | Pin this client to `conversation` (a ref), or couple it again (`null`) — §11. An unknown ref → `focus_refused`, focus unchanged |
| `{type:"speak_mute", muted}` | Server-wide speech mute |
| `{type:"emit", event:{type,…}}` | Internal producers (the voice server's `voice.*`) |

Order matters: a client's messages must follow its `hello`. A frame
that overtakes it (written into the socket before `onOpen` fires —
WebSocket libraries quietly queue those) lands with no client identity:
the source stamps as `"ws"`, no speaker is assigned the reply. Clients
hold sends until their hello has gone out (BlueSmart queues them behind
it; BlueClient refuses while the socket isn't `OPEN`).

The director submits forwarded `/transcribe` takes as the declaring
client (`client_id`) — the intake is first-party now. A `voice` peer
may still add `on_behalf_of: <client_id>` to a `prompt` for compat
(the old voice-server intake used it); other peers cannot.

## 5. REST `GET /session`

Lightweight revalidation: the same identity fields `hello_ack` carries
(`ref`, `title`, `day`, `backend`, `blue_id`, `agent`,
`conversation_version`) plus `server_time`. A client that suspects it
missed a `conversation_changed` — a stored event or `speech_assign`
naming another `ref`, a drop, an upload — asks here which conversation
is current, instead of waiting for the next socket.

The forwarded-take response
(`POST /transcribe?forward=1` → `202`) also reports `ref` and
`conversation_version` — which conversation the take is joining — when
known. The intake's `/detect-speech` preflight rejects silence-only
takes synchronously (422, before any turn exists); speech that dies
inside STT still closes asynchronously as the usual `notice`. The silence gate runs inside the shared
STT service asynchronously: its verdict reaches the uploader as the
usual closing `notice` (`reason: "no_speech"`), while sync
`/transcribe` calls pass the gate's `speech_detected` / `speech_ms` /
`total_ms` / `segments` report through in their response.
`&conversation=<ref>` pins the take to that conversation
(its transcript joins that conversation's queue). `&prompt=<text>`
overrides the configured whisper base prompt for that take only —
per-request, nothing persisted.

Which STT engine served a take is part of its contract too: the sync
`/transcribe` response carries `engine` (`stt-service`/`groq`) plus
`fallback_from`/`primary_error` when the cloud fallback fired, and a
forwarded take's events carry the same fields as `stt` — on the turn's
`speech_assign` and its stored `turn_end` (a batch-folded take keeps
its own on the `merged` close), or on the drop `notice`.

### `GET /conversations/{ref}/identity`

The same binding fields for **any** conversation, without switching to
it (and without opening a closed one): `ref`, `title`, `day`,
`backend`, `blue_id`, `agent`, `model`, `default_agent`,
`default_model`, `active` (is it the server-current one),
`server_time`. `conversation_version` is included for shape
compatibility but is still the epoch of the **server-current**
conversation — a decoupled client must not use it to judge its own
focus. 404 for an unknown ref. Decoupled clients read it when they pin
or restore a focus.

## 6. REST `GET /conversations/{ref}/events`

`ref` is a conversation ref (URL-encode `#` as `%23`) or `current`.

| Parameter | Meaning |
|---|---|
| `after=<id>` | events with `id > after`, oldest first. `after=0` = from the beginning |
| `before=<id>` | the newest `limit` events with `id < before`, returned oldest first (scrolling up) |
| neither | the newest `limit` events (the latest page) |
| `limit=<n>` | default 200, max 1000 |
| `kinds=<k1,k2>` | only these kinds |

Response: `{ref, events: [...], has_more}`; `has_more` says whether
another page exists in the requested direction. `after` and `before`
together are an error (400).

## 7. Client algorithm

1. **Connect** the WebSocket; read `hello_ack` (state, clock offset);
   send `hello`. Buffer live events until step 3 is done.
2. If the snapshot's `ref` is not the conversation the client shows,
   switch to it (clear the view).
3. **Catch up** over REST on that `ref`:
   - opening a conversation: no range (the latest page);
   - after a drop: `after=<last id seen>`.
4. **Merge** REST events and buffered live events: deduplicate by `id`,
   sort by `id`. Then apply live events as they come.
5. **Render** stored kinds. An `agent_chunk` only extends a reply whose
   turn the client saw start live (its `user_message`, `event_message`
   or `speech_assign` came over the WebSocket, or the turn was in
   `open_turns`); other chunks are ignored, and the `agent_message`
   shows the complete text. A `message_end` under the same gate closes
   the streaming bubble at once (the stored `agent_message` for the
   same `turn_id` + `n` — or, without `n`, the same text — then only
   fills in the authoritative text: render once, speak once); a
   `turn_end` force-closes any still-open bubble.
6. **Speak** (§2):
   - live `agent_message`s of turns whose `target` is this client, when
     its setting allows the `source_kind`;
   - from a catch-up after a drop, only replies to **this client's own**
     turns that were still open when it dropped, younger than 10 minutes
     (`id // 1000` corrected by the clock offset);
   - of its own turns, only the latest **started** one speaks — a
     prompt waiting in the queue (§10) does not count, and a turn that
     ran out of a queue queues its speech behind whatever is still
     playing instead of cutting it; replies to an older own turn are
     shown, not spoken.
   Nothing else that comes from REST is spoken.
   A client shows (and speaks) only the conversation of its effective
   focus: events of any other `ref` are never rendered or spoken here,
   whoever the server assigned the turn to.
7. **`conversation_changed`**: clear the view, catch up on the new `ref`
   (coupled clients; a decoupled one only notes the new server-current
   ref, §11).
   **`conversation_titled`**: update that `ref`'s title wherever it is
   shown (current header, conversation list) — never a switch.
8. **Background turns** (§10): a `speech_assign` naming another `ref`
   at the client's own `conversation_version` (or older) belongs to a
   turn running in another conversation. Remember its `turn_id → ref`;
   its events (stored or not) are not rendered here and are not a
   missed switch. Its `turn_end` may be surfaced as a notification
   ("reply ready in …"). On switching to a conversation, turns still
   open there are adopted: shown from then on, never spoken.
9. **Stale-ref recovery** (coupled clients only — for a decoupled
   client a foreign `ref` is ordinary background traffic): any other
   stored event or `speech_assign`
   whose `ref` is not the client's current conversation means a live
   switch was missed — drop the event, mark the state stale and **revalidate
   with `GET /session`** (§5), then switch to the returned `ref` and
   catch up like in `conversation_changed`. An answer naming a
   *different* `ref` at an older `conversation_version` is itself
   stale (it raced a newer switch) — retry, bounded. `hello_ack` is
   always authoritative: after a reconnect the version can step back
   (server restart) and still applies.
10. **Reconnect** with backoff: repeat 1–4 with `after=<last id seen>`.

Events whose `ref` is not the client's current conversation are never
rendered — for a coupled client they trigger the step-9 revalidation
unless they belong to a known background turn (step 8).

## 8. Other transports

`POST /chat` (`forget: true` returns `{turn_id, speech_assign}` at once
and the turn plays out on the bus) and `POST /chat/stream` (SSE of the
reply) are kept for poor connections and small devices. Their turns go
through the same pipeline: stored, broadcast, same ids. Both accept
`conversation` to bind the turn to another conversation; they wait for
that conversation's running turn instead of joining its queue.

`POST /conversations/{ref}/prompt {text, source?, turn_id?, mentions?}` is the
REST twin of the bus `prompt` with `conversation`: it runs now or
queues, and answers `{ref, turn_id, queued, position}`.
`DELETE /conversations/{ref}/queued/{turn_id}` is the REST twin of the
bus `unqueue` (404 when the prompt is no longer waiting there).
`POST /chat`/`/chat/stream` accept the same `mentions` field.

### File mentions

A prompt may carry `mentions`: a list of structured file references
`{kind, project, path, line_start?, line_end?, label?}` — `kind:
"file"` is a checkout-relative path under a `runner.projects_paths`
project; `kind: "plan"` is a plans_dir-relative draft under the
`#plans` pseudo-project (`project` may be `"#plans"` or omitted for
plans). A `path` ending in `/` is a directory mention: it expands to
a bounded listing of the paths under it (paths only, no file bodies);
`normalize_mention` keeps exactly one trailing slash so `chat` and
`chat/` cannot collide. The secretary expands them into the turn's
prompt as a trailing `[System note: file mentions …]` block
(resolved content, bounded) — the stored user text stays clean. The
`@` head lines and the chips carry the compressed label
(`<project> <parent> <basename>`, dirs keep `/`, plans keep the
`#plans` sigil; `mention_label` in `bluedirector/mentions.py`). The
echo keeps them on
`user_message`, `turn_queued`, the hello_ack `queued` snapshot and
the journal `user_message` frame's `data`; queued prompts merged
into a batch turn union their mentions. Two REST endpoints feed the
pickers: `GET /projects/{project}/files` (checkout-relative listing,
git-aware, capped → `{files, truncated}`) and `GET
/projects/{project}/file?path=&start=&end=` (bounded content →
`{path, lines, total_lines, truncated, start?, end?}`; `agent_users`
projects answer through their sidecar's worker exec).

## 9. Storage

Each conversation is one JSONL file under `<home>/conversations-v2/`
(`sessions.dir` in the config). Stored events are its `kind: "event"`
records; the other records (`meta`, `msg`, `tool`, `memory`) are the
secretary's own memory of the conversation. The older `conversations/`
store is not read.

## 10. Several conversations at once

The active conversation is only what clients show. Turns belong to the
conversation they started in:

- **Switching never waits.** `new`/`resume` (REST, or the secretary's
  own `new_conversation`/`resume_conversation` tool mid-turn) apply at
  once and emit `conversation_changed`. A turn still running in the
  previous conversation keeps going there — its records, tool calls and
  events (`agent_message`, `turn_end`, `journal`, …) carry *its* `ref`
  — and coupled clients stop showing and speaking it (§2: a client's
  own turn keeps it as speaker, an automated one moves to a client
  still following it, else `none`). Resuming it while it runs shows it
  live again.
- **Creating without switching.** `POST /conversations/new {title?,
  agent?, model?, activate?}` — `activate` defaults to `true` (create
  and switch). `activate: false` only creates it: server-current stays,
  no `conversation_changed`, only `conversation_created`.
- **Sending elsewhere.** A prompt may name its `conversation` (bus
  `prompt`, `POST /conversations/{ref}/prompt`, `/chat`, forwarded
  takes); it runs bound to that conversation without switching to it.
- **One queue per conversation.** Turns of one conversation run one at
  a time. A bus/REST prompt for a conversation with a turn running (or
  prompts already waiting) is queued — `turn_queued` goes out — and runs
  when the conversation frees up; its `speech_assign` and
  `user_message` mark that it started. Queues follow their conversation
  across switches, are listed in `hello_ack.queued` and as `busy`/
  `queued` on `GET /conversations` rows, and persist across a server
  restart (`index.json`, key `queued`). A forwarded audio take is
  transcribed as usual; its text is what gets queued. **The whole
  waiting batch drains as one turn**: when the running turn frees the
  conversation, every queued prompt joins into a single user message —
  the texts concatenated in FIFO order with a `----------` rule between
  them — carried by the first item's `turn_id`, `source` and submitter.
  Each folded `turn_id` gets `turn_end {interrupted: false, merged:
  true, merged_into: <winning turn_id>}` the moment the batch turn is
  announced, so queue trackers resolve it at once (like `unqueued`)
  instead of waiting on a turn that will never start; prompts arriving
  while the batch turn runs form the next batch. A waiting prompt
  can be dropped (`unqueue` / `DELETE …/queued/{turn_id}`): it leaves
  the queue (persisted), `turn_unqueued` and a closing
  `turn_end {unqueued}` go out, and it never runs. Dropping races with
  the drainer on the secretary lock — once popped to run, it is no
  longer droppable.
- **Archiving** (`POST /conversations/archive {ref, archived}`) is
  visual only: the flag rides the conversation's meta records,
  `GET /conversations` filters archived rows out by default
  (`?archived=only` lists them, `?archived=all` mixes them in),
  `conversation_archived` tells clients to refilter, and nothing else
  changes — resume, dispatch and queues all keep working on an
  archived conversation.
- **Deleting** (`DELETE /conversations/{ref}`) a conversation with a
  turn running or prompts queued is refused (409) — the current one
  included. Deleting the current (idle) conversation switches first:
  the next conversation in MRU order is resumed (stale index entries
  skipped), or a new untitled one opens when none is left —
  `conversation_changed` goes out *before* the file is removed — and
  the answer's `current` (`{ref, title}`) names it, so the caller does
  not depend on the event alone. `conversation_deleted {ref, current}`
  follows every successful delete. The conversation's plans dir goes
  with it; agent sidecar sessions it was bound to are untouched, and
  dispatched tasks keep running without their plan file.
- **Tools over REST** (`POST /tools/{name}`, used by the agent CLI)
  carry no conversation: they act on the conversation whose agent turn
  is in flight when there is exactly one, else on the active one.

## 11. Per-client focus (coupled / decoupled)

The server-current conversation stays the default, control-plane
conversation: coupled clients, HTTP callers, the voice server and tools
without an explicit conversation use it, and a new client starts there.
On top of it every bus client has a nullable **pinned focus**:

- `null` (or never sent) = **coupled**: the client shows the
  server-current conversation and moves with every
  `conversation_changed` — the single-conversation behavior.
- a ref = **decoupled**: the client shows that conversation whatever
  the server-current one is. Two Blue Client windows, or the phone and
  a window, can show two conversations side by side.

Parallelism is across conversations: one conversation still runs its
turns one at a time through its queue (§10).

**Protocol.** A client announces its focus in `hello` (`focus:
{conversation}`) on every connect, and sends `{type:"focus",
conversation}` whenever it changes (`null` = couple again). The server
canonicalizes the ref; an unknown one leaves the previous focus in place
and emits `focus_refused {client_id, conversation, reason}`. Focus is in
memory only, keyed by the client's identity (`webclient-…` for web, the
`client_id` for mobile), bounded, and never persisted by the server —
the client owns it and re-announces it. The voice server sends no focus
and is always coupled.

**Tool-driven switches.** When the secretary's `new_conversation` /
`resume_conversation` tool runs mid-turn, *who asked* decides the
path: the in-flight turn's stamped `source` names the requesting
client, and its pin in the focus map decides which path it takes.

- **Coupled or non-client requester** (no pin, the voice server,
  automation, a REST/host call): the global switch happens as always —
  `conversation_changed` (and `conversation_created`) carry an
  optional `from_ref`, the conversation the tool ran in. UI and REST
  switches leave it out. A decoupled client pinned to `from_ref`
  follows: it re-pins to the event's `ref` (stays decoupled) — the
  user's current conversation moved there. Coupled clients follow the
  global switch as always.
- **Decoupled requester** (the turn's `source_kind` is `user` and its
  `source` is a client key holding a pin — pinning opts out of the
  global conversation whatever it is, the server-current one
  included): the switch is fully isolated to that client.
  `new_conversation` creates with `activate: false`;
  `resume_conversation` validates the ref only — no resume, no
  `conversation_changed`, no `from_ref`: nobody else moves or even
  reacts. A non-stored `focus_directive {client_id, ref, title}` names
  only the requesting client; on a `client_id` match it re-pins to
  `ref`, re-announces its focus and reloads the view — the same move
  as the `from_ref` follow. Every other client ignores it.

Either way the turn's reply ("done, I created it") still finishes in
the old conversation; once the client has moved, the foreign-ref
filter keeps it from being rendered or spoken — the same as a coupled
mid-turn switch. The tool result carries a `note` telling the
secretary so (on the isolated path, also that the global conversation
did not move). A requester that disconnected mid-turn misses its
directive and re-announces its old pin on reconnect — the same as a
missed follow today; a batched queue turn carries the first item's
source, so only that client follows.

**Client algorithm (decoupled).**

1. Keep `serverCurrentRef` and `pinnedFocusRef`; the shown conversation
   is `pinnedFocusRef ?? serverCurrentRef`.
2. `hello_ack` and `conversation_changed` update `serverCurrentRef`
   only; they never move the view.
3. Foreign refs are ordinary background traffic: they update busy and
   queue state and turn bookkeeping, never trigger `GET /session`
   revalidation.
4. Selecting a conversation: set the pin, send `focus` **before** any
   prompt (the socket is ordered), read
   `GET /conversations/{ref}/identity`, clear the view, load the latest
   events and adopt that conversation's open turns. Never call
   `POST /conversations/resume` for it — that moves every coupled
   client.
5. Creating: `POST /conversations/new {activate: false}`, then pin the
   returned ref.
6. Prompts, interrupts and unqueues always name the shown `ref`.
7. Views filtered to "this conversation" — the plan-drafts drawer and
   the phone's plan picker — match each `GET /agent/plans` group's
   owner `ref` to the shown `ref`; a group's `current` flag names the
   server-current conversation, so it is only a coupled-mode fallback
   for groups with no resolvable owner.
8. When the pinned conversation is deleted (`conversation_deleted`) or
   refused (`focus_refused`), stay decoupled but re-pin to the
   server-current conversation, announce it, reload the view and tell
   the user.
9. A `focus_directive` naming this client (its own tool call ran
   isolated): re-pin to `ref`, re-announce the focus and reload — the
   same move as a `from_ref` follow.

Switching decoupled → coupled sends `{type:"focus", conversation:
null, current:"<ref>"}` (`current` = the conversation on screen), then
revalidates with `GET /session`. **Leader rule:** when no other coupled
follower (a connected web/mobile client with no pin) exists — the voice
server doesn't count — the coupling client leads: the server resumes
`current` (a normal `conversation_changed`, a no-op for that client)
and the client doesn't jump. With at least one coupled follower, the
client follows server-current as before. A `hello` without focus (a
fresh connect) never leads; it just follows. Coupled → decoupled pins
the conversation already on screen (no reload) and sends it at once, so
speaker selection and reconnects use it.

**Speech.** Rules in §2: a client's own turn is spoken by it whenever it
shows that conversation (server-current or not), and an automated turn
by at most one client, preferring one that shows its conversation.
