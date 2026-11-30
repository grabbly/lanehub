"""MCP server at /{lane}/mcp (docs/MCP-SPEC.md): protocol, auth, every tool,
one-time upload/download links, and the media kinds in both directions."""
import base64
from urllib.parse import urlparse

import pytest

from conftest import _make_client, login, make_lane

# A made-up value for the secret hand-over tests — built at runtime, never a literal.
FAKE_VALUE = "-".join(["not", "a", "real", "value"])


def _secret(slug):
    from app import db

    return db.get_lane(slug)["webhook_secret"]


def _push(client, slug, update_id, message_id, chat_id=-100500, user="alice", date=None, **content):
    msg = {
        "message_id": message_id,
        "from": {"id": 42, "is_bot": False, "username": user},
        "chat": {"id": chat_id, "title": "Test chat", "type": "supergroup" if chat_id < 0 else "private"},
        "date": date or 1_700_000_000 + update_id,
        **content,
    }
    resp = client.post(f"/{slug}/webhook", json={"update_id": update_id, "message": msg},
                       headers={"X-Telegram-Bot-Api-Secret-Token": _secret(slug)})
    assert resp.status_code == 200, resp.text


def rpc(client, slug, key, method, params=None, msg_id=1, headers=None):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post(f"/{slug}/mcp", json=body, headers={"X-Bridge-Token": key, **(headers or {})})


def call(client, slug, key, name, args=None):
    resp = rpc(client, slug, key, "tools/call", {"name": name, "arguments": args or {}})
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    if not result["isError"]:
        assert result["structuredContent"] is not None
    return result


def ok(result):
    assert result["isError"] is False, result["content"]
    return result["structuredContent"]


def err(result):
    assert result["isError"] is True, result
    return result["content"][0]["text"]


def _path(url):
    return urlparse(url).path


def _sends(client, method):
    return [c for c in client.fake_tg.calls if c[1] == method]


@pytest.fixture
def lane(client):
    login(client)
    return make_lane(client)


# --- protocol ----------------------------------------------------------------------


