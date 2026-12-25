---
name: "no-personal-data"
description: "Always-on dispatch rule — apply on every turn: this repo is public, never commit real personal data (phone numbers, tailnet names, IPs, usernames, home paths, emails, device names); use generic placeholders and grep the diff before committing"
---

# No personal data in the repo

This repo is public. Never commit real personal data — use generic
placeholders everywhere: code, comments, docs, tests, fixtures, plans.

- **Phone numbers**: no real numbers anywhere, including binary-looking
  fixtures such as BCD-encoded SMS PDU hex blobs. Regenerate fixtures
  programmatically with synthetic numbers — never hand-edit hex and
  never reuse a captured PDU verbatim.
- **Network identity**: no real Tailscale tailnet names, MagicDNS
  hostnames, or tailnet/LAN IPs. Use placeholders (`x.ts.net` style,
  `100.64.0.1`-style CGNAT addresses) or make the value configurable.
- **Usernames and paths**: no real OS account names or home paths
  (`/Users/<real-name>`, `/home/<real-name>`) in code, comments, docs,
  or tests. Use the generic conventions already present in the test
  suite (`/Users/me`, `/Users/user`, `worker`).
- **Emails and handles**: no personal email addresses or GitHub handles
  in tracked files. Use project identities
  (`Blue Director <secretary@blue.local>`).
- **Device context**: do not name the user's real devices — phone
  models tied to captures, car/head units, personal network names — in
  comments, docs, plans, or fixtures. Describe them generically
  ("a MediaTek-based stack", "the head unit").
- Before committing, grep the diff for these patterns and scrub
  anything personal in the same commit — do not leave cleanup for a
  later pass.
