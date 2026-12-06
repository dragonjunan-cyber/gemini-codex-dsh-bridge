from __future__ import annotations

import os
import re
from pathlib import Path

from .git_utils import _read_git, is_git_repo

IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build",
    ".next", ".nuxt", "target", ".idea", ".vscode", ".gradle", ".cache",
    ".DS_Store", "coverage", ".eggs",
}

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".zst", ".bz2",
    ".exe", ".dll", ".so", ".dylib", ".pyd", ".pyc", ".pyo", ".class",
    ".jar", ".whl", ".egg", ".wasm", ".mp3", ".mp4", ".wav", ".avi", ".mov",
    ".ttf", ".otf", ".woff", ".woff2", ".db", ".sqlite", ".sqlite3", ".bin",
    ".dat", ".npy", ".npz", ".pt", ".pth", ".ckpt", ".onnx", ".safetensors",
    ".parquet", ".arrow", ".lock",
}

PRIORITY_FILENAMES = {
    "readme.md", "readme.rst", "readme.txt", "readme",
    "pyproject.toml", "package.json", "cargo.toml", "go.mod",
    "requirements.txt", "makefile", "dockerfile", "agents.md", "claude.md",
}

_EXT_LANG = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "tsx", ".jsx": "jsx", ".json": "json",
    ".md": "markdown", ".yml": "yaml", ".yaml": "yaml", ".toml": "toml",
    ".html": "html", ".htm": "html", ".css": "css", ".sh": "bash",
    ".ps1": "powershell", ".bat": "bat", ".cmd": "bat", ".sql": "sql",
    ".rs": "rust", ".go": "go", ".java": "java", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".cs": "csharp", ".rb": "ruby", ".php": "php",
    ".xml": "xml", ".ini": "ini", ".cfg": "ini", ".env": "dotenv", ".txt": "text",
}

GEMINI_ALLOWED_TEXT_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json", ".md", ".markdown",
    ".txt", ".csv", ".tsv", ".yml", ".yaml", ".toml", ".xml", ".ini", ".cfg", ".conf",
    ".html", ".htm", ".css", ".scss", ".less", ".sh", ".bash", ".zsh", ".ps1", ".bat",
    ".cmd", ".sql", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs",
    ".rb", ".php", ".swift", ".kt", ".scala", ".r", ".tex", ".bib", ".vue", ".svelte",
    ".graphql", ".proto", ".dockerfile", ".makefile", ".gradle", ".properties",
}

GEMINI_ALLOWED_BASENAMES = {
    "readme", "license", "makefile", "dockerfile", "procfile", "gemfile", "rakefile",
    "cmakelists.txt", "requirements.txt", "agents.md", "claude.md",
}

SKIPPED_LOCK_OR_MIN_SUFFIXES = (
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock",
    ".min.js", ".min.css", ".map",
)

_EXT_MIME = {
    ".py": "text/x-python", ".js": "text/javascript", ".mjs": "text/javascript",
    ".cjs": "text/javascript", ".ts": "text/plain", ".tsx": "text/plain", ".jsx": "text/plain",
    ".json": "application/json", ".md": "text/markdown", ".markdown": "text/markdown",
    ".html": "text/html", ".htm": "text/html", ".css": "text/css", ".csv": "text/csv",
    ".xml": "application/xml", ".yml": "text/yaml", ".yaml": "text/yaml",
}

MAX_WORKSPACE_ATTACHMENTS_PER_BATCH = 8
MAX_WORKSPACE_AUTO_BATCHES = 4


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _fence_block(text: str, lang: str = "") -> str:
    runs = re.findall(r"`+", text)
    width = max((len(r) for r in runs), default=2) + 1
    fence = "`" * max(3, width)
    body = text.rstrip("\n")
    return f"{fence}{lang}\n{body}\n{fence}"


def _lang_for(rel_path: str) -> str:
    return _EXT_LANG.get(Path(rel_path).suffix.lower(), "")


def _read_text_file(path: Path, max_bytes: int) -> tuple[str | None, str | None]:
    """Return (text, note). If unreadable/binary/oversized, text is None and note explains why."""
    try:
        st = path.stat()
    except OSError:
        return None, "unreadable"
    if not path.is_file():
        return None, "not a regular file"
    ext = path.suffix.lower()
    if ext in BINARY_EXTENSIONS:
        return None, f"binary file ({st.st_size} bytes)"
    try:
        with path.open("rb") as fh:
            head = fh.read(min(4096, max_bytes + 1))
            if b"\x00" in head:
                return None, f"binary file ({st.st_size} bytes)"
            if st.st_size > max_bytes:
                rest = fh.read(max(0, max_bytes - len(head)))
                raw = head + rest
                text = raw.decode("utf-8", errors="replace")
                return text, f"truncated ({st.st_size} bytes total, showing first {max_bytes} bytes)"
            rest = fh.read(max(0, st.st_size - len(head)))
            raw = head + rest
            return raw.decode("utf-8", errors="replace"), None
    except OSError:
        return None, "unreadable"


