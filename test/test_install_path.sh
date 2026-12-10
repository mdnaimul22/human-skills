#!/usr/bin/env sh
set -eu

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
INSTALL="$REPO_DIR/scripts/install.sh"

if [ "$(id -u)" -eq 0 ]; then
    echo "SKIP: run this test as a non-root user so DEST_DIR resolves to ~/.local/bin."
    exit 0
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

run_install() {
    env -i HOME="$1" SHELL="$2" PATH="$3" TERM=dumb sh "$INSTALL" >"$TMP/out" 2>&1
}

fail() {
    echo "❌ $1" >&2
    cat "$TMP/out" >&2
    exit 1
}

mkdir -p "$TMP/fresh"
run_install "$TMP/fresh" /bin/bash "/usr/bin:/bin"
[ -f "$TMP/fresh/.bashrc" ] || fail "fresh HOME did not create .bashrc"
grep -Fq "export PATH=" "$TMP/fresh/.bashrc" || fail ".bashrc has no PATH export"
grep -Fq "source" "$TMP/out" || fail "no reload guidance for fresh HOME"

run_install "$TMP/fresh" /bin/bash "/usr/bin:/bin"
[ "$(grep -Fc "$TMP/fresh/.local/bin" "$TMP/fresh/.bashrc")" -eq 1 ] || fail "rerun added a duplicate PATH entry"
grep -Fq "Shell Profile Updated" "$TMP/out" && fail "rerun printed a false profile-updated message"

run_install "$TMP/fresh" /bin/bash "$TMP/fresh/.local/bin:/usr/bin:/bin"
grep -Fq "not yet in your current shell PATH" "$TMP/out" && fail "warned although DEST_DIR is already in PATH"

mkdir -p "$TMP/zsh"
run_install "$TMP/zsh" /bin/zsh "/usr/bin:/bin"
[ -f "$TMP/zsh/.zshrc" ] || fail "zsh HOME did not create .zshrc"
[ -f "$TMP/zsh/.bashrc" ] && fail "zsh HOME created an unrelated .bashrc"

echo "✅ install.sh PATH/RC tests passed."
