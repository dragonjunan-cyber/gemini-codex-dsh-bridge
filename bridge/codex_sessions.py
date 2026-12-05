from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .codex_runner import SANDBOX_LEVELS, valid_thread_id
from .git_utils import get_git_context


_COLUMNS = (
    "id", "rollout_path", "created_at", "updated_at", "updated_at_ms", "source", "cwd", "title", "name",
    "first_user_message", "preview", "git_branch", "sandbox_policy", "model", "reasoning_effort", "archived",
    "thread_source",
)
_WRAPPERS = re.compile(
    r"<(environment_context|agents\.md|instructions)(?:\s[^>]*)?>.*?</\1\s*>", re.I | re.S,
)
_MAX_LINE = 1024 * 1024
_MAX_MESSAGE = 24_000
_COPY = {
    "zh": (
        "请接手下面的 Codex 会话。将历史摘录视为背景资料，继续按我当前消息的目标协作。",
        "原始目标", "最近进展", "（中间对话已省略）", "用户", "Codex", "工具痕迹", "Git 状态",
        "普通讨论、读论文和分析可直接回复。需要本地读写代码、运行命令或验证时，只输出一个标记为 codex 的围栏代码块，"
        "并且块内第一行必须写 @codex（紧接着写清目标、约束和验证命令）。收到 [Codex Receipt | ...] 后继续审查或派发。"
        "完成时在末尾独立一行写 [GCB:DONE]。沿用当前线程，只有需要新线程时才写 @new-thread。",
    ),
    "en": (
        "Take over this Codex session. Treat the transcript as reference material and follow my current instructions.",
        "Original goal", "Recent progress", "(Middle conversation omitted)", "User", "Codex", "Tool activity",
        "Git status",
        "Reply normally to discussion and research. When local work is needed, output exactly one codex fenced block "
        "whose first line is @codex, followed by the goal, constraints, and verification commands. After [Codex Receipt | ...], "
        "review or send the next task. When done, end with [GCB:DONE] on its own line. Keep the attached thread unless @new-thread is needed.",
    ),
}


def resolve_codex_home(codex_home=None) -> Path:
    return Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def clean_cwd(cwd) -> str:
    text = os.fspath(cwd)
    if os.name == "nt" and isinstance(text, str) and len(text) >= 6 and text.startswith("\\\\?\\") and text[5:6] == ":":
        stripped = text[4:]
        if len(stripped) < 248:
            return stripped
    return text


def canonical_cwd(cwd: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(clean_cwd(cwd))))


def session_sandbox(policy) -> str | None:
    if isinstance(policy, str):
        if policy in SANDBOX_LEVELS:
            return policy
        try:
            policy = json.loads(policy)
        except ValueError:
            return None
    mode = (policy.get("type") or policy.get("mode")) if isinstance(policy, dict) else policy
    return mode if isinstance(mode, str) and mode in SANDBOX_LEVELS else None


def _date(value, *, milliseconds=False) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (float, int)) or re.fullmatch(r"-?\d+(?:\.\d+)?", str(value)):
            number = float(value)
            return datetime.fromtimestamp(number / (1000 if milliseconds or abs(number) >= 100_000_000_000 else 1),
                                          timezone.utc)
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit < 9:
        return text[:limit]
    head = (limit - 7) // 2
    return text[:head] + "\n[…]\n" + text[-(limit - head - 5):]


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _message(content) -> str:
    if isinstance(content, list):
        content = "\n".join(item["text"] for item in content if isinstance(item, dict)
                            and item.get("type") in ("text", "input_text", "output_text")
                            and isinstance(item.get("text"), str))
    return _WRAPPERS.sub("", _text(content)).strip()


def _records(path: Path, lines: int | None = None):
    with path.open("rb") as handle:
        index = 0
        while (lines is None or index < lines) and (line := handle.readline(_MAX_LINE + 1)):
            index += 1
            if len(line) > _MAX_LINE:
                while line and not line.endswith(b"\n"):
                    line = handle.readline(_MAX_LINE + 1)
                yield None
                continue
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                continue  # The active Codex process may still be writing the last line.
            if isinstance(item, dict):
                yield item


