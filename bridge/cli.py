from __future__ import annotations

import argparse
import math
import os
import secrets
import signal
import string
import sys

from . import __version__
from .codex_locator import get_codex_version, locate_codex_binary
from .dsh_locator import get_dsh_version, locate_dsh_binary
from .git_utils import get_git_branch, is_git_repo
from .receipt import MIN_RECEIPT_CHARS
from .server import SANDBOXES, create_server
from .state import BridgeState


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero and finite")
    return seconds


def _receipt_limit(value: str) -> int:
    limit = int(value)
    if limit < MIN_RECEIPT_CHARS:
        raise argparse.ArgumentTypeError(f"receipt limit must be at least {MIN_RECEIPT_CHARS}")
    return limit


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local Gemini-Codex Bridge.")
    parser.add_argument("--backend", choices=("auto", "codex", "dsh"), default="auto",
                        help="Initial local agent backend (default: %(default)s)")
    parser.add_argument("--cwd", help="Lock to a workspace directory (default: select a workspace or session in the side panel)")
    parser.add_argument("--session", help="Attach an existing session by ID or unique prefix")
    parser.add_argument("--codex-home", help="Codex data directory (default: CODEX_HOME or ~/.codex)")
    parser.add_argument("--dsh-home", help="DeepSeek Harness data directory (default: DSH_HOME or ~/.dsh)")
    parser.add_argument("--allow-session-switch", action="store_true", help="Allow switching to other workspaces with --cwd")
    parser.add_argument("--host", default="127.0.0.1", help="Listen address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8765, help="Listen port (default: %(default)s)")
    parser.add_argument("--token", help="Pairing token (default: generated eight-character code)")
    parser.add_argument("--codex-bin", help="Path to the Codex CLI executable")
    parser.add_argument("--dsh-bin", help="Path to the DeepSeek Harness (`dsh`) executable")
    parser.add_argument("--sandbox", choices=SANDBOXES, default="danger-full-access",
                        help="Codex sandbox mode (default: %(default)s, full access without sandbox)")
    parser.add_argument("--model", help="Codex model override")
    parser.add_argument("--effort", help="Codex model reasoning effort override")
    parser.add_argument("--timeout", type=_positive_seconds, default=1200, help="Task timeout in seconds")
    parser.add_argument("--max-receipt-chars", type=_receipt_limit, default=6000)
    parser.add_argument("--persist-state", action="store_true", help="Save thread and history under ~/.gemini-codex-bridge")
    return parser


def _banner(state: BridgeState, host: str, port: int) -> None:
    cwd = state.cwd
    branch = get_git_branch(cwd) or ("(detached HEAD)" if is_git_repo(cwd) else "(no Git worktree)") if cwd else "—"
    session = state.active_session
    session_text = (f"  Session   {session['title']} ({session['id']})\n" if session else "")
    backend_label = "DeepSeek Harness" if state.backend == "dsh" else "Codex"
    codex_line = f"{state.codex_bin} ({state.codex_version or 'unknown'})" if state.codex_bin else "(not found)"
    dsh_line = f"{state.dsh_bin} ({state.dsh_version or 'unknown'})" if state.dsh_bin else "(not found)"
    hint = ("  Open the side panel to start a blank session or attach an existing session.\n"
            if not cwd else "")
    print(f"\n  Gemini-Codex Bridge {__version__}\n"
          f"  {'-' * 42}\n"
          f"  Address   http://{host}:{port}\n"
          f"  Backend   {backend_label}\n"
          f"  Workspace {cwd or '(waiting for workspace or session)'}\n"
          f"{session_text}"
          f"  Git       {branch}\n"
          f"  Codex     {codex_line}\n"
          f"  DSH       {dsh_line}\n"
          f"  Token     {state.token}\n\n"
          f"{hint}"
          "  Press Ctrl+C to stop.\n", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    cwd = os.path.abspath(os.path.expanduser(args.cwd)) if args.cwd is not None else None
    if cwd is not None and not os.path.isdir(cwd):
        parser.error(f"workspace directory does not exist: {cwd}")
    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    if args.token is not None and (not args.token or not args.token.isascii() or
                                   any(not 33 <= ord(char) <= 126 for char in args.token)):
        parser.error("token must contain only visible ASCII characters")
    token = args.token or "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))

    codex_bin: str | None = None
    codex_err: str | None = None
    try:
        codex_bin = locate_codex_binary(args.codex_bin)
    except FileNotFoundError as exc:
        codex_err = str(exc)
        if args.codex_bin is not None or args.backend == "codex":
            parser.error(codex_err)

    dsh_bin: str | None = None
    dsh_err: str | None = None
    try:
        dsh_bin = locate_dsh_binary(args.dsh_bin)
    except FileNotFoundError as exc:
        dsh_err = str(exc)
        if args.dsh_bin is not None or args.backend == "dsh":
            parser.error(dsh_err)

    if not codex_bin and not dsh_bin:
        parser.error(f"Neither Codex CLI nor DeepSeek Harness (`dsh`) was found.\n- {codex_err}\n- {dsh_err}")

    if args.backend == "auto":
        if args.session and args.session.startswith("session-") and dsh_bin:
            active_backend = "dsh"
        elif codex_bin:
            active_backend = "codex"
        else:
            active_backend = "dsh"
    else:
        active_backend = args.backend

    codex_version = get_codex_version(codex_bin) if codex_bin else None
    dsh_version = get_dsh_version(dsh_bin) if dsh_bin else None

    try:
        state = BridgeState(cwd, codex_bin, codex_version, args.sandbox, args.model, args.effort,
                            args.timeout, args.max_receipt_chars, token, args.persist_state,
                            codex_home=args.codex_home, dsh_home=args.dsh_home,
                            backend=active_backend, dsh_bin=dsh_bin, dsh_version=dsh_version,
                            cwd_locked=cwd is not None and not args.allow_session_switch)
        if args.session is not None:
            state.attach_session(args.session, expected_cwd=cwd)
    except (ValueError, FileNotFoundError, PermissionError) as exc:
        parser.error(str(exc))
    try:
        server = create_server(state, args.host, args.port)
    except OSError as exc:
        print(f"Could not start Bridge on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        _banner(state, args.host, server.server_port)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        try:
            server.server_close()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return 0
