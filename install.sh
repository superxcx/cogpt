#!/usr/bin/env bash
# install.sh: One-click installer for cogpt on Linux / WSL2
# Usage:
#   ./install.sh                              # Interactive first-time model setup + symlink CLI & skill
#   ./install.sh --copy                       # Copy files instead of symlinking
#   ./install.sh --preset recommended         # Non-interactive: write recommended 3-model split config
#   ./install.sh --preset codex-default       # Non-interactive: use Codex CLI default model ("")
#   ./install.sh --skill-dir <DIR>            # Install SKILL.md + references into a custom skill directory
#   ./install.sh --bin-dir <DIR>              # Install CLI scripts into a custom bin directory
#   ./install.sh --with-decision-plugin       # Also install & build optional cogpt-decision MCP App plugin (needs Node 20+)
#   ./install.sh --plugin-dir <DIR>           # Custom target directory for cogpt-decision plugin
#   ./install.sh --no-config                  # Skip creating ~/.askgpt/config.json
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
SKILL_DIR="$HOME/.gemini/config/skills/cogpt"
PLUGIN_DIR="$HOME/.gemini/config/plugins/cogpt-decision"
CONFIG_FILE="$HOME/.askgpt/config.json"
MODE="symlink"
INIT_CONFIG=1
WITH_PLUGIN=0
PRESET=""

while [ $# -gt 0 ]; do
  case "${1:-}" in
    --copy) MODE="copy"; shift ;;
    --symlink) MODE="symlink"; shift ;;
    --bin-dir) BIN_DIR="${2:?missing --bin-dir value}"; shift 2 ;;
    --skill-dir) SKILL_DIR="${2:?missing --skill-dir value}"; shift 2 ;;
    --plugin-dir) PLUGIN_DIR="${2:?missing --plugin-dir value}"; shift 2 ;;
    --with-decision-plugin) WITH_PLUGIN=1; shift ;;
    --config-file) CONFIG_FILE="${2:?missing --config-file value}"; shift 2 ;;
    --preset) PRESET="${2:?missing --preset value (recommended|codex-default)}"; shift 2 ;;
    --no-config) INIT_CONFIG=0; shift ;;
    -h|--help)
      sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$BIN_DIR" "$SKILL_DIR/references" "$(dirname "$CONFIG_FILE")"

install_item() {
  local src="$1" dst="$2"
  if [ "$MODE" = "copy" ]; then
    cp -f "$src" "$dst"
  else
    ln -sfn "$src" "$dst"
  fi
}

write_model_config() {
  local coder="$1" reviewer="$2" relay="$3"
  python3 - "$REPO_DIR/config.example.json" "$CONFIG_FILE" "$coder" "$reviewer" "$relay" <<'PY'
import json, sys
from pathlib import Path
src, dst, coder, reviewer, relay = sys.argv[1:6]
cfg = json.loads(Path(src).read_text(encoding="utf-8"))
cfg["models"] = {"coder": coder.strip(), "reviewer": reviewer.strip(), "relay": relay.strip()}
Path(dst).write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
}

setup_models_first_time() {
  if [ "$INIT_CONFIG" -eq 0 ]; then
    echo "[SKIP] 已跳过模型配置初始化 (--no-config)"
    return 0
  fi
  if [ -f "$CONFIG_FILE" ] && [ -z "$PRESET" ]; then
    echo "[KEEP] 保留已有模型配置: $CONFIG_FILE"
    return 0
  fi

  local choice=""
  if [ "$PRESET" = "recommended" ]; then
    choice="1"
  elif [ "$PRESET" = "codex-default" ]; then
    choice="2"
  elif [ -n "$PRESET" ]; then
    echo "错误: 不支持的 --preset 值 '$PRESET'（可选: recommended / codex-default）" >&2
    exit 2
  elif [ -t 0 ]; then
    echo
    echo "=== 首次安装：配置 cogpt 三角色模型（可随时修改 $CONFIG_FILE） ==="
    echo "  1) 推荐三模型分流预设（默认）:"
    echo "     - Coder    (核心编码 / 架构方案 / 独立终审): gpt-6.3-astra"
    echo "     - Reviewer (只读摸底 / 全部脚本 / 独立测试 / 报告草案，默认 Fast): gpt-6.2-sol"
    echo "     - Relay    (超算异常与归档接力):           gpt-6-luna"
    echo "  2) 全部沿用本机 Codex CLI 默认模型（~/.codex/config.toml，不指定 -m）"
    echo "  3) 手动输入自定义模型名（某项留空则沿用 Codex 默认模型）"
    printf '请选择模型方案 [1/2/3]（直接回车选 1）: '
    read -r choice || choice="1"
    [ -n "$choice" ] || choice="1"
  else
    choice="1"
  fi

  case "$choice" in
    1)
      write_model_config "gpt-6.3-astra" "gpt-6.2-sol" "gpt-6-luna"
      echo "[INIT] 已写入推荐三模型分流配置 -> $CONFIG_FILE (gpt-6.3-astra / gpt-6.2-sol / gpt-6-luna)" ;;
    2)
      write_model_config "" "" ""
      echo "[INIT] 已配置为沿用 Codex CLI 默认模型 -> $CONFIG_FILE" ;;
    3)
      local c_m="" r_m="" l_m=""
      printf '  Coder    编码模型名 [默认 gpt-6.3-astra，输入 none 留空]: '
      read -r c_m || true
      printf '  Reviewer 审测模型名 [默认 gpt-6.2-sol，输入 none 留空]: '
      read -r r_m || true
      printf '  Relay    接力模型名 [默认 gpt-6-luna，输入 none 留空]: '
      read -r l_m || true
      [ -z "$c_m" ] && c_m="gpt-6.3-astra"; [ "$c_m" = "none" ] && c_m=""
      [ -z "$r_m" ] && r_m="gpt-6.2-sol";   [ "$r_m" = "none" ] && r_m=""
      [ -z "$l_m" ] && l_m="gpt-6-luna";    [ "$l_m" = "none" ] && l_m=""
      write_model_config "$c_m" "$r_m" "$l_m"
      echo "[INIT] 已写入自定义模型配置 -> $CONFIG_FILE (Coder=${c_m:-<default>} / Reviewer=${r_m:-<default>} / Relay=${l_m:-<default>})" ;;
    *)
      echo "[WARN] 未识别选项 '$choice'，回退写入推荐预设（选项 1）"
      write_model_config "gpt-6.3-astra" "gpt-6.2-sol" "gpt-6-luna" ;;
  esac
}