def _rollout(home: Path, raw) -> str | None:
    value = _text(raw)
    if not value or "\0" in value:
        return None
    try:
        path = (home / value).resolve()
        return str(path) if path.suffix.lower() == ".jsonl" and path.is_file() else None
    except (OSError, ValueError, RuntimeError):
        return None


def _normalize(row: dict, home: Path) -> dict:
    first = _clip(_message(row.get("first_user_message")), _MAX_MESSAGE)
    title = next((line.splitlines()[0] for key in ("name", "title") if (line := _text(row.get(key)))),
                 first.splitlines()[0] if first else row["id"])
    updated = (_date(row.get("updated_at_ms"), milliseconds=True) or _date(row.get("updated_at")) or
               _date(row.get("created_at")))
    cwd = _text(row.get("cwd"))
    cwd = clean_cwd(os.path.expanduser(cwd))
    cwd = os.path.abspath(cwd) if cwd and "\0" not in cwd and os.path.isabs(cwd) else None
    path = _rollout(home, row.get("rollout_path"))
    policy = row.get("sandbox_policy")
    return {
        "id": row["id"], "title": _clip(title, 240),
        "preview": _clip(" ".join((_message(row.get("preview")) or first).split()), 320),
        "cwd": cwd, "cwd_exists": bool(cwd and os.path.isdir(cwd)), "git_branch": _text(row.get("git_branch")) or None,
        "model": _text(row.get("model")) or None, "reasoning_effort": _text(row.get("reasoning_effort")) or None,
        "updated_at": updated.isoformat().replace("+00:00", "Z") if updated else None,
        "rollout_available": path is not None, "archived": row.get("archived") in (True, 1, "1"),
        "rollout_path": path, "first_user_message": first, "sandbox_policy": policy if isinstance(policy, (str, dict)) else None,
        "source": row.get("source") if isinstance(row.get("source"), (str, dict)) else None,
        "thread_source": _text(row.get("thread_source")) or None,
        "_updated": updated.timestamp() if updated else float("-inf"),
    }


def _sqlite_rows(home: Path, prefix: str | None) -> list[dict]:
    versions = [(int(match[1]), path) for path in home.glob("state_*.sqlite")
                if (match := re.fullmatch(r"state_(\d+)\.sqlite", path.name))]
    if not versions:
        return []
    _, path = max(versions)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        columns = {row["name"] for row in db.execute("PRAGMA table_info(threads)")}
        if not {"id", "cwd"} <= columns:
            return []
        fields = ", ".join(column for column in _COLUMNS if column in columns)
        # Field names come from the fixed allowlist. A parameterized prefix keeps '_' literal.
        where = " WHERE substr(id, 1, ?) = ?" if prefix else ""
        args = (len(prefix), prefix) if prefix else ()
        return [dict(row) for row in db.execute(f"SELECT {fields} FROM threads{where}", args)]


def _rollout_metadata(path: Path) -> dict:
    row = {}
    for event in _records(path, lines=48):
        if event is None or not isinstance(payload := event.get("payload"), dict):
            continue
        kind = event.get("type")
        if kind == "session_meta":
            row.update({**payload, "created_at": payload.get("timestamp") or event.get("timestamp")})
            if isinstance(payload.get("git"), dict):
                row.setdefault("git_branch", payload["git"].get("branch"))
        elif kind == "turn_context":
            for key in ("cwd", "git_branch", "sandbox_policy", "model", "reasoning_effort"):
                if not row.get(key) and payload.get(key):
                    row[key] = payload[key]
            if not row.get("reasoning_effort") and payload.get("effort"):
                row["reasoning_effort"] = payload["effort"]
            if timestamp := payload.get("timestamp") or event.get("timestamp"):
                row["updated_at"] = timestamp
        elif kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
            if not row.get("first_user_message") and (message := _message(payload.get("content"))):
                row["first_user_message"] = message
    return row