def _walk_workspace(cwd: str | None, max_files: int = 4000) -> list[tuple[str, Path, int, int]]:
    """Return list of (rel_path, abs_path, mtime_ns, size) skipping ignored dirs."""
    if not cwd or not os.path.isdir(cwd):
        return []
    root = Path(cwd).resolve()
    entries: list[tuple[str, Path, int, int]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS and not d.endswith(".egg-info"))
        for name in sorted(filenames):
            if len(entries) >= max_files:
                return entries
            full = Path(dirpath) / name
            try:
                if full.is_symlink():
                    continue
                st = full.stat()
            except OSError:
                continue
            rel = _norm_rel(os.path.relpath(full, root))
            entries.append((rel, full, st.st_mtime_ns, st.st_size))
    return entries


def capture_workspace_snapshot(cwd: str | None, *, max_files: int = 4000) -> dict[str, tuple[int, int]]:
    """Capture a lightweight {rel_path: (mtime_ns, size)} snapshot of workspace files."""
    return {rel: (mtime_ns, size) for rel, _, mtime_ns, size in _walk_workspace(cwd, max_files=max_files)}


def diff_workspace_snapshots(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
    reported_files: list[str] | None = None,
    cwd: str | None = None,
) -> dict[str, list[str]]:
    """Compute created, modified, and deleted relative paths between two snapshots + runner events."""
    created = set()
    modified = set()
    deleted = set()

    for rel, meta in after.items():
        if rel not in before:
            created.add(rel)
        elif before[rel] != meta:
            modified.add(rel)
    for rel in before:
        if rel not in after:
            deleted.add(rel)

    root = Path(cwd).resolve() if cwd and os.path.isdir(cwd) else None
    for raw in reported_files or ():
        if not isinstance(raw, str) or not raw.strip():
            continue
        candidate = raw.strip()
        rel = None
        if root is not None:
            p = Path(candidate)
            if not p.is_absolute():
                p = (root / p).resolve()
            else:
                try:
                    p = p.resolve()
                except OSError:
                    continue
            try:
                rel = _norm_rel(str(p.relative_to(root)))
            except ValueError:
                rel = str(p)
        else:
            rel = _norm_rel(candidate)
        if not rel or rel in created or rel in modified or rel in deleted:
            continue
        target_file = Path(rel) if Path(rel).is_absolute() else (root / rel if root is not None else None)
        if target_file is not None and not target_file.exists():
            if rel in before:
                deleted.add(rel)
        elif rel in before:
            modified.add(rel)
        else:
            created.add(rel)

    return {
        "created": sorted(created),
        "modified": sorted(modified),
        "deleted": sorted(deleted),
    }


_SYSTEM_DIR_PREFIXES_WIN = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)", "c:\\programdata",
    "c:\\$recycle.bin", "c:\\system volume information",
)
_SYSTEM_DIR_PREFIXES_POSIX = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/system", "/library", "/proc", "/sys", "/dev")


def _is_system_dir(path: Path) -> bool:
    s = str(path).lower() if os.name == "nt" else str(path)
    prefixes = _SYSTEM_DIR_PREFIXES_WIN if os.name == "nt" else _SYSTEM_DIR_PREFIXES_POSIX
    for pref in prefixes:
        if s == pref or s.startswith(pref + os.sep) or s.startswith(pref + "/"):
            return True
    return False


def extract_target_dirs_from_text(text: str, cwd: str | None = None) -> list[Path]:
    """Extract candidate external directories referenced in a task prompt (never OS/system dirs)."""
    if not text or not text.strip():
        return []
    cwd_root = Path(cwd).resolve() if cwd and os.path.isdir(cwd) else None
    seen: set[str] = set()
    dirs: list[Path] = []
    pattern = _WIN_ABS_PATH_RE if os.name == "nt" else _POSIX_ABS_PATH_RE
    candidates = list(pattern.findall(text))
    if os.name == "nt":
        candidates.extend(_POSIX_ABS_PATH_RE.findall(text))
    for raw in candidates:
        cleaned = raw.rstrip(".,;:!?/\\")
        if not cleaned or len(cleaned) < 4:
            continue
        p = Path(cleaned)
        # If it looks like a file path (has suffix and is not an existing dir), watch its parent directory.
        target = p.parent if (p.suffix and not p.is_dir()) else p
        try:
            target = target.resolve()
        except OSError:
            continue
        # Never scan filesystem root (e.g. C:\ or /) or OS system directories.
        if target.parent == target or _is_system_dir(target):
            continue
        if cwd_root is not None:
            try:
                target.relative_to(cwd_root)
                continue
            except ValueError:
                pass
        key = str(target).lower() if os.name == "nt" else str(target)
        if key not in seen:
            seen.add(key)
            dirs.append(target)
    return dirs


def capture_multi_snapshot(cwd: str | None, extra_dirs: list[Path] | None = None, *, max_files: int = 4000) -> dict[str, tuple[int, int]]:
    """Capture snapshot of `cwd` plus any existing external target directories."""
    snap = capture_workspace_snapshot(cwd, max_files=max_files)
    for d in extra_dirs or ():
        if d.is_dir():
            for rel, full, mtime_ns, size in _walk_workspace(str(d), max_files=500):
                snap[str(full)] = (mtime_ns, size)
    return snap


