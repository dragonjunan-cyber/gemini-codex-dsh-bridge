# Gemini-Codex Bridge 部署与使用指南

本指南涵盖 **Gemini-Codex Bridge** 在 Windows、macOS 和 Linux 上的完整部署步骤、双后端（Codex CLI / DeepSeek Harness）配置、日常工作流、安全边界以及常见问题排查。

---

## 目录

1. [环境要求与前置准备](#1-环境要求与前置准备)
2. [部署本地 Bridge](#2-部署本地-bridge)
3. [安装浏览器扩展（含 Gemini PWA）](#3-安装浏览器扩展含-gemini-pwa)
4. [配对连接与切换本地后端](#4-配对连接与切换本地后端)
5. [日常使用工作流](#5-日常使用工作流)
6. [自动化模式与协作协议](#6-自动化模式与协作协议)
7. [CLI 启动参数速查](#7-cli-启动参数速查)
8. [安全与隐私边界](#8-安全与隐私边界)
9. [常见问题与故障排查](#9-常见问题与故障排查)
10. [本地 HTTP / SSE 接口参考](#10-本地-http--sse-接口参考)

---

## 1. 环境要求与前置准备

| 组件 | 要求 | 说明 |
| --- | --- | --- |
| **Python** | 3.9 及以上 | 仅依赖标准库，无需 `pip install` 任何第三方包 |
| **浏览器** | Chrome 116+ 或 Edge 116+ | 需支持 Manifest V3 与 Side Panel |
| **Gemini 账号** | 能正常访问 [gemini.google.com](https://gemini.google.com/app) | 使用浏览器登录态，无需 Gemini API Key |
| **本地执行后端（至少安装其一）** | **OpenAI Codex CLI** 或 **DeepSeek Harness (`dsh`)** | 支持同时安装并在侧边栏热切换 |
| **Git（可选）** | 任意现代版本 | 用于在回执和侧边栏展示工作区变更与 Diff |
| **Node.js（可选）** | 20+（推荐 24） | 仅运行扩展测试或解压独立安装的 `dsh` zstd 会话时需要（DeepSeek Harness 桌面端已内置） |

### 准备本地执行后端

- **选项 A：OpenAI Codex CLI / Codex Desktop**
  - 安装 CLI：`npm install -g @openai/codex`，或在 Windows Store 安装 Codex Desktop，并提前完成账号登录。
  - Bridge 会自动探测 `--codex-bin`、`CODEX_BIN`、`PATH`、npm/Cargo 目录以及 Windows Store Codex Desktop MSIX 包内置的 `app\resources\codex.exe`（自动跳过 GUI `Codex.exe`）。
- **选项 B：DeepSeek Harness (`dsh`)**
  - 安装 **DeepSeek Harness Desktop** 或全局安装 `npm install -g @deepseek-ai/dsh`，并在桌面端/网页端配置好 API Key（或导出环境变量 `DEEPSEEK_API_KEY`）。
  - Bridge 会自动探测 `--dsh-bin`、`DSH_BIN`、`PATH`、npm/pnpm 以及 Windows 注册表中的 DeepSeek Harness 桌面端安装路径，并在调用 `dsh --profile headless` 时自动启用本地凭据服务，直接复用你已保存的 Key。

---

## 2. 部署本地 Bridge

### 方式一：直接运行（推荐，零安装）

```bash
git clone https://github.com/dragonjunan-cyber/gemini-codex-dsh-bridge.git
cd gemini-codex-dsh-bridge

# Windows
python -m bridge

# macOS / Linux
python3 -m bridge
```

仓库也提供了便捷脚本：
- Windows PowerShell：`.\scripts\start-bridge.ps1`
- macOS / Linux：`./scripts/start-bridge.sh`

### 方式二：以可编辑包安装为全局命令

```bash
pip install -e . --no-build-isolation
# 安装后可在任意目录直接运行：
gcb
# 或
gemini-codex-bridge
```

### 验证启动成功

启动后终端会打印类似横幅：

```text
  Gemini-Codex Bridge 0.2.0
  ------------------------------------------
  Address   http://127.0.0.1:8765
  Backend   Codex
  Workspace (waiting for workspace or session)
  Git       —
  Codex     C:\...\codex.exe (codex-cli 0.173.0)
  DSH       D:\...\dsh.cmd (0.2.2-rc.5)
  Token     A1B2C3D4

  Open the side panel to start a blank session or attach an existing session.
  Press Ctrl+C to stop.
```

如果本机只安装了 DeepSeek Harness（未安装 Codex），Bridge 会自动将初始后端设为 `DeepSeek Harness`；也可以显式指定 `python -m bridge --backend dsh`。

---

## 3. 安装浏览器扩展（含 Gemini PWA）

### Chrome / Edge 加载扩展

1. 地址栏输入 `chrome://extensions`（Chrome）或 `edge://extensions`（Edge）。
2. 开启 **开发者模式（Developer mode）**。
3. 点击 **加载已解压的扩展程序（Load unpacked）**，选择项目根目录下的 `extension/` 文件夹。
4. 建议将工具栏中的 **Gemini-Codex Bridge** 图标固定（Pin），方便随时打开侧边栏。
5. 如果已经打开了 Gemini 标签页，请刷新一次页面以注入内容脚本。

### 在 Gemini PWA 桌面窗口中使用（可选）

1. 使用安装了扩展的同一个浏览器配置文件访问 [gemini.google.com](https://gemini.google.com/app)。
2. Chrome：菜单 → **投放、保存和分享 → 将网页安装为应用**；Edge：菜单 → **应用 → 将此站点作为应用安装**。
3. 如果 PWA 窗口支持打开扩展侧边栏，可直接配对使用；若精简窗口没有侧边栏入口，在普通浏览器标签页打开同一条 Gemini 对话使用即可。

---

## 4. 配对连接与切换本地后端

1. 打开 Gemini 页面，点击扩展图标打开侧边栏。
2. 在 **Connection settings** 填入终端打印的 **Bridge URL**（默认 `http://127.0.0.1:8765`）与 **Pairing token**，点击 **Save & connect**。
   - 如不想每次重启 Bridge 都更新配对码，启动时可固定 Token：`python -m bridge --token MY_LOCAL_TOKEN`（请使用足够复杂、仅本机知晓的随机串）。
3. 右上角状态变为绿色 **Connected** 即配对成功。
4. 在 **本地执行后端** 分段按钮中可随时在 **Codex** 和 **DeepSeek Harness** 之间热切换（未安装的后端自动置灰）：
   - 切换后端会自动清空旧线程并刷新对应后端的历史会话与最近工作区列表；
   - 按钮文案、开场提示词与任务块格式（`@codex` / `@dsh`）也会同步切换。

---

## 5. 日常使用工作流

### 工作流 A：一键新建空白会话（最常用）

适合从零开始一个新任务或新项目：

1. 在 Gemini 页面新建一条空白对话。
2. （可选）如果想指定特定项目目录，在侧边栏 **新建空白会话** 卡片中点 **选择文件夹…** 弹出系统文件夹选择框，或从下拉框选一个最近工作区；**不选也能直接开始**（默认使用当前目录 → 最近工作区 → 用户主目录）。
3. 点击 **新建会话并注入开场提示词**：
   - Bridge 会绑定目录并重置为空白线程；
   - 扩展会自动把对应后端的协作开场提示词发送给 Gemini（若 Gemini 输入框已有未发送草稿，会保护草稿并改为复制到剪贴板）。
4. Gemini 回复确认后，你直接用自然语言提需求即可。
5. 如果 Gemini 对话里已有上下文、只想切一下本地目录/开新线程，点 **仅开新会话**。

### 工作流 B：接管本机 Codex / DeepSeek Harness 历史会话

适合在 Codex CLI/Desktop 或 DeepSeek Harness 中做到一半，想换由 Gemini 网页版接手规划和指挥：

1. 展开侧边栏中的 **会话接力** 折叠面板，按标题、路径、分支或会话 ID 搜索（默认隐藏归档与子代理会话，可勾选显示）。
2. 在卡片顶部选择 **交接语言**（中文 / English）与 **交接模式**：
   - **完整历史（超长自动转附件）**（默认）：读取 rollout 中全部对话并清洗系统内部标签。≤ 9,000 字直接完整填入 Gemini 输入框；超出 9,000 字时自动生成 `*.md` 附件挂载到 Gemini 输入框，并填入精简协作说明。
   - **始终附件上传完整历史**：无论会话长短都导出完整 Markdown 附件挂载。
   - **精简摘要（9000字）**：按「约 1/3 原始目标 + 约 2/3 最近进展」裁剪，直接填入输入框。
3. 点击目标会话的 **接管并注入 Gemini**（若 Gemini 已有背景可点 **仅绑定会话**），检查输入框/附件确认不含不希望上传的敏感信息后手动发送。
4. **附件兜底**：如果某次 Gemini 改版导致自动附件挂载未获确认，侧边栏会自动展示两个兜底按钮：
   - **下载完整历史 `.md`**：下载到本地后直接拖入 Gemini 输入框；
   - **多轮分段自动发送**：自动按段落切分并逐段发给 Gemini（每段等 Gemini 回复完成后发下一段，最后一段留待确认，随时可点 **Stop / Cancel** 中止）。

> **DeepSeek Harness 桌面端会话说明**：DeepSeek Harness 桌面端创建的会话带有 `agentPreset: "standard"`，而官方 `dsh --profile headless` 不允许直接 `--session-id` 接管带 preset 的会话。Bridge 会自动识别这类会话：依然完整导出历史注入 Gemini 并绑定原工作目录，首轮执行时自动在同目录新建兼容的 `headless` 会话，从第二轮起无缝续接。

---

## 6. 自动化模式与协作协议

### 三种自动化模式

| 模式 | 派发本地执行 | 回传回执给 Gemini | 适用场景 |
| --- | --- | --- | --- |
| **Manual** | 手动点 **Run in Codex / DeepSeek Harness** | 手动点 **Fill into Gemini** 或 **Fill & Send** | 涉及敏感仓库或每步都想先审阅回执 |
| **Semi-Auto（默认）** | 手动审核并点执行 | **自动发送回执给 Gemini**，由 Gemini 在主对话汇报完成状态与下一步 | 日常最推荐：人为把关每一步执行，省去回贴回执 |
| **Full-Auto** | 自动执行绑定对话中产生的新任务块 | 自动回传并等待下一轮，直到达到轮次上限或 `[GCB:DONE]` | 明确边界的批量修改、测试修复、重复实验 |

**Full-Auto 安全护栏**：
- 仅作用于启用时绑定的当前 Gemini 对话，切换对话自动暂停；
- 仅自动执行启用之后新生成的任务块，页面历史块不会误触发；
- 默认最多自动往返 **5 轮**（可设 1–20），默认开启 **Pause on failure**（失败/超时即暂停）；
- 检测到 Gemini 输入框有未发送草稿时自动暂停保护草稿；
- 点击 **⏹ Stop / Cancel** 会立即停止循环并终止当前本地进程树。

### 协作协议速查

Gemini 需要本地执行时，输出一个包含 `@codex`（Codex 后端）或 `@dsh`（DeepSeek Harness 后端）首行标记的围栏代码块：

````markdown
```codex
@codex
@new-thread
@workspace-write
目标：检查配置加载逻辑并修复覆盖顺序问题。
约束：仅修改相关文件，不改动公共接口。
验证：运行 python -m unittest discover -s tests -v。
```
````

支持的头部元指令（必须位于正文之前）：

| 元指令 | 作用 |
| --- | --- |
| `@codex` / `@dsh` / `@deepseek` | 显式标记任务块（即使网页隐藏了未知代码块语言名也能稳定识别） |
| `@new-thread` | 忽略当前绑定线程，强制开启新线程/新会话 |
| `@read-only` / `@workspace-write` / `@danger-full-access` | 在 Bridge `--sandbox` 上限内指定沙箱权限 |
| `@model <模型名>` / `@effort <级别>` | 为本次任务覆盖模型或推理强度 |

任务结束后，Bridge 会返回以 `[Codex Receipt | ...]` 或 `[DeepSeek Harness Receipt | ...]` 开头的 Markdown 回执（末尾自动附带 1 行 `[Bridge Reminder]` 防止长对话遗忘协议）。全部完成后，Gemini 在无任务块的最终回复末尾独立一行输出 `[GCB:DONE]` 结束循环。

---

## 7. CLI 启动参数速查

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--backend <auto\|codex\|dsh>` | `auto` | 初始本地后端（运行中可在侧边栏热切换） |
| `--cwd <目录>` | 无（未锁定） | 启动时绑定并锁定工作目录 |
| `--allow-session-switch` | 关闭 | 配合 `--cwd` 使用，允许后续在侧边栏切换到其他目录 |
| `--session <ID或前缀>` | 无 | 启动时直接绑定指定历史会话及其目录 |
| `--codex-bin <路径>` / `--dsh-bin <路径>` | 自动探测 | 手动指定 Codex / `dsh` 可执行文件（也支持 `CODEX_BIN` / `DSH_BIN` 环境变量） |
| `--codex-home <目录>` / `--dsh-home <目录>` | `~/.codex` / `~/.dsh` | 覆盖历史会话数据目录（也支持 `CODEX_HOME` / `DSH_HOME`） |
| `--host <地址>` / `--port <端口>` | `127.0.0.1:8765` | 监听地址与端口（扩展仅允许 `127.0.0.1` 或 `localhost`） |
| `--token <配对码>` | 随机 8 位码 | 固定配对 Token（仅限可见 ASCII 字符） |
| `--sandbox <模式>` | `danger-full-access` | 默认沙箱及权限上限：`danger-full-access`（默认全权限）、`workspace-write`、`read-only` |
| `--model <模型>` / `--effort <级别>` | 后端默认 | 全局覆盖默认模型或推理级别 |
| `--timeout <秒>` | `600` | 单任务超时时间，超时后强制清理进程树 |
| `--max-receipt-chars <字符>` | `6000` | 单条回执最大字符数（最小 `800`） |
| `--persist-state` | 关闭 | 将线程状态与最近 50 条历史持久化到 `~/.gemini-codex-bridge/state-<hash>.json` |

### 常见启动组合示例

```powershell
# 1. 常规启动（全权限、不锁定目录、支持侧边栏自由切换 Codex / DSH）
python -m bridge

# 2. 固定配对码 + 持久化历史（省去每次重启重贴 Token）
python -m bridge --token MY_SECRET_TOKEN --persist-state

# 3. 敏感仓库保守模式（锁定目录 + 仅限工作区写入）
python -m bridge --cwd "D:\projects\sensitive-repo" --sandbox workspace-write

# 4. 直接以 DeepSeek Harness 后端启动
python -m bridge --backend dsh
```

---

## 8. 安全与隐私边界

- **仅限本机访问**：默认仅绑定 `127.0.0.1`，所有 REST 与 SSE 接口要求 `Authorization: Bearer <token>`，并校验 `Origin` 白名单（显式拒绝 `Origin: null` 与非白名单网页）。
- **权限说明**：为贴合多数开发者的日常本地 Agent 体验，`--sandbox` 默认为 `danger-full-access`（无沙箱全权限，Codex 传 `--dangerously-bypass-approvals-and-sandbox`，DSH 传 `--permission-mode danger-full-access --approval-policy never`）。处理不可信代码或敏感仓库时，请显式传入 `--sandbox workspace-write` 或 `--sandbox read-only`，并使用 `Manual` 模式。
- **Git 隔离**：Git 状态与 Diff 仅收集当前绑定目录的子树（`-- .`），并禁用仓库级 `core.fsmonitor` 与 `core.hooksPath`，防止打开陌生仓库时触发恶意钩子。
- **外发内容提醒**：交接上下文、导出 `.md` 附件与任务回执会被发送至 `gemini.google.com`。切勿在未确认的情况下将包含密钥、凭据或受限数据的目录内容提交给网页端。
- **状态存储位置**：`--persist-state` 始终写在 `~/.gemini-codex-bridge/` 下且强制位于工作区之外，避免污染项目 Git 仓库。

---

## 9. 常见问题与故障排查

### Q1：`thread <id> already has an active writer`（Codex 线程冲突）
- **原因**：你在另一个窗口（例如 Codex Desktop、VS Code 插件或另一个终端）里还打开着同一条 Codex 会话，它持有写锁。
- **解决**：在侧边栏点 **Reset Thread**（或勾选 **New Thread**）另开新线程继续；或者彻底退出占用该线程的 Codex 实例后重试。

### Q2：Gemini 网页改版后，识别不到回复 / 填不进输入框 / 发不出去
1. 切到侧边栏 **Tools & Selectors** 标签页，点击 **Run DOM Diagnostics**，查看各选择器的命中数与可见数。
2. 用浏览器开发者工具检查目标元素，在 **Custom selectors (JSON)** 填入新选择器（例如 `{"inputBox":["rich-textarea .ql-editor[contenteditable='true']"]}`）并点 **Save Selectors**（立即生效且优先于默认项）。
3. 确认可用后欢迎向 `extension/selectors.json` 提 PR 帮助其他用户。

### Q3：系统找不到 Codex 或 DeepSeek Harness
- 先确认在普通终端能直接运行 `codex --version` 或 `dsh --version`。
- 如果安装了桌面版但不在 `PATH` 中，可用参数显式指定路径：
  ```powershell
  python -m bridge --codex-bin "C:\path\to\codex.exe" --dsh-bin "C:\path\to\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
  ```
- Windows 上如果 `codex` 解析到 `.cmd` 且遇到特殊字符路径报错，建议将 `--codex-bin` 指向原生 `codex.exe`。

### Q4：DeepSeek Harness 报 `MISSING_CREDENTIAL`
- 确认已在 DeepSeek Harness 桌面端/网页端保存了 API Key（存储在 `~/.dsh/.credentials.yaml`），或在启动 Bridge 前设置环境变量 `DEEPSEEK_API_KEY`。

### Q5：修改代码后怎么让改动生效？
- 修改 `bridge/` 下的 Python 代码 → 终端按 `Ctrl+C` 重启 `python -m bridge`（无需刷新扩展）。
- 修改 `extension/` 下的扩展代码 → 到 `chrome://extensions` 或 `edge://extensions` 点刷新图标，并刷新 Gemini 页面。

---

## 10. 本地 HTTP / SSE 接口参考

所有接口（除 `/api/health`）均需携带 `Authorization: Bearer <token>` 请求头：

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/health` | 健康检查（免鉴权，返回 `{"ok": true, "version": "...", "busy": false}`） |
| `GET /api/info` | 当前后端、可用后端列表、工作区、线程、Git 分支与默认配置 |
| `GET /api/events` | SSE 实时事件流（`snapshot`、`session_attached`、`task_started`、`task_progress`、`task_log`、`thread_updated`、`thread_reset`、`task_finished`） |
| `POST /api/backend/select` | 切换本地后端：`{"backend": "codex" \| "dsh"}` |
| `GET /api/workspaces?limit=12` | 获取当前后端最近使用的去重本机目录及 `default_cwd` |
| `POST /api/workspace/select` | 绑定目录并开空白线程：`{}`（默认目录）或 `{"cwd": "<dir>"}` |
| `POST /api/workspace/pick` | 弹出系统原生文件夹选择框：`{}` 或 `{"initial_dir": "<dir>"}` |
| `GET /api/sessions` | 搜索/列出当前后端的历史会话（支持 `q`、`limit`、`include_archived`、`include_subagents`） |
| `POST /api/sessions/select` | 绑定历史会话：`{"session_id": "<id或唯一前缀>"}` |
| `GET /api/sessions/<id>/handoff` | 导出 9,000 字预算内的精简交接摘要（`lang`、`max_chars`、`include_bootstrap`） |
| `GET /api/sessions/<id>/transcript` | 导出完整清洗后的 Markdown 对话记录（`lang`、`max_bytes`、`include_bootstrap`） |
| `POST /api/tasks` | 提交执行任务：`{"prompt": "...", "new_thread": false, "sandbox": "...", "model": "...", "effort": "..."}` |
| `GET /api/tasks` / `GET /api/tasks/<id>` | 获取当前任务与最近 50 条历史概览 / 单条完整日志详情 |
| `POST /api/tasks/cancel` | 取消运行中任务：`{"task_id": "..."}` |
| `POST /api/thread/reset` | 清空当前线程绑定 |
| `GET /api/git/diff` | 获取当前工作区子树 Git 状态与 Diff |
