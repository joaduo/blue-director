<!-- project: blue-director -->

# Refresh Blue Director README

# Refresh Blue Director README

Update `README.md` so it reflects what the project is now.

## Changes

- Rename "secretary server" to "director server" throughout (intro, diagram, prose, quickstart comments). The server's product name is Blue Director; "secretary" survives only where it names the agent persona/home, not the server.
- De-emphasize the voice server: it is no longer a headline feature. Lead with the director server (conversation, plans, dispatch, agent sessions); mention voice/STT as one input path, not the opening pitch. Trim the model-download/mic-permission details or move them lower.
- Remove `blue-hud` from the client list in the intro diagram and from "Where things live" (the removal plan deletes the app; this plan makes the README consistent regardless of ordering).
- Keep the rest of the structure: Requirements, Quickstart, Where things live, Documentation.

## Notes

- Runs after the blue-hud removal plan; if that lands first, the blue-hud edits here become no-ops.
- Documentation impact: README only — no `docs/` changes needed unless a subsystem description changes.