def build_task_artifacts(
    cwd: str | None,
    file_changes: dict[str, list[str]] | None,
    *,
    task_id: str = "",
    backend: str = "codex",
    max_total_bytes: int = 300_000,
    max_file_bytes: int = 60_000,
    inline_max_chars: int = 2200,
    batch_size: int = MAX_WORKSPACE_ATTACHMENTS_PER_BATCH,
) -> dict | None:
    """Build both individual uploadable files and a Markdown summary bundle for Gemini to review."""
    if not file_changes:
        return None
    created = list(file_changes.get("created") or [])
    modified = list(file_changes.get("modified") or [])
    deleted = list(file_changes.get("deleted") or [])
    if not (created or modified or deleted):
        return None

    root = Path(cwd).resolve() if cwd and os.path.isdir(cwd) else None
    git_repo = bool(root and is_git_repo(str(root)))
    short_id = re.sub(r"[^a-zA-Z0-9_-]", "", task_id[:8]) or "latest"
    prefix = "dsh" if backend == "dsh" else "codex"
    filename = f"{prefix}-artifacts-{short_id}.md"

    def resolve_path(entry: str) -> Path | None:
        p = Path(entry)
        if p.is_absolute():
            return p
        return (root / entry) if root is not None else None

    def display_rel(entry: str) -> str:
        p = Path(entry)
        if p.is_absolute():
            return p.name
        return _norm_rel(entry)

    sections = [
        f"# Task Artifacts for Review ({prefix} · {short_id})",
        "",
        f"- Created: {len(created)}",
        f"- Modified: {len(modified)}",
        f"- Deleted: {len(deleted)}",
        "",
    ]

    used_bytes = len("\n".join(sections).encode("utf-8"))
    included_files: list[str] = []
    omitted_files: list[str] = []
    individual_files: list[dict] = []
    used_attachment_names: set[str] = set()

    def unique_att_name(entry: str) -> str:
        base = _attachment_filename(display_rel(entry))
        if base not in used_attachment_names:
            used_attachment_names.add(base)
            return base
        stem, suffix = Path(base).stem, Path(base).suffix
        idx = 2
        while f"{stem}_{idx}{suffix}" in used_attachment_names:
            idx += 1
        name = f"{stem}_{idx}{suffix}"
        used_attachment_names.add(name)
        return name

    def append_file(entry: str, tag: str) -> None:
        nonlocal used_bytes
        full = resolve_path(entry)
        if full is None:
            omitted_files.append(entry)
            return
        text, note = _read_text_file(full, max_file_bytes)
        header = f"## [{tag}] `{entry}`"
        if text is None:
            block = f"{header}\n\n> ({note or 'skipped'})\n"
        else:
            # Collect as standalone uploadable file for Gemini Web if text/code.
            ext = full.suffix.lower()
            if not (note and note.startswith("binary")) and len(individual_files) < 40:
                individual_files.append({
                    "rel_path": entry,
                    "filename": unique_att_name(entry),
                    "mime_type": _EXT_MIME.get(ext, "text/plain"),
                    "content": text,
                    "status": tag.lower(),
                    "bytes": len(text.encode("utf-8", errors="replace")),
                })
            body = text
            lang = _lang_for(str(full))
            if tag == "Modified" and git_repo and root is not None and not Path(entry).is_absolute() and len(text) > 12_000:
                diff_text, _ = _read_git(
                    str(root), "diff", "--no-color", "--no-ext-diff", "--", entry, limit=max_file_bytes
                )
                if diff_text.strip():
                    body = diff_text
                    lang = "diff"
                    note = "unified diff (file > 12 KB)"
            note_line = f"> Note: {note}\n\n" if note else ""
            block = f"{header}\n\n{note_line}{_fence_block(body, lang)}\n"
        block_bytes = len(block.encode("utf-8"))
        if used_bytes + block_bytes > max_total_bytes:
            omitted_files.append(entry)
            return
        sections.append(block)
        used_bytes += block_bytes
        included_files.append(entry)

    for entry in created:
        append_file(entry, "Created")
    for entry in modified:
        append_file(entry, "Modified")
    if deleted:
        sections.append("## [Deleted]\n\n" + "\n".join(f"- `{rel}`" for rel in deleted) + "\n")
    if omitted_files:
        sections.append("## [Omitted due to size limit]\n\n" + "\n".join(f"- `{rel}`" for rel in omitted_files) + "\n")

    content = "\n".join(sections).strip() + "\n"

    # Compact inline preview for small created/modified artifacts (especially non-Git created files).
    inline_parts: list[str] = []
    inline_chars = 0
    for tag, group in (("Created", created), ("Modified", modified)):
        for entry in group:
            if inline_chars >= inline_max_chars:
                break
            full = resolve_path(entry)
            if full is None:
                continue
            text, note = _read_text_file(full, min(max_file_bytes, 4000))
            if text is None:
                piece = f"[{tag}] {entry} ({note or 'binary'})"
            else:
                room = inline_max_chars - inline_chars - len(entry) - 40
                if room < 120:
                    break
                excerpt = text if len(text) <= room else text[:room].rstrip() + "\n[truncated]"
                piece = f"[{tag}] {entry}\n{excerpt}"
            inline_parts.append(piece)
            inline_chars += len(piece) + 2

    batch_count = (len(individual_files) + batch_size - 1) // batch_size if individual_files else 0
    return {
        "filename": filename,
        "mime_type": "text/markdown",
        "content": content,
        "files": individual_files,
        "batch_size": batch_size,
        "batch_count": batch_count,
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "included_files": included_files,
        "omitted_files": omitted_files,
        "inline_preview": "\n\n".join(inline_parts),
        "bytes": len(content.encode("utf-8")),
    }


