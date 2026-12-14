# cogpt

**面向 Linux / WSL2 的多角色 AI 团队协作 Skill（主 Agent 轻量总指挥 + 本地 Codex CLI 后端自动调度、防失控守卫与实时监控中心）。**

核心零外部 Python 依赖 · 核心零常驻进程（可选配 `cogpt-decision` 内联决策卡 MCP App 插件） · 直连官方本地 `codex` CLI · 不碰凭证 · 专为复杂软件工程与科研/超算（Slurm）迭代设计。

---

## 工作原理：你只管对话，`askgpt` 在后台干活

```text
用户（自然语言对话：“用 cogpt ……”）
        │
        ▼
主 Agent（加载 skill/SKILL.md，充当轻量总指挥 Coordinator）
  • 负责理需求、冻结验收判据、跟你拍板、做 0-Token 审计与最终交付
  • 日常你几乎不需要手动敲任何 CLI 命令
        │  自动调用底层后端 `askgpt`
        ▼
┌──────────────────────────────────────────────────────────┐
│  askgpt（底层调度后端）+ askgpt_guard.py（守卫与 0-Token 审计） │
├──────────────┬───────────────────────┬───────────────────┤
│    Coder     │       Reviewer        │       Relay       │
│ 编码/管道/冒烟│ 摸底/独立测试/只读终审 │ 超算长等待接力归档 │
└──────────────┴───────────────────────┴───────────────────┘
        │
        ▼
本地实时监控中心（askgpt --ui 8765，仅监听 127.0.0.1）
```

> **定位说明**：`askgpt` 是 `cogpt` 的底层执行后端。实际使用时你只需直接跟主 Agent 对话触发 `cogpt`，主 Agent 会自动按流程调用 `askgpt` 分派任务、审计日志与验收；使用者平时唯一会手动用到的命令通常只有 `askgpt --doctor`（装完体检）和 `askgpt --ui 8765`（打开网页监控看板）。

---

## 核心特性

- **三模型清晰分工 + Reviewer 默认 Fast + 写测分离**：Coder（默认 `gpt-6.3-astra`）负责核心业务源码（小改 `low` / 推导 `medium` / 核心 `high`）、架构方案与**独立严格只读终审（`--review`/`--recheck`，默认 `medium`）**；Reviewer（默认 `gpt-6.2-sol`，自动开启 Fast `service_tier="priority"`）负责只读摸底、**全部脚本编写（`--sol`，常规 `low` / 复杂比较器与 `report` 草案 `high`，不用 `medium`）**与独立测试；Relay（`gpt-6-luna`，默认 `medium`）作为超算异常/缺字段归档兜底。
- **0-Token 受控实验门禁（`--experiment`）与防多文件翻读双门禁**：支持 `askgpt --experiment <proj> <check|bundle|submit|status|watch|collect|wait-and-collect|cancel>` 统一受控实验入口并入审计账；`--coder --explore` 新增**启动前 0-Token 拦截**（提示词含 ≥3 份报告/日志/结案/证据/CSV 路径或通配符批量读即返回退出码 `42`，可用 `--allow-reports` 仅跳过前置检查）+ **运行期硬熔断**（≥35 条命令 / ≥256 KiB 累计输出 / ≥20 条且重复循环自动强杀）。
- **四合一轻量技能套件**：除完整流程 `cogpt`（`skill/SKILL.md`）外，内置 `cogpt-ask`（跨模型只读会诊）、`cogpt-do`（点名模型直派执行）与 `cogpt-agentsmd`（项目级 `AGENTS.md` + `doc/ops/` 多站点工程文档整理），随 `install.sh` 一键安装。
- **0-Token 确定性日志审计**：后台每次执行完自动/按需用确定性脚本扫描真实执行的 Shell/SSH 命令（自动剥离 heredoc 正文、拆解 `ssh` 远端命令），汇总 SSH 主机、Slurm JobID、非零退出码与高危越界操作，**不以模型口头自述“无越界”代替独立审计**。
- **防误杀自动熔断守卫**：启动前拦截超限 `--resume`（同会话 `≤2` 次、`≥60 轮` 或 `≥120K` 自动要求开新会话），运行中监控真实超算算例/轮询、终端输出预算与上下文/轮次试行上限（退出码 `42` 规范回报）；命令级解析避免把 `cat srun.log`、`rg 'mpirun'`、写 `jobctl.py` 误判为跑算例。
- **临时会话模式（`--ephemeral`）**：摸底、测试、终审、接力等一次性后台任务默认不落盘，不污染 Codex 桌面端侧边栏；Coder 编码任务默认持久化以保留 `--resume` 与上下文追踪。
- **官方周额度直读 + 本地实时看板**：通过本机官方 `codex app-server --stdio` 读取周额度（0 Token、不碰凭证），在 `http://127.0.0.1:8765` 实时展示多会话进度、去重净耗 Token、命令流中文摘要、**每条告警后续实际实施的解决方法**，以及可直接在网页端拍板/取消倒计时的待决卡片与全展开会话决策台账。
- **可选「托管推进模式」与内联倒计时决策卡插件（`plugins/cogpt-decision/`）**：默认先拍板再开工；用户按需口头触发托管或在决策卡点选开启后，常规可逆项自动按推荐推进并记入台账，无法代决项与安全红线永不自动放行并留到最终总结集中拍板（收尾未决手工项自动贴底重弹 1 张纯手动汇总卡，省去往回翻找）；单卡倒计时超时仅结算当前卡，绝不自动开启持续托管。未安装插件时自动退回宿主内置选项卡或文本确认。

