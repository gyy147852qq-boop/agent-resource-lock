#!/usr/bin/env bash
# Install the agent-resource-lock skill into a skills directory.
# Usage: ./install.sh [skills_dir]   (default: ~/.claude/skills)
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST_ROOT="${1:-$HOME/.claude/skills}"
DEST="$DEST_ROOT/agent-resource-lock"
mkdir -p "$DEST"
if [ "$SRC" -ef "$DEST" ]; then
  echo "Source and destination are the same directory, nothing to do: $DEST"
  exit 0
fi
for item in SKILL.md README.md LICENSE scripts references examples; do
  if [ -e "$SRC/$item" ]; then
    cp -R "$SRC/$item" "$DEST/"
  fi
done
chmod +x "$DEST/scripts/reslock.py" "$DEST/scripts/reslock.sh" 2>/dev/null || true
echo "Installed agent-resource-lock skill to: $DEST"
echo "Try: python3 \"$DEST/scripts/reslock.py\" doctor"