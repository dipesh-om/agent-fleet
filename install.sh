#!/usr/bin/env bash
# Install agent-fleet under $PREFIX (default ~/.local) and its skills under
# $SKILLS_DIR (default ~/.claude/skills). Starts nothing: run `fleet setup` next.
set -euo pipefail

PREFIX="${PREFIX:-$HOME/.local}"
SKILLS_DIR="${SKILLS_DIR:-$HOME/.claude/skills}"
SRC="$(cd "$(dirname "$0")" && pwd)"

command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }

BIN="$PREFIX/bin"
LIB="$PREFIX/lib/agent-fleet"
SHARE="$PREFIX/share/agent-fleet"

mkdir -p "$BIN" "$LIB" "$SHARE"
install -m 0755 "$SRC"/bin/* "$BIN/"

rm -rf "$LIB/fleetlib"
cp -R "$SRC/lib/fleetlib" "$LIB/fleetlib"
find "$LIB/fleetlib" -name __pycache__ -type d -prune -exec rm -rf {} +

for d in systemd launchd templates skills; do
  if [ -d "$SRC/$d" ]; then
    rm -rf "${SHARE:?}/$d"
    cp -R "$SRC/$d" "$SHARE/$d"
  fi
done

if [ -d "$SRC/share/pool" ]; then
  rm -rf "${SHARE:?}/pool"
  cp -R "$SRC/share/pool" "$SHARE/pool"
fi

if [ -d "$SRC/skills" ]; then
  mkdir -p "$SKILLS_DIR"
  for s in "$SRC"/skills/*/; do
    rm -rf "${SKILLS_DIR:?}/$(basename "$s")"
    cp -R "$s" "$SKILLS_DIR/$(basename "$s")"
  done
fi

case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "note: add $BIN to your PATH" ;;
esac

echo "installed to $PREFIX"
echo "next: fleet setup"
