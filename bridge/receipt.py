from __future__ import annotations

import textwrap


MIN_RECEIPT_CHARS = 800
RECEIPT_REMINDER = (
    "[Bridge Reminder] 请简述本次结果；若需继续本地执行，请仅输出一个首行为 @codex 的 ```codex 块；"
    "若已完成，请在末尾独立一行写 [GCB:DONE]。"
)
DSH_RECEIPT_REMINDER = (
    "[Bridge Reminder] 请简述本次结果；若需继续本地执行，请仅输出一个首行为 @dsh 的 ```dsh 块；"
    "若已完成，请在末尾独立一行写 [GCB:DONE]。"
)


def _code(text: str) -> str:
    return textwrap.indent(text, "    ", lambda line: True)


def _tail(text: str, limit: int) -> str:
    marker = "[earlier content truncated]\n"
    remaining = limit - len(_code(marker))
    if len(text) <= limit and len(_code(text)) <= limit:
        return text
    kept = []
    for line in reversed(text[-limit:].splitlines(keepends=True)):
        cost = len(line) + 4
        if cost > remaining:
            if not kept and remaining > 4:
                kept.append(line[-(remaining - 4):])
            break
        kept.append(line)
        remaining -= cost
    return marker + "".join(reversed(kept))


def format_receipt(status: str, duration: float, exit_code: int, thread_id: str | None = None,
                   summary: str = "", commands: list[dict] | None = None,
                   git_changes: dict | None = None, stderr: str = "", max_chars: int = 6000,
                   *, backend: str = "codex") -> str:
    if max_chars < MIN_RECEIPT_CHARS:
        raise ValueError(f"max_chars must be at least {MIN_RECEIPT_CHARS}")

    if backend == "dsh":
        short_id = thread_id[:16] if thread_id else "-"
        header = (f"[DeepSeek Harness Receipt | status: {status} | duration: {duration:.1f}s | "
                  f"exit_code: {exit_code} | session: {short_id}]")
        reminder = DSH_RECEIPT_REMINDER
    else:
        header = (f"[Codex Receipt | status: {status} | duration: {duration:.1f}s | "
                  f"exit_code: {exit_code} | thread: {thread_id[:8] if thread_id else '-'}]")
        reminder = RECEIPT_REMINDER
    summary = summary.strip()
    diagnostics = stderr.strip() if status in ("failed", "timeout") or not summary else ""
    summary = summary or "No final reply."
    commands = commands or []
    command_lines = []
    for command in commands[:10]:
        code = command.get("exit_code")
        text = " ".join(str(command.get("command", "")).splitlines())
        command_lines.append(f"[exit_code: {code if code is not None else '-'}] {text}")
    commands_omitted = len(commands) > len(command_lines)

    git_changes = git_changes or {}
    git_status = git_changes.get("status_short", "")
    git_stat = git_changes.get("diff_stat", "")
    preview = git_changes.get("diff_preview", "")

    def render() -> str:
        sections = [header, "### Summary\n\n" + summary]
        if command_lines or commands_omitted:
            lines = command_lines + (["[commands truncated]"] if commands_omitted else [])
            sections.append("### Commands Run\n\n" + _code("\n".join(lines)))
        if git_status or git_stat or preview:
            git_sections = [f"{label}\n\n{_code(value)}" for label, value in (
                ("`git status --short`", git_status), ("`git diff --stat`", git_stat), ("Diff preview", preview),
            ) if value]
            sections.append("### Git Changes\n\n" + "\n\n".join(git_sections))
        if diagnostics:
            sections.append("### Diagnostics (stderr)\n\n" + _code(diagnostics))
        sections.append(reminder)
        return "\n\n".join(sections)

    diagnostics = _tail(diagnostics, 1600)
    receipt = render()
    if len(receipt) > max_chars and preview:
        original = preview
        marker = "[diff preview truncated]"
        preview = marker
        remaining = max_chars - len(render())
        if remaining > 0:
            excerpt = []
            for line in original[:remaining].splitlines(keepends=True):
                remaining -= len(line) + 4  # Code indent.
                if remaining < 0 or not line.endswith(("\n", "\r")):
                    break
                excerpt.append(line)
            preview = "".join(excerpt) + marker
        receipt = render()

    while len(receipt) > max_chars and command_lines:
        command_lines.pop()
        commands_omitted = True
        receipt = render()

    if len(receipt) > max_chars:
        git_status = _tail(git_status, max_chars // 10)
        git_stat = _tail(git_stat, max_chars // 10)
        diagnostics = _tail(diagnostics, max_chars // 5)
        receipt = render()

    if len(receipt) > max_chars:
        original = summary
        marker = "[summary truncated]"
        summary = marker
        remaining = max_chars - len(render()) - 2
        if remaining > 0:
            summary = original[:remaining].rstrip() + "\n\n" + marker
        receipt = render()

    return receipt[:max_chars]