---

## 实时监控看板预览

### 1. 多会话总览（官方周额度直读 + 实时活跃任务 + 去重 Token）
![cogpt 多会话实时监控总览](./docs/dashboard-overview.png)

### 2. 单会话详情（四阶段流水线 + 实时命令流 + 预警/熔断最终实施方案表）
![cogpt 单会话详情与告警表](./docs/dashboard-detail.png)

### 3. 熔断拦截详情弹窗（自动追踪真实后续落地动作与一键跳日志）
![cogpt 熔断拦截详情弹窗](./docs/dashboard-alert-modal.png)

---

## 快速开始（Linux / WSL2）

### 1. 环境要求
- **操作系统**：Linux 或 Windows WSL2（v1.0 目标平台，需 `bash`、`flock`、`sha256sum`、`realpath`、`git`、`ssh`）
- **Python**：3.11+（零第三方依赖）
- **Codex CLI**：已安装并完成 `codex login`

### 2. 一键安装、交互选模型与体检
```bash
git clone https://github.com/superxcx/cogpt.git
cd cogpt
./install.sh
```
`install.sh` 首次安装时会交互式提示你选择三角色模型配置（随后写入 `~/.askgpt/config.json`，后续重装不会覆盖你的已有配置）；如果你未通过脚本初始化配置，**首次在对话中触发 `cogpt` 时，主 Agent 也会优先通过弹出交互选项卡（`ask_question`；无卡片环境退化为文本）引导你选择并落盘**：
1. **推荐三模型分流预设（默认推荐）**：`Coder = gpt-6.3-astra`、`Reviewer = gpt-6.2-sol`（默认 Fast）、`Relay = gpt-6-luna`；
2. **沿用本机 Codex CLI 默认模型**：三个角色均留空 `""`，直接走 `~/.codex/config.toml` 默认模型；
3. **手动输入自定义模型名**：逐项自定义三个角色模型。

同时自动安装底层后端到 `~/.local/bin/`、安装 Skill 到 `~/.gemini/config/skills/cogpt/`（可用 `--skill-dir` 指定 Claude Code / Cursor 等目录），并运行 `askgpt --doctor` 完成自检。

如需非交互式安装，可显式指定 `./install.sh --preset recommended` 或 `./install.sh --preset codex-default`。

