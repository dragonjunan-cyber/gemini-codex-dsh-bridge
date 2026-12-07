<div align="center">

<img src="extension/icons/icon128.png" width="84" height="84" alt="Gemini-Codex-dsh Bridge">

# Gemini-Codex-dsh Bridge

**面向 Gemini 网页版 / PWA 的本地 Agent 桥接插件与可视化侧边栏**

零 API 费用 · 零 Python 第三方依赖 · 免构建 Chrome / Edge 扩展 · 双后端热切换（Codex & DeepSeek Harness）· 完整历史附件接力

<p>
  <img src="https://img.shields.io/badge/version-v0.2.0-f59e0b?style=flat-square" alt="version v0.2.0">
  <img src="https://img.shields.io/badge/Chrome_%2F_Edge-MV3_Side_Panel-195785?style=flat-square" alt="Chrome / Edge MV3">
  <img src="https://img.shields.io/badge/Python-3.9%2B_Stdlib_Only-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/Backends-Codex_%7C_DeepSeek_Harness-107167?style=flat-square" alt="Codex | DeepSeek Harness">
  <img src="https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square" alt="MIT License">
  <a href="https://github.com/dragonjunan-cyber/gemini-codex-dsh-bridge/stargazers">
    <img src="https://img.shields.io/github/stars/dragonjunan-cyber/gemini-codex-dsh-bridge?style=flat-square&color=f59e0b" alt="GitHub stars">
  </a>
</p>

<p>
  <a href="#-核心亮点">✨ 核心亮点</a> ·
  <a href="#-架构一览">🏗️ 架构一览</a> ·
  <a href="#-3-分钟快速开始">🚀 快速安装</a> ·
  <a href="docs/DEPLOYMENT_AND_USAGE.md">📖 部署与使用指南</a> ·
  <a href="#-目录结构">📂 目录结构</a>
</p>

<br>

<img src="docs/assets/preview.png" width="100%" alt="Gemini-Codex-dsh Bridge 界面预览">

</div>

---

> 用 **Gemini 网页版 / PWA** 做大脑（讨论、读论文、规划、代码审查），用本机 **Codex CLI** 或 **DeepSeek Harness (`dsh`)** 做双手（读写文件、改代码、跑测试、执行命令），全程无需手动复制粘贴。
>
> 当 Antigravity 或其他 IDE 工具额度耗尽、而你仍有可用的 Gemini 网页版订阅额度时，通过本工具即可无缝衔接本地开发与科研工作流——双方各走各自账号的独立额度，无需额外付费 Gemini API Key。

## ✨ 核心亮点

- **双本地后端热切换**：原生支持 **OpenAI Codex CLI** 与 **DeepSeek Harness (`dsh`)**，启动自动探测本机已安装版本，在扩展侧边栏一键热切换，无需重启服务。
- **真·零依赖架构**：本地 Bridge 仅使用 **Python 3.9+ 标准库**（无需 `pip install` 第三方包），Chrome / Edge 扩展为**免构建原生 Manifest V3**，拉下来即可运行。
- **一键新建空白会话**：无需手敲路径，默认选用最近工作区或主目录，支持点击弹出系统原生文件夹选择框，自动向 Gemini 发送中/英文协作开场提示词。
- **完整历史会话接力**：只读发现本机 Codex（`~/.codex`）与 DeepSeek Harness（`~/.dsh`）的历史会话；超长会话自动清洗并导出完整 Markdown 附件挂载到 Gemini（附带一键下载与多轮分段自动发送兜底）。
- **可控的自动化闭环**：提供 **Manual / Semi-Auto（默认）/ Full-Auto** 三种模式，支持实时 SSE 日志、结构化 Markdown 回执（含命令、Git Diff 与诊断信息）、单次任务取消、轮次上限、草稿保护与 `[GCB:DONE]` 自动收尾。

## 🏗️ 架构一览

