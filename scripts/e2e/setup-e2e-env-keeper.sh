#!/usr/bin/env bash
# Provision the dev_e2e env in PortKeeper — run as the registry
# owner (the keeper's registry.yaml stays theirs; the secretary
# user never touches it).
#
# What it does:
#   1. Extends the secretary's existing scoped minter key
#      (identity blue-secretary/dev/launcher, already sitting in
#      ~/.config/port-keeper/port_keeper.yaml's master_key:) with a
#      mint grant for blue-secretary/dev_e2e/* — same key, new scope.
#   2. Creates the e2e client user for dev_e2e
#      (vault key dev_e2e/e2e, scoped to the env's services).
#      Re-type the same password used for dev/e2e — the wire
#      credential is the same H1, so
#      ~/.config/blue-secretary/e2e-auth.json keeps working as-is.
#   3. Seeds the service grants for dev_e2e — the same pairs
#      run_blue_director.sh seed_grants writes for a fixed env. The
#      launcher seeds them into the *caller's* registry, which only
#      the daemon honours when caller == registry owner; a
#      multi-user (host-multi) install must therefore seed them here,
#      once.
#
# Usage:
#   scripts/e2e/setup-e2e-env-keeper.sh                 # uses `port-keeper` on PATH
#   PORT_KEEPER_REPO=<pk-repo> scripts/e2e/setup-e2e-env-keeper.sh   # uv run fallback
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

if command -v port-keeper >/dev/null 2>&1; then
    PK=(port-keeper)
else
    PK_REPO="${PORT_KEEPER_REPO:-$ROOT/port-keeper}"
    PK=(uv run --project "$PK_REPO" port-keeper)
fi
echo "using: ${PK[*]}"

GROUP=blue-secretary
NEW_ENV=dev_e2e
MINTER_ID="$GROUP/dev/launcher"

# 1 — same minter key, one more scope (idempotent).
"${PK[@]}" minter "$MINTER_ID" "$GROUP/$NEW_ENV/*"

# 2 — e2e client user for the new env. H1 binds the bare username
#    (client presents `e2e`); the env/ prefix is vault namespacing.
#    Skipped when the client already exists.
if "${PK[@]}" client list | grep -q "^$NEW_ENV/e2e "; then
    echo "client $NEW_ENV/e2e already provisioned — skipping" >&2
else
    echo -n "password for e2e client on $NEW_ENV (same as dev's to reuse the auth file): " >&2
    read -rs PASS; echo >&2
    printf '%s' "$PASS" | "${PK[@]}" client hash e2e \
        | "${PK[@]}" client set "$NEW_ENV/e2e" "$GROUP/$NEW_ENV/*"
fi

# 3 — service grants (idempotent; mirrors run_blue_director.sh
#    seed_grants pairs, sidecar identity env = the env itself).
for pair in \
    "$GROUP/$NEW_ENV/voice-server $GROUP/$NEW_ENV/blue-director" \
    "$GROUP/$NEW_ENV/voice-server $GROUP/shared/stt-server" \
    "$GROUP/$NEW_ENV/blue-director $GROUP/shared/stt-server" \
    "$GROUP/$NEW_ENV/blue-director $GROUP/$NEW_ENV/blue-agent" \
    "$GROUP/$NEW_ENV/blue-director $GROUP/$NEW_ENV/blue-agent-secretary" \
    "$GROUP/$NEW_ENV/voice-server $GROUP/shared/voice-server:*" \
    "$GROUP/$NEW_ENV/blue-director $GROUP/shared/blue-director:*" \
    "$GROUP/$NEW_ENV/blue-agent $GROUP/shared/blue-agent:*" \
    "$GROUP/$NEW_ENV/blue-agent-secretary $GROUP/shared/blue-agent:*"
do
    "${PK[@]}" grant $pair
done

# The env's secrets UI brokers writes through the director — on the
# env's own roles only (mirrors seed_grants' write grant).
"${PK[@]}" grant "$GROUP/$NEW_ENV/blue-director" "$GROUP/$NEW_ENV/*:*" \
    -a create -a update -a delete

echo "done — dev_e2e minter scope + e2e client + service grants provisioned" >&2
