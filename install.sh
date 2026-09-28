#!/usr/bin/env bash
# Install claude-tasks into ~/.local/bin and enable the supervisor timer.
set -euo pipefail

BIN="$HOME/.local/bin"
UNITS="$HOME/.config/systemd/user"
SRC="$(cd "$(dirname "$0")" && pwd)"

command -v tmux   >/dev/null || { echo "tmux is required"; exit 1; }
command -v python3>/dev/null || { echo "python3 is required"; exit 1; }
command -v claude >/dev/null || echo "warning: 'claude' not on PATH yet"

mkdir -p "$BIN" "$UNITS"
install -m 0755 "$SRC"/bin/* "$BIN/"
install -m 0644 "$SRC"/systemd/*.service "$SRC"/systemd/*.timer "$UNITS/"

case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "note: add $BIN to your PATH" ;;
esac

if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now claude-tasks.timer
  # Runs without anyone logged in (needed on a headless box).
  command -v loginctl >/dev/null && sudo -n loginctl enable-linger "$USER" 2>/dev/null \
    || echo "note: run  sudo loginctl enable-linger $USER  so the timer runs without a login"
  systemctl --user list-timers claude-tasks.timer --no-pager | head -2
else
  echo "no systemd user session; run 'ct sync' from cron instead:"
  echo "  */2 * * * * $BIN/ct-sync"
fi

echo
echo "installed. try:  ct ls"
