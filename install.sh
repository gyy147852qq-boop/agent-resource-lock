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

# Copy file by file, overwriting in place.  Never `cp -R src/dir dest/dir`
# onto an existing directory: that nests a second copy (scripts/scripts/...).
for file in SKILL.md README.md LICENSE; do
  if [ -f "$SRC/$file" ]; then
    cp -f "$SRC/$file" "$DEST/$file"
  fi
done
for dir in scripts references examples; do
  if [ -d "$SRC/$dir" ]; then
    mkdir -p "$DEST/$dir"
    for f in "$SRC/$dir/"*; do
      if [ -f "$f" ]; then
        cp -f "$f" "$DEST/$dir/$(basename "$f")"
      fi
    done
  fi
done
chmod +x "$DEST/scripts/reslock.py" "$DEST/scripts/reslock.sh" 2>/dev/null || true
echo "Installed agent-resource-lock skill to: $DEST"
echo "Try: python3 \"$DEST/scripts/reslock.py\" doctor"