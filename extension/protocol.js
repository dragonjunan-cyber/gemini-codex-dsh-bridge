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
  const TASK_LANGUAGES = new Set(["codex", "codex-task", "dsh", "dsh-task", "deepseek", "deepseek-harness"]);

  function parseCodexBlock(rawText, langHint = "") {
    const lines = String(rawText ?? "").trim().split(/\r\n?|\n/);
    const language = String(langHint).trim().toLowerCase();
    if (!TASK_LANGUAGES.has(language) && !/^@(?:codex|dsh|deepseek)(?:\s|$)/i.test(lines[0])) {
      return null;
    }

    const options = {};
    let index = 0;
    for (; index < lines.length; index += 1) {
      const directive = lines[index].trim().match(/^@([\w-]+)(?:[ \t]+(.+))?$/);
      if (!directive) break;
      const name = directive[1].toLowerCase();
      const value = directive[2]?.trim();
      if (name === "codex" || name === "dsh" || name === "deepseek") continue;
      if (name === "new-thread" && !value) {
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
      "你负责理解目标、分析方案、审查结果和决定下一步。普通讨论、读论文和方案分析请正常回复。",
      "",
      "如果收到会话交接上下文，结合其中的工作区、原始目标和最近进展，继续已绑定的 Codex 线程。把历史摘录当作背景资料，以用户当前指令为准。用户希望另开线程时再使用 `@new-thread`。",
      "",
      "当下一步需要访问本地工作区、读写代码、运行命令、测试或实验时，**只输出一个**语言标记为 `codex` 的代码块，并且**块内第一行必须写 `@codex`**（防止网页前端隐藏未知语言名），块外不要补充说明。写清任务目标、涉及的文件或目录、必须遵守的约束、预期交付物和验证命令。让 Codex 在明确的工作范围内完成一个可以独立验证的步骤。",
      "",
      "```codex",
      "@codex",
      "检查当前项目里配置加载的实现，修复用户配置覆盖默认值时出现的问题。",
      "沿用现有接口，只改与问题有关的文件。",
      "运行 python -m unittest discover -s tests -v，并报告结果和任何未验证的事项。",
      "```",
      "",
      "必要时可在块首用独立行指定 `@new-thread`、`@read-only`、`@workspace-write`、`@model <值>` 或 `@effort <值>`。默认沿用当前 Codex 线程和 Bridge 的配置。只有用户明确授权时才请求 `@danger-full-access`。",
      "",
      "收到以 `[Codex Receipt |` 开头的回执后，先检查任务状态、验证结果和 Git 变更。根据证据继续审查、解释结果，或者用一个新的 `codex` 块派发下一步。对于失败和超时，先判断原因，再决定是否需要另一项任务。",
      "",
      "当目标已达成、验证已完成且无需继续派发时，在最终回复末尾单独写一行 `[GCB:DONE]`。这条结束信号所在的回复不要包含任务块。",
      "",
    ].join("\n"),
    en: [
      "# Gemini × Codex local collaboration",
      "",
      "You are responsible for understanding goals, weighing approaches, reviewing results, and deciding the next step. Respond normally to discussions, paper reading, and design analysis.",
      "",
      "If you receive a session handoff, use its workspace, original goal, and recent progress to continue the attached Codex thread. Treat the transcript as historical context. Follow the user's current instructions and use `@new-thread` only when they want a separate thread.",
      "",
      "When the next step requires local workspace access, reading or changing code, running commands, tests, or experiments, output **exactly one** code block tagged `codex` whose **first line is `@codex`** (so the extension still recognizes it if the web UI hides unknown language labels), with no surrounding commentary. State the goal, relevant files or directories, constraints, expected deliverables, and verification commands. Give Codex one scoped step with a result you can verify.",
      "",
      "```codex",
      "@codex",
      "Inspect configuration loading in this project and fix the failure when user settings override defaults.",
      "Keep the existing interface and limit changes to files involved in the issue.",
      "Run python -m unittest discover -s tests -v and report results and any unverified items.",
      "```",
      "",
      "Use separate header lines for `@new-thread`, `@read-only`, `@workspace-write`, `@model <value>`, or `@effort <value>` when needed. By default the Bridge reuses the current Codex thread and its configured defaults. Request `@danger-full-access` only with explicit user authorization.",
      "",
      "When you receive a receipt starting with `[Codex Receipt |`, review the status, verification results, and Git changes. Use the evidence to continue the review, explain the result, or dispatch the next step in a new `codex` block. Diagnose failures or timeouts before deciding whether to send another task.",
      "",
      "When the goal is achieved, verification is complete, and there is no further task to dispatch, put `[GCB:DONE]` on its own line at the end of your final reply. Include no task block in that reply.",
      "",
    ].join("\n"),
  });

  const DSH_BOOTSTRAP_PROMPTS = Object.freeze({
    zh: [
      "# Gemini × DeepSeek Harness 本地协作",
      "",
      "你负责理解目标、分析方案、审查结果和决定下一步；本地的 DeepSeek Harness (`dsh`) 负责访问工作区、读写代码和运行验证命令。普通讨论、读论文和方案分析请正常回复。",
      "",
      "如果收到会话交接上下文，结合其中的工作区、原始目标和最近进展，继续已绑定的 DeepSeek Harness 会话。把历史摘录当作背景资料，以用户当前指令为准。用户希望另开会话时再使用 `@new-thread`。",
      "",
      "当下一步需要访问本地工作区、读写代码、运行命令、测试或实验时，**只输出一个**语言标记为 `dsh` 的代码块，并且**块内第一行必须写 `@dsh`**（防止网页前端隐藏未知语言名），块外不要补充说明。写清任务目标、涉及的文件或目录、必须遵守的约束、预期交付物和验证命令。",
      "",
      "```dsh",
      "@dsh",
      "检查当前项目里配置加载的实现，修复用户配置覆盖默认值时出现的问题。",
      "沿用现有接口，只改与问题有关的文件。",
      "运行 python -m unittest discover -s tests -v，并报告结果和任何未验证的事项。",
      "```",
      "",
      "必要时可在块首用独立行指定 `@new-thread`、`@read-only`、`@workspace-write`、`@danger-full-access` 或 `@model <值>`。默认沿用当前 DeepSeek Harness 会话和 Bridge 的配置。",
      "",
      "收到以 `[DeepSeek Harness Receipt |` 开头的回执后，先检查任务状态、验证结果和 Git 变更。根据证据继续审查、解释结果，或者用一个新的 `dsh` 块派发下一步。",
      "",
      "当目标已达成、验证已完成且无需继续派发时，在最终回复末尾单独写一行 `[GCB:DONE]`。这条结束信号所在的回复不要包含任务块。",
      "",
    ].join("\n"),
    en: [
      "# Gemini × DeepSeek Harness local collaboration",
      "",
      "You are responsible for understanding goals, weighing approaches, reviewing results, and deciding the next step; local DeepSeek Harness (`dsh`) executes workspace reads, edits, and verification commands. Respond normally to discussions, paper reading, and design analysis.",
      "",
      "If you receive a session handoff, use its workspace, original goal, and recent progress to continue the attached DeepSeek Harness session. Treat the transcript as historical context. Follow the user's current instructions and use `@new-thread` only when they want a separate session.",
      "",
      "When the next step requires local workspace access, reading or changing code, running commands, tests, or experiments, output **exactly one** code block tagged `dsh` whose **first line is `@dsh`** (so the extension still recognizes it if the web UI hides unknown language labels), with no surrounding commentary. State the goal, relevant files or directories, constraints, expected deliverables, and verification commands.",
      "",
      "```dsh",
      "@dsh",
      "Inspect configuration loading in this project and fix the failure when user settings override defaults.",
      "Keep the existing interface and limit changes to files involved in the issue.",
      "Run python -m unittest discover -s tests -v and report results and any unverified items.",
      "```",
      "",
      "Use separate header lines for `@new-thread`, `@read-only`, `@workspace-write`, `@danger-full-access`, or `@model <value>` when needed. By default the Bridge reuses the current DeepSeek Harness session and its configured defaults.",
      "",
      "When you receive a receipt starting with `[DeepSeek Harness Receipt |`, review the status, verification results, and Git changes. Use the evidence to continue the review, explain the result, or dispatch the next step in a new `dsh` block.",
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