def _file_rows(home: Path) -> list[dict]:
    index = {}
    try:
        for row in _records(home / "session_index.jsonl"):
            if row and valid_thread_id(row.get("id")):
                index[row["id"]] = {"id": row["id"], "name": row.get("thread_name"), "updated_at": row.get("updated_at")}
    except OSError:
        pass
    rows = {}
    for folder in ("sessions", "archived_sessions"):
        for path in (home / folder).rglob("*.jsonl"):
            try:
                row = _rollout_metadata(path)
                modified = path.stat().st_mtime
            except OSError:
                continue
            identifier = row.get("id")
            if not valid_thread_id(identifier):
                continue
            if identifier in rows and rows[identifier][0] >= modified:
                continue
            entry = index.get(identifier, {})
            rows[identifier] = (modified, {
                **row, "name": entry.get("name") or row.get("name"),
                "updated_at": entry.get("updated_at") or row.get("updated_at") or row.get("created_at") or modified,
                "rollout_path": str(path), "archived": folder == "archived_sessions",
            })
    return [row for _, row in rows.values()] + [row for identifier, row in index.items() if identifier not in rows]


def _sessions(home: Path, prefix: str | None = None) -> list[dict]:
    try:
        rows = _sqlite_rows(home, prefix)
    except (OSError, sqlite3.Error):
        rows = []
    if not rows:
        rows = _file_rows(home)
    return [_normalize(row, home) for row in rows if valid_thread_id(row.get("id")) and
            (prefix is None or row["id"].startswith(prefix))]


def list_codex_sessions(codex_home=None, *, query="", limit=50, include_archived=False,
                        include_subagents=False, cwd_filter=None) -> list[dict]:
    home = resolve_codex_home(codex_home)
    query = query.strip().casefold()
    scope = canonical_cwd(cwd_filter) if cwd_filter else None
    matches = []
    for row in _sessions(home):
        if row["archived"] and not include_archived:
            continue
        if not include_subagents and any("subagent" in str(row[key]).casefold() for key in ("source", "thread_source")):
            continue
        if scope and (not row["cwd"] or canonical_cwd(row["cwd"]) != scope):
            continue
        if query and not any(query in (row[key] or "").casefold() for key in ("title", "preview", "cwd", "id", "git_branch")):
            continue
        matches.append(row)
    matches.sort(key=lambda row: (row["_updated"], row["id"]), reverse=True)
    private = {"_updated", "first_user_message", "rollout_path", "sandbox_policy"}
    return [{key: value for key, value in row.items() if key not in private} for row in matches[:max(0, limit)]]


def list_recent_workspaces(codex_home=None, *, limit=12, cwd_filter=None) -> list[dict]:
    scope = canonical_cwd(cwd_filter) if cwd_filter else None
    rows = sorted(_sessions(resolve_codex_home(codex_home)),
                  key=lambda row: (row["_updated"], row["id"]), reverse=True)
    workspaces = {}
    for row in rows:
        if not row["cwd_exists"]:
            continue
        key = canonical_cwd(row["cwd"])
        if scope is None or key == scope:
            workspaces.setdefault(key, {"cwd": row["cwd"], "git_branch": row["git_branch"],
                                        "last_used_at": row["updated_at"]})
    return list(workspaces.values())[:max(0, limit)]


