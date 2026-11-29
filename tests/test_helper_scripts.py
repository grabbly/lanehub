"""Run the served helper scripts against a local HTTP stub with real curl."""

import json
import os
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FAKE_KEY = "-".join(["test", "only"])

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("curl") and shutil.which("jq")),
    reason="needs bash, curl and jq",
)


@pytest.fixture
def hub():
    """A stub hub that records each request and answers like POST /{lane}/sendFile."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
            out = json.dumps({"ok": True, "messageId": 7, "chatId": "-100"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def _project(tmp_path, base, chat_id=""):
    shutil.copy(SCRIPTS / "tg-send-file.sh", tmp_path / "tg-send-file.sh")
    env_lines = [f"LANEHUB_BASE={base}", "LANEHUB_LANE=backend", f"LANEHUB_API_KEY={FAKE_KEY}"]
    if chat_id:
        env_lines.append(f"LANEHUB_CHAT_ID={chat_id}")
    (tmp_path / ".lanehub.env").write_text("\n".join(env_lines) + "\n")
    (tmp_path / "shot.png").write_bytes(b"\x89PNG fake")
    return tmp_path


def _field(body: bytes, name: str) -> str:
    marker = f'name="{name}"\r\n\r\n'.encode()
    assert marker in body, f"no {name} field in the upload"
    return body.split(marker, 1)[1].split(b"\r\n--", 1)[0].decode()


@pytest.mark.parametrize("caption", [
    "@IrishkaSit Ира, глянь превью",   # a mention first: -F read it as a file and curl exited 26
    "<not-a-file> still text",          # -F reads "<path" as file contents
    "plain caption",
])
def test_send_file_caption_is_sent_verbatim(tmp_path, hub, caption):
    base, seen = hub
    proj = _project(tmp_path, base, chat_id="-100")
    res = subprocess.run(["bash", "tg-send-file.sh", "shot.png", caption],
                         cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "sent ✓ shot.png" in res.stdout
    assert len(seen) == 1
    req = seen[0]
    assert req["path"] == "/backend/sendFile"
    assert req["headers"]["X-Bridge-Token"] == FAKE_KEY
    assert _field(req["body"], "caption") == caption
    assert _field(req["body"], "asDocument") == "false"
    assert _field(req["body"], "chatId") == "-100"
    assert b"\x89PNG fake" in req["body"]
    logged = json.loads((proj / "tg-chat-log.jsonl").read_text().splitlines()[-1])
    assert logged["text"] == caption and logged["ok"] is True and logged["file"] == "shot.png"


def test_send_file_without_caption_sends_no_caption_field(tmp_path, hub):
    base, seen = hub
    proj = _project(tmp_path, base)
    res = subprocess.run(["bash", "tg-send-file.sh", "--doc", "shot.png"],
                         cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    body = seen[0]["body"]
    assert b'name="caption"' not in body and b'name="chatId"' not in body
    assert _field(body, "asDocument") == "true"


@pytest.fixture
def make_hub():
    """Factory for configurable local HTTP stub hubs (POST /send and GET /feed)."""
    servers = []

    def start(post_handler=None, get_handler=None):
        seen = []

        def _write_reply(handler, result):
            status, payload = result if isinstance(result, tuple) else (200, result)
            if isinstance(payload, (dict, list)):
                raw = json.dumps(payload).encode()
                ctype = "application/json"
            elif isinstance(payload, str):
                raw = payload.encode()
                ctype = "text/plain"
            else:
                raw = payload
                ctype = "application/octet-stream"
            handler.send_response(status)
            handler.send_header("Content-Type", ctype)
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                parsed = urlparse(self.path)
                req = {
                    "method": "POST",
                    "path": parsed.path,
                    "query": parse_qs(parsed.query),
                    "headers": dict(self.headers),
                    "body": body,
                }
                seen.append(req)
                res = post_handler(req) if post_handler else {"ok": True, "messageId": 7, "chatId": "-100"}
                _write_reply(self, res)

            def do_GET(self):
                parsed = urlparse(self.path)
                req = {
                    "method": "GET",
                    "path": parsed.path,
                    "query": parse_qs(parsed.query),
                    "headers": dict(self.headers),
                }
                seen.append(req)
                res = get_handler(req) if get_handler else {"messages": [], "count": 0, "nextCursor": None}
                _write_reply(self, res)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    try:
        yield start
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def _setup_script(tmp_path: Path, script_name: str, base: str | None, chat_id: str = "") -> Path:
    shutil.copy(SCRIPTS / script_name, tmp_path / script_name)
    if base is not None:
        env_lines = [f"LANEHUB_BASE={base}", "LANEHUB_LANE=backend", f"LANEHUB_API_KEY={FAKE_KEY}"]
        if chat_id:
            env_lines.append(f"LANEHUB_CHAT_ID={chat_id}")
        (tmp_path / ".lanehub.env").write_text("\n".join(env_lines) + "\n")
    return tmp_path


def _feed_row(
    seq: int,
    *,
    lane: str = "frontend",
    update_id: int | None = None,
    date: int = 1700000000,
    text: str = "msg",
    outgoing: bool = False,
    media: dict | None = None,
) -> dict:
    return {
        "lane": lane,
        "updateId": seq if update_id is None else update_id,
        "seq": seq,
        "chatId": -100,
        "from": "Alex" if not outgoing else lane,
        "fromIsBot": outgoing,
        "messageId": seq + 1000,
        "date": date,
        "text": text,
        "outgoing": outgoing,
        "media": media,
    }


def _unused_base_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


# --- tg-report.sh -----------------------------------------------------------


@pytest.mark.parametrize("text", [
    "@name привет",
    "<not-a-file>",
    'quotes "double" and \'single\'',
    "first line\nsecond line\nthird line",
    "статус 🚀✅ готово",
    "Привет, мир! Кириллица и спецсимволы: & $ \\",
])
def test_report_arg_text_is_sent_verbatim(tmp_path, make_hub, text):
    base, seen = make_hub()
    proj = _setup_script(tmp_path, "tg-report.sh", base, chat_id="-100")

    res = subprocess.run(
        ["bash", "tg-report.sh", text],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "sent ✓ via lanehub" in res.stdout
    assert len(seen) == 1

    req = seen[0]
    assert req["path"] == "/backend/send"
    assert req["headers"]["X-Bridge-Token"] == FAKE_KEY
    assert req["headers"]["Content-Type"] == "application/json"
    payload = json.loads(req["body"])
    assert payload == {"text": text, "chatId": "-100"}

    lines = (proj / "tg-chat-log.jsonl").read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["dir"] == "out"
    assert entry["via"] == "lanehub"
    assert entry["chat_id"] == "-100"
    assert entry["message_id"] == 7
    assert entry["ok"] is True
    assert entry["text"] == text
    assert entry["ts"].endswith("Z")


def test_report_reads_stdin_and_appends_log(tmp_path, make_hub):
    base, seen = make_hub()
    proj = _setup_script(tmp_path, "tg-report.sh", base, chat_id="-100")

    res1 = subprocess.run(
        ["bash", "tg-report.sh"],
        cwd=proj,
        input="строка 1\nстрока 2",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr

    res2 = subprocess.run(
        ["bash", "tg-report.sh", "второе сообщение"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res2.returncode == 0, res2.stdout + res2.stderr

    assert [json.loads(r["body"])["text"] for r in seen] == [
        "строка 1\nстрока 2",
        "второе сообщение",
    ]
    entries = [json.loads(line) for line in (proj / "tg-chat-log.jsonl").read_text().splitlines()]
    assert [e["text"] for e in entries] == ["строка 1\nстрока 2", "второе сообщение"]


@pytest.mark.parametrize("file_chat_id,env_chat_id,expected_chat_id", [
    ("", "", None),
    ("-100111", "", "-100111"),
    ("-100111", "-100999", "-100999"),
    ("", "-100999", "-100999"),
])
def test_report_chat_id_resolution(tmp_path, make_hub, file_chat_id, env_chat_id, expected_chat_id):
    base, seen = make_hub()
    proj = _setup_script(tmp_path, "tg-report.sh", base, chat_id=file_chat_id)
    env = os.environ.copy()
    if env_chat_id:
        env["TG_CHAT_ID"] = env_chat_id
    else:
        env.pop("TG_CHAT_ID", None)

    res = subprocess.run(
        ["bash", "tg-report.sh", "ping"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    payload = json.loads(seen[0]["body"])
    if expected_chat_id is None:
        assert "chatId" not in payload
    else:
        assert payload["chatId"] == expected_chat_id


def test_report_hub_ok_false_logs_and_exits_nonzero(tmp_path, make_hub):
    base, _ = make_hub(post_handler=lambda req: (403, {"ok": False, "error": "forbidden"}))
    proj = _setup_script(tmp_path, "tg-report.sh", base, chat_id="-100")

    res = subprocess.run(
        ["bash", "tg-report.sh", "hello"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 1
    assert "FAILED:" in res.stdout
    assert "forbidden" in res.stdout

    entry = json.loads((proj / "tg-chat-log.jsonl").read_text().strip())
    assert entry["ok"] is False
    assert entry["message_id"] is None
    assert entry["chat_id"] == "null"
    assert entry["text"] == "hello"


@pytest.mark.parametrize("status,body", [
    (500, {"detail": "upstream error"}),
    (502, "Bad Gateway"),  # a proxy's plain-text page: jq used to kill the script under set -e
    (502, "<html><body>502 Bad Gateway</body></html>"),
])
def test_report_hub_error_is_logged_and_reported(tmp_path, make_hub, status, body):
    base, _ = make_hub(post_handler=lambda req: (status, body))
    proj = _setup_script(tmp_path, "tg-report.sh", base, chat_id="-100")

    res = subprocess.run(
        ["bash", "tg-report.sh", "hello"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert "FAILED:" in res.stdout
    entry = json.loads((proj / "tg-chat-log.jsonl").read_text().strip())
    assert entry["ok"] is False and entry["text"] == "hello" and entry["message_id"] is None


def test_report_hub_unreachable_is_logged_and_reported(tmp_path):
    proj = _setup_script(tmp_path, "tg-report.sh", _unused_base_url(), chat_id="-100")

    res = subprocess.run(
        ["bash", "tg-report.sh", "hello"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert "FAILED:" in res.stdout and "hub unreachable" in res.stdout
    entry = json.loads((proj / "tg-chat-log.jsonl").read_text().strip())
    assert entry["ok"] is False and entry["text"] == "hello"


def test_report_missing_env_fails(tmp_path):
    proj = _setup_script(tmp_path, "tg-report.sh", base=None)
    env = {k: v for k, v in os.environ.items() if not k.startswith("LANEHUB_")}
    res = subprocess.run(
        ["bash", "tg-report.sh", "hello"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode != 0
    assert "LANEHUB_BASE" in res.stderr
    assert not (proj / "tg-chat-log.jsonl").exists()


# --- tg-fetch.sh ------------------------------------------------------------


def test_fetch_initial_run_saves_cursors_and_skips_own_outgoing(tmp_path, make_hub):
    rows = [
        _feed_row(100, lane="backend", update_id=10, date=1700000010, text="hi", outgoing=False),
        _feed_row(101, lane="backend", update_id=11, date=1700000011, text="own out", outgoing=True),
        _feed_row(
            102,
            lane="frontend",
            update_id=12,
            date=1700000012,
            text="other out",
            outgoing=True,
            media={"kind": "photo", "fileId": "f1"},
        ),
    ]
    base, seen = make_hub(get_handler=lambda req: {"messages": rows, "count": len(rows), "nextCursor": 102})
    proj = _setup_script(tmp_path, "tg-fetch.sh", base)

    res = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "fetched 3 feed row(s), appended 2 new" in res.stdout

    assert len(seen) == 1
    req = seen[0]
    assert req["path"] == "/backend/feed"
    assert req["headers"]["X-Bridge-Token"] == FAKE_KEY
    assert req["query"]["order"] == ["asc"]
    assert req["query"]["limit"] == ["500"]
    assert req["query"]["sinceDate"] == ["0"]

    logged = [json.loads(line) for line in (proj / "tg-chat-log.jsonl").read_text().splitlines()]
    assert len(logged) == 2
    assert logged[0]["dir"] == "in" and logged[0]["text"] == "hi" and logged[0]["seq"] == 100
    assert logged[1]["dir"] == "out-lane" and logged[1]["lane"] == "frontend"
    assert logged[1]["media"] == {"kind": "photo", "fileId": "f1"}

    assert (proj / ".lanehub.feed.cursor").read_text().strip() == "102"
    assert (proj / ".lanehub.feed.since").read_text().strip() == "1700000012"


def test_fetch_subsequent_run_uses_after_cursor_and_handles_empty(tmp_path, make_hub):
    rows = [_feed_row(10, lane="frontend", update_id=1, date=1700000100, text="one")]

    def on_get(req):
        if "sinceDate" in req["query"]:
            return {"messages": rows, "count": 1, "nextCursor": 10}
        return {"messages": [], "count": 0, "nextCursor": 10}

    base, seen = make_hub(get_handler=on_get)
    proj = _setup_script(tmp_path, "tg-fetch.sh", base)

    res1 = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res1.returncode == 0, res1.stdout + res1.stderr
    res2 = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "fetched 0 feed row(s), appended 0 new" in res2.stdout

    assert len(seen) == 2
    assert seen[1]["query"]["after"] == ["10"]
    assert len((proj / "tg-chat-log.jsonl").read_text().splitlines()) == 1
    assert (proj / ".lanehub.feed.cursor").read_text().strip() == "10"


def test_fetch_paginates_multiple_pages_by_next_cursor(tmp_path, make_hub):
    page1 = [_feed_row(seq, lane="frontend", update_id=seq, date=1700000000 + seq, text=f"m{seq}") for seq in range(11, 511)]
    page2 = [_feed_row(seq, lane="frontend", update_id=seq, date=1700000000 + seq, text=f"m{seq}") for seq in range(511, 514)]

    def on_get(req):
        after = req["query"].get("after", [""])[0]
        if after == "10":
            return {"messages": page1, "count": len(page1), "nextCursor": 510}
        if after == "510":
            return {"messages": page2, "count": len(page2), "nextCursor": 513}
        return {"messages": [], "count": 0, "nextCursor": int(after)}

    base, seen = make_hub(get_handler=on_get)
    proj = _setup_script(tmp_path, "tg-fetch.sh", base)
    (proj / ".lanehub.feed.cursor").write_text("10\n")

    res = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "fetched 503 feed row(s), appended 503 new" in res.stdout
    assert [req["query"]["after"][0] for req in seen] == ["10", "510"]

    logged = [json.loads(line) for line in (proj / "tg-chat-log.jsonl").read_text().splitlines()]
    assert [row["seq"] for row in logged] == list(range(11, 514))
    assert (proj / ".lanehub.feed.cursor").read_text().strip() == "513"
    assert (proj / ".lanehub.feed.since").read_text().strip() == "1700000513"

    res_again = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res_again.returncode == 0, res_again.stdout + res_again.stderr
    assert "fetched 0 feed row(s), appended 0 new" in res_again.stdout
    assert seen[-1]["query"]["after"] == ["513"]
    assert len((proj / "tg-chat-log.jsonl").read_text().splitlines()) == 503


def test_fetch_deduplicates_on_rerun_without_cursor(tmp_path, make_hub):
    calls = 0

    def on_get(req):
        nonlocal calls
        calls += 1
        if calls == 1:
            rows = [
                _feed_row(1, lane="frontend", update_id=1, date=100, text="first"),
                _feed_row(2, lane="frontend", update_id=2, date=105, text="boundary"),
            ]
        else:
            rows = [
                _feed_row(2, lane="frontend", update_id=2, date=105, text="boundary"),
                _feed_row(3, lane="frontend", update_id=3, date=106, text="next"),
            ]
        return {"messages": rows, "count": len(rows)}

    base, seen = make_hub(get_handler=on_get)
    proj = _setup_script(tmp_path, "tg-fetch.sh", base)

    res1 = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert not (proj / ".lanehub.feed.cursor").exists()
    assert (proj / ".lanehub.feed.since").read_text().strip() == "105"

    res2 = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "fetched 2 feed row(s), appended 1 new" in res2.stdout
    assert seen[1]["query"]["sinceDate"] == ["104"]

    logged = [json.loads(line) for line in (proj / "tg-chat-log.jsonl").read_text().splitlines()]
    assert [(row["lane"], row["update_id"]) for row in logged] == [
        ("frontend", 1),
        ("frontend", 2),
        ("frontend", 3),
    ]


def test_fetch_bootstraps_from_since_file(tmp_path, make_hub):
    rows = [_feed_row(42, lane="frontend", update_id=42, date=505, text="bootstrapped")]
    base, seen = make_hub(get_handler=lambda req: {"messages": rows, "count": 1, "nextCursor": 42})
    proj = _setup_script(tmp_path, "tg-fetch.sh", base)
    (proj / ".lanehub.feed.since").write_text("500\n")

    res = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert seen[0]["query"]["sinceDate"] == ["499"]
    assert (proj / ".lanehub.feed.cursor").read_text().strip() == "42"


def test_fetch_hub_unreachable_fails_without_touching_log(tmp_path):
    proj = _setup_script(tmp_path, "tg-fetch.sh", _unused_base_url())
    existing_log = json.dumps({"dir": "in", "text": "keep me"}) + "\n"
    (proj / "tg-chat-log.jsonl").write_text(existing_log)
    (proj / ".lanehub.feed.cursor").write_text("50\n")
    (proj / ".lanehub.feed.since").write_text("1700000000\n")

    res = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode != 0
    assert (proj / "tg-chat-log.jsonl").read_text() == existing_log
    assert (proj / ".lanehub.feed.cursor").read_text() == "50\n"
    assert (proj / ".lanehub.feed.since").read_text() == "1700000000\n"


@pytest.mark.parametrize("status,body", [
    (500, {"detail": "db down"}),
    (502, "Bad Gateway"),
])
def test_fetch_hub_5xx_fails_without_touching_log(tmp_path, make_hub, status, body):
    base, _ = make_hub(get_handler=lambda req: (status, body))
    proj = _setup_script(tmp_path, "tg-fetch.sh", base)
    existing_log = json.dumps({"dir": "in", "text": "keep me"}) + "\n"
    (proj / "tg-chat-log.jsonl").write_text(existing_log)
    (proj / ".lanehub.feed.cursor").write_text("50\n")

    res = subprocess.run(["bash", "tg-fetch.sh"], cwd=proj, capture_output=True, text=True, timeout=30)
    assert res.returncode == 1
    assert "FAILED:" in res.stderr
    assert (proj / "tg-chat-log.jsonl").read_text() == existing_log
    assert (proj / ".lanehub.feed.cursor").read_text() == "50\n"
