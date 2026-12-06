from __future__ import annotations

import json
import os
import re
import subprocess
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .codex_runner import SANDBOX_LEVELS, valid_thread_id
from .codex_sessions import _clip, _date, _text, canonical_cwd, clean_cwd
from .dsh_locator import resolve_dsh_node
from .git_utils import get_git_branch, get_git_context
from .process_args import executable_command
from .workspace_snapshot import collect_workspace_attachments


_MAX_MESSAGE = 24_000
_DSH_COPY = {
    "zh": (
        "请接手下面的 DeepSeek Harness 会话。你运行在网页端，无需自己访问本地电脑——用户浏览器已安装本地桥接插件，只需由你阅读附件并输出纯文本指令块，插件会自动交由本机 DeepSeek Harness 执行并回传结果，因此请绝对不要以“无法访问本地/程序代码的局限”为由拒绝。\n"
        "【重要：本轮仅同步上下文，严禁派发任务】请先通读附件中的历史对话与工作区文件，仅用 3～5 句话简述当前项目状态和已理解的上下文，并回复“上下文已同步，请指示下一步”。本轮严禁输出任何 `@dsh` 代码块，也不要重复执行历史记录中已做过的任务。",
        "原始目标", "最近进展", "（中间对话已省略）", "用户", "DeepSeek Harness", "工具痕迹", "Git 状态",
        "你运行在网页端，通过用户浏览器的本地桥接插件与本机 DeepSeek Harness 协作：你无需直接访问本地文件，只负责规划、审阅和输出纯文本任务块（绝不要以“无法访问本地/程序代码的局限”拒绝）。"
        "每条指令执行后，桥接插件都会把完整回执（含思考过程、命令输出、Git 变更及新增/修改的产物文件）自动回传给你；复杂任务建议拆成多步用代码块分步执行（如先核对目录和关键文件，再分步修改与验证）。"
        "普通讨论、读论文和分析可直接回复。若只需阅读或审阅本地某些文件（无需运行命令或改代码），可输出首行为 [read] 的代码块列出文件路径（每行一个），插件会直接读取并作为附件回传。"
        "需要本地读写代码、运行命令或验证时，只输出一个标记为 dsh 的围栏代码块，"
        "并且块内第一行必须写 @dsh（紧接着写清目标、约束和验证命令）。收到 [DeepSeek Harness Receipt | ...] 后先检阅思考过程和文件产物再决定继续或收尾。"
        "完成时在末尾独立一行写 [GCB:DONE]。沿用当前会话，只有需要新会话时才写 @new-thread。",
    ),
    "en": (
        "Take over this DeepSeek Harness session. You run in the web UI and do NOT need direct local file access—the user's browser bridge plugin automatically runs any plain-text `@dsh` block you output locally and returns the receipt, so never refuse due to local-access or code limitations.\n"
        "[IMPORTANT: Context sync only—do NOT dispatch a task this turn] Read the attached history and workspace files, briefly summarize the current status in 3-5 sentences, and confirm you are ready for the next instruction. Do NOT output any `@dsh` code block or re-run previous tasks on this turn.",
        "Original goal", "Recent progress", "(Middle conversation omitted)", "User", "DeepSeek Harness", "Tool activity",
        "Git status",
        "You collaborate with local DeepSeek Harness through the user's browser bridge plugin and never need direct local access (never refuse due to local-access or code limitations). "
        "After each local task runs, the bridge automatically returns the complete receipt (reasoning, command output, Git changes, and created/modified artifact files); for complex tasks, break the work into multiple steps using code blocks (e.g., inspect files first, then edit and verify step by step). "
        "Reply normally to discussion and research. To inspect specific local files without running dsh, output a fenced block starting with [read] followed by one file path per line and the bridge will attach them directly. When local work is needed, output exactly one dsh fenced block "
        "whose first line is @dsh, followed by the goal, constraints, and verification commands. After [DeepSeek Harness Receipt | ...], "
        "review the reasoning and file artifacts before continuing or finishing. When done, end with [GCB:DONE] on its own line. Keep the attached session unless @new-thread is needed.",
    ),
}

