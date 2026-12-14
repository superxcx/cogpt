#!/usr/bin/env bash
# uninstall.sh: Cleanly remove cogpt binaries and skill files (preserves ~/.askgpt/ history & config)
set -euo pipefail

BIN_DIR="$HOME/.local/bin"
SKILL_DIR="$HOME/.gemini/config/skills/cogpt"
PLUGIN_DIR="$HOME/.gemini/config/plugins/cogpt-decision"
REMOVE_PLUGIN=0

while [ $# -gt 0 ]; do
  case "${1:-}" in
    --bin-dir) BIN_DIR="${2:?missing --bin-dir value}"; shift 2 ;;
    --skill-dir) SKILL_DIR="${2:?missing --skill-dir value}"; shift 2 ;;
    --plugin-dir) PLUGIN_DIR="${2:?missing --plugin-dir value}"; shift 2 ;;
    --with-decision-plugin) REMOVE_PLUGIN=1; shift ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--bin-dir DIR] [--skill-dir DIR] [--with-decision-plugin] [--plugin-dir DIR]"
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

for f in askgpt askgpt_guard.py askgpt-ui; do
  rm -f "$BIN_DIR/$f"
done
rm -f "$SKILL_DIR/SKILL.md" "$SKILL_DIR/references/hpc-scicomp.md" "$SKILL_DIR/references/worktree.md"
rmdir "$SKILL_DIR/references" 2>/dev/null || true
rmdir "$SKILL_DIR" 2>/dev/null || true
SKILLS_PARENT="$(dirname "$SKILL_DIR")"
for sub in cogpt-ask cogpt-do cogpt-agentsmd; do
  rm -f "$SKILLS_PARENT/$sub/SKILL.md" "$SKILLS_PARENT/$sub/references/templates.md" 2>/dev/null || true
  rmdir "$SKILLS_PARENT/$sub/references" 2>/dev/null || true
  rmdir "$SKILLS_PARENT/$sub" 2>/dev/null || true
done

if [ "$REMOVE_PLUGIN" -eq 1 ] && [ -e "$PLUGIN_DIR" -o -L "$PLUGIN_DIR" ]; then
  if [ -L "$PLUGIN_DIR" ]; then
    rm -f "$PLUGIN_DIR"
  else
    rm -rf "$PLUGIN_DIR"
  fi
  echo "[OK] Removed cogpt-decision plugin from $PLUGIN_DIR"
fi

echo "[OK] Removed cogpt CLI from $BIN_DIR and skill from $SKILL_DIR"
echo "[INFO] Preserved user state & logs in $HOME/.askgpt/ (delete manually if no longer needed)"
