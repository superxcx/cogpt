# cogpt-decision（可选 MCP App 决策卡插件）

面向支持 MCP Apps 的宿主（如 Antigravity）的内联交互式决策卡插件，配合 `cogpt` 的「单卡倒计时结算 / 托管推进模式」以及本地监控看板（`askgpt --ui 8765`）联动使用。

## 功能亮点
- **默认纯手动安全模式**：`present_decision_card` 默认 `timeout_sec=0, allow_timeout_settle=false, allow_unattended=false`，仅在显式开启时才显示倒计时或「全部按推荐开启托管」按钮；
- **单卡超时结算（不自动升级持续托管）**：超时只按推荐项结算当前这张卡并写入 `~/.askgpt/decisions.jsonl`，绝不自动开启后续持续托管；
- **文件级并发互斥锁**：同一张卡在网页看板投票、内联卡片提交与定时结算并发竞争时，服务端严格串行裁决，确保仅一方胜出且不产生冲突状态；
- **干净台账分层**：普通手动拍板与聊天直接回复收口不污染托管台账，仅记录超时自动结算、手动开启托管与托管期自动采纳/跳过事项。

## 依赖与构建
- Node.js 20+（推荐 22+）与 `npm`

```bash
cd plugins/cogpt-decision
npm ci        # 或 npm install
npm run build # 生成 dist/card.html
npm test      # 运行 7 项并发、互斥锁与防越权回归测试
```

或直接在仓库根目录运行一键安装（默认装到 `~/.gemini/config/plugins/cogpt-decision`）：

```bash
./install.sh --with-decision-plugin
```

> 若宿主不支持 MCP Apps 插件，`cogpt` 会自动退回宿主内置选项卡或普通文本确认，不影响核心功能使用。
