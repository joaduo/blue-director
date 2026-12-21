<!-- project: blue-director -->

# BlueSmart: stop must not wipe the SMS draft; hands-free record button stops into the field

**Status: done** — `resolveTakeEnd` reordered (composer wins; `handsFree` dropped from the rule), media-key takes no longer preset `sendOnTakeEnd`, `takeSendsOnFinish` mirrors the new rule; unit tests + 31 instrumented tests pass.

# BlueSmart SMS/hands-free take-end fixes

## Goal

Two take-end behavior fixes in the SMS composer (`blue-smart/`):

1. **SMS mode, dictating, press stop → the input field must not lose the user's text.** Today stopping a take can clear or ship the whole draft. Reproduce on device first, then fix so a stop always preserves the user's own draft text.
2. **Hands-free mode with the text field open → the record button acts as stop, not send.** When the composer is visible, ending a take should land the text in the field for review; auto-send stays only for the eyes-free path (field closed).

## Current mechanics (verified in code)

- `ui/sms/SmsViewModel.kt` — `toggleRecording()` (mic button: stop = `sttHub.stop()` when listening), `send()` (mid-take send sets `sendOnTakeEnd` then stops), `cancelTake()` (X: removes the take span), `sendNow()` (clears the whole draft unless `keepDraft`).
- `ui/sms/SmsTakeSession.kt::resolveTakeEnd(handsFree, sendOnTakeEnd, composerVisible)` — the take-end rule:
  - `sendOnTakeEnd && composerVisible` → `SEND_DRAFT` (merge + ship whole draft, field clears)
  - `handsFree || sendOnTakeEnd || !composerVisible` → `SEND_TAKE` (send take text only, `keepDraft=true`)
  - else → `INSERT` (land in field)
- `TakeEnd.SEND_DRAFT`/`SEND_TAKE`/`INSERT` handling lives in `SmsViewModel.startTake`'s `sttJob` (~lines 400-431); `TakeSpan` (`ui/sms/TakeSpan.kt`) owns the take's footprint inside the draft — frozen on user edits, removed on cancel.
- Hands-free record button UI: `ui/blue/handsfree/HandsFreeControls.kt` (`HandsFreeRecordButton`, tips "Record a take / Interrupt and record"); SMS screen wiring in `ui/sms/SmsChatScreen.kt` + `SmsSections.kt`.

## Desired behavior

- **Stop never destroys draft text.** Whatever "stop" the user hits (mic toggle, media key, notification stop), the take ends and the field keeps: user's typed text + the take's final text landed at the cursor (INSERT semantics). Only an explicit send ships anything.
- **Hands-free + field open = review-then-send.** With `composerVisible`, a finished take INSERTs into the draft even when `handsFree` is on; the user reviews and taps send. `SEND_TAKE` remains for `!composerVisible` (true eyes-free). `SEND_DRAFT` stays reserved for the explicit dictate-&-send gesture (`sendOnTakeEnd` set by pressing send mid-take).
- Likely core change: reorder/adjust `resolveTakeEnd` so `composerVisible` wins over `handsFree` (e.g. `sendOnTakeEnd && composerVisible → SEND_DRAFT`; `composerVisible → INSERT`; `handsFree || sendOnTakeEnd || !composerVisible → SEND_TAKE`), plus audit every path that can reach `sendNow` without `keepDraft` or clear `draft` — confirm none fires on a plain stop.
- Check the media-key/notification stop routes too (`RecordingMediaService`, `MediaActionRouter`, `hub.markDirectTakeCancelled`) — a stop arriving there must resolve to the same INSERT-when-visible rule, not a send or a draft wipe.

## Edge cases to cover

- Take with empty final text after stop (silence) — span removed, draft untouched.
- Frozen span (user edited mid-take) — final text dropped, user text kept.
- `sendOnTakeEnd` consumed correctly on every outcome (already handled ~line 390).
- Draft cleared only on a real send.

## Tests

- Unit: `TakeEndTest.kt` / `TakeSpanTest.kt` style — extend `resolveTakeEnd` cases for handsFree×composerVisible×sendOnTakeEnd matrix.
- `./gradlew testDevDebugUnitTest` must pass; UI/service changes also run `blue-smart/scripts/e2e_android.sh --fast` on the emulator per AGENTS.md §13.
- Deploy to the user's phone only via `blue-smart/scripts/deploy_remote.sh` (dev variant) — never stable.

## Docs

- `docs/project-features/` BlueSmart section if take-end semantics are documented; update any user-facing description of hands-free "tap again to send" behavior (the record button's Tip strings in `HandsFreeControls.kt` will need new wording for the field-open case).
