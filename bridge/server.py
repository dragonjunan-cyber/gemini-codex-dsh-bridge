from __future__ import annotations

import hmac
import json
import math
import queue
import re
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .codex_runner import SANDBOX_LEVELS
from .git_utils import get_full_diff, get_git_branch, is_git_repo
from .receipt import MIN_RECEIPT_CHARS
from .state import BridgeState, BusyError, PickerUnavailableError, SandboxError


SANDBOXES = tuple(SANDBOX_LEVELS)
MAX_BODY_BYTES = 16 * 1024 * 1024
SSE_HEARTBEAT_SECONDS = 15


def _allowed_origin(origin: str | None) -> bool:
    if origin is None:
        return True
    if re.fullmatch(r"(?:chrome|edge|moz)-extension://[a-zA-Z0-9-]+", origin):
        return True
    return re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", origin, re.I) is not None


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON value {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON numbers must be finite")
    return number


def _bounded_integer(query: dict, name: str, default: int, maximum: int, *, minimum: int = 1) -> int:
    value = int(query.get(name, [default])[-1])
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _query_flag(query: dict, name: str, default: str = "0") -> bool:
    value = query.get(name, [default])[-1]
    if value not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1.")
    return value == "1"


def _validate_source(value, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("source must be at most 32 levels deep")
    if isinstance(value, dict):
        for item in value.values():
            _validate_source(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_source(item, depth + 1)


class BodyTooLargeError(ValueError):
    pass


class BridgeHTTPServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: BridgeState):
        self.state = state
        super().__init__(address, BridgeRequestHandler)

    def server_close(self) -> None:
        super().server_close()
        self.state.shutdown()


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = f"GeminiCodexBridge/{__version__}"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> BridgeState:
        return self.server.state

    def setup(self) -> None:
        self.request.settimeout(30)
        super().setup()

    def log_message(self, format: str, *args) -> None:
        # Request lines can contain the SSE pairing token.
        pass

    def _headers(self, status: int, content_type: str | None = None, length: int | None = None) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Origin")
        origin = self.headers.get("Origin")
        if origin is not None and _allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        if self.close_connection:
            self.send_header("Connection", "close")

    def _json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: HTTPStatus, message: str) -> None:
        self.close_connection = True
        self._json(status, {"error": message})

    def _origin_ok(self) -> bool:
        origins = self.headers.get_all("Origin", [])
        if len(origins) <= 1 and _allowed_origin(self.headers.get("Origin")):
            return True
        self._error(HTTPStatus.FORBIDDEN, "Origin is not allowed")
        return False

    def _authorize(self, event_query: str | None = None) -> bool:
        scheme, _, supplied = self.headers.get("Authorization", "").partition(" ")
        candidates = [supplied.strip()] if scheme.lower() == "bearer" else []
        if event_query is not None:
            candidates.extend(parse_qs(event_query).get("token", []))
        expected = self.state.token.encode("utf-8")
        if expected and any(hmac.compare_digest(expected, candidate.encode("utf-8")) for candidate in candidates):
            return True
        self._error(HTTPStatus.UNAUTHORIZED, "A valid pairing token is required")
        return False

    def do_OPTIONS(self) -> None:
        if not self._origin_ok():
            return
        self.close_connection = True
        self._headers(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def _get_url(self):
        try:
            return urlsplit(self.path)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid URL")
            return None

    def do_GET(self) -> None:
        if not self._origin_ok():
            return
        url = self._get_url()
        if url is None:
            return
        path = url.path
        if path == "/api/health":
            self._json(HTTPStatus.OK, {"ok": True, "version": __version__, "busy": self.state.busy})
            return
        if not self._authorize(url.query if path == "/api/events" else None):
            return

        if path == "/api/info":
            self._json(HTTPStatus.OK, self._with_git_info(self.state.info()))
        elif path == "/api/tasks":
            self._json(HTTPStatus.OK, self.state.tasks())
        elif match := re.fullmatch(r"/api/tasks/([^/]+)/artifacts", path):
            task = self.state.task(unquote(match[1]))
            if task is None:
                self._error(HTTPStatus.NOT_FOUND, "Task not found")
            elif not task.get("artifacts"):
                self._error(HTTPStatus.NOT_FOUND, "No artifacts for this task")
            else:
                self._json(HTTPStatus.OK, task["artifacts"])
        elif path.startswith("/api/tasks/"):
            task = self.state.task(path.removeprefix("/api/tasks/"))
            if task is None:
                self._error(HTTPStatus.NOT_FOUND, "Task not found")
            else:
                self._json(HTTPStatus.OK, task)
        elif path == "/api/git/diff":
            cwd = self.state.info()["cwd"]
            diff = get_full_diff(cwd) if cwd else {
                "is_git_repo": False, "branch": None, "status_short": "", "diff_stat": "", "diff": "", "truncated": False,
            }
            self._json(HTTPStatus.OK, diff)
        elif path in ("/api/sessions", "/api/workspaces") or path.startswith("/api/sessions/"):
            self._get_sessions(path, parse_qs(url.query, keep_blank_values=True))
        elif path == "/api/events":
            self._events()
        else:
            self._error(HTTPStatus.NOT_FOUND, "Endpoint not found")

    def _get_sessions(self, path: str, query: dict) -> None:
        try:
            if path == "/api/workspaces":
                result = self.state.list_workspaces(limit=_bounded_integer(query, "limit", 12, 50))
            elif path == "/api/sessions":
                result = self.state.list_sessions(
                    query=query.get("q", [""])[-1], limit=_bounded_integer(query, "limit", 50, 500),
                    include_archived=_query_flag(query, "include_archived"),
                    include_subagents=_query_flag(query, "include_subagents"),
                )
            elif match := re.fullmatch(r"/api/sessions/([^/]+)/handoff", path):
                result = self.state.session_handoff(
                    unquote(match[1]), lang=query.get("lang", ["zh"])[-1],
                    max_chars=_bounded_integer(query, "max_chars", 9000, 50000),
                    include_bootstrap=_query_flag(query, "include_bootstrap", "1"),
                )
            elif match := re.fullmatch(r"/api/sessions/([^/]+)/transcript", path):
                raw_files_dir = query.get("files_dir", [""])[-1].strip() or None
                result = self.state.session_transcript(
                    unquote(match[1]), lang=query.get("lang", ["zh"])[-1],
                    max_bytes=_bounded_integer(query, "max_bytes", 2_000_000, 5_000_000, minimum=16_384),
                    include_bootstrap=_query_flag(query, "include_bootstrap", "1"),
                    files_dir=raw_files_dir,
                )
            else:
                self._error(HTTPStatus.NOT_FOUND, "Endpoint not found")
                return
        except FileNotFoundError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
        except PermissionError as exc:
            self._error(HTTPStatus.FORBIDDEN, str(exc))
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        else:
            self._json(HTTPStatus.OK, result)

    def do_POST(self) -> None:
        # Cancel/reset allow an empty body. Close after POST to discard any
        # unread body and prevent it from becoming a second request.
        self.close_connection = True
        if not self._origin_ok() or not self._authorize():
            return
        url = self._get_url()
        if url is None:
            return
        try:
            if url.path == "/api/tasks":
                self._submit_task()
            elif url.path == "/api/sessions/select":
                body = self._read_json()
                if not isinstance(body, dict) or set(body) != {"session_id"}:
                    raise ValueError("Provide a JSON object containing only session_id.")
                self._json(HTTPStatus.OK, self.state.attach_session(body["session_id"]))
            elif url.path == "/api/backend/select":
                body = self._read_json()
                if not isinstance(body, dict) or set(body) != {"backend"}:
                    raise ValueError("Provide a JSON object containing only backend.")
                self._json(HTTPStatus.OK, self.state.select_backend(body["backend"]))
            elif url.path == "/api/workspace/select":
                body = self._read_json(allow_empty=True)
                if not isinstance(body, dict) or set(body) - {"cwd"}:
                    raise ValueError("Workspace selection body only accepts cwd.")
                self._json(HTTPStatus.OK, self.state.attach_workspace(body.get("cwd")))
            elif url.path == "/api/workspace/pick":
                body = self._read_json(allow_empty=True)
                if not isinstance(body, dict) or set(body) - {"initial_dir"}:
                    raise ValueError("Folder picker body only accepts initial_dir.")
                self._json(HTTPStatus.OK, self.state.pick_workspace(body.get("initial_dir")))
            elif url.path == "/api/tasks/cancel":
                body = self._read_json(allow_empty=True)
                if not isinstance(body, dict):
                    raise ValueError("Cancellation body must be a JSON object")
                if set(body) - {"task_id"}:
                    raise ValueError("Cancellation body only accepts task_id")
                task_id = body.get("task_id")
                if "task_id" in body and (not isinstance(task_id, str) or not task_id.strip()):
                    raise ValueError("task_id must be a nonempty string")
                self._json(HTTPStatus.OK, self.state.cancel_task(task_id))
            elif url.path == "/api/thread/reset":
                self.state.reset_thread()
                self._json(HTTPStatus.OK, {"thread_id": None})
            else:
                self._error(HTTPStatus.NOT_FOUND, "Endpoint not found")
        except BusyError as exc:
            self._error(HTTPStatus.CONFLICT, str(exc))
        except FileNotFoundError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
        except (SandboxError, PermissionError) as exc:
            self._error(HTTPStatus.FORBIDDEN, str(exc))
        except BodyTooLargeError as exc:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except (ValueError, RecursionError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except PickerUnavailableError as exc:
            self._error(HTTPStatus.NOT_IMPLEMENTED, str(exc))

    def _read_json(self, allow_empty: bool = False):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Transfer-Encoding is not supported")
        if not lengths and allow_empty:
            return {}
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise ValueError("A valid Content-Length is required")
        length_text = lengths[0].lstrip("0") or "0"
        if len(length_text) > len(str(MAX_BODY_BYTES)) or int(length_text) > MAX_BODY_BYTES:
            raise BodyTooLargeError("Request body is too large")
        length = int(length_text)
        if not length and allow_empty:
            return {}
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("Incomplete request body")
        return json.loads(body.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite_float)

    def _submit_task(self) -> None:
        options = self._task_options(self._read_json())
        task = self.state.start_task(**options)
        self._json(HTTPStatus.ACCEPTED, {"task_id": task["task_id"], "status": "running", "task": task})

    def _task_options(self, task) -> dict:
        if not isinstance(task, dict) or not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError("prompt must be a nonempty string")
        task["prompt"].encode("utf-8")
        new_thread = task.get("new_thread", False)
        if not isinstance(new_thread, bool):
            raise ValueError("new_thread must be a boolean")
        read_files = task.get("read_files", False)
        if not isinstance(read_files, bool):
            raise ValueError("read_files must be a boolean")
        sandbox = task.get("sandbox")
        if sandbox is not None and sandbox not in SANDBOXES:
            raise ValueError("sandbox must be one of " + ", ".join(SANDBOXES))
        for name in ("model", "effort"):
            value = task.get(name)
            if value is not None:
                if not isinstance(value, str) or not value.strip() or "\0" in value:
                    raise ValueError(f"{name} must be a nonempty string")
                value.encode("utf-8")
        limit = task.get("max_receipt_chars")
        if limit is not None and (type(limit) is not int or limit < MIN_RECEIPT_CHARS):
            raise ValueError(f"max_receipt_chars must be an integer of at least {MIN_RECEIPT_CHARS}")
        _validate_source(task.get("source"))
        binding_id = task.get("binding_id")
        if binding_id is not None and (not isinstance(binding_id, str) or not binding_id):
            raise ValueError("binding_id must be a nonempty string.")
        names = ("prompt", "new_thread", "read_files", "sandbox", "model", "effort", "max_receipt_chars", "source", "binding_id")
        return {name: task[name] for name in names if name in task}

    def _with_git_info(self, info: dict) -> dict:
        cwd = info["cwd"]
        info["is_git_repo"] = bool(cwd and is_git_repo(cwd))
        info["git_branch"] = get_git_branch(cwd) if info["is_git_repo"] else None
        return info

    def _sse_write(self, event_type: str, data: dict) -> None:
        payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
        self.wfile.write(f"event: {event_type}\ndata: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _events(self) -> None:
        subscriber, snapshot = self.state.subscribe_snapshot()
        try:
            self.close_connection = True
            self._headers(HTTPStatus.OK, "text/event-stream; charset=utf-8")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self._sse_write("snapshot", self._with_git_info(snapshot))
            next_ping = time.monotonic() + SSE_HEARTBEAT_SECONDS
            while True:
                remaining = next_ping - time.monotonic()
                if remaining <= 0:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    next_ping = time.monotonic() + SSE_HEARTBEAT_SECONDS
                    continue
                try:
                    event = subscriber.get(timeout=remaining)
                except queue.Empty:
                    continue
                if event is None:
                    return
                self._sse_write(*event)
        except OSError:
            pass  # The client disconnected or stopped reading.
        finally:
            self.state.unsubscribe(subscriber)


def create_server(state: BridgeState, host: str = "127.0.0.1", port: int = 8765) -> BridgeHTTPServer:
    return BridgeHTTPServer((host, port), state)