若使用支持 MCP Apps 的宿主（如 Antigravity）并希望启用内联倒计时决策卡（需 Node.js 20+ 与 `npm`），可追加 `--with-decision-plugin` 一并安装构建（详情见 [plugins/cogpt-decision/README.md](./plugins/cogpt-decision/README.md)）：
```bash
./install.sh --with-decision-plugin
```

如需查看实时监控面板（可选）：
```bash
askgpt --ui 8765
# 浏览器打开 http://127.0.0.1:8765
```

> 卸载运行 `./uninstall.sh`（默认保留 `~/.askgpt/` 历史日志与配置）。

---

## `worklog/` 三层档案目录规范

`cogpt` 统一用项目内的 `worklog/`（若仓库已有 `doc/worklog/` 或 `AGENTS.md` 另有约定则沿用）沉淀计划、原始证据与报告——**每个大类下先按 `<任务简写>` 建子文件夹，子文件夹里面再放具体文件**：

```text
worklog/
├── INDEX.md                            # 可选：多专题/合龙总索引表（不新增第四层目录）
├── plan/<任务简写>/
│   └── 20261206-<具体任务>.md          # 计划文档（冻结判据、改动范围、含生效起点的补充约束）
├── log/<任务简写>/
│   └── <run-id>/                       # 每次运行的独立原始日志、manifest.json、timing.csv
└── report/<任务简写>/
    └── 20261206-<具体任务>-report.md   # 顶部结论表（一行串三层）+ 下方追加式判定流水
```

- **按技术专题分目录，不按聊天会话分目录**：同专题迭代留在原 `<任务简写>` 目录下升 `plan` 版本（不新建 `*-new`/`*-v2` 碎片目录）；不同优化专题各自独立目录，需要全貌或叠加总收益时在 `worklog/INDEX.md` 用 1 页总表串联；
- **报告一行串三层 + 正式证据分级持久归档**：报告中每个正式数字直接标明 `主张ID | plan版本 | 基线 run vs 候选 run | 原始证据/表 | 结论`；日常 `log/**` 不入 git，进入论文或正式交付的轻量元数据与原始表同步归档到持久位置并在报告注明；
- **已有目录直接复用**：如果你已经提前建好目录或 `<任务简写>` 子文件夹，Agent 会**直接使用**，不会重复另建目录；
- **新建子文件夹必须先确认命名（优先弹出选项卡）**：当 Agent 需要创建新的 `<任务简写>` 子文件夹时，支持卡片的宿主会优先**弹出交互选项卡（`ask_question`）**提供 2–3 个简洁候选并允许自定义输入（有其他待拍板项时合并在同一张卡片中问完）；不支持卡片的环境退化为文本确认。

---

## 日常使用示例（全部通过自然语言触发 `cogpt`）

平时普通对话不会触发 `cogpt`；当你需要团队分工时，直接像下面这样发消息即可：

### 示例 1：常规工程开发 / 重构（先定方案，拍板再开工）
**第 1 句（只规划，不动代码）：**
> 用 cogpt 启动团队模式，先只讨论方案、不要改代码。帮我摸底这个仓库的认证与权限模块，列出现有调用链、重构方案和验收标准，写入 `worklog/plan/`，等我确认再开工。

*后台自动发生的事*：主 Agent 自动派 Reviewer 做严格只读勘察并落盘素材 → 起草带冻结判据的 `worklog/plan/YYYYMMDD-auth-refactor.md` → 停下来向你汇报关键取舍并等你拍板（绝不偷跑改代码）。

**第 2 句（你确认后开工）：**
> 方案没问题，定稿，开工。

*后台自动发生的事*：主 Agent 派 Coder 按 plan 写代码并跑基础冒烟 → 派 Reviewer 独立写反例/回归测试 → 主 Agent 跑 0-Token 审计摘要确认无越界 → 高风险任务再派 Reviewer 做严格只读终审 → 最终按「通过 / 失败 / 跳过 / 无法验证」向你人话汇报。

---