```text
+-------------------+   @codex / @dsh & Receipt   +----------------------+
| Gemini Web / PWA  | <-------------------------> | Chrome / Edge MV3    |
+-------------------+                             | Content + Side Panel |
                                                  +----------+-----------+
                                                             | REST + SSE (127.0.0.1)
                                                             | Bearer Pairing Token
                                                  +----------v-----------+
                                                  | Local Python Bridge  |
                                                  +----------+-----------+
                                                             | JSONL + stdin
                                      +----------------------+----------------------+
                                      v                                             v
                         +-------------------------+                   +-------------------------+
                         | OpenAI Codex CLI + Git  |                   | DeepSeek Harness (dsh)  |
                         +-------------------------+                   +-------------------------+
```

## 🚀 3 分钟快速开始

完整跨平台配置、CLI 参数速查、安全边界与故障排查请查看 **[完整部署与使用指南](docs/DEPLOYMENT_AND_USAGE.md)**。

### 1. 启动本地 Bridge

```powershell
# 克隆仓库
git clone https://github.com/dragonjunan-cyber/gemini-codex-dsh-bridge.git
cd gemini-codex-dsh-bridge

# 直接启动（零依赖，自动探测 Codex 与 DeepSeek Harness）
python -m bridge
```

> 也可通过 `pip install -e . --no-build-isolation` 安装后直接运行 `gcb` / `gemini-codex-bridge`，或使用 `scripts/start-bridge.ps1`（Windows）/ `scripts/start-bridge.sh`（macOS / Linux）。

终端会输出本机监听地址（默认 `http://127.0.0.1:8765`）、探测到的 Codex / DeepSeek Harness 版本和配对码（Token）。

### 2. 安装浏览器扩展

1. 在 Chrome 打开 `chrome://extensions` 或在 Edge 打开 `edge://extensions`。
2. 开启右上角 **开发者模式（Developer mode）**。
3. 点击 **加载已解压的扩展程序（Load unpacked）**，选择本仓库中的 `extension/` 目录。
4. 打开 [Gemini](https://gemini.google.com/app) 并点击工具栏里的 **Gemini-Codex Bridge** 图标打开侧边栏。

### 3. 配对并开始协作

1. 在侧边栏填入终端打印的地址和配对码，点击 **Save & connect**。
2. 在 **本地执行后端** 选择 `Codex` 或 `DeepSeek Harness`。
3. 开始任务（二选一）：
   - **新建空白会话**：直接点击 **新建会话并注入开场提示词**（如需切换目录可先点 **选择文件夹…**），开场提示词会自动发送给 Gemini。
   - **接管已有会话**：展开 **会话接力** 搜索历史会话，点 **接管并注入 Gemini**，检查交接上下文或自动挂载的 `.md` 附件后发送。
4. 之后在 Gemini 中正常提需求即可。需要本地执行时，Gemini 会输出 `@codex` 或 `@dsh` 任务块，在侧边栏点 **Run**（或切到 `Full-Auto`），执行完回执会自动发回 Gemini 并由 Gemini 汇报结果。

## 📂 目录结构

```text
gemini-codex-bridge/
├── bridge/                 # 零依赖 Python Bridge 服务端（HTTP + SSE + Codex / DSH 驱动）
├── extension/              # 免构建 Chrome / Edge Manifest V3 扩展
├── prompts/                # Codex 与 DeepSeek Harness 中英文开场提示词模板
├── scripts/                # Windows / macOS / Linux 便捷启动脚本
├── docs/                   # 完整部署与使用指南及预览资源
├── tests/                  # Python + Node.js 自动化测试套件（62 项测试）
├── bridge.py               # 单文件兼容启动入口
├── pyproject.toml          # 可选标准 Python 打包元数据（零外部依赖）
├── CONTRIBUTING.md         # 贡献与选择器维护指南
└── LICENSE                 # MIT 开源协议
```

## 🧪 运行测试

```bash
python -m unittest discover -s tests -v
```

需要 Python 3.9+；运行扩展工作流测试需本机安装 Node.js。

## 📄 文档与协议

- [完整部署与使用指南（中文）](docs/DEPLOYMENT_AND_USAGE.md)
- [贡献指南（CONTRIBUTING.md）](CONTRIBUTING.md)
- [MIT License](LICENSE)
