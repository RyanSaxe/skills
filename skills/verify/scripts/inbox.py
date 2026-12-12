#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Zero-dependency localhost non-blocking ask inbox for the verify skill."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlparse

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

UI_PATH = Path(__file__).with_name("inbox_ui.html")
MAX_BODY_BYTES = 65536


@contextlib.contextmanager
def _state_lock(state_path: Path) -> Generator[None]:
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_state_atomic(state_path: Path, data: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    payload = json.dumps(data, indent=2) + "\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    tmp_path.replace(state_path)


def _mutate_state(state_path: Path, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    with _state_lock(state_path):
        data = json.loads(state_path.read_text(encoding="utf-8"))
        mutator(data)
        data["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        _write_state_atomic(state_path, data)
        return data


def _apply_reply(
    data: dict[str, Any],
    *,
    item_id: str,
    answer: str,
    note: str = "",
    skipped: bool = False,
) -> bool:
    for item in data.get("items", []):
        if item.get("id") == item_id:
            item["answered"] = True
            item["skipped"] = skipped
            item["answer"] = answer
            item["note"] = note
            item["answered_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            item["consumed"] = False
            return True
    return False


def _apply_undo(data: dict[str, Any], *, item_id: str) -> Literal["reopened", "already_read", "unknown"]:
    for item in data.get("items", []):
        if item.get("id") == item_id:
            # Once triage has read an answer it may already be acting on it; only a new answer can revise it.
            if item.get("answered") and item.get("consumed"):
                return "already_read"
            item.update(answered=False, skipped=False, answer="", note="", consumed=False)
            item.pop("answered_at", None)
            return "reopened"
    return "unknown"


class _InboxServer(ThreadingHTTPServer):
    def __init__(self, *, state_path: Path, token: str, ui_bytes: bytes) -> None:
        self.state_path = state_path
        self.token = token
        self.ui_bytes = ui_bytes
        super().__init__(("127.0.0.1", 0), _InboxHandler)


class _InboxHandler(BaseHTTPRequestHandler):
    def _inbox(self) -> _InboxServer:
        if not isinstance(self.server, _InboxServer):
            msg = "unexpected HTTP server type"
            raise TypeError(msg)
        return self.server

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — stdlib BaseHTTPRequestHandler signature
        _ = (format, args)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self, query_token: str = "") -> bool:
        header_tok = self.headers.get("X-Inbox-Token", "")
        candidate = header_tok or query_token
        return bool(candidate) and secrets.compare_digest(candidate, self._inbox().token)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        q_tok = (query.get("token") or [""])[0]
        inbox = self._inbox()
        if parsed.path in {"/", "/index.html"}:
            if not self._authorized(q_tok):
                self.send_error(HTTPStatus.FORBIDDEN, "Missing or invalid inbox token")
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(inbox.ui_bytes)))
            self.end_headers()
            self.wfile.write(inbox.ui_bytes)
            return
        if parsed.path == "/api/state":
            if not self._authorized(q_tok):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
                return
            with _state_lock(inbox.state_path):
                raw_state = json.loads(inbox.state_path.read_text(encoding="utf-8"))
            data = {key: val for key, val in raw_state.items() if key != "token"}
            self._send_json(HTTPStatus.OK, data)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def _read_reply_body(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid body size"})
            return None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return None
        if not isinstance(body, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json object"})
            return None
        return body

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/reply":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self._authorized():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return
        body = self._read_reply_body()
        if body is None:
            return
        item_id = str(body.get("id") or "").strip()
        if item_id and body.get("undo") is True:
            self._undo_reply(item_id)
            return
        answer = str(body.get("answer") or "").strip()
        note = str(body.get("note") or "").strip()
        skipped = bool(body.get("skipped"))
        if not item_id or (not answer and not skipped):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "id and answer required"})
            return
        matched = {"ok": False}

        def _update(data: dict[str, Any]) -> None:
            matched["ok"] = _apply_reply(data, item_id=item_id, answer=answer, note=note, skipped=skipped)

        _mutate_state(self._inbox().state_path, _update)
        if not matched["ok"]:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown item {item_id}"})
            return
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _undo_reply(self, item_id: str) -> None:
        outcome: dict[str, str] = {}

        def _update(data: dict[str, Any]) -> None:
            outcome["value"] = _apply_undo(data, item_id=item_id)

        _mutate_state(self._inbox().state_path, _update)
        if outcome["value"] == "unknown":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown item {item_id}"})
        elif outcome["value"] == "already_read":
            error = f"triage already read {item_id}; send a new answer to revise it"
            self._send_json(HTTPStatus.CONFLICT, {"error": error})
        else:
            self._send_json(HTTPStatus.OK, {"ok": True})


def _cmd_serve(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    with _state_lock(state_path):
        data = json.loads(state_path.read_text(encoding="utf-8"))
    token = str(data["token"])
    ui_bytes = UI_PATH.read_bytes()
    server = _InboxServer(state_path=state_path, token=token, ui_bytes=ui_bytes)
    port = int(server.server_address[1])

    def _record_bound(cur: dict[str, Any]) -> None:
        cur["pid"] = os.getpid()
        cur["port"] = port
        cur["url"] = f"http://127.0.0.1:{port}/?token={token}"
        cur["status"] = "running"

    _mutate_state(state_path, _record_bound)

    shutting_down = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        # Run shutdown off the signal-handling main thread to avoid deadlocking serve_forever().
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    if args.state:
        state_path = Path(args.state)
        state_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        run_dir = Path(tempfile.mkdtemp(prefix="verify-inbox-"))
        run_dir.chmod(0o700)
        state_path = run_dir / "state.json"

    token = secrets.token_urlsafe(18)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    initial = {
        "title": args.title,
        "status": "starting",
        "round": 1,
        "stage": "Starting verification",
        "note": "",
        "pid": 0,
        "port": 0,
        "url": "",
        "token": token,
        "items": [],
        "created_at": now,
        "updated_at": now,
    }
    with _state_lock(state_path):
        _write_state_atomic(state_path, initial)

    subprocess.Popen(  # noqa: S603 — spawns this script's own localhost server subcommand
        [sys.executable, str(Path(__file__).resolve()), "_serve", "--state", str(state_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with _state_lock(state_path):
            cur = json.loads(state_path.read_text(encoding="utf-8"))
        if cur.get("url"):
            sys.stdout.write(json.dumps({"url": cur["url"], "state": str(state_path), "pid": cur["pid"]}) + "\n")
            return 0
        time.sleep(0.05)
    sys.stderr.write("verify inbox server failed to bind localhost port\n")
    return 1


def _cmd_status(args: argparse.Namespace) -> int:
    state_path = Path(args.state)

    def _update(data: dict[str, Any]) -> None:
        if args.round is not None:
            data["round"] = args.round
        if args.stage is not None:
            data["stage"] = args.stage
        if args.note is not None:
            data["note"] = args.note

    updated = _mutate_state(state_path, _update)
    sys.stdout.write(json.dumps({"round": updated["round"], "stage": updated["stage"], "note": updated["note"]}) + "\n")
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    new_item = {
        "id": args.id,
        "kind": args.kind,
        "round": args.round,
        "title": args.title,
        "body": args.body,
        "options": list(args.option or []),
        "default": args.default or "",
        "evidence": list(args.evidence or []),
        "answered": False,
        "skipped": False,
        "answer": "",
        "note": "",
        "consumed": False,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }

    def _upsert(data: dict[str, Any]) -> None:
        items = data.setdefault("items", [])
        for idx, existing in enumerate(items):
            if existing.get("id") == args.id:
                preserved = {
                    key: existing[key]
                    for key in ("answered", "skipped", "answer", "note", "consumed", "answered_at", "created_at")
                    if key in existing
                }
                items[idx] = {**existing, **new_item, **preserved}
                return
        items.append(new_item)

    _mutate_state(state_path, _upsert)
    sys.stdout.write(json.dumps({"ok": True, "id": args.id}) + "\n")
    return 0


def _cmd_reply(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    matched = {"ok": False}

    def _update(data: dict[str, Any]) -> None:
        answer = args.answer or ("" if not args.skip else "skipped")
        matched["ok"] = _apply_reply(data, item_id=args.id, answer=answer, note=args.note or "", skipped=args.skip)

    _mutate_state(state_path, _update)
    if not matched["ok"]:
        sys.stderr.write(f"unknown ask id: {args.id}\n")
        return 1
    sys.stdout.write(json.dumps({"ok": True, "id": args.id}) + "\n")
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    result: list[dict[str, Any]] = []

    def _collect(data: dict[str, Any]) -> None:
        for item in data.get("items", []):
            if args.unread:
                if item.get("answered") and not item.get("consumed"):
                    result.append(dict(item))
                    item["consumed"] = True
            else:
                result.append(dict(item))

    _mutate_state(state_path, _collect)
    if args.json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
        return 0
    for item in result:
        status = "answered" if item.get("answered") else "open"
        sys.stdout.write(f"[{item['id']}] ({status}) {item['title']}: {item.get('answer') or '(no reply yet)'}\n")
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    pid = 0

    def _finish(data: dict[str, Any]) -> None:
        nonlocal pid
        pid = int(data.get("pid") or 0)
        data["status"] = "finished"
        data["pid"] = 0

    final = _mutate_state(state_path, _finish)
    if pid > 0:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    items = final.get("items", [])
    answered = [it["id"] for it in items if it.get("answered")]
    open_ids = [it["id"] for it in items if not it.get("answered")]
    payload = {"stopped": True, "answered": answered, "unanswered": open_ids, "state": str(state_path)}
    sys.stdout.write(json.dumps(payload) + "\n")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Non-blocking localhost ask inbox for verify.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="Start background localhost inbox server.")
    p_start.add_argument("--title", default="Verify Inbox", help="Session title displayed in the header.")
    p_start.add_argument("--state", default="", help="Optional state JSON path (defaults to private $TMPDIR file).")

    p_status = sub.add_parser("status", help="Update live loop round and stage.")
    p_status.add_argument("--state", required=True)
    p_status.add_argument("--round", type=int, default=None)
    p_status.add_argument("--stage", default=None)
    p_status.add_argument("--note", default=None)

    p_ask = sub.add_parser("ask", help="Add a non-blocking question card.")
    p_ask.add_argument("--state", required=True)
    p_ask.add_argument("--id", required=True)
    p_ask.add_argument("--kind", choices=("ux", "bug"), default="ux")
    p_ask.add_argument("--round", type=int, default=1)
    p_ask.add_argument("--title", required=True)
    p_ask.add_argument("--body", default="")
    p_ask.add_argument("--option", action="append", default=[])
    p_ask.add_argument("--default", default="")
    p_ask.add_argument(
        "--evidence",
        action="append",
        default=[],
        help="Short verbatim snippet shown in monospace, such as CLI output or a README line. Repeatable.",
    )

    p_reply = sub.add_parser("reply", help="Answer or skip a question from the CLI.")
    p_reply.add_argument("--state", required=True)
    p_reply.add_argument("--id", required=True)
    p_reply.add_argument("--answer", default="")
    p_reply.add_argument("--note", default="")
    p_reply.add_argument("--skip", action="store_true")

    p_read = sub.add_parser("read", help="Read questions and answers without blocking.")
    p_read.add_argument("--state", required=True)
    p_read.add_argument("--unread", action="store_true", help="Only return newly answered items and mark them read.")
    p_read.add_argument("--json", action="store_true")

    p_stop = sub.add_parser("stop", help="Stop the localhost inbox server and summarize.")
    p_stop.add_argument("--state", required=True)

    p_serve = sub.add_parser("_serve", help=argparse.SUPPRESS)
    p_serve.add_argument("--state", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    handlers = {
        "start": _cmd_start,
        "status": _cmd_status,
        "ask": _cmd_ask,
        "reply": _cmd_reply,
        "read": _cmd_read,
        "stop": _cmd_stop,
        "_serve": _cmd_serve,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