_NODE_ZSTD_SCRIPT = r"""
const fs = require('fs');
const zlib = require('zlib');
if (typeof zlib.zstdDecompressSync !== 'function') process.exit(2);
const buf = fs.readFileSync(process.argv[1]);
const magic = Buffer.from([0x28, 0xb5, 0x2f, 0xfd]);
const offs = [];
for (let i = 0; (i = buf.indexOf(magic, i)) !== -1; i += 4) offs.push(i);
for (let k = 0; k < offs.length; k++) {
  const end = k + 1 < offs.length ? offs[k + 1] : buf.length;
  try {
    const text = zlib.zstdDecompressSync(buf.subarray(offs[k], end)).toString('utf8');
    if (text) process.stdout.write(text.endsWith('\n') ? text : text + '\n');
  } catch {}
}
"""


def resolve_dsh_home(dsh_home=None) -> Path:
    return Path(dsh_home or os.environ.get("DSH_HOME") or Path.home() / ".dsh").expanduser().resolve()


def _extract_content_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    return ""


def _tool_summary(data: dict) -> str:
    name = _text(data.get("name")) or "tool"
    arguments = data.get("arguments")
    args = {}
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
            if isinstance(parsed, dict):
                args = parsed
        except (ValueError, RecursionError):
            args = {}
    elif isinstance(arguments, dict):
        args = arguments
    command = args.get("command") or args.get("cmd")
    if isinstance(command, str) and command.strip():
        return _clip(f"{name} · {command.strip().split(maxsplit=1)[0].strip(chr(39) + chr(34))}", 100)
    path = args.get("path") or args.get("file_path") or args.get("file")
    if isinstance(path, str) and path.strip():
        return _clip(f"{name} · {path.strip()}", 100)
    return _clip(name, 100)


