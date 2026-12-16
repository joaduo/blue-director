# echo-acp

Deterministic ACP (Agent Client Protocol) agent for tests. It speaks
the subset of ACP that `devin-acp`'s `DevinSession` calls — initialize,
authenticate, session/new, session/load, session/prompt, session/cancel —
so `blue-agent`'s broker can run a secretary conversation against it
end-to-end through the real journal pipeline with zero external
credentials.

## Reply resolution

For a prompt `text`:

1. `!sleep N <text>` — sleep `N` seconds (capped at 30, cancellable),
   then reply with `<text>` (the whole prompt when the remainder is
   empty).
2. `!fail <text>` — the `session/prompt` call returns a JSON-RPC error
   (a journal `error` frame; faults are injectable).
3. `!reply <text>` — reply with `<text>` verbatim.
4. Script file — `ECHO_ACP_SCRIPT` points at a JSON document
   `{"map": {"<prompt>": "<reply>"}, "queue": ["<reply>", ...]}`.
   Exact-match map entries win, then the queue drains one reply per
   prompt. Re-read whenever the file's mtime changes; unmatched
   prompts fall through.
5. Verbatim echo of the prompt text.

Replies stream as `session/update` `agent_message_chunk` notifications
(in ~40-char chunks, so streaming/delta plumbing is exercised) followed
by `{stopReason, usage}`.
