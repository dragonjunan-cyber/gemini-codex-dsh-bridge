# Contributing to Gemini-Codex Bridge

欢迎提 Issue 和 Pull Request！本项目坚持**零第三方 Python 依赖 + 免构建原生 Manifest V3 扩展**的轻量设计，请尽量保持简单、可读、易维护。

## 本地运行测试

需要 Python 3.9+ 和 Node.js（仅用于运行扩展协议与流程测试）：

```bash
python -m unittest discover -s tests -v
```

单独测试扩展侧逻辑：

```bash
node tests/check_extension_workflow.js
```

## 更新 Gemini 页面选择器

Gemini 网页版 DOM 结构会不定期改版。如果发现回复识别、输入框填充、发送按钮或附件挂载失效：

1. 在侧边栏 **Tools & Selectors** 点击 **Run DOM Diagnostics** 查看当前选择器命中情况。
2. 先在 **Custom selectors (JSON)** 中验证新选择器（自定义选择器优先级高于默认项）。
3. 提 PR 时更新 `extension/selectors.json`，把最稳定的新选择器排在前面并保留旧回退；在 PR 说明里注明浏览器类型、Gemini 界面语言，以及验证过的操作流程。

## 提 PR 前检查清单

- [ ] 不引入第三方 Python 依赖或前端打包工具链
- [ ] 不在代码、测试或文档中保留个人路径、用户名、Token 或私有会话 ID
- [ ] 修改 `extension/protocol.js` 中的开场提示词时，同步更新 `prompts/` 下对应的 Markdown 文件
- [ ] `python -m unittest discover -s tests -v` 全部通过