### 示例 2：科研计算 / Slurm 超算并行优化（自动防重提 + 长作业接力）
**你的对话指令：**
> 走 cogpt 团队流程，优化这个 MPI 求解器的通信与内存开销。目标超算主机 `hpc-login`，远端工作目录 `/work/me/proj`，参考基准目录 `/work/me/ref` 严禁改动。先只读分析并出 plan，正确性要求和基准逐位一致且有独立触发日志，跑通正确性后再做 3 次干净计时。

*后台自动发生的事*：
1. 主 Agent 加载 `references/hpc-scicomp.md`，先派只读摸底（复杂架构取舍按需再派 Coder 只读出方案草稿），把 5 字段派活契约和冻结容差写入 `worklog/plan/` 等你拍板；
2. 拍板开工后，Coder 负责改求解器 + 写单入口 `submit/status/collect` 脚本 + 1 次极短编译冒烟；
3. Reviewer 掌握比较逻辑与容差（首次新建比较器自动用负样本验证比较器会报错），并核对实际跑的是新二进制；
4. 若超算作业排队超 180 秒或总等待超 300 秒，Reviewer 写入 `manifest.json` 后自动返回 `handoff`，主 Agent 接力派 **Relay** 沿用同一 `JobID` 阻塞等待并回传归档；
5. 归档完成后，主 Agent 用 0-Token 日志审计核查 SSH 边界，再交 Reviewer 只读终审并追加 `worklog/report/`。

---

### 示例 3：疑难 Bug 排障（失败三分流闭环）
**你的对话指令：**
> 用 cogpt 排查一下昨天多进程跑批偶发死锁的问题，失败日志在 `worklog/log/run-03/`。先只读定位根因并给证据，确认原因后再修。

*后台自动发生的事*：主 Agent 不自己盲翻几十个源码文件，直接把报错摘要转派 Coder 只读定位，要求先区分「业务/求解器失败 / 测试脚本失败 / 作业环境失败」并给出能排除其他解释的直接证据；确认后由 Coder 修复并短冒烟，再交 Reviewer 重跑原失败用例验证闭环。

---

### 示例 4：长任务跨阶段接力 & 随时退出团队模式
- **跨阶段切段省主 Agent 上下文**（上一阶段验收完成后新开对话）：
  > 用 cogpt 接着做下一阶段：参考 `worklog/plan/2026xxxx-opt.md` 和最新 `manifest.json`，当前改动在本地工作区，阶段一已验证通过，现在只做阶段二。
- **随时退出团队模式**：
  > 这个改文案的小事不用走 cogpt 了，你直接帮我改掉。

---

## 模型与阈值配置（`~/.askgpt/config.json`）

> **关于默认模型**：首次运行 `./install.sh` 会交互引导你选模型，**默认推荐三模型分流预设**（`Coder = gpt-6.2-astra`、`Reviewer = gpt-6.2-sol`、`Relay = gpt-6-luna`）；如果你的 Codex 账号使用其他模型名或只用单一主力模型，安装时直接选 **2（沿用 Codex CLI 默认模型）** 或 **3（手动输入自定义模型名）** 即可，后续也可随时编辑 `~/.askgpt/config.json` 或用环境变量 `COGPT_CODER_MODEL` / `COGPT_REVIEW_MODEL` / `COGPT_RELAY_MODEL` 覆盖。

```json
{
  "models": {
    "coder": "gpt-6.2-astra",
    "reviewer": "gpt-6.2-sol",
    "relay": "gpt-6-luna"
  },
  "efforts": {
    "work": "high",
    "resume": "medium",
    "explore": "medium",
    "explore_coder": "medium",
    "test": "low",
    "review": "medium",
    "recheck": "medium",
    "relay": "high",
    "check": "low"
  },
  "ephemeral_default": "auto",
  "extra_solver_keywords": [],
  "thresholds": {
    "launch_resume_ctx_crit": 120000,
    "launch_resume_turns_crit": 60,
    "ctx_warn": 145000,
    "ctx_crit": 210000,
    "turns_warn": 75,
    "turns_crit": 130
  }
}
```