chmod +x "$REPO_DIR/bin/askgpt" "$REPO_DIR/bin/askgpt_guard.py" "$REPO_DIR/bin/askgpt-ui"
for f in askgpt askgpt_guard.py askgpt-ui; do
  install_item "$REPO_DIR/bin/$f" "$BIN_DIR/$f"
done

install_item "$REPO_DIR/skill/SKILL.md" "$SKILL_DIR/SKILL.md"
install_item "$REPO_DIR/skill/references/hpc-scicomp.md" "$SKILL_DIR/references/hpc-scicomp.md"
[ -f "$REPO_DIR/skill/references/worktree.md" ] && install_item "$REPO_DIR/skill/references/worktree.md" "$SKILL_DIR/references/worktree.md"

SKILLS_PARENT="$(dirname "$SKILL_DIR")"
for sub in cogpt-ask cogpt-do cogpt-agentsmd; do
  if [ -f "$REPO_DIR/skills/$sub/SKILL.md" ]; then
    mkdir -p "$SKILLS_PARENT/$sub"
    install_item "$REPO_DIR/skills/$sub/SKILL.md" "$SKILLS_PARENT/$sub/SKILL.md"
    if [ -d "$REPO_DIR/skills/$sub/references" ]; then
      mkdir -p "$SKILLS_PARENT/$sub/references"
      for rf in "$REPO_DIR/skills/$sub/references/"*; do
        [ -f "$rf" ] && install_item "$rf" "$SKILLS_PARENT/$sub/references/$(basename "$rf")"
      done
    fi
  fi
done

setup_models_first_time

install_decision_plugin() {
  local src="$REPO_DIR/plugins/cogpt-decision"
  if [ ! -d "$src" ]; then
    echo "[ERROR] 仓库内未找到 plugins/cogpt-decision" >&2
    exit 1
  fi
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    echo "[ERROR] 安装 cogpt-decision 插件需要 Node.js 20+ 与 npm，当前未检测到 node/npm。" >&2
    exit 1
  fi
  mkdir -p "$(dirname "$PLUGIN_DIR")"
  chmod +x "$src/bin/decision-server"
  if [ "$MODE" = "copy" ] || { [ -d "$PLUGIN_DIR" ] && [ ! -L "$PLUGIN_DIR" ]; }; then
    mkdir -p "$PLUGIN_DIR/bin" "$PLUGIN_DIR/src"
    cp -f "$src/plugin.json" "$src/mcp_config.json" "$src/package.json" "$src/package-lock.json" "$src/build.mjs" "$src/test.mjs" "$PLUGIN_DIR/"
    cp -f "$src/bin/decision-server" "$PLUGIN_DIR/bin/decision-server"
    cp -f "$src/src/server.mjs" "$src/src/ui.js" "$PLUGIN_DIR/src/"
    chmod +x "$PLUGIN_DIR/bin/decision-server"
    (cd "$PLUGIN_DIR" && (npm ci --no-audit --no-fund || npm install --no-audit --no-fund) && npm run build)
  else
    (cd "$src" && (npm ci --no-audit --no-fund || npm install --no-audit --no-fund) && npm run build)
    ln -sfn "$src" "$PLUGIN_DIR"
  fi
  echo "[OK] Installed cogpt-decision MCP App plugin -> $PLUGIN_DIR"
}

if [ "$WITH_PLUGIN" -eq 1 ]; then
  install_decision_plugin
fi

echo "[OK] Installed cogpt CLI -> $BIN_DIR (mode=$MODE)"
echo "[OK] Installed cogpt skill -> $SKILL_DIR"
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo "[NOTE] Add $BIN_DIR to your PATH (e.g. export PATH=\"$BIN_DIR:\$PATH\" in ~/.bashrc)"
fi

echo
"$BIN_DIR/askgpt" --doctor || true