def test_initialize_negotiates_version_and_carries_instructions(client, lane):
    key = lane["apiKey"]
    res = rpc(client, "backend", key, "initialize",
              {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert res.status_code == 200
    r = res.json()
    assert r["id"] == 1 and r["jsonrpc"] == "2.0"
    body = r["result"]
    assert body["protocolVersion"] == "2025-06-18"
    assert body["capabilities"] == {"tools": {"listChanged": False}}
    assert body["serverInfo"]["name"] == "lanehub"
    assert "@test_bot" in body["instructions"]
    assert "-100500" in body["instructions"]
    assert "/autopilot_on_test" in body["instructions"]
    assert key not in body["instructions"]

    older = rpc(client, "backend", key, "initialize", {"protocolVersion": "2024-11-05"}).json()["result"]
    assert older["protocolVersion"] == "2024-11-05"
    future = rpc(client, "backend", key, "initialize", {"protocolVersion": "2099-01-01"}).json()["result"]
    assert future["protocolVersion"] == "2025-06-18"


def test_tools_list_ping_notifications_and_errors(client, lane):
    key = lane["apiKey"]
    tools = rpc(client, "backend", key, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "read_chat", "send_message", "send_file", "get_file", "lane_info",
        "ask_operator", "autopilot", "send_secret", "get_secret",
    }
    for t in tools:
        assert t["inputSchema"]["type"] == "object" and t["description"]

    assert rpc(client, "backend", key, "ping").json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    note = client.post("/backend/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                       headers={"X-Bridge-Token": key})
    assert note.status_code == 202 and note.content == b""

    assert rpc(client, "backend", key, "nope").json()["error"]["code"] == -32601
    unknown = rpc(client, "backend", key, "tools/call", {"name": "rm_rf", "arguments": {}}).json()
    assert unknown["error"]["code"] == -32602
    bad = client.post("/backend/mcp", content=b"{not json", headers={"X-Bridge-Token": key})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700

    batch = client.post("/backend/mcp", headers={"X-Bridge-Token": key}, json=[
        {"jsonrpc": "2.0", "id": 7, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
    ]).json()
    assert [a["id"] for a in batch] == [7, 8]


def test_auth_origin_and_no_stream(client, lane):
    make_lane(client, slug="front")
    assert rpc(client, "backend", "", "ping").status_code == 401
    assert rpc(client, "backend", "wrong", "ping").status_code == 401
    from app import db

    other_key = db.get_lane("front")["api_key"]
    assert rpc(client, "backend", other_key, "ping").status_code == 401  # one key = one lane
    assert rpc(client, "ghost", lane["apiKey"], "ping").status_code == 404

    evil = rpc(client, "backend", lane["apiKey"], "ping", headers={"Origin": "https://evil.example.com"})
    assert evil.status_code == 403
    own = rpc(client, "backend", lane["apiKey"], "ping", headers={"Origin": "http://testserver"})
    assert own.status_code == 200

    assert client.get("/backend/mcp", headers={"X-Bridge-Token": lane["apiKey"]}).status_code == 405

    client.patch("/admin/api/lanes/backend", json={"enabled": False})
    assert rpc(client, "backend", lane["apiKey"], "ping").status_code == 403


def test_flag_off_means_no_endpoint(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "mcp_enabled", False)
    gen = _make_client(tmp_path, monkeypatch)
    c = next(gen)
    try:
        login(c)
        lane = make_lane(c)
        assert rpc(c, "backend", lane["apiKey"], "ping").status_code == 404
        assert c.get("/api/session").json()["mcpEnabled"] is False
    finally:
        gen.close()


def test_session_reports_mcp_on_by_default(client):
    assert client.get("/api/session").json()["mcpEnabled"] is True


# --- read_chat ---------------------------------------------------------------------


def test_read_chat_latest_cursor_and_unread(client, lane):
    key = lane["apiKey"]
    for i in range(1, 4):
        _push(client, "backend", i, 100 + i, text=f"m{i}")

    page = ok(call(client, "backend", key, "read_chat"))
    assert [m["text"] for m in page["messages"]] == ["m1", "m2", "m3"]  # oldest first
    row = page["messages"][0]
    assert row["from"] == "alice" and row["fromIsBot"] is False and row["outgoing"] is False
    assert "lane" not in row and "updateId" not in row and "chatId" not in row

    last2 = ok(call(client, "backend", key, "read_chat", {"limit": 2}))
    assert [m["text"] for m in last2["messages"]] == ["m2", "m3"]

    first = page["messages"][0]["seq"]
    after = ok(call(client, "backend", key, "read_chat", {"after": first, "limit": 1}))
    assert [m["text"] for m in after["messages"]] == ["m2"] and after["more"] is True

    unread = ok(call(client, "backend", key, "read_chat", {"unread": True}))
    assert [m["text"] for m in unread["messages"]] == ["m1", "m2", "m3"]
    assert ok(call(client, "backend", key, "read_chat", {"unread": True}))["messages"] == []
    _push(client, "backend", 4, 104, text="m4")
    assert [m["text"] for m in ok(call(client, "backend", key, "read_chat", {"unread": True}))["messages"]] == ["m4"]

    assert "limit" in err(call(client, "backend", key, "read_chat", {"limit": 0}))


def test_read_chat_shows_own_dms_but_never_another_lanes(client, lane):
    front = make_lane(client, slug="front")
    _push(client, "backend", 1, 1, text="team")
    _push(client, "backend", 2, 2, chat_id=4242, text="dm to backend")
    _push(client, "front", 3, 3, chat_id=4343, text="dm to front")

    rows = ok(call(client, "backend", lane["apiKey"], "read_chat"))["messages"]
    assert [(m["text"], m.get("dm", False)) for m in rows] == [("team", False), ("dm to backend", True)]
    front_rows = ok(call(client, "front", front["apiKey"], "read_chat"))["messages"]
    assert "dm to backend" not in [m["text"] for m in front_rows]


# --- send_message ------------------------------------------------------------------


def test_send_message_goes_to_the_bound_chat(client, lane):
    res = ok(call(client, "backend", lane["apiKey"], "send_message",
                  {"text": "deploy done", "silent": True, "parseMode": "HTML", "replyToMessageId": 5}))
    assert res["ok"] is True and res["parts"] == 1 and res["messageId"]
    payload = _sends(client, "sendMessage")[-1][2]
    assert payload["chat_id"] == "-100500" and payload["text"] == "deploy done"
    assert payload["parse_mode"] == "HTML" and payload["disable_notification"] is True

    # it lands in the feed like any /send
    rows = ok(call(client, "backend", lane["apiKey"], "read_chat"))["messages"]
    assert rows[-1]["text"] == "deploy done" and rows[-1]["outgoing"] is True

    assert "parseMode" in err(call(client, "backend", lane["apiKey"], "send_message",
                                   {"text": "x", "parseMode": "BBCode"}))
    assert "text is required" in err(call(client, "backend", lane["apiKey"], "send_message", {"text": ""}))


def test_send_message_on_unbound_lane_is_a_tool_error(client):
    login(client)
    lane = make_lane(client, chat_id="")
    assert "not bound" in err(call(client, "backend", lane["apiKey"], "send_message", {"text": "hi"}))


# --- send_file ---------------------------------------------------------------------


def test_send_file_inline_text_and_base64(client, lane):
    key = lane["apiKey"]
    res = ok(call(client, "backend", key, "send_file",
                  {"filename": "report.md", "content": "# Report\nall green", "caption": "nightly"}))
    assert res["kind"] == "document"
    tg = _sends(client, "sendDocument")[-1][2]
    assert tg["filename"] == "report.md" and tg["mime"] == "text/markdown" and tg["caption"] == "nightly"

    png = base64.b64encode(b"\x89PNG fake").decode()
    assert ok(call(client, "backend", key, "send_file", {"filename": "shot.png", "contentBase64": png}))["kind"] == "photo"

    assert "base64" in err(call(client, "backend", key, "send_file", {"filename": "a.bin", "contentBase64": "@@@"}))
    big = "x" * (1024 * 1024 + 1)
    assert "over 1 MB" in err(call(client, "backend", key, "send_file", {"filename": "big.txt", "content": big}))
    assert "either" in err(call(client, "backend", key, "send_file",
                                {"filename": "a.txt", "content": "a", "contentBase64": png}))


@pytest.mark.parametrize("filename,method,kind", [
    ("shot.png", "sendPhoto", "photo"),
    ("photo.JPG", "sendPhoto", "photo"),
    ("demo.mp4", "sendVideo", "video"),
    ("screen.mov", "sendVideo", "video"),
    ("note.ogg", "sendVoice", "voice"),
    ("song.mp3", "sendAudio", "audio"),
    ("call.m4a", "sendAudio", "audio"),
    ("fun.gif", "sendAnimation", "animation"),
    ("spec.pdf", "sendDocument", "document"),
    ("dump.bin", "sendDocument", "document"),
])
def test_send_file_upload_link_picks_the_telegram_form(client, lane, filename, method, kind):
    link = ok(call(client, "backend", lane["apiKey"], "send_file", {"filename": filename, "caption": "look"}))
    assert link["command"].startswith("curl -sS -F file=@") and link["uploadUrl"] in link["command"]
    assert lane["apiKey"] not in link["uploadUrl"]
    # curl labels most files application/octet-stream: the hub goes by the name
    up = client.post(_path(link["uploadUrl"]), files={"file": (filename, b"bytes", "application/octet-stream")})
    assert up.status_code == 200, up.text
    assert up.json()["ok"] is True and up.json()["kind"] == kind
    call_ = _sends(client, method)[-1][2]
    assert call_["chat_id"] == "-100500" and call_["caption"] == "look"

    again = client.post(_path(link["uploadUrl"]), files={"file": (filename, b"bytes", "application/octet-stream")})
    assert again.status_code == 404  # works once


def test_send_file_explicit_send_as(client, lane):
    link = ok(call(client, "backend", lane["apiKey"], "send_file", {"filename": "shot.png", "sendAs": "document"}))
    client.post(_path(link["uploadUrl"]), files={"file": ("shot.png", b"x", "image/png")})
    assert _sends(client, "sendDocument") and not _sends(client, "sendPhoto")
    assert "sendAs" in err(call(client, "backend", lane["apiKey"], "send_file", {"filename": "a", "sendAs": "hologram"}))


def test_upload_link_is_bound_to_its_lane_and_expires(client, lane):
    from app import db

    make_lane(client, slug="front")
    link = ok(call(client, "backend", lane["apiKey"], "send_file", {"filename": "a.txt"}))
    ticket = link["uploadUrl"].rsplit("/", 1)[-1]
    assert client.post(f"/front/upload/{ticket}", files={"file": ("a.txt", b"x")}).status_code == 404
    # the wrong-lane attempt did not use it up
    assert client.post(_path(link["uploadUrl"]), files={"file": ("a.txt", b"x")}).status_code == 200

    stale = db.create_ticket("backend", "up", {"action": "send_file", "filename": "a.txt"}, -1)
    assert client.post(f"/backend/upload/{stale['id']}", files={"file": ("a.txt", b"x")}).status_code == 404

    link = ok(call(client, "backend", lane["apiKey"], "send_file", {"filename": "a.txt"}))
    client.patch("/admin/api/lanes/backend", json={"enabled": False})
    assert client.post(_path(link["uploadUrl"]), files={"file": ("a.txt", b"x")}).status_code == 403


def test_rest_send_file_takes_send_as_and_keeps_old_default(client, lane):
    h = {"X-Bridge-Token": lane["apiKey"]}
    r = client.post("/backend/sendFile", headers=h, files={"file": ("demo.mp4", b"v", "video/mp4")})
    assert r.json()["kind"] == "document"  # no sendAs: photo-or-document, as before
    r = client.post("/backend/sendFile", headers=h, files={"file": ("demo.mp4", b"v", "video/mp4")},
                    data={"sendAs": "auto"})
    assert r.json()["kind"] == "video"
    r = client.post("/backend/sendFile", headers=h, files={"file": ("n.ogg", b"v", "audio/ogg")},
                    data={"sendAs": "voice"})
    assert r.json()["kind"] == "voice"


# --- get_file ----------------------------------------------------------------------


def test_get_file_photo_comes_back_as_an_image(client, lane):
    _push(client, "backend", 1, 1, caption="pic", photo=[
        {"file_id": "AgACphoto", "file_unique_id": "u1", "width": 10, "height": 10, "file_size": 3}])
    row = ok(call(client, "backend", lane["apiKey"], "read_chat"))["messages"][-1]
    assert row["media"]["kind"] == "photo"
    res = call(client, "backend", lane["apiKey"], "get_file", {"fileId": row["media"]["fileId"]})
    assert res["isError"] is False
    image, text = res["content"]
    assert image == {"type": "image", "data": base64.b64encode(b"\xff\xd8\xff").decode(), "mimeType": "image/jpeg"}
    assert '"kind": "photo"' in text["text"]
    assert "downloadUrl" not in res["structuredContent"]


def test_get_file_small_text_document_inline(client, lane, monkeypatch):
    async def fake_download(bot_token, file_path, timeout=60):
        return b"line one\nline two", "application/octet-stream"

    monkeypatch.setattr("app.telegram.download_file", fake_download)
    _push(client, "backend", 1, 1, document={"file_id": "BQAlog", "file_unique_id": "d1", "file_name": "app.log",
                                              "mime_type": "text/plain", "file_size": 17})
    res = ok(call(client, "backend", lane["apiKey"], "get_file", {"fileId": "BQAlog"}))
    assert res["text"] == "line one\nline two" and "downloadUrl" not in res


def test_get_file_video_is_a_one_time_download_link(client, lane):
    _push(client, "backend", 1, 1, video={"file_id": "BAAvideo", "file_unique_id": "v1", "mime_type": "video/mp4",
                                           "file_size": 9_000_000, "duration": 12, "file_name": "demo clip.mp4"})
    downloads_before = len(_sends(client, "download"))
    res = ok(call(client, "backend", lane["apiKey"], "get_file", {"fileId": "BAAvideo"}))
    assert res["kind"] == "video" and res["duration"] == 12 and res["mime"] == "video/mp4"
    assert res["command"] == f"curl -sS -o democlip.mp4 {res['downloadUrl']}"
    assert len(_sends(client, "download")) == downloads_before  # nothing fetched until the link is used

    got = client.get(_path(res["downloadUrl"]))
    assert got.status_code == 200 and got.content == b"\xff\xd8\xff"
    assert got.headers["content-disposition"] == 'attachment; filename="democlip.mp4"'
    assert client.get(_path(res["downloadUrl"])).status_code == 404  # works once


def test_get_file_voice_gives_transcript_and_link(client, lane, monkeypatch):
    from app import db
    from app.config import settings

    voice = {"file_id": "AwAvoice", "file_unique_id": "vo1", "mime_type": "audio/ogg", "file_size": 900, "duration": 7}
    _push(client, "backend", 1, 1, voice=voice)
    res = ok(call(client, "backend", lane["apiKey"], "get_file", {"fileId": "AwAvoice"}))
    assert res["kind"] == "voice" and res["transcriptStatus"] == "off" and res["downloadUrl"]

    monkeypatch.setattr(settings, "stt_url", "http://stt.example.com/transcribe")
    res = ok(call(client, "backend", lane["apiKey"], "get_file", {"fileId": "AwAvoice"}))
    assert res["transcriptStatus"] == "pending" and res["transcript"] is None
    db.update_transcript_done("vo1", "привет, глянь деплой")
    res = ok(call(client, "backend", lane["apiKey"], "get_file", {"fileId": "AwAvoice"}))
    assert res["transcriptStatus"] == "done" and res["transcript"] == "привет, глянь деплой"


def test_get_file_does_not_describe_another_chats_file(client, lane):
    other = make_lane(client, slug="other", chat_id="-100600")
    _push(client, "backend", 1, 1, document={"file_id": "BQAsecretdoc", "file_unique_id": "d9",
                                              "file_name": "plans.pdf", "mime_type": "application/pdf", "file_size": 5})
    res = ok(call(client, "other", other["apiKey"], "get_file", {"fileId": "BQAsecretdoc"}))
    assert res["name"] is None and res["kind"] is None


# --- lane_info, ask_operator, autopilot --------------------------------------------


def test_lane_info(client, lane):
    info = ok(call(client, "backend", lane["apiKey"], "lane_info"))
    assert info["lane"] == "backend" and info["defaultChatId"] == "-100500"
    assert info["botCanPost"]["ok"] is True


def test_ask_operator(client, lane):
    from app import db

    assert "no operator chat" in err(call(client, "backend", lane["apiKey"], "ask_operator", {"question": "uk or pl?"}))
    db.set_lane_state("backend", "operator_chat_id", "-100999")
    res = ok(call(client, "backend", lane["apiKey"], "ask_operator", {"question": "uk or pl?"}))
    assert res["ok"] is True and "wait" in res["note"]
    payload = _sends(client, "sendMessage")[-1][2]
    assert payload["chat_id"] == "-100999" and payload["text"] == "❓ uk or pl?"
    assert db.get_lane_state("backend", "awaiting_answer") == "1"


def test_autopilot(client, lane):
    key = lane["apiKey"]
    assert ok(call(client, "backend", key, "autopilot"))["on"] is False
    on = ok(call(client, "backend", key, "autopilot", {"action": "on", "hours": 2}))
    assert on["on"] is True and on["until"] and "no watcher" in on["note"]
    off = ok(call(client, "backend", key, "autopilot", {"action": "off"}))
    assert off["on"] is False
    assert "hours" in err(call(client, "backend", key, "autopilot", {"action": "on", "hours": 500}))


# --- secrets -----------------------------------------------------------------------


def test_secret_hand_over_never_passes_through_tool_results(client, lane):
    front = make_lane(client, slug="front")
    assert "unknown target lane" in err(call(client, "backend", lane["apiKey"], "send_secret", {"to": "ghost"}))

    send = call(client, "backend", lane["apiKey"], "send_secret", {"to": "front", "note": "test key"})
    link = ok(send)
    up = client.post(_path(link["uploadUrl"]), files={"file": ("v.txt", (FAKE_VALUE + "\n").encode())})
    assert up.status_code == 200, up.text
    ref = up.json()["ref"]
    assert ref.startswith("lanehub-secret:") and up.json()["to"] == "front"

    # a lane it wasn't meant for gets nothing (and doesn't use it up)
    wrong = ok(call(client, "backend", lane["apiKey"], "get_secret", {"ref": ref}))
    assert client.get(_path(wrong["downloadUrl"])).status_code == 404

    get = call(client, "front", front["apiKey"], "get_secret", {"ref": ref})
    link = ok(get)
    assert "umask 077" in link["command"]
    got = client.get(_path(link["downloadUrl"]))
    assert got.status_code == 200 and got.text == FAKE_VALUE
    assert got.headers["cache-control"] == "no-store"

    again = ok(call(client, "front", front["apiKey"], "get_secret", {"ref": ref}))
    assert client.get(_path(again["downloadUrl"])).status_code == 404  # read once
    for result in (send, get):
        assert FAKE_VALUE not in str(result)
    assert all(FAKE_VALUE not in str(c) for c in client.fake_tg.calls)


def test_panel_dialog_offers_mcp_command(client):
    html = client.get("/").text
    assert 'id="rec-mode-mcp"' in html and "function mcpPromptText" in html
    assert "claude mcp add --transport http --scope local lanehub ${base}/mcp" in html