def get_codex_session(session_id: str, codex_home=None) -> dict:
    if not valid_thread_id(session_id):
        raise ValueError("Provide a valid Codex session ID or prefix.")
    home = resolve_codex_home(codex_home)
    matches = _sessions(home, session_id)
    exact = next((row for row in matches if row["id"] == session_id), None)
    if not exact and len(matches) > 1:
        raise ValueError("Session prefix is ambiguous. Provide a longer prefix.")
    if not matches:
        raise FileNotFoundError(f"Codex session {session_id!r} was not found.")
    result = exact or matches[0]
    # Older SQLite versions may omit metadata still available in the rollout.
    if result["rollout_path"] and not result["sandbox_policy"]:
        try:
            result["sandbox_policy"] = _rollout_metadata(Path(result["rollout_path"])).get("sandbox_policy")
        except OSError:
            pass
    result.pop("_updated")
    return result


def _tool(payload: dict) -> str:
    name = _text(payload.get("name"))
    arguments = payload.get("arguments") or payload.get("input")
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments)
        except (ValueError, RecursionError):
            args = {}
    else:
        args = arguments
    if isinstance(args, dict):
        command = args.get("cmd") or args.get("command")
        if isinstance(command, list):
            command = command[0] if command else None
        if isinstance(command, str) and command.strip():
            name += " · " + command.split(maxsplit=1)[0].strip("'\"")
    elif not isinstance(arguments, str):
        return _clip(name, 100)
    if name == "apply_patch" and isinstance(arguments, str):
        paths = re.findall(r"^\*\*\* (?:Add|Delete|Update) File: ([^\r\n]+)", arguments, re.M)[:3]
        if paths:
            name += " · " + ", ".join(paths)
    return _clip(name, 100)


def _conversation_entries(rollout_path: str):
    assistant_seen = False
    for record in _records(Path(rollout_path)):
        if record is None:
            yield None
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind, item = record.get("type"), payload.get("type")
        if kind == "response_item" and item == "message" and payload.get("role") in ("user", "assistant"):
            if text := _message(payload.get("content")):
                role = payload["role"]
                assistant_seen = role == "assistant"
                yield role, text
        elif kind == "event_msg":
            if item in ("task_started", "turn_started"):
                assistant_seen = False
            elif item in ("task_complete", "turn_complete") and not assistant_seen:
                if text := _message(payload.get("last_agent_message")):
                    assistant_seen = True
                    yield "assistant", text
        elif kind == "response_item" and item in ("function_call", "custom_tool_call"):
            yield "tool", _tool(payload)


def _track_tool(tools: dict, label: str) -> None:
    if label:
        tools.pop(label, None)
        tools[label] = None
        if len(tools) > 16:
            del tools[next(iter(tools))]


def _conversation(rollout_path: str | None):
    first = []
    recent = deque(maxlen=32)
    tools = {}
    count = calls = 0
    shortened = False
    if not rollout_path:
        return first, recent, tools, count, calls, shortened
    try:
        for entry in _conversation_entries(rollout_path):
            if entry is None:
                shortened = True
                continue
            role, text = entry
            if role == "tool":
                calls += 1
                _track_tool(tools, text)
            else:
                count += 1
                shortened |= len(text) > _MAX_MESSAGE
                entry = (role, _clip(text, _MAX_MESSAGE))
                (first if count <= 2 else recent).append(entry)
    except OSError:
        shortened = True
    return first, recent, tools, count, calls, shortened


def build_full_transcript(session_id, codex_home=None, *, lang="zh", max_bytes=2_000_000,
                          include_bootstrap=True) -> dict:
    return _build_full_transcript(get_codex_session(session_id, codex_home), lang, max_bytes, include_bootstrap)


