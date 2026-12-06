#!/usr/bin/env bash
# uninstall.sh: Cleanly remove cogpt binaries and skill files (preserves ~/.askgpt/ history & config)
set -euo pipefail

BIN_DIR="$HOME/.local/bin"
SKILL_DIR="$HOME/.gemini/config/skills/cogpt"

while [ $# -gt 0 ]; do
  case "${1:-}" in
    --bin-dir) BIN_DIR="${2:?missing --bin-dir value}"; shift 2 ;;
    --skill-dir) SKILL_DIR="${2:?missing --skill-dir value}"; shift 2 ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--bin-dir DIR] [--skill-dir DIR]"
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

for f in askgpt askgpt_guard.py askgpt-ui; do
  rm -f "$BIN_DIR/$f"
done
rm -f "$SKILL_DIR/SKILL.md" "$SKILL_DIR/references/hpc-scicomp.md"
rmdir "$SKILL_DIR/references" 2>/dev/null || true
rmdir "$SKILL_DIR" 2>/dev/null || true

echo "[OK] Removed cogpt CLI from $BIN_DIR and skill from $SKILL_DIR"
echo "[INFO] Preserved user state & logs in $HOME/.askgpt/ (delete manually if no longer needed)"