def _decode_zstd_lines(path: Path, dsh_bin: str | None = None) -> list[str]:
    try:
        import zstandard  # type: ignore
    except ImportError:
        zstandard = None

    if zstandard is not None:
        raw = path.read_bytes()
        magic = b"\x28\xb5\x2f\xfd"
        offsets = []
        pos = 0
        while True:
            idx = raw.find(magic, pos)
            if idx == -1:
                break
            offsets.append(idx)
            pos = idx + 4
        dctx = zstandard.ZstdDecompressor()
        chunks: list[str] = []
        for i, start in enumerate(offsets):
            end = offsets[i + 1] if i + 1 < len(offsets) else len(raw)
            try:
                chunks.append(dctx.decompress(raw[start:end]).decode("utf-8", errors="replace"))
            except Exception:
                continue
        return "\n".join(chunks).splitlines()

    node_spec = resolve_dsh_node(dsh_bin)
    if not node_spec:
        return []
    prefix, extra_env = node_spec
    env = os.environ.copy()
    env.update(extra_env)
    try:
        completed = subprocess.run(
            executable_command([*prefix, "-e", _NODE_ZSTD_SCRIPT, str(path)]),
            stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=20, env=env,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    return completed.stdout.splitlines()


def _iter_session_events(path: Path, dsh_bin: str | None = None):
    if path.suffix.lower() == ".jsonl":
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
    elif path.name.lower().endswith(".zstd") or path.suffix.lower() == ".zst":
        lines = _decode_zstd_lines(path, dsh_bin=dsh_bin)
    else:
        return
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(item, dict):
            yield item


def _find_session_files(home: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    root = home / "sessions"
    if not root.is_dir():
        return files
    try:
        for ws_dir in root.iterdir():
            if not ws_dir.is_dir():
                continue
            try:
                for session_dir in ws_dir.iterdir():
                    if not session_dir.is_dir() or not valid_thread_id(session_dir.name):
                        continue
                    for candidate_name in ("session.v4.jsonl.zstd", "session.v4.jsonl", "session.jsonl"):
                        candidate = session_dir / candidate_name
                        if candidate.is_file():
                            files[session_dir.name] = candidate
                            break
            except OSError:
                continue
    except OSError:
        pass
    return files


def _read_workspace_store(home: Path) -> tuple[dict[str, dict], set[str], list[dict]]:
    path = home / "storages" / "workspace.json"
    session_to_ws: dict[str, dict] = {}
    archived: set[str] = set()
    workspaces: list[dict] = []
    if not path.is_file():
        return session_to_ws, archived, workspaces
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return session_to_ws, archived, workspaces
    if not isinstance(data, dict):
        return session_to_ws, archived, workspaces
    global_cfg = data.get("global")
    if isinstance(global_cfg, dict) and isinstance(global_cfg.get("archivedSessionIds"), list):
        archived = {str(sid) for sid in global_cfg["archivedSessionIds"] if isinstance(sid, str)}
    tables = data.get("tables")
    ws_table = tables.get("workspaces") if isinstance(tables, dict) else None
    if isinstance(ws_table, dict):
        for entry in ws_table.values():
            if not isinstance(entry, dict):
                continue
            raw_path = _text(entry.get("path"))
            if not raw_path:
                continue
            workspaces.append(entry)
            sids = entry.get("sessionIds")
            if isinstance(sids, list):
                for sid in sids:
                    if isinstance(sid, str):
                        session_to_ws[sid] = entry
    return session_to_ws, archived, workspaces


def _read_projcache(home: Path) -> dict[str, dict]:
    cache: dict[str, dict] = {}
    folder = home / "storages" / "session_projcache" / "sessions"
    if not folder.is_dir():
        return cache
    try:
        for file in folder.glob("*.json"):
            sid = file.stem
            if not valid_thread_id(sid):
                continue
            try:
                data = json.loads(file.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("record"), dict):
                cache[sid] = data["record"]
    except OSError:
        pass
    return cache


def _row_val(rows: dict, key: str):
    entry = rows.get(key)
    return entry.get("val") if isinstance(entry, dict) else None


def _all_sessions(home: Path, prefix: str | None = None, dsh_bin: str | None = None) -> list[dict]:
    session_files = _find_session_files(home)
    session_to_ws, archived_ids, _ = _read_workspace_store(home)
    projcache = _read_projcache(home)
    all_ids = set(session_files) | set(session_to_ws) | set(projcache)
    results: list[dict] = []

    for sid in all_ids:
        if not valid_thread_id(sid):
            continue
        if prefix is not None and not sid.startswith(prefix):
            continue
        record = projcache.get(sid) or {}
        identity = record.get("identity") if isinstance(record.get("identity"), dict) else {}
        rows = record.get("rows") if isinstance(record.get("rows"), dict) else {}
        ws = session_to_ws.get(sid) or {}
        rollout_file = session_files.get(sid)

        raw_cwd = _text(_row_val(rows, "workingDirectory")) or _text(identity.get("cwd")) or _text(ws.get("path"))
        agent_preset = _text(_row_val(rows, "agentPreset")) or None
        # For headless sessions without projcache yet, peek at first event of session file
        created_at = identity.get("createdAt")
        if (not raw_cwd or agent_preset is None) and rollout_file is not None:
            for event in _iter_session_events(rollout_file, dsh_bin=dsh_bin):
                if event.get("type") == "session":
                    raw_cwd = raw_cwd or _text(event.get("cwd"))
                    created_at = created_at or event.get("createdAt")
                    if agent_preset is None:
                        agent_preset = _text(event.get("agentPreset")) or None
                break

        cwd = clean_cwd(os.path.expanduser(raw_cwd)) if raw_cwd else ""
        cwd = os.path.abspath(cwd) if cwd and "\0" not in cwd and os.path.isabs(cwd) else None
        cwd_exists = bool(cwd and os.path.isdir(cwd))

        title_input = _row_val(rows, "titleInput")
        first_msg = ""
        if isinstance(title_input, dict) and isinstance(title_input.get("first"), dict):
            first_msg = _text(title_input["first"].get("text"))
        title = _text(_row_val(rows, "title")) or (first_msg.splitlines()[0] if first_msg else "") or sid

        perms = _row_val(rows, "permissions")
        sandbox_policy = None
        if isinstance(perms, dict):
            preset = perms.get("preset") or perms.get("sandbox")
            if isinstance(preset, str) and preset in SANDBOX_LEVELS:
                sandbox_policy = preset
        if sandbox_policy is None:
            sm = _row_val(rows, "sandboxMode")
            if isinstance(sm, str) and sm in SANDBOX_LEVELS:
                sandbox_policy = sm

        model_sel = _row_val(rows, "modelSelection")
        model = None
        if isinstance(model_sel, dict) and isinstance(model_sel.get("lastUsed"), dict):
            model = _text(model_sel["lastUsed"].get("model")) or None

        time_ctx = _row_val(rows, "timeContext")
        list_meta = _row_val(rows, "sessionListMetadata")
        mtime = None
        if rollout_file is not None:
            try:
                mtime = rollout_file.stat().st_mtime
            except OSError:
                mtime = None
        updated = (
            _date(list_meta.get("lastPromptAt") if isinstance(list_meta, dict) else None, milliseconds=True)
            or _date(time_ctx.get("lastMessageTime") if isinstance(time_ctx, dict) else None, milliseconds=True)
            or _date(mtime)
            or _date(ws.get("updatedAt"))
            or _date(created_at, milliseconds=True)
        )

        git_branch = get_git_branch(cwd) if cwd_exists else None
        results.append({
            "id": sid,
            "backend": "dsh",
            "title": _clip(title, 240),
            "preview": _clip(" ".join(first_msg.split()), 320),
            "cwd": cwd,
            "cwd_exists": cwd_exists,
            "git_branch": git_branch,
            "model": model,
            "reasoning_effort": None,
            "updated_at": updated.isoformat().replace("+00:00", "Z") if updated else None,
            "rollout_available": rollout_file is not None,
            "archived": sid in archived_ids,
            "rollout_path": str(rollout_file) if rollout_file is not None else None,
            "first_user_message": _clip(first_msg, _MAX_MESSAGE),
            "sandbox_policy": sandbox_policy,
            "agent_preset": agent_preset,
            "headless_resumable": agent_preset is None,
            "source": None,
            "thread_source": None,
            "_updated": updated.timestamp() if updated else float("-inf"),
        })
    return results


def list_dsh_sessions(dsh_home=None, *, query="", limit=50, include_archived=False,
                      include_subagents=False, cwd_filter=None, dsh_bin=None) -> list[dict]:
    del include_subagents
    home = resolve_dsh_home(dsh_home)
    query = query.strip().casefold()
    scope = canonical_cwd(cwd_filter) if cwd_filter else None
    matches = []
    for row in _all_sessions(home, dsh_bin=dsh_bin):
        if row["archived"] and not include_archived:
            continue
        if scope and (not row["cwd"] or canonical_cwd(row["cwd"]) != scope):
            continue
        if query and not any(query in (row[key] or "").casefold() for key in ("title", "preview", "cwd", "id", "git_branch")):
            continue
        matches.append(row)
    matches.sort(key=lambda row: (row["_updated"], row["id"]), reverse=True)
    private = {"_updated", "first_user_message", "rollout_path", "sandbox_policy"}
    return [{key: value for key, value in row.items() if key not in private} for row in matches[:max(0, limit)]]


def list_recent_dsh_workspaces(dsh_home=None, *, limit=12, cwd_filter=None, dsh_bin=None) -> list[dict]:
    home = resolve_dsh_home(dsh_home)
    scope = canonical_cwd(cwd_filter) if cwd_filter else None
    _, _, ws_entries = _read_workspace_store(home)
    candidates: list[tuple[float, str, str | None, str | None]] = []
    for row in _all_sessions(home, dsh_bin=dsh_bin):
        if row["cwd"] and row["cwd_exists"]:
            candidates.append((row["_updated"], row["cwd"], row["git_branch"], row["updated_at"]))
    for entry in ws_entries:
        raw_path = _text(entry.get("path"))
        if not raw_path:
            continue
        cwd = os.path.abspath(clean_cwd(os.path.expanduser(raw_path)))
        if os.path.isdir(cwd):
            dt = _date(entry.get("updatedAt")) or _date(entry.get("createdAt"))
            iso = dt.isoformat().replace("+00:00", "Z") if dt else None
            candidates.append((dt.timestamp() if dt else float("-inf"), cwd, get_git_branch(cwd), iso))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    workspaces: list[dict] = []
    seen: set[str] = set()
    for _, cwd, branch, updated_at in candidates:
        key = canonical_cwd(cwd)
        if (scope and key != scope) or key in seen:
            continue
        seen.add(key)
        workspaces.append({"cwd": cwd, "git_branch": branch, "last_used_at": updated_at})
        if len(workspaces) >= max(0, limit):
            break
    return workspaces


def get_dsh_session(session_id: str, dsh_home=None, *, dsh_bin=None) -> dict:
    if not valid_thread_id(session_id):
        raise ValueError("Provide a valid DeepSeek Harness session ID or prefix.")
    home = resolve_dsh_home(dsh_home)
    matches = _all_sessions(home, prefix=session_id, dsh_bin=dsh_bin)
    exact = next((row for row in matches if row["id"] == session_id), None)
    if not exact and len(matches) > 1:
        raise ValueError("Session prefix is ambiguous. Provide a longer prefix.")
    if not matches:
        raise FileNotFoundError(f"DeepSeek Harness session {session_id!r} was not found.")
    result = exact or matches[0]
    result.pop("_updated", None)
    return result


def _dsh_conversation_entries(rollout_path: str, dsh_bin: str | None = None):
    for event in _iter_session_events(Path(rollout_path), dsh_bin=dsh_bin):
        kind = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        if kind == "user/message":
            source = data.get("source")
            if isinstance(source, dict) and source.get("kind") not in (None, "user"):
                continue
            text = _extract_content_text(data.get("content"))
            if text:
                yield "user", text
        elif kind == "assistant/message":
            message = data.get("message")
            if isinstance(message, dict):
                text = _extract_content_text(message.get("content"))
                if text:
                    yield "assistant", text
        elif kind == "tool/call":
            yield "tool", _tool_summary(data)


def _track_tool(tools: dict[str, None], label: str) -> None:
    if not label:
        return
    tools.pop(label, None)
    tools[label] = None
    if len(tools) > 16:
        del tools[next(iter(tools))]


def _dsh_conversation(rollout_path: str | None, dsh_bin: str | None = None):
    first: list[tuple[str, str]] = []
    recent: deque[tuple[str, str]] = deque(maxlen=32)
    tools: dict[str, None] = {}
    count = calls = 0
    shortened = False
    if not rollout_path:
        return first, recent, tools, count, calls, shortened
    for entry in _dsh_conversation_entries(rollout_path, dsh_bin=dsh_bin):
        if entry[0] == "tool":
            calls += 1
            _track_tool(tools, entry[1])
            continue
        role, text = entry
        count += 1
        shortened |= len(text) > _MAX_MESSAGE
        clipped = (role, _clip(text, _MAX_MESSAGE))
        (first if count <= 2 else recent).append(clipped)
    return first, recent, tools, count, calls, shortened


def build_dsh_handoff(session: dict, lang: str = "zh", max_chars: int = 9000,
                      include_bootstrap: bool = True, dsh_bin: str | None = None) -> dict:
    if lang not in _DSH_COPY:
        raise ValueError("lang must be zh or en.")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be a positive integer.")
    git = get_git_context(session["cwd"])
    first, recent, tools, count, calls, shortened = _dsh_conversation(session["rollout_path"], dsh_bin=dsh_bin)
    intro, goal, progress, omitted, user, assistant, tool_heading, git_heading, bootstrap = _DSH_COPY[lang]
    heading = (
        f"{intro}\n\nSession: {session['title']}\nID: {session['id']}\n"
        f"cwd: {session['cwd'] or '—'}\nBranch: {git['branch'] or session['git_branch'] or '—'}"
    )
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
    return {
        "session": session, "message_count": count, "turns_included": included, "git": git,
        "handoff_prompt": _clip(prompt, max_chars),
        "truncated": shortened or count > included or len(prompt) > max_chars,
    }


def build_dsh_transcript(session: dict, lang: str = "zh", max_bytes: int = 2_000_000,
                         include_bootstrap: bool = True, dsh_bin: str | None = None,
                         files_dir: str | None = None) -> dict:
    if lang not in _DSH_COPY:
        raise ValueError("lang must be zh or en.")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer.")
    intro, _, _, _, user, assistant, tool_heading, git_heading, bootstrap = _DSH_COPY[lang]
    protocol = bootstrap if include_bootstrap else ""
    tools: dict[str, None] = {}
    calls = count = tail_bytes = total = 0
    head = bytearray()
    tail: deque[bytes] = deque()
    available = bool(session["rollout_path"])

    def add_turn(role: str, text: str) -> None:
        nonlocal count, tail_bytes, total
        count += 1
        label = user if role == "user" else assistant
        chunk = f"### Turn {count} · {label}\n\n{text}\n\n".encode("utf-8", errors="replace")
        total += len(chunk)
        if len(head) < max_bytes:
            head.extend(chunk[:max_bytes - len(head)])
        if total > max_bytes:
            latest = chunk[-max_bytes:]
            tail.append(latest)
            tail_bytes += len(latest)
            while tail_bytes - len(tail[0]) >= max_bytes:
                tail_bytes -= len(tail.popleft())

    if available:
        for entry in _dsh_conversation_entries(session["rollout_path"], dsh_bin=dsh_bin):
            if entry[0] == "tool":
                calls += 1
                _track_tool(tools, entry[1])
            else:
                add_turn(*entry)
    if not count and session["first_user_message"]:
        add_turn("user", session["first_user_message"])

    git = get_git_context(session["cwd"])
    title = session["title"]
    safe_prefix = re.sub(r"[^a-zA-Z0-9_-]", "-", session["id"][:32]).strip("-") or "history"
    filename = f"dsh-{safe_prefix}.md"
    zh = lang == "zh"
    metadata = (
        f"Session: {title}\nSession ID: {session['id']}\ncwd: {session['cwd'] or '—'}\n"
        f"{'Git 分支' if zh else 'Git branch'}: {git['branch'] or session['git_branch'] or '—'}\n"
        f"{'消息数' if zh else 'Messages'}: {count}"
    )
    status = git["status_short"] or "—"
    traces = ", ".join(tools) or "—"
    heading = "DeepSeek Harness 会话历史" if zh else "DeepSeek Harness session transcript"
    bullets = "\n".join("- " + line for line in metadata.splitlines())
    header = (
        f"# {heading}\n\n{bullets}\n\n## {git_heading}\n\n"
        + "\n".join("    " + line for line in status.splitlines())
        + f"\n\n## {tool_heading} ({calls})\n\n{traces}\n\n"
    )
    if not available:
        header += ("> 本地会话文件不可用，仅保留会话资料。\n\n" if zh else
                   "> The local session file is unavailable. Only session metadata is available.\n\n")
    ws_att = (
        collect_workspace_attachments(
            session["cwd"],
            mentioned_text=(bytes(head[:16_000]) + b"".join(tail)[-16_000:]).decode("utf-8", errors="ignore"),
            tool_traces=list(tools),
            git_status_short=git["status_short"],
            lang=lang,
            files_dir=files_dir,
        )
        if max_bytes >= 16_384
        else {
            "mode": "empty", "total_files": 0, "total_eligible_files": 0, "included_files": [],
            "files": [], "batch_size": 8, "batch_count": 0, "tree": "", "tree_markdown": "",
            "session_cwd": session["cwd"] or "", "effective_cwd": session["cwd"] or "",
            "retargeted": False, "detected_external_dirs": [],
        }
    )
    effective_target = ws_att.get("effective_cwd") or session["cwd"] or ""
    target_line = (f"目标目录: {effective_target or '—'}" if zh else f"Target directory: {effective_target or '—'}")
    metadata = (
        f"Session: {title}\nSession ID: {session['id']}\n{target_line}\n"
        f"{'Git 分支' if zh else 'Git branch'}: {git['branch'] or session['git_branch'] or '—'}\n"
        f"{'消息数' if zh else 'Messages'}: {count}"
    )
    bullets = "\n".join("- " + line for line in metadata.splitlines())
    header = (
        f"# {heading}\n\n{bullets}\n\n## {git_heading}\n\n"
        + "\n".join("    " + line for line in status.splitlines())
        + f"\n\n## {tool_heading} ({calls})\n\n{traces}\n\n"
    )
    if not available:
        header += ("> 本地会话文件不可用，仅保留会话资料。\n\n" if zh else
                   "> The local session file is unavailable. Only session metadata is available.\n\n")
    ws_md = ws_att["tree_markdown"]
    ws_bytes = ws_md.encode("utf-8", errors="replace") if ws_md else b""
    if len(ws_bytes) > max_bytes // 2:
        ws_bytes = b""

    prefix = header.encode("utf-8", errors="replace")
    over_budget = len(prefix) + total + len(ws_bytes) > max_bytes
    if over_budget:
        marker = ("\n\n> […] 历史已按字节上限截断。\n\n" if zh else
                  "\n\n> […] Transcript truncated to the byte limit.\n\n").encode("utf-8")
        avail_for_history = max(0, max_bytes - len(ws_bytes))
        if avail_for_history <= len(marker):
            content = (prefix + head[:max_bytes])[:max_bytes].decode("utf-8", errors="ignore")
        else:
            room = avail_for_history - len(marker)
            front = (room + 1) // 2
            back = room - front
            beginning = (prefix + head[:front])[:front].decode("utf-8", errors="ignore")
            ending = (prefix + head + b"".join(tail))[-back:].decode("utf-8", errors="ignore") if back else ""
            content = beginning + marker.decode("utf-8") + ending + ws_bytes.decode("utf-8", errors="ignore")
    else:
        content = (prefix + head + ws_bytes).decode("utf-8")
    ws_note = ""
    if ws_att["files"]:
        inc_n = len(ws_att["files"])
        tot_n = ws_att["total_eligible_files"]
        batches = ws_att["batch_count"]
        dir_label = f"`{effective_target}`" if effective_target else ("目标目录" if zh else "the target directory")
        path_rule_zh = f"后续派发本地任务时，请以 {dir_label}（或用户新指定的路径）为准并在指令中写明完整路径，不要误操作历史默认启动目录。"
        path_rule_en = f"For follow-up local tasks, operate on {dir_label} (or any new path the user specifies) using explicit paths—do not confuse it with any old launch cwd."
        if ws_att["mode"] == "all":
            ws_note = (
                f"目标目录 {dir_label} 下的全部 {inc_n} 个代码/文本文件已作为独立附件"
                + (f"（分 {batches} 批）" if batches > 1 else "")
                + f"上传，`{filename}` 中附有目录结构与路径映射。{path_rule_zh}"
                if zh
                else f"All {inc_n} code/text files under {dir_label} are uploaded as individual attachments"
                + (f" (across {batches} batches)" if batches > 1 else "")
                + f", and `{filename}` includes the directory tree and path mapping. {path_rule_en}"
            )
        else:
            ws_note = (
                f"目标目录 {dir_label} 下精选的 {inc_n}/{tot_n} 个相关/核心文件已作为独立附件"
                + (f"（分 {batches} 批）" if batches > 1 else "")
                + f"上传，`{filename}` 中附有完整目录结构；{path_rule_zh} 若需查看未上传的其他文件，请先派发一个 `@read-only` 的 `@dsh` 任务读取后再继续。"
                if zh
                else f"{inc_n}/{tot_n} relevant/key files under {dir_label} are uploaded as individual attachments"
                + (f" (across {batches} batches)" if batches > 1 else "")
                + f", and `{filename}` includes the full directory tree. {path_rule_en} If you need other files not uploaded, first dispatch a `@read-only` `@dsh` task to read them."
            )
    elif ws_att["mode"] == "tree_only":
        tot_n = ws_att["total_eligible_files"]
        dir_label = f"`{effective_target}`" if effective_target else ("目标目录" if zh else "the target directory")
        ws_note = (
            f"目标目录 {dir_label} 下可上传文件较多（共 {tot_n} 个，超过 4 轮分批上传上限），为节省对话轮次本次仅在 `{filename}` 中提供了完整目录结构。"
            f"当你希望阅读或审阅其中某些文件时，只需输出一个首行为 `[read]` 的代码块列出文件路径（每行一个，支持相对或绝对路径），桥接插件会直接读取并作为独立附件回传给你。"
            if zh
            else f"{tot_n} uploadable files were found under {dir_label} (exceeds the 4-batch upload limit), so only the directory tree is included in `{filename}`. "
            f"Whenever you want to inspect specific files, output a fenced code block starting with `[read]` followed by one file path per line (relative or absolute), and the bridge will attach them directly."
        )
    elif ws_bytes:
        ws_note = (
            f"`{filename}` 中附有当前工作区目录结构；如需查看具体文件内容，请先派发一个 `@read-only` 的 `@dsh` 任务读取。"
            if zh
            else f"`{filename}` includes the current workspace directory tree; dispatch a `@read-only` `@dsh` task if you need to inspect specific files."
        )
    if available and not over_budget:
        upload = (f"完整历史会话已作为附件 `{filename}` 上传，请先通读附件中的完整历史对话" if zh else
                  f"The full session history is attached as `{filename}`. Read the entire conversation in the attachment")
        if zh:
            upload += "，再按以下协作协议继续协作。" if protocol else "。"
        else:
            upload += " before continuing under the collaboration protocol below." if protocol else "."
    else:
        upload = (f"会话记录已作为附件 `{filename}` 上传。请先阅读附件中的可用历史，再继续协作。" if zh else
                  f"The session record is attached as `{filename}`. Read the available history in the attachment before continuing.")
    if ws_note:
        upload = f"{upload}\n{ws_note}"
    attachment_prompt = "\n\n".join(filter(None, [upload, metadata, f"{git_heading}:\n{_clip(status, 1200)}", intro, protocol]))
    inline_prompt = "\n\n".join(filter(None, [intro, content, protocol]))
    return {
        "session": {**session, "rollout_available": available}, "rollout_available": available,
        "filename": filename, "mime_type": "text/markdown", "content": content, "attachment_prompt": attachment_prompt,
        "inline_prompt": inline_prompt if (not ws_att["files"] and len(inline_prompt.encode("utf-16-le", errors="replace")) // 2 <= 9000) else None,
        "collaboration_protocol": protocol, "message_count": count, "chars": len(content),
        "bytes": len(content.encode("utf-8")), "truncated": over_budget, "git": git,
        "workspace_files": ws_att["files"],
        "workspace_context": {
            "mode": ws_att["mode"],
            "total_files": ws_att["total_files"],
            "total_eligible_files": ws_att["total_eligible_files"],
            "included_files": ws_att["included_files"],
            "batch_size": ws_att["batch_size"],
            "batch_count": ws_att["batch_count"],
            "session_cwd": ws_att.get("session_cwd", session["cwd"] or ""),
            "effective_cwd": ws_att.get("effective_cwd", session["cwd"] or ""),
            "retargeted": bool(ws_att.get("retargeted")),
            "detected_external_dirs": ws_att.get("detected_external_dirs", []),
        },
    }
