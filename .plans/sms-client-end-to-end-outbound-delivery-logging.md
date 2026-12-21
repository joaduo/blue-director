<!-- project: blue-director -->

# SMS client: end-to-end outbound delivery logging

Status: completed

## Goal

Make every outbound SMS traceable across the whole path — director reply → bus → sms-client → Android app → radio — so a missing reply can be pinpointed to the exact hop that dropped it. The user reports replies sometimes never reach the phone; today several hops fail silently.

## Current state (verified)

- `blue-sms/client/client.py` already logs some hops: `sms_out to %r` on send, `queued sms_out` when no app, `turn flush` drops for missing dest / not-in-`outbound_senders`, session open/close/handoff, `_on_ack` delivery status and `_report_delivery_failure`.
- Gaps on the client: bus events that produce no SMS are invisible; `_flush_turn` drops for empty texts / automation filtering are not logged; `_drain_pending` sends are not logged per frame; app connect/disconnect granularity is thin.
- Android side (`blue-sms/android/.../GatewayService.java`, `SmsSendManager.java`) already logs via `AppLog` (ring buffer + logcat, visible in `LogActivity`): `sms_out <id> accepted`, per-attempt send, sent result, failures — correlated by the client's outbound `id`. This side is mostly done; verify coverage and log level.

## Scope

Instrument the client so each outbound SMS leaves a trail with its `id` (the `out…` correlation id already on every `sms_out` frame):

1. **Arrival from director**: when a bus turn/message for an SMS-tracked ref completes, log the decision — turn id, resolved dest, msg count, verbosity — including the cases that produce nothing (all-quiet, automation with no `__IMPORTANT__`).
2. **Client → app**: log every `sms_out` frame handed to the socket AND every frame queued to `_pending_out`, plus each `_drain_pending` send, all carrying the outbound id, dest, and body preview.
3. **App → radio → ack**: verify the app logs receipt (`sms_out <id> accepted`), each send attempt, sent result, and failure — and that the client logs the returned `ack` status per id including retries and terminal failure (`_on_ack`, `_report_delivery_failure` already partially do this; fill gaps).
4. **Drop audit**: every silent drop gets a log line — no session/dest, sender not in `outbound_senders`, empty body, queue overflow (`PENDING_OUT_MAX`), stale/duplicate ack.

Keep it `LOG.info` for the happy path and `LOG.warning` for drops/failures, consistent with existing style. No behavior changes — logging only.

## Also worth checking

- Where the client's logs actually land in the beta deployment (jduo screen session) — if they're hard to reach, note in docs how to tail them; do NOT restructure logging infra in this plan.
- `docs/` — update the SMS client doc (`blue-sms/README.md` or `docs/reference/event-bus.md`) with the log-line inventory so future debugging knows what to grep.

## Tests

- Unit tests in `blue-sms/client/` test style: assert the new log lines fire on send/queue/drain/drop paths (caplog or mock LOG).
- `./gradlew testDevDebugUnitTest` not needed (no Android changes expected); run the blue-sms client test suite.

## Docs

- Update `blue-sms/README.md` session/outbound section with the delivery-trail log inventory.