def _extract_dirty_paths(git_status_short: str) -> set[str]:
    dirty: set[str] = set()
    for line in (git_status_short or "").splitlines():
        if len(line) < 4 or line.startswith("["):
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        raw = raw.strip('"')
        if raw:
            dirty.add(_norm_rel(raw))
    return dirty


def build_workspace_context(
    cwd: str | None,
    *,
    mentioned_text: str = "",
    tool_traces: list[str] | None = None,
    git_status_short: str = "",
    lang: str = "zh",
    all_files_max_count: int = 25,
    all_files_max_bytes: int = 200_000,
    selected_max_bytes: int = 250_000,
    max_file_bytes: int = 40_000,
    max_tree_entries: int = 200,
) -> dict:
    """Build workspace directory tree and adaptive file contents for session handoff.

    - If the workspace has <= all_files_max_count readable text files and total size <= all_files_max_bytes,
      include ALL text files directly.
    - Otherwise, prioritize files mentioned in the session/tools, git-dirty files, key project files (README,
      pyproject.toml, package.json, etc.), and recently modified files within selected_max_bytes.
    """
    zh = lang == "zh"
    entries = _walk_workspace(cwd, max_files=4000)
    if not entries:
        return {
            "mode": "empty",
            "total_files": 0,
            "total_text_files": 0,
            "included_files": [],
            "tree": "",
            "markdown": "",
        }

    # 1. Directory tree listing
    tree_lines = [rel for rel, _, _, _ in entries[:max_tree_entries]]
    if len(entries) > max_tree_entries:
        more = len(entries) - max_tree_entries
        tree_lines.append(f"... (+{more} more files)" if not zh else f"...（其余 {more} 个文件已省略）")
    tree_text = "\n".join(tree_lines)

    # 2. Identify readable text files
    text_entries: list[tuple[str, Path, int, int]] = []
    total_text_bytes = 0
    for rel, full, mtime_ns, size in entries:
        if full.suffix.lower() in BINARY_EXTENSIONS or size > max_file_bytes:
            continue
        text_entries.append((rel, full, mtime_ns, size))
        total_text_bytes += size

    include_all = len(text_entries) <= all_files_max_count and total_text_bytes <= all_files_max_bytes
    mode = "all" if include_all else "selected"

    if include_all:
        ordered = text_entries
        byte_budget = all_files_max_bytes + 50_000
    else:
        haystack = (mentioned_text or "") + "\n" + "\n".join(tool_traces or ())
        haystack_lower = haystack.lower()
        dirty_paths = _extract_dirty_paths(git_status_short)
        basename_counts: dict[str, int] = {}
        for rel, _, _, _ in text_entries:
            base = Path(rel).name.lower()
            basename_counts[base] = basename_counts.get(base, 0) + 1

        def score(item: tuple[str, Path, int, int]) -> tuple[int, int]:
            rel, _, mtime_ns, _ = item
            rel_lower = rel.lower()
            base = Path(rel).name.lower()
            priority = 0
            if rel_lower in haystack_lower or (basename_counts.get(base, 0) == 1 and len(base) >= 4 and base in haystack_lower):
                priority += 100
            if rel in dirty_paths:
                priority += 80
            if base in PRIORITY_FILENAMES and "/" not in rel:
                priority += 60
            elif base in PRIORITY_FILENAMES:
                priority += 30
            return (priority, mtime_ns)

        ordered = sorted(text_entries, key=score, reverse=True)
        byte_budget = selected_max_bytes

    included_files: list[str] = []
    file_blocks: list[str] = []
    used_bytes = 0
    max_selected_count = len(ordered) if include_all else 20

    for rel, full, _, _ in ordered:
        if len(included_files) >= max_selected_count:
            break
        text, note = _read_text_file(full, max_file_bytes)
        if text is None:
            continue
        note_line = f"> Note: {note}\n\n" if note else ""
        block = f"### `{rel}`\n\n{note_line}{_fence_block(text, _lang_for(rel))}\n"
        block_bytes = len(block.encode("utf-8"))
        if used_bytes + block_bytes > byte_budget:
            if not included_files and byte_budget > 2000:
                clipped = text[: max(500, byte_budget - 500)].rstrip() + "\n[truncated]"
                block = f"### `{rel}`\n\n{_fence_block(clipped, _lang_for(rel))}\n"
                file_blocks.append(block)
                included_files.append(rel)
                used_bytes += len(block.encode("utf-8"))
            continue
        file_blocks.append(block)
        included_files.append(rel)
        used_bytes += block_bytes

    tree_heading = "工作区目录结构" if zh else "Workspace Directory Tree"
    if mode == "all":
        files_heading = (
            f"工作区文件内容（目录文件较少，已全部附带 {len(included_files)} 个文本文件）"
            if zh
            else f"Workspace Files (All {len(included_files)} text files included)"
        )
    else:
        files_heading = (
            f"工作区核心文件内容（共 {len(text_entries)} 个文本文件，已精选附带 {len(included_files)} 个提及/近期改动/核心文件）"
            if zh
            else f"Key Workspace Files ({len(included_files)} of {len(text_entries)} text files included)"
        )

    parts = [
        f"## {tree_heading} ({len(entries)})\n\n" + _fence_block(tree_text, "text"),
    ]
    if file_blocks:
        parts.append(f"## {files_heading}\n\n" + "\n".join(file_blocks))

    return {
        "mode": mode,
        "total_files": len(entries),
        "total_text_files": len(text_entries),
        "included_files": included_files,
        "tree": tree_text,
        "markdown": "\n\n".join(parts) + "\n\n",
    }


