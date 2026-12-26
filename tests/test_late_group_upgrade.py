"""A group that became a supergroup before the lane was bound to its old id:
the service message found no lane to rebind, so the hub must learn the new id
from Telegram's errors."""
import types

import pytest

from conftest import login, make_lane

OLD, NEW = "-5000000001", "-1005000000001"
UPGRADED = "Bad Request: group chat was upgraded to a supergroup chat"


@pytest.fixture
def upgraded(client, monkeypatch):
    """Real Telegram's behaviour: getChat on the old id still answers "group",
    other calls fail and name the new id."""
    from app.telegram import TelegramError
    login(client)
    client.fake_tg.basic_groups.add(OLD)
    real = client.fake_tg.__class__.__call__
    real_upload = client.fake_tg.upload

    def refuse(payload):
        if str(payload.get("chat_id")) == OLD:
            raise TelegramError(UPGRADED, {"parameters": {"migrate_to_chat_id": int(NEW)}})

    async def call(self, bot_token, method, payload=None, timeout=15):
        if method not in ("getChat", "getChatMember"):
            refuse(payload or {})
        return await real(self, bot_token, method, payload, timeout)

    async def upload(bot_token, method, field, filename, content, mime, data, timeout=120):
        refuse(data)
        return await real_upload(bot_token, method, field, filename, content, mime, data, timeout)

    monkeypatch.setattr("app.telegram.tg_call", types.MethodType(call, client.fake_tg))
    monkeypatch.setattr("app.telegram.tg_upload", upload)
    return client


def _bound_to_old(client):
    """A lane already sitting on the old id, as 0.19.0 left it."""
    from app import db
    lane = make_lane(client)
    db.update_lane("backend", {"default_chat_id": OLD})
    return {"X-Bridge-Token": lane["apiKey"]}


def test_binding_to_the_old_id_takes_the_new_one(upgraded):
    assert make_lane(upgraded, chat_id=OLD)["defaultChatId"] == NEW
    body = upgraded.post("/admin/api/bot-check", json={"fromLane": "backend", "chatId": OLD}).json()
    assert body["chatId"] == NEW


def test_plain_basic_group_keeps_its_id(client):
    login(client)
    client.fake_tg.basic_groups.add("-4242")
    assert make_lane(client, chat_id="-4242")["defaultChatId"] == "-4242"


def test_refused_send_rebinds_and_goes_out(upgraded):
    from app import db
    h = _bound_to_old(upgraded)
    text = "a" * 3900 + "\n" + "b" * 3900
    resp = upgraded.post("/backend/send", json={"text": text, "replyToMessageId": 7}, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["chatId"] == int(NEW) and resp.json()["parts"] == 2
    assert db.get_lane("backend")["default_chat_id"] == NEW
    sent = [p for _, m, p in upgraded.fake_tg.calls if m == "sendMessage"]
    assert [p["chat_id"] for p in sent] == [NEW, NEW]
    assert "reply_parameters" not in sent[0]  # the old chat's message ids mean nothing there
    # agents that still pass the old id keep working
    assert upgraded.post("/backend/send", json={"text": "x", "chatId": OLD}, headers=h).status_code == 200


def test_refused_file_rebinds_and_goes_out(upgraded):
    from app import db
    h = _bound_to_old(upgraded)
    resp = upgraded.post("/backend/sendFile", files={"file": ("a.txt", b"hi", "text/plain")}, headers=h)
    assert resp.status_code == 200, resp.text
    assert db.get_lane("backend")["default_chat_id"] == NEW


def test_messages_received_before_the_rebind_show_in_the_feed(upgraded):
    from app import db
    h = _bound_to_old(upgraded)
    db.store_message(lane_slug="other", update_id=1, message_id=2, chat_id=int(NEW), chat_title="G",
                     from_user="owner", text="missed", date=5, is_outgoing=False)
    assert upgraded.get("/backend/feed", headers=h).json()["count"] == 0
    upgraded.post("/backend/send", json={"text": "hi"}, headers=h)
    texts = [m["text"] for m in upgraded.get("/backend/feed", headers=h).json()["messages"]]
    assert "missed" in texts