- **多模型分流建议**：`coder` 填你账号最强的编码/推理模型，`reviewer` 填更快更轻量的审测模型，`relay` 填适合长等待/归档的模型；如只用一个主力模型，保持 `""` 即可，系统仍会通过推理强度（`low / medium / high / max`）与角色隔离来兼顾质量与成本。
- **`extra_solver_keywords`**：如你使用自研求解器二进制名，可填入该数组（或环境变量 `COGPT_SOLVER_KEYWORDS="mySolver,mySim"`），让守卫更准确地区分 `srun` 纯编译与求解运行。

---

## 与常驻 MCP 方案的差异

| 维度 | 常见 `codex app-server` MCP 方案 | `cogpt` |
| :--- | :--- | :--- |
| 使用方式 | Agent 调 MCP 工具 | 对话触发 `cogpt` Skill，底层由轻量 `askgpt` 调度 |
| 运行架构 | 常驻 MCP Server 进程 | 零常驻进程（仅按需启动本地看板） |
| 外部依赖 | 需配 MCP 客户端 | Python 3.11+ 标准库 + 官方 `codex` CLI |
| 安全审计 | 依赖提示词约束 | 脚本层硬锁 `read-only` / 禁 `--ssh` + 0-Token 确定性 `--audit-log` |
| 额度风控 | 多为口头建议 | CLI 唯一熔断执行者（退出码 `42`）+ 告警落地自动追踪 |
| 科研/超算适配 | 通用编码向 | 内置 `submit/status/collect` 防重提协议、`--relay` 长等待接力与 `worklog/` 规范 |

---

<details>
<summary><strong>底层后端 <code>askgpt</code> 命令参考（默认由主 Agent 自动调用，一般无需手动执行）</strong></summary>

```bash
# 环境体检 & 官方周额度直读（均 0 Token）
askgpt --doctor
askgpt --quota

# 启动本地实时监控看板（仅监听 127.0.0.1）
askgpt --ui 8765

# 只读勘察 / 复杂架构只读方案（默认临时会话，第 3 参数外层落盘）
askgpt --explore /path/to/repo "梳理核心调用链" worklog/plan/explore.md
askgpt --coder --explore /path/to/repo "基于 explore.md 起草方案" worklog/plan/design.md

# 核心编码 & 短追改（持久化，默认 high / medium）
askgpt /path/to/repo "按 plan 实现改动并跑基础冒烟"
askgpt --resume <SESSION_ID> /path/to/repo "修复冒烟报错"

# 独立测试验收 & 超算长等待接力（默认临时会话）
askgpt --ssh --test /path/to/repo "按冻结判据跑算例校验并归档"
askgpt --ssh --relay /path/to/repo "沿用 manifest.json 与 JobID 接手等待与归档"

# 0-Token 确定性日志审计 & 严格只读终审
askgpt --audit-log ~/.askgpt/2026xxxx-test.log
askgpt --review /path/to/repo "基线 <commit>，按 plan 逐条验收"
askgpt --recheck /path/to/repo "核实上轮挡上线问题"
```

</details>

---

## 安全与隐私说明
- 监控看板严格绑定 `127.0.0.1`，不对外网监听，`GET /api/state` 全程只读；
- 额度读取通过本机官方 `codex app-server --stdio` 完成，不读取或转发任何凭证文件；
- 与 Antigravity 的会话标题同步为可选增强：脱离 Antigravity 在其他 Agent 或纯终端使用时自动降级展示；
- 所有运行日志仅存于本机 `~/.askgpt/`，请勿提交至公开仓库。

## 开发与测试

```bash
# 核心 Python 单元测试与脱敏防泄漏检查
python3 -m unittest discover -s tests -v

# 可选：构建并测试 cogpt-decision 决策卡插件（需 Node.js 20+）
cd plugins/cogpt-decision && npm ci && npm run build && npm test
```

## License

[MIT](./LICENSE)