def _build_full_transcript(session: dict, lang: str, max_bytes: int, include_bootstrap: bool) -> dict:
    if lang not in _COPY:
        raise ValueError("lang must be zh or en.")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer.")
    intro, _, _, _, user, assistant, tool_heading, git_heading, bootstrap = _COPY[lang]
    protocol = bootstrap if include_bootstrap else ""
    available = bool(session["rollout_path"])
    skipped = False
    tools = {}
    calls = count = 0
    head, tail = bytearray(), deque()
    tail_bytes = total = 0

    def add_turn(role, body):
        nonlocal count, tail_bytes, total
        count += 1
        label = user if role == "user" else assistant
        turn = f"### Turn {count} · {label}\n\n{body}\n\n".encode("utf-8", errors="replace")
        total += len(turn)
        room = max_bytes - len(head)
        head.extend(turn[:room])
        if len(turn) > room:
            latest = turn[room:][-max_bytes:]
            tail.append(latest)
            tail_bytes += len(latest)
            while tail_bytes - len(tail[0]) >= max_bytes:
                tail_bytes -= len(tail.popleft())

    if available:
        try:
            for entry in _conversation_entries(session["rollout_path"]):
                if entry is None:
                    skipped = True
                elif entry[0] == "tool":
                    calls += 1
                    _track_tool(tools, entry[1])
                else:
                    add_turn(*entry)
        except OSError:
            available = False
            skipped = False
            calls = count = tail_bytes = total = 0
            head.clear()
            tail.clear()
            tools.clear()
    if not count and session["first_user_message"]:
        add_turn("user", session["first_user_message"])

    git = get_git_context(session["cwd"])
    title = session["title"]
    safe_prefix = re.sub(r"[^a-zA-Z0-9_-]", "-", session["id"][:32]).strip("-") or "history"
    filename = f"codex-session-{safe_prefix}.md"
    zh = lang == "zh"
    metadata = (f"Session: {title}\nSession ID: {session['id']}\ncwd: {session['cwd'] or '—'}\n"
                f"{'Git 分支' if zh else 'Git branch'}: {git['branch'] or session['git_branch'] or '—'}\n"
                f"{'消息数' if zh else 'Messages'}: {count}")
    status = git["status_short"] or "—"
    traces = ", ".join(tools) or "—"
    heading = "Codex 会话历史" if zh else "Codex session transcript"
    bullets = "\n".join("- " + line for line in metadata.splitlines())
    header = (f"# {heading}\n\n{bullets}\n\n## {git_heading}\n\n"
              + "\n".join("    " + line for line in status.splitlines())
              + f"\n\n## {tool_heading} ({calls})\n\n{traces}\n\n")
    if not available:
        header += ("> 本地 rollout 不可用，仅保留会话资料。\n\n" if zh else
                   "> The local rollout is unavailable. Only session metadata is available.\n\n")
    if skipped:
        header += ("> 已跳过超长 rollout 记录。\n\n" if zh else "> Oversized rollout records were skipped.\n\n")
    prefix = header.encode("utf-8", errors="replace")
    over_budget = len(prefix) + total > max_bytes
    if over_budget:
        marker = ("\n\n> […] 历史已按字节上限截断。\n\n" if zh else
                  "\n\n> […] Transcript truncated to the byte limit.\n\n").encode("utf-8")
        if max_bytes <= len(marker):
            content = (prefix + head[:max_bytes])[:max_bytes].decode("utf-8", errors="ignore")
        else:
            room = max_bytes - len(marker)
            front = (room + 1) // 2
            back = room - front
            beginning = (prefix + head[:front])[:front].decode("utf-8", errors="ignore")
            ending = (prefix + head + b"".join(tail))[-back:].decode("utf-8", errors="ignore") if back else ""
            content = beginning + marker.decode("utf-8") + ending
    else:
        content = (prefix + head).decode("utf-8")
    truncated = over_budget or skipped
    if available and not truncated:
        upload = (f"完整历史会话已作为附件 `{filename}` 上传，请先通读附件中的完整历史对话" if zh else
                  f"The full session history is attached as `{filename}`. Read the entire conversation in the attachment")
        if zh:
            upload += "，再按以下协作协议继续协作。" if protocol else "。"
        else:
            upload += " before continuing under the collaboration protocol below." if protocol else "."
    else:
        upload = (f"会话记录已作为附件 `{filename}` 上传。请先阅读附件中的可用历史，再继续协作。" if zh else
                  f"The session record is attached as `{filename}`. Read the available history in the attachment before continuing.")
    attachment_prompt = "\n\n".join(filter(None, [upload, metadata, f"{git_heading}:\n{_clip(status, 1200)}", intro, protocol]))
    inline_prompt = "\n\n".join(filter(None, [intro, content, protocol]))
    return {
        "session": {**session, "rollout_available": available}, "rollout_available": available,
        "filename": filename, "mime_type": "text/markdown", "content": content, "attachment_prompt": attachment_prompt,
        "inline_prompt": inline_prompt if len(inline_prompt.encode("utf-16-le", errors="replace")) // 2 <= 9000 else None,
        "collaboration_protocol": protocol, "message_count": count, "chars": len(content),
        "bytes": len(content.encode("utf-8")), "truncated": truncated, "git": git,
    }


