from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

INBOX_SCRIPT = Path(__file__).resolve().parents[2] / "skills" / "verify" / "scripts" / "inbox.py"


def _run_inbox(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — invokes the repo's own inbox script with test arguments
        [sys.executable, str(INBOX_SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
    )


def _http_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if data is not None else "GET")  # noqa: S310 — test requests target 127.0.0.1 ephemeral port only
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 — localhost test server only
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        parsed = json.loads(raw) if raw.startswith("{") else {"raw": raw}
        return int(err.code), parsed


def test_inbox_token_auth_and_ui(tmp_path: Path) -> None:
    state_file = tmp_path / "inbox-auth.json"
    started = _run_inbox("start", "--title", "Verify: auth-check", "--state", str(state_file))
    assert started.returncode == 0, started.stderr
    url = str(json.loads(started.stdout)["url"])
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    token = parse_qs(parsed.query)["token"][0]

    try:
        with pytest.raises(urllib.error.HTTPError) as ui_err:
            urllib.request.urlopen(f"{base}/", timeout=5)  # noqa: S310 — localhost test server only
        assert ui_err.value.code == HTTPStatus.FORBIDDEN

        state_code, _ = _http_json(f"{base}/api/state")
        assert state_code == HTTPStatus.FORBIDDEN

        reply_code, _ = _http_json(f"{base}/api/reply", body={"id": "U1", "answer": "Option A"})
        assert reply_code == HTTPStatus.FORBIDDEN

        with urllib.request.urlopen(url, timeout=5) as page_resp:  # noqa: S310 — localhost test server only
            html = page_resp.read().decode("utf-8")
            assert page_resp.status == HTTPStatus.OK
            assert "Verify Inbox" in html

        ok_code, state_payload = _http_json(f"{base}/api/state", headers={"X-Inbox-Token": token})
        assert ok_code == HTTPStatus.OK
        assert "token" not in state_payload
        assert state_payload["title"] == "Verify: auth-check"
    finally:
        stopped = _run_inbox("stop", "--state", str(state_file))
        assert stopped.returncode == 0, stopped.stderr


def test_inbox_ask_reply_and_unread_consumption(tmp_path: Path) -> None:
    state_file = tmp_path / "inbox-flow.json"
    started = _run_inbox("start", "--title", "Verify: test-pr", "--state", str(state_file))
    assert started.returncode == 0, started.stderr
    parsed = urlparse(str(json.loads(started.stdout)["url"]))
    base = f"{parsed.scheme}://{parsed.netloc}"
    token = parse_qs(parsed.query)["token"][0]

    try:
        assert (
            _run_inbox(
                "ask",
                "--state",
                str(state_file),
                "--id",
                "U1",
                "--kind",
                "ux",
                "--round",
                "1",
                "--title",
                "Exclude dist/ from preview?",
                "--body",
                "Explorers noticed dist/ files in the folder preview.",
                "--option",
                "Keep current behavior",
                "--option",
                "Skip build dirs",
                "--default",
                "Keep current behavior",
            ).returncode
            == 0
        )
        assert (
            _run_inbox(
                "ask",
                "--state",
                str(state_file),
                "--id",
                "B1",
                "--kind",
                "bug",
                "--round",
                "1",
                "--title",
                "Code vs docs conflict on --json empty output",
                "--body",
                "Docs say [] while code prints null.",
                "--evidence",
                "$ tool list --json\nnull",
                "--evidence",
                "README.md:42 prints [] when nothing matches",
                "--option",
                "Fix code to print []",
                "--option",
                "Update docs",
            ).returncode
            == 0
        )
        assert (
            _run_inbox(
                "status",
                "--state",
                str(state_file),
                "--round",
                "2",
                "--stage",
                "Re-running fresh explorers",
                "--note",
                "3 explorers active",
            ).returncode
            == 0
        )

        _, live_state = _http_json(f"{base}/api/state", headers={"X-Inbox-Token": token})
        evidence = {item["id"]: item["evidence"] for item in live_state["items"]}
        assert evidence == {"U1": [], "B1": ["$ tool list --json\nnull", "README.md:42 prints [] when nothing matches"]}

        reply_code, reply_body = _http_json(
            f"{base}/api/reply",
            headers={"X-Inbox-Token": token},
            body={"id": "U1", "answer": "Skip build dirs", "note": "Only common build outputs"},
        )
        assert reply_code == HTTPStatus.OK
        assert reply_body == {"ok": True}

        cli_reply = _run_inbox("reply", "--state", str(state_file), "--id", "B1", "--answer", "Fix code to print []")
        assert cli_reply.returncode == 0, cli_reply.stderr

        first_read = _run_inbox("read", "--state", str(state_file), "--unread", "--json")
        assert first_read.returncode == 0, first_read.stderr
        unread_items = json.loads(first_read.stdout)
        assert {item["id"]: item["answer"] for item in unread_items} == {
            "U1": "Skip build dirs",
            "B1": "Fix code to print []",
        }
        assert unread_items[0]["note"] == "Only common build outputs"

        second_read = _run_inbox("read", "--state", str(state_file), "--unread", "--json")
        assert json.loads(second_read.stdout) == []
    finally:
        stopped = _run_inbox("stop", "--state", str(state_file))
        stop_payload = json.loads(stopped.stdout)
        assert stop_payload["stopped"] is True
        assert set(stop_payload["answered"]) == {"U1", "B1"}
        assert stop_payload["unanswered"] == []


def test_inbox_undo_reopens_only_answers_triage_has_not_read(tmp_path: Path) -> None:
    state_file = tmp_path / "inbox-undo.json"
    started = _run_inbox("start", "--title", "Verify: undo-check", "--state", str(state_file))
    assert started.returncode == 0, started.stderr
    parsed = urlparse(str(json.loads(started.stdout)["url"]))
    reply_url = f"{parsed.scheme}://{parsed.netloc}/api/reply"
    auth = {"X-Inbox-Token": parse_qs(parsed.query)["token"][0]}

    def unread() -> list[dict[str, Any]]:
        return json.loads(_run_inbox("read", "--state", str(state_file), "--unread", "--json").stdout)

    try:
        ask = ("ask", "--state", str(state_file), "--title", "Hide dist/?", "--option", "Keep", "--option", "Hide")
        assert _run_inbox(*ask, "--id", "U1").returncode == 0

        _http_json(reply_url, headers=auth, body={"id": "U1", "answer": "Hide"})
        assert _http_json(reply_url, headers=auth, body={"id": "U1", "undo": True}) == (HTTPStatus.OK, {"ok": True})
        assert unread() == []

        _http_json(reply_url, headers=auth, body={"id": "U1", "answer": "Keep"})
        assert [item["answer"] for item in unread()] == ["Keep"]
        refused_code, refused = _http_json(reply_url, headers=auth, body={"id": "U1", "undo": True})
        assert refused_code == HTTPStatus.CONFLICT
        assert "already read U1" in refused["error"]

        _http_json(reply_url, headers=auth, body={"id": "U1", "answer": "Hide", "note": "Changed my mind"})
        assert [(item["answer"], item["note"]) for item in unread()] == [("Hide", "Changed my mind")]

        missing_code, _ = _http_json(reply_url, headers=auth, body={"id": "NOPE", "undo": True})
        assert missing_code == HTTPStatus.NOT_FOUND
    finally:
        _run_inbox("stop", "--state", str(state_file))


def test_inbox_unknown_reply_fails_clearly(tmp_path: Path) -> None:
    state_file = tmp_path / "inbox-err.json"
    started = _run_inbox("start", "--title", "Verify: err-check", "--state", str(state_file))
    assert started.returncode == 0, started.stderr
    try:
        missing = _run_inbox("reply", "--state", str(state_file), "--id", "NOPE", "--answer", "Yes")
        assert missing.returncode == 1
        assert "unknown ask id: NOPE" in missing.stderr
    finally:
        _run_inbox("stop", "--state", str(state_file))