def _is_gemini_uploadable_text(rel: str, full: Path, size: int, max_file_bytes: int) -> bool:
    if size <= 0 or size > max_file_bytes:
        return False
    lower = rel.lower()
    if lower.endswith(SKIPPED_LOCK_OR_MIN_SUFFIXES):
        return False
    ext = full.suffix.lower()
    base = full.name.lower()
    if ext in BINARY_EXTENSIONS:
        return False
    return ext in GEMINI_ALLOWED_TEXT_EXTENSIONS or base in GEMINI_ALLOWED_BASENAMES


def _attachment_filename(rel: str) -> str:
    """Flatten nested relative paths with '__' so Gemini shows directory context without collisions."""
    clean = _norm_rel(rel)
    if "/" not in clean:
        return clean
    return clean.replace("/", "__")


_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]:\\[^\s\"'`<>|*?,;；，。()（）\[\]【】]+)")
_POSIX_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])(/(?:Users|home|workspace|workspaces|tmp|var|opt|srv|mnt)/[^\s\"'`<>|*?,;；，。()（）\[\]【】]+)")


def _extract_referenced_external_paths(mentioned_text: str, tool_traces: list[str] | None, cwd: str | None) -> tuple[list[Path], list[Path]]:
    """Find existing external directories and files explicitly referenced in session text/tools."""
    haystack = (mentioned_text or "") + "\n" + "\n".join(tool_traces or ())
    if not haystack.strip():
        return [], []
    cwd_root = Path(cwd).resolve() if cwd and os.path.isdir(cwd) else None
    seen: set[str] = set()
    dirs: list[Path] = []
    files: list[Path] = []
    pattern = _WIN_ABS_PATH_RE if os.name == "nt" else _POSIX_ABS_PATH_RE
    candidates = list(pattern.findall(haystack))
    if os.name == "nt":
        candidates.extend(_POSIX_ABS_PATH_RE.findall(haystack))
    for raw in candidates:
        cleaned = raw.rstrip(".,;:!?/\\")
        if not cleaned or len(cleaned) < 4:
            continue
        try:
            p = Path(cleaned).resolve()
        except OSError:
            continue
        key = str(p).lower() if os.name == "nt" else str(p)
        if key in seen:
            continue
        if cwd_root is not None:
            try:
                p.relative_to(cwd_root)
                continue  # Already inside cwd.
            except ValueError:
                pass
        try:
            if p.is_file():
                seen.add(key)
                files.append(p)
            elif p.is_dir():
                seen.add(key)
                dirs.append(p)
        except OSError:
            continue
    return dirs, files


def _any_cwd_file_mentioned(entries: list[tuple[str, Path, int, int]], mentioned_text: str, tool_traces: list[str] | None) -> bool:
    haystack = ((mentioned_text or "") + "\n" + "\n".join(tool_traces or ())).lower()
    if not haystack.strip():
        return False
    for rel, _, _, _ in entries:
        if rel.lower() in haystack:
            return True
        base = Path(rel).name.lower()
        if len(base) >= 5 and "." in base and base in haystack:
            return True
    return False


def collect_workspace_attachments(
    cwd: str | None,
    *,
    mentioned_text: str = "",
    tool_traces: list[str] | None = None,
    git_status_short: str = "",
    lang: str = "zh",
    files_dir: str | None = None,
    max_total_files: int | None = None,
    max_total_bytes: int = 2_000_000,
    max_file_bytes: int = 500_000,
    batch_size: int = MAX_WORKSPACE_ATTACHMENTS_PER_BATCH,
    max_auto_batches: int = MAX_WORKSPACE_AUTO_BATCHES,
    max_tree_entries: int = 400,
) -> dict:
    """Collect workspace directory tree and standalone uploadable files for Gemini Web.

    - If `files_dir == '__none__'`, skip uploading workspace files (keep directory tree only).
    - If `files_dir` is an explicit directory path, upload eligible files from that directory directly.
    - Otherwise, if the session explicitly references existing external directories/files (e.g. D:\\try)
      while none of `cwd`'s files are mentioned, suggest/retarget to those referenced paths (`retargeted=True`)
      so the UI can ask the user to confirm or override the directory.
    - When eligible files fit within `max_auto_batches` batches (default 4 batches × 8 = 32 files) and
      `max_total_bytes`, upload all eligible files as individual attachments (`mode='all'`).
    - When eligible files exceed `max_auto_batches` batches (and `max_total_files` is not explicitly overridden),
      return ONLY the directory tree (`mode='tree_only'`, `files=[]`) so Gemini can selectively request files
      using a `[read]` block without wasting many upload turns.
    """
    zh = lang == "zh"
    session_cwd = cwd or ""
    entries = _walk_workspace(cwd, max_files=4000)
    retargeted = False
    detected_external_dirs: list[str] = []
    effective_root_label = session_cwd

    explicit_dir = (files_dir or "").strip()
    if explicit_dir == "__none__":
        tree_lines = [rel for rel, _, _, _ in entries[:max_tree_entries]]
        tree_text = "\n".join(tree_lines)
        tree_heading = "工作区目录结构" if zh else "Workspace Directory Tree"
        tree_md = f"## {tree_heading} ({len(entries)})\n\n" + _fence_block(tree_text, "text") + "\n\n" if tree_text else ""
        return {
            "mode": "none",
            "total_files": len(entries),
            "total_eligible_files": 0,
            "included_files": [],
            "files": [],
            "batch_size": batch_size,
            "batch_count": 0,
            "tree": tree_text,
            "tree_markdown": tree_md,
            "session_cwd": session_cwd,
            "effective_cwd": "",
            "retargeted": False,
            "detected_external_dirs": [],
        }

    if explicit_dir:
        expanded = os.path.expanduser(explicit_dir)
        if not os.path.isdir(expanded):
            raise ValueError(f"指定的附件目录不存在：{explicit_dir}")
        resolved_dir = str(Path(expanded).resolve())
        effective_root_label = resolved_dir
        entries = _walk_workspace(resolved_dir, max_files=4000)
    else:
        ext_dirs, ext_files = _extract_referenced_external_paths(mentioned_text, tool_traces, cwd)
        detected_external_dirs = [str(d) for d in ext_dirs]
        if (ext_dirs or ext_files) and not _any_cwd_file_mentioned(entries, mentioned_text, tool_traces):
            retargeted_entries: list[tuple[str, Path, int, int]] = []
            seen_paths: set[str] = set()
            if ext_dirs:
                primary_dir = ext_dirs[0]
                effective_root_label = str(primary_dir)
                for rel, full, mtime_ns, size in _walk_workspace(str(primary_dir), max_files=4000):
                    key = str(full).lower() if os.name == "nt" else str(full)
                    seen_paths.add(key)
                    retargeted_entries.append((rel, full, mtime_ns, size))
            for full in ext_files:
                key = str(full).lower() if os.name == "nt" else str(full)
                if key in seen_paths:
                    continue
                try:
                    st = full.stat()
                except OSError:
                    continue
                seen_paths.add(key)
                rel = full.name
                if ext_dirs:
                    try:
                        rel = _norm_rel(str(full.relative_to(ext_dirs[0])))
                    except ValueError:
                        rel = full.name
                else:
                    effective_root_label = str(full.parent)
                retargeted_entries.append((rel, full, st.st_mtime_ns, st.st_size))
            if retargeted_entries:
                entries = retargeted_entries
                retargeted = True

    if not entries:
        return {
            "mode": "empty",
            "total_files": 0,
            "total_eligible_files": 0,
            "included_files": [],
            "files": [],
            "batch_size": batch_size,
            "batch_count": 0,
            "tree": "",
            "tree_markdown": "",
            "session_cwd": session_cwd,
            "effective_cwd": effective_root_label,
            "retargeted": retargeted,
            "detected_external_dirs": detected_external_dirs,
        }

    tree_lines = [rel for rel, _, _, _ in entries[:max_tree_entries]]
    if len(entries) > max_tree_entries:
        more = len(entries) - max_tree_entries
        tree_lines.append(f"... (+{more} more files)" if not zh else f"...（其余 {more} 个文件已省略）")
    tree_text = "\n".join(tree_lines)

    eligible: list[tuple[str, Path, int, int]] = []
    total_eligible_bytes = 0
    for rel, full, mtime_ns, size in entries:
        if _is_gemini_uploadable_text(rel, full, size, max_file_bytes):
            eligible.append((rel, full, mtime_ns, size))
            total_eligible_bytes += size

    auto_limit = max(1, batch_size * max_auto_batches)
    if max_total_files is None and (len(eligible) > auto_limit or total_eligible_bytes > max_total_bytes):
        tree_heading = "目标目录结构" if zh else "Target Directory Tree"
        note = (
            f"> 目录内可上传文件共 {len(eligible)} 个（超过 {max_auto_batches} 轮分批上限），本次仅提供目录结构；"
            f"请按需使用 `[read]` 代码块列出要阅读的文件路径，桥接插件会自动回传对应文件附件。"
            if zh
            else f"> {len(eligible)} uploadable files found (exceeds the {max_auto_batches}-batch limit), so only the directory tree is included. "
            f"Use a `[read]` code block listing the file paths you want to inspect and the bridge will attach them."
        )
        return {
            "mode": "tree_only",
            "total_files": len(entries),
            "total_eligible_files": len(eligible),
            "included_files": [],
            "files": [],
            "batch_size": batch_size,
            "batch_count": 0,
            "max_auto_batches": max_auto_batches,
            "tree": tree_text,
            "tree_markdown": f"## {tree_heading} ({len(entries)})\n\n{note}\n\n" + _fence_block(tree_text, "text") + "\n\n",
            "session_cwd": session_cwd,
            "effective_cwd": effective_root_label,
            "retargeted": retargeted,
            "detected_external_dirs": detected_external_dirs,
        }

    effective_max_files = max_total_files if max_total_files is not None else auto_limit
    include_all = len(eligible) <= effective_max_files and total_eligible_bytes <= max_total_bytes
    mode = "all" if include_all else "selected"

    if include_all:
        ordered = eligible
    else:
        haystack = ((mentioned_text or "") + "\n" + "\n".join(tool_traces or ())).lower()
        dirty_paths = _extract_dirty_paths(git_status_short)
        basename_counts: dict[str, int] = {}
        for rel, _, _, _ in eligible:
            base = Path(rel).name.lower()
            basename_counts[base] = basename_counts.get(base, 0) + 1

        def score(item: tuple[str, Path, int, int]) -> tuple[int, int]:
            rel, _, mtime_ns, _ = item
            rel_lower = rel.lower()
            base = Path(rel).name.lower()
            priority = 0
            if rel_lower in haystack or (basename_counts.get(base, 0) == 1 and len(base) >= 4 and base in haystack):
                priority += 100
            if rel in dirty_paths:
                priority += 80
            if base in PRIORITY_FILENAMES and "/" not in rel:
                priority += 60
            elif base in PRIORITY_FILENAMES:
                priority += 30
            return (priority, mtime_ns)

        ordered = sorted(eligible, key=score, reverse=True)

    files: list[dict] = []
    used_bytes = 0
    for rel, full, _, _ in ordered:
        if len(files) >= effective_max_files:
            break
        text, note = _read_text_file(full, max_file_bytes)
        if text is None or (note and note.startswith("binary")):
            continue
        encoded_bytes = len(text.encode("utf-8", errors="replace"))
        if used_bytes + encoded_bytes > max_total_bytes:
            continue
        ext = full.suffix.lower()
        files.append({
            "rel_path": rel,
            "filename": _attachment_filename(rel),
            "mime_type": _EXT_MIME.get(ext, "text/plain"),
            "content": text,
            "bytes": encoded_bytes,
        })
        used_bytes += encoded_bytes

    included_files = [item["rel_path"] for item in files]
    batch_count = (len(files) + batch_size - 1) // batch_size if files else 0

    tree_heading = "工作区目录结构" if zh else "Workspace Directory Tree"
    parts = [f"## {tree_heading} ({len(entries)})\n\n" + _fence_block(tree_text, "text")]
    if files:
        map_heading = (
            f"独立上传的工作区文件清单（共 {len(files)} 个，分 {batch_count} 批作为独立附件上传）"
            if zh
            else f"Workspace Files Uploaded as Individual Attachments ({len(files)} files in {batch_count} batch(es))"
        )
        mapping_lines = [
            f"- `{item['rel_path']}` → 附件 `{item['filename']}`"
            if item["rel_path"] != item["filename"]
            else f"- `{item['rel_path']}`"
            for item in files
        ]
        parts.append(f"## {map_heading}\n\n" + "\n".join(mapping_lines))

    return {
        "mode": mode,
        "total_files": len(entries),
        "total_eligible_files": len(eligible),
        "included_files": included_files,
        "files": files,
        "batch_size": batch_size,
        "batch_count": batch_count,
        "tree": tree_text,
        "tree_markdown": "\n\n".join(parts) + "\n\n",
        "session_cwd": session_cwd,
        "effective_cwd": effective_root_label,
        "retargeted": retargeted,
        "detected_external_dirs": detected_external_dirs,
    }


def _clean_read_line(line: str) -> str:
    s = line.strip()
    if not s or s.startswith("#"):
        return ""
    if re.fullmatch(r"\[read\]|@(?:read|codex|dsh|deepseek)", s, re.I):
        return ""
    # Strip markdown list bullets / numbering
    s = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", s).strip()
    # Strip inline comments like "path/to/file.py  # reason"
    s = re.split(r"\s+(?:#|//|—)\s+", s, maxsplit=1)[0].strip()
    s = s.strip("`\"'“”‘’")
    return s


def read_requested_files(
    prompt: str,
    cwd: str | None,
    *,
    extra_roots: list[str | Path] | None = None,
    task_id: str = "",
    max_files: int = 32,
    max_file_bytes: int = 500_000,
    max_total_bytes: int = 2_000_000,
    batch_size: int = MAX_WORKSPACE_ATTACHMENTS_PER_BATCH,
) -> dict:
    """Read local files requested by Gemini via a `[read]` block and package them as standalone attachments."""
    search_roots: list[Path] = []
    for raw_root in list(extra_roots or ()) + ([cwd] if cwd else []):
        if not raw_root:
            continue
        p = Path(os.path.expanduser(str(raw_root)))
        if p.is_dir():
            resolved = p.resolve()
            if resolved not in search_roots:
                search_roots.append(resolved)

    requested: list[str] = []
    for line in (prompt or "").splitlines():
        cleaned = _clean_read_line(line)
        if cleaned and cleaned not in requested:
            requested.append(cleaned)

    files: list[dict] = []
    missing: list[str] = []
    skipped: list[str] = []
    dir_listings: list[str] = []
    used_bytes = 0
    used_names: set[str] = set()

    def unique_name(rel_or_name: str) -> str:
        base = _attachment_filename(rel_or_name)
        if base not in used_names:
            used_names.add(base)
            return base
        stem, suffix = Path(base).stem, Path(base).suffix
        idx = 2
        while f"{stem}_{idx}{suffix}" in used_names:
            idx += 1
        out = f"{stem}_{idx}{suffix}"
        used_names.add(out)
        return out

    def resolve_item(raw: str) -> tuple[Path | None, str]:
        expanded = os.path.expanduser(raw)
        p = Path(expanded)
        if p.is_absolute():
            try:
                rp = p.resolve()
                if rp.exists():
                    for root in search_roots:
                        try:
                            return rp, _norm_rel(str(rp.relative_to(root)))
                        except ValueError:
                            continue
                    return rp, rp.name
            except OSError:
                pass
            return None, raw
        for root in search_roots:
            candidate = (root / raw)
            try:
                if candidate.exists():
                    rc = candidate.resolve()
                    try:
                        rel = _norm_rel(str(rc.relative_to(root)))
                    except ValueError:
                        rel = rc.name
                    return rc, rel
            except OSError:
                continue
        return None, raw

    for raw in requested:
        if len(files) >= max_files:
            skipped.append(f"{raw} (exceeded {max_files}-file limit)")
            continue
        resolved, rel_label = resolve_item(raw)
        if resolved is None:
            missing.append(raw)
            continue
        if resolved.is_dir():
            sub_entries = _walk_workspace(str(resolved), max_files=100)
            listing = "\n".join(f"  - {r}" for r, _, _, _ in sub_entries) or "  (empty)"
            dir_listings.append(f"目录 `{raw}` ({len(sub_entries)} 项):\n{listing}")
            continue
        text, note = _read_text_file(resolved, max_file_bytes)
        if text is None or (note and note.startswith("binary")):
            skipped.append(f"{raw} ({note or 'unreadable'})")
            continue
        encoded_bytes = len(text.encode("utf-8", errors="replace"))
        if used_bytes + encoded_bytes > max_total_bytes:
            skipped.append(f"{raw} (exceeded total size limit)")
            continue
        ext = resolved.suffix.lower()
        files.append({
            "rel_path": raw,
            "filename": unique_name(rel_label),
            "mime_type": _EXT_MIME.get(ext, "text/plain"),
            "content": text,
            "status": "read",
            "bytes": encoded_bytes,
        })
        used_bytes += encoded_bytes

    batch_count = (len(files) + batch_size - 1) // batch_size if files else 0
    summary_parts: list[str] = []
    if files:
        mapped = [
            f"- `{f['rel_path']}` → 附件 `{f['filename']}` ({f['bytes']} bytes)"
            if f["rel_path"] != f["filename"]
            else f"- `{f['rel_path']}` ({f['bytes']} bytes)"
            for f in files
        ]
        summary_parts.append(
            f"已读取 {len(files)} 个请求的文件并作为独立附件"
            + (f"（分 {batch_count} 批）" if batch_count > 1 else "")
            + "回传：\n"
            + "\n".join(mapped)
        )
    if dir_listings:
        summary_parts.append("\n\n".join(dir_listings))
    if missing:
        summary_parts.append("未找到以下路径：\n" + "\n".join(f"- `{m}`" for m in missing))
    if skipped:
        summary_parts.append("以下文件已跳过：\n" + "\n".join(f"- `{s}`" for s in skipped))
    if not summary_parts:
        summary_parts.append("未在 `[read]` 块中解析到有效文件路径。")

    short_id = re.sub(r"[^a-zA-Z0-9_-]", "", task_id[:8]) or "latest"
    summary_text = "\n\n".join(summary_parts)
    artifacts = (
        {
            "filename": f"read-files-{short_id}.md",
            "mime_type": "text/markdown",
            "content": f"# Requested Files ({len(files)})\n\n{summary_text}\n",
            "files": files,
            "batch_size": batch_size,
            "batch_count": batch_count,
            "created": [],
            "modified": [],
            "deleted": [],
            "included_files": [f["rel_path"] for f in files],
            "omitted_files": skipped,
            "inline_preview": "",
            "bytes": used_bytes,
        }
        if files
        else None
    )
    return {
        "status": "ok" if (files or dir_listings) else "failed",
        "files": files,
        "missing": missing,
        "skipped": skipped,
        "dir_listings": dir_listings,
        "summary": summary_text,
        "artifacts": artifacts,
    }
