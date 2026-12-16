#!/bin/bash
# Sets up dev commands (adb, java, pnpm, node, homebrew) on PATH for the
# current user across zsh, bash and fish.
# Run as the target user, e.g.:  sudo -u <worker-user> bash setup-worker-dev-env.sh
set -euo pipefail

ENV_DIR="$HOME/.config/dev-env"
ENV_FILE="$ENV_DIR/env.sh"
ZSHENV_FILE="$HOME/.zshenv"
BASHRC_FILE="$HOME/.bashrc"
BASH_PROFILE_FILE="$HOME/.bash_profile"
FISH_DIR="$HOME/.config/fish/conf.d"
FISH_FILE="$FISH_DIR/dev-env.fish"

mkdir -p "$ENV_DIR" "$FISH_DIR"

# Shared POSIX env file, sourced by zshenv and bash startup files.
cat > "$ENV_FILE" <<'EOF'
# Managed by setup-worker-dev-env.sh — edit the script, not this file.
if [ -z "${__DEV_ENV_LOADED:-}" ]; then
    export __DEV_ENV_LOADED=1
    export JAVA_HOME="/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home"
    export ANDROID_HOME="$HOME/Library/Android/sdk"
    export ANDROID_SDK_ROOT="$HOME/Library/Android/sdk"
    export PATH="$JAVA_HOME/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$ANDROID_HOME/cmdline-tools/latest/bin:/opt/homebrew/bin:$PATH"
fi
EOF

write_managed_block() {
    # write_managed_block <file> <start-marker> <end-marker> <body...>
    local file="$1" start="$2" end="$3"
    shift 3
    local tmp
    tmp="$(mktemp)"
    {
        if [ -f "$file" ]; then
            awk -v s="$start" -v e="$end" '
                $0 == s { skip=1; next }
                $0 == e { skip=0; next }
                !skip { print }
            ' "$file"
        fi
        printf '%s\n' "$start" "$@" "$end"
    } > "$tmp"
    mv "$tmp" "$file"
}

write_managed_block "$ZSHENV_FILE" \
    '# >>> dev-env >>>' '# <<< dev-env <<<' \
    '[ -f "$HOME/.config/dev-env/env.sh" ] && . "$HOME/.config/dev-env/env.sh"'

# bash: profile for login shells, bashrc for interactive non-login.
for f in "$BASH_PROFILE_FILE" "$BASHRC_FILE"; do
    write_managed_block "$f" \
        '# >>> dev-env >>>' '# <<< dev-env <<<' \
        '[ -f "$HOME/.config/dev-env/env.sh" ] && . "$HOME/.config/dev-env/env.sh"'
done

cat > "$FISH_FILE" <<'EOF'
# Managed by setup-worker-dev-env.sh — edit the script, not this file.
set -gx JAVA_HOME /opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home
set -gx ANDROID_HOME $HOME/Library/Android/sdk
set -gx ANDROID_SDK_ROOT $HOME/Library/Android/sdk
fish_add_path $JAVA_HOME/bin $ANDROID_HOME/platform-tools $ANDROID_HOME/emulator $ANDROID_HOME/cmdline-tools/latest/bin /opt/homebrew/bin
EOF

# The old blue-smart block in .zshrc is now redundant (zshenv covers every
# zsh invocation, including non-interactive ones). Remove it if present.
if [ -f "$HOME/.zshrc" ] && grep -q 'blue-smart android env' "$HOME/.zshrc"; then
    awk '
        /# >>> blue-smart android env >>>/ { skip=1; next }
        /# <<< blue-smart android env <<</ { skip=0; next }
        !skip { print }
    ' "$HOME/.zshrc" > "$HOME/.zshrc.tmp" && mv "$HOME/.zshrc.tmp" "$HOME/.zshrc"
    echo "Removed the old blue-smart env block from ~/.zshrc"
fi

echo "Done. New shells will have adb, java, javac, node and pnpm on PATH."
echo "Files written:"
echo "  $ENV_FILE"
echo "  $ZSHENV_FILE"
echo "  $BASH_PROFILE_FILE"
echo "  $BASHRC_FILE"
echo "  $FISH_FILE"