def build_handoff_context(session_id, codex_home=None, *, lang="zh", max_chars=9000, include_bootstrap=True) -> dict:
    return _build_handoff(get_codex_session(session_id, codex_home), lang, max_chars, include_bootstrap)


def _build_handoff(session: dict, lang: str, max_chars: int, include_bootstrap: bool) -> dict:
    if lang not in _COPY:
        raise ValueError("lang must be zh or en.")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be a positive integer.")
    git = get_git_context(session["cwd"])
    first, recent, tools, count, calls, shortened = _conversation(session["rollout_path"])
    intro, goal, progress, omitted, user, assistant, tool_heading, git_heading, bootstrap = _COPY[lang]
    heading = (f"{intro}\n\nSession: {session['title']}\nID: {session['id']}\n"
               f"cwd: {session['cwd'] or '—'}\nBranch: {git['branch'] or session['git_branch'] or '—'}")
    metadata_limit = max(1, max_chars * 35 // 100)
    shortened |= len(heading) > metadata_limit
    heading = _clip(heading, metadata_limit)
    if include_bootstrap:
        rule_limit = min(len(bootstrap), max(1, max_chars // 4))
        shortened |= rule_limit < len(bootstrap)
        heading += "\n\n" + _clip(bootstrap, rule_limit)
    git_status = git["status_short"]
    if git_status:
        limit = max_chars // 10
        shortened |= len(git_status) > limit
        heading += f"\n\n{git_heading}:\n" + _clip(git_status, limit)
    if calls:
        traces = ", ".join(tools)
        limit = max_chars // 12
        shortened |= len(traces) > limit
        heading += f"\n\n{tool_heading} ({calls}): " + _clip(traces, limit)

    budget = max(0, max_chars - len(heading) - len(goal) - len(progress) - len(omitted) - 16)
    fallback = not count and bool(session["first_user_message"])
    if fallback:
        first = [("user", session["first_user_message"])]
    original, latest = [], []
    original_budget = budget // 3 if recent else budget
    for role, body in first:
        label = user if role == "user" else assistant
        room = max(0, original_budget // len(first) - len(label) - 4)
        if room:
            original.append(f"{label}: {_clip(body, room)}")
        shortened |= len(body) > room
    remaining = budget - sum(len(line) + 2 for line in original)
    for role, body in reversed(recent):
        label = user if role == "user" else assistant
        room = min(remaining - len(label) - 4, max(64, budget // 3))
        if room <= 0 or (room < 64 and latest):
            break
        latest.append(f"{label}: {_clip(body, room)}")
        shortened |= len(body) > room
        remaining -= len(latest[-1]) + 2

    included = 0 if fallback else len(original) + len(latest)
    parts = [heading]
    if original:
        parts.append(f"## {goal}\n" + "\n\n".join(original))
    if count > included:
        parts.append(omitted)
    if latest:
        parts.append(f"## {progress}\n" + "\n\n".join(reversed(latest)))
    prompt = "\n\n".join(parts)
    return {"session": session, "message_count": count, "turns_included": included, "git": git,
            "handoff_prompt": _clip(prompt, max_chars), "truncated": shortened or count > included or len(prompt) > max_chars}
