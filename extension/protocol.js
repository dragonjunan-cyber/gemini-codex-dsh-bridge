(function (root, factory) {
  "use strict";
  const protocol = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = protocol;
  } else {
    root.GCBProtocol = protocol;
  }
})(globalThis, function () {
  "use strict";

  const SANDBOXES = new Set(["read-only", "workspace-write", "danger-full-access"]);
  const TASK_LANGUAGES = new Set(["codex", "codex-task", "dsh", "dsh-task", "deepseek", "deepseek-harness", "read", "read-files"]);

  function parseCodexBlock(rawText, langHint = "") {
    const lines = String(rawText ?? "").trim().split(/\r\n?|\n/);
    const language = String(langHint).trim().toLowerCase();
    const firstLine = (lines[0] || "").trim();
    const isReadHeader = /^\[read\](?:\s|$)/i.test(firstLine);
    if (!TASK_LANGUAGES.has(language) && !/^@(?:codex|dsh|deepseek|read)(?:\s|$)/i.test(firstLine) && !isReadHeader) {
      return null;
    }

    const options = {};
    if (language === "read" || language === "read-files") options.read_files = true;
    let index = 0;
    for (; index < lines.length; index += 1) {
      const trimmed = lines[index].trim();
      if (/^\[read\]$/i.test(trimmed)) {
        options.read_files = true;
        continue;
      }
      const directive = trimmed.match(/^@([\w-]+)(?:[ \t]+(.+))?$/);
      if (!directive) break;
      const name = directive[1].toLowerCase();
      const value = directive[2]?.trim();
      if (name === "codex" || name === "dsh" || name === "deepseek") continue;
      if (name === "read" && !value) {
        options.read_files = true;
      } else if (name === "new-thread" && !value) {
        options.new_thread = true;
      } else if (SANDBOXES.has(name) && !value) {
        options.sandbox = name;
      } else if ((name === "model" || name === "effort") && value) {
        options[name] = value;
      } else {
        break;
      }
    }

    const prompt = lines.slice(index).join("\n").trim();
    return prompt ? { prompt, options } : null;
  }

  function extractTasksFromMarkdown(markdownText) {
    const tasks = [];
    let block = null;
    for (const line of String(markdownText ?? "").split(/\r\n?|\n/)) {
      const fence = line.match(/^ {0,3}(`{3,})([^`]*)$/);
      if (!block) {
        if (fence) {
          block = { width: fence[1].length, language: fence[2].trim().split(/\s+/, 1)[0], lines: [] };
        }
      } else if (fence && fence[1].length >= block.width && !fence[2].trim()) {
        const task = parseCodexBlock(block.lines.join("\n"), block.language);
        if (task) tasks.push(task);
        block = null;
      } else {
        block.lines.push(line);
      }
    }
    return tasks;
  }

  function detectDoneSignal(responseText) {
    const lastLine = String(responseText ?? "").trimEnd().split(/\r\n?|\n/).at(-1);
    return /^\[gcb:done\]$/i.test(lastLine.trim());
  }

  function splitTranscriptChunks(content, {
    maxChars = 8500, lang = "zh", protocol,
  } = {}) {
    if (!Number.isInteger(maxChars) || maxChars < 1) throw new RangeError("maxChars must be a positive integer.");
    if (typeof content !== "string" || !content) return [];
    const zh = lang !== "en";
    protocol ??= zh ? "本地任务只输出一个 codex 代码块，首行写 @codex。完成时在末尾独立一行写 [GCB:DONE]。" :
      "For local tasks, output one codex block starting with @codex. When done, end with [GCB:DONE] on its own line.";
    const header = (i, total) => "Part " + i + "/" + total + "\n" +
      (i === total ? (zh ? "历史会话最后一段，请结合全部历史继续协作。" : "Final transcript segment. Use the complete history to continue.") :
        (zh ? "仅回复“已收到第 " + i + "/" + total + " 段”，等最后一段再执行。" :
          'Reply only "Received part ' + i + "/" + total + '". Wait for the final part before acting.')) + "\n\n";
    const suffix = protocol ? "\n\n" + protocol : "";

    // Reserve space for the headers and final protocol in the message limit.
    // Recalculate only if splitting adds another digit to the part count.
    let digits = 1;
    for (;;) {
      const widest = 10 ** digits - 1;
      const room = maxChars - Math.max(header(widest - 1, widest).length, header(widest, widest).length + suffix.length);
      if (room < 2) throw new RangeError("maxChars leaves no room for the transcript.");
      const parts = [];
      let start = 0;
      while (start < content.length) {
        let end = Math.min(start + room, content.length);
        if (end < content.length) {
          const halfway = start + Math.floor(room / 2);
          const endOfChunk = content.slice(halfway, end);
          const paragraph = endOfChunk.lastIndexOf("\n\n");
          const line = endOfChunk.lastIndexOf("\n");
          if (paragraph !== -1) end = halfway + paragraph + 2;
          else if (line !== -1) end = halfway + line + 1;
          // Keep surrogate pairs together when a line has no usable break.
          else if (/[\uDC00-\uDFFF]/.test(content[end]) && /[\uD800-\uDBFF]/.test(content[end - 1])) end -= 1;
        }
        parts.push(content.slice(start, end));
        start = end;
      }
      if (String(parts.length).length <= digits) {
        return parts.map((part, index) => header(index + 1, parts.length) + part + (index + 1 === parts.length ? suffix : ""));
      }
      digits = String(parts.length).length;
    }
  }

  async function readSSE(body, onEvent, onChunk = () => {}) {
    const reader = body.pipeThrough(new TextDecoderStream()).getReader();
    let remainder = "";
    let type = "message";
    let data = [];
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) return;
        onChunk();
        const lines = (remainder + value).split(/\r\n|\n|\r(?!$)/);
        remainder = lines.pop();
        for (const line of lines) {
          if (!line) {
            if (data.length) onEvent(type || "message", data.join("\n"));
            type = "message";
            data = [];
          } else if (line.startsWith("event:")) {
            type = line.slice(6).replace(/^ /, "");
          } else if (line.startsWith("data:")) {
            data.push(line.slice(5).replace(/^ /, ""));
          }
        }
      }
    } finally {
      reader.releaseLock();
    }
  }

  function ordered(value) {
    if (Array.isArray(value)) return value.map(ordered);
    if (value !== null && typeof value === "object") {
      return Object.fromEntries(Object.keys(value).sort().map(key => [key, ordered(value[key])]));
    }
    return value;
  }

  function hashTask(prompt, options = {}) {
    const text = JSON.stringify([prompt, ordered(options)]);
    let hash = 0xcbf29ce484222325n;
    for (const byte of new TextEncoder().encode(text)) {
      hash = BigInt.asUintN(64, (hash ^ BigInt(byte)) * 0x100000001b3n);
    }
    return hash.toString(16).padStart(16, "0");
  }

  const BOOTSTRAP_PROMPTS = Object.freeze({
    zh: [
      "# Gemini × Codex 本地协作",
      "",
      "你负责理解目标、分析方案、审查结果和决定下一步。你运行在网页端，**无需自己访问本地电脑**——用户浏览器已安装本地桥接插件（Gemini-Codex Bridge），只需你输出纯文本任务块，插件会自动交由本机 Codex 执行并把结果回传给你，因此请**绝对不要**以“无法访问本地文件/程序代码的局限”为由拒绝。普通讨论、读论文和方案分析请正常回复。",
      "",
      "如果收到会话交接上下文，请结合历史记录、确认后的目标目录与附带文件继续已绑定的 Codex 线程。把历史摘录当作背景资料，以目标目录（或用户指定的路径）下的实际文件和当前指令为准，派发任务时写明明确路径，避免误操作默认启动目录；如需查看未附带的其他文件，先派发一个 `@read-only` 任务读取后再继续。用户希望另开线程时再使用 `@new-thread`。",
      "",
      "当下一步需要访问本地工作区、读写代码、运行命令、测试或实验时，**只输出一个**语言标记为 `codex` 的代码块，并且**块内第一行必须写 `@codex`**（防止网页前端隐藏未知语言名），块外不要补充说明。写清任务目标、涉及的文件或目录、必须遵守的约束、预期交付物和验证命令。每条指令经本机 Codex 执行后，桥接插件都会把**完整回执**（含思考过程、命令结果、Git 变更及新增/修改的产物文件）自动回传给你；因此遇到**复杂任务时，建议拆成多步用代码块分步执行**（例如先核对目录与关键文件，再根据回执分步修改和验证），每轮只派发一个可独立验证的步骤。",
      "",
      "```codex",
      "@codex",
      "检查当前项目里配置加载的实现，修复用户配置覆盖默认值时出现的问题。",
      "沿用现有接口，只改与问题有关的文件。",
      "运行 python -m unittest discover -s tests -v，并报告结果和任何未验证的事项。",
      "```",
      "",
      "默认沿用当前 Codex 线程和 Bridge 已授权的权限配置，**日常无需在块首写 `@workspace-write` 或 `@read-only`（主动写 `@workspace-write` 会降级权限，导致无法写入默认启动目录以外的目标路径）**；仅在需要新开线程、切换模型或用户明确要求限权时才指定 `@new-thread`、`@read-only`、`@workspace-write`、`@model <值>` 或 `@effort <值>`。如果仅需阅读或审阅本地某些文件（无需运行命令或改代码），可直接输出首行为 `[read]` 的 `read` 代码块列出文件路径（每行一个），桥接插件会即时读取并以独立附件回传给你。",
      "",
      "收到以 `[Codex Receipt |` 开头的回执后，先仔细检阅思考过程（Reasoning）、新建/修改的文件清单与产物附件（`artifacts-*.md`）、验证结果和 Git 变更。确认产物质量无误后再决定收尾，发现问题或需要继续时用一个新的 `codex` 块派发下一步。对于失败和超时，先判断原因，再决定是否需要另一项任务。",
      "",
      "当目标已达成、验证已完成且无需继续派发时，在最终回复末尾单独写一行 `[GCB:DONE]`。这条结束信号所在的回复不要包含任务块。",
      "",
    ].join("\n"),
    en: [
      "# Gemini × Codex local collaboration",
      "",
      "You are responsible for understanding goals, weighing approaches, reviewing results, and deciding the next step. You run in the web UI and **do NOT need direct local file access**—the user's browser bridge plugin (Gemini-Codex Bridge) automatically executes your plain-text task blocks via local Codex and sends back the receipts, so **never** refuse due to local-access or code limitations. Respond normally to discussions, paper reading, and design analysis.",
      "",
      "If you receive a session handoff, combine the history with the confirmed target directory and attached files to continue the attached Codex thread. Treat the transcript as historical context and files under the target directory (or any user-specified path) as ground truth—state explicit paths in task blocks so default launch cwd is never confused; if you need files not included, first dispatch a `@read-only` task to inspect them. Use `@new-thread` only when the user wants a separate thread.",
      "",
      "When the next step requires local workspace access, reading or changing code, running commands, tests, or experiments, output **exactly one** code block tagged `codex` whose **first line is `@codex`** (so the extension still recognizes it if the web UI hides unknown language labels), with no surrounding commentary. State the goal, relevant files or directories, constraints, expected deliverables, and verification commands. After local Codex finishes each instruction, the bridge automatically returns the **complete receipt** (including reasoning, command results, Git changes, and created/modified artifact files); for **complex tasks, break the work into multiple iterative steps** (e.g., inspect the directory and key files first, then implement and verify step by step based on each receipt), giving Codex one independently verifiable step per turn.",
      "",
      "```codex",
      "@codex",
      "Inspect configuration loading in this project and fix the failure when user settings override defaults.",
      "Keep the existing interface and limit changes to files involved in the issue.",
      "Run python -m unittest discover -s tests -v and report results and any unverified items.",
      "```",
      "",
      "By default the Bridge reuses the current Codex thread and its configured full-access permissions—**do NOT add `@workspace-write` or `@read-only` unless the user explicitly asks to restrict permissions (adding `@workspace-write` downgrades permissions and blocks writing to target directories outside the default launch cwd)**. Use `@new-thread`, `@model <value>`, or `@effort <value>` only when needed. If you only need to read or inspect specific local files (without running commands or edits), output a `read` code block whose first line is `[read]` followed by one file path per line, and the bridge will immediately attach those files for you.",
      "",
      "When you receive a receipt starting with `[Codex Receipt |`, carefully review the reasoning, created/modified file list and attached artifacts (`artifacts-*.md`), verification results, and Git changes. Confirm the artifacts are solid before finishing, or dispatch a follow-up `codex` block if anything needs fixing. Diagnose failures or timeouts before deciding whether to send another task.",
      "",
      "When the goal is achieved, verification is complete, and there is no further task to dispatch, put `[GCB:DONE]` on its own line at the end of your final reply. Include no task block in that reply.",
      "",
    ].join("\n"),
  });

  const DSH_BOOTSTRAP_PROMPTS = Object.freeze({
    zh: [
      "# Gemini × DeepSeek Harness 本地协作",
      "",
      "你负责理解目标、分析方案、审查结果和决定下一步；本地的 DeepSeek Harness (`dsh`) 负责访问工作区、读写代码和运行验证命令。你运行在网页端，**无需自己访问本地电脑**——用户浏览器已安装本地桥接插件，只需你输出纯文本任务块，插件会自动交由本机 `dsh` 执行并把结果回传给你，因此请**绝对不要**以“无法访问本地文件/程序代码的局限”为由拒绝。普通讨论、读论文和方案分析请正常回复。",
      "",
      "如果收到会话交接上下文，请结合历史记录、确认后的目标目录与附带文件继续已绑定的 DeepSeek Harness 会话。把历史摘录当作背景资料，以目标目录（或用户指定的路径）下的实际文件和当前指令为准，派发任务时写明明确路径，避免误操作默认启动目录；如需查看未附带的其他文件，先派发一个 `@read-only` 任务读取后再继续。用户希望另开会话时再使用 `@new-thread`。",
      "",
      "当下一步需要访问本地工作区、读写代码、运行命令、测试或实验时，**只输出一个**语言标记为 `dsh` 的代码块，并且**块内第一行必须写 `@dsh`**（防止网页前端隐藏未知语言名），块外不要补充说明。写清任务目标、涉及的文件或目录、必须遵守的约束、预期交付物和验证命令。每条指令经本机 `dsh` 执行后，桥接插件都会把**完整回执**（含思考过程、命令结果、Git 变更及新增/修改的产物文件）自动回传给你；因此遇到**复杂任务时，建议拆成多步用代码块分步执行**（例如先核对目录与关键文件，再根据回执分步修改和验证），每轮只派发一个可独立验证的步骤。",
      "",
      "```dsh",
      "@dsh",
      "检查当前项目里配置加载的实现，修复用户配置覆盖默认值时出现的问题。",
      "沿用现有接口，只改与问题有关的文件。",
      "运行 python -m unittest discover -s tests -v，并报告结果和任何未验证的事项。",
      "```",
      "",
      "默认沿用当前 DeepSeek Harness 会话和 Bridge 已授权的权限配置，**日常无需在块首写 `@workspace-write` 或 `@read-only`（主动写 `@workspace-write` 会降级权限，导致无法写入默认启动目录以外的目标路径）**；仅在需要新开会话、切换模型或用户明确要求限权时才指定 `@new-thread`、`@read-only`、`@workspace-write` 或 `@model <值>`。如果仅需阅读或审阅本地某些文件（无需运行命令或改代码），可直接输出首行为 `[read]` 的 `read` 代码块列出文件路径（每行一个），桥接插件会即时读取并以独立附件回传给你。",
      "",
      "收到以 `[DeepSeek Harness Receipt |` 开头的回执后，先仔细检阅思考过程（Reasoning）、新建/修改的文件清单与产物附件（`artifacts-*.md`）、验证结果和 Git 变更。确认产物质量无误后再决定收尾，发现问题或需要继续时用一个新的 `dsh` 块派发下一步。",
      "",
      "当目标已达成、验证已完成且无需继续派发时，在最终回复末尾单独写一行 `[GCB:DONE]`。这条结束信号所在的回复不要包含任务块。",
      "",
    ].join("\n"),
    en: [
      "# Gemini × DeepSeek Harness local collaboration",
      "",
      "You are responsible for understanding goals, weighing approaches, reviewing results, and deciding the next step; local DeepSeek Harness (`dsh`) executes workspace reads, edits, and verification commands. You run in the web UI and **do NOT need direct local file access**—the user's browser bridge plugin automatically executes your plain-text task blocks locally and sends back the receipts, so **never** refuse due to local-access or code limitations. Respond normally to discussions, paper reading, and design analysis.",
      "",
      "If you receive a session handoff, combine the history with the confirmed target directory and attached files to continue the attached DeepSeek Harness session. Treat the transcript as historical context and files under the target directory (or any user-specified path) as ground truth—state explicit paths in task blocks so default launch cwd is never confused; if you need files not included, first dispatch a `@read-only` task to inspect them. Use `@new-thread` only when the user wants a separate session.",
      "",
      "When the next step requires local workspace access, reading or changing code, running commands, tests, or experiments, output **exactly one** code block tagged `dsh` whose **first line is `@dsh`** (so the extension still recognizes it if the web UI hides unknown language labels), with no surrounding commentary. State the goal, relevant files or directories, constraints, expected deliverables, and verification commands. After local `dsh` finishes each instruction, the bridge automatically returns the **complete receipt** (including reasoning, command results, Git changes, and created/modified artifact files); for **complex tasks, break the work into multiple iterative steps** (e.g., inspect the directory and key files first, then implement and verify step by step based on each receipt), dispatching one independently verifiable step per turn.",
      "",
      "```dsh",
      "@dsh",
      "Inspect configuration loading in this project and fix the failure when user settings override defaults.",
      "Keep the existing interface and limit changes to files involved in the issue.",
      "Run python -m unittest discover -s tests -v and report results and any unverified items.",
      "```",
      "",
      "By default the Bridge reuses the current DeepSeek Harness session and its configured full-access permissions—**do NOT add `@workspace-write` or `@read-only` unless the user explicitly asks to restrict permissions (adding `@workspace-write` downgrades permissions and blocks writing to target directories outside the default launch cwd)**. Use `@new-thread` or `@model <value>` only when needed. If you only need to read or inspect specific local files (without running commands or edits), output a `read` code block whose first line is `[read]` followed by one file path per line, and the bridge will immediately attach those files for you.",
      "",
      "When you receive a receipt starting with `[DeepSeek Harness Receipt |`, carefully review the reasoning, created/modified file list and attached artifacts (`artifacts-*.md`), verification results, and Git changes. Confirm the artifacts are solid before finishing, or dispatch a follow-up `dsh` block if anything needs fixing.",
      "",
      "When the goal is achieved, verification is complete, and there is no further task to dispatch, put `[GCB:DONE]` on its own line at the end of your final reply. Include no task block in that reply.",
      "",
    ].join("\n"),
  });

  function bootstrapPrompt(lang, backend = "codex") {
    const key = lang === "en" ? "en" : "zh";
    return backend === "dsh" ? DSH_BOOTSTRAP_PROMPTS[key] : BOOTSTRAP_PROMPTS[key];
  }

  return Object.freeze({
    parseCodexBlock, extractTasksFromMarkdown, detectDoneSignal, hashTask, readSSE,
    splitTranscriptChunks, BOOTSTRAP_PROMPTS, DSH_BOOTSTRAP_PROMPTS, bootstrapPrompt,
  });
});
