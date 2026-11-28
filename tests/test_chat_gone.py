"""Tests for the per-lane `chat_gone` flag (chat deleted / bot kicked)."""
import asyncio
import types

import pytest

from conftest import login, make_lane


def _patch_tg_error(client, monkeypatch, method_to_fail: str, description: str, payload: dict | None = None):
    """Make FakeTG raise TelegramError for one Bot API method."""
    real = client.fake_tg.__class__.__call__

    async def failing(self, bot_token, method, call_payload=None, timeout=15):
        if method == method_to_fail:
            from app.telegram import TelegramError
            raise TelegramError(description, payload)
        return await real(self, bot_token, method, call_payload, timeout)

    monkeypatch.setattr("app.telegram.tg_call", types.MethodType(failing, client.fake_tg))
    return real


def _push_update(client, slug: str, *, update_id: int, chat_id: int, text: str = "hello"):
    from app import db
    resp = client.post(
        f"/{slug}/webhook",
        json={
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "from": {"id": 42, "is_bot": False, "username": "alice"},
                "chat": {"id": chat_id, "title": "Test chat", "type": "supergroup"},
                "date": 1_700_000_000 + update_id,
                "text": text,
            },
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": db.get_lane(slug)["webhook_secret"]},
    )
    assert resp.status_code == 200, resp.text


def _admin_lane(client, slug: str) -> dict:
    lanes = client.get("/admin/api/lanes").json()["lanes"]
    return next(lane for lane in lanes if lane["slug"] == slug)


def test_set_my_commands_group_deleted_sets_chat_gone_in_admin_and_info(client, monkeypatch):
    from app import db
    from app.config import settings
    from app.runtime import chat_gone, runtime

    login(client)
    lane = make_lane(client, slug="back")
    h = {"X-Bridge-Token": lane["apiKey"]}

    assert _admin_lane(client, "back")["chatGone"] is None
    assert client.get("/back/info", headers=h).json()["chatGone"] is None

    monkeypatch.setattr(settings, "delivery_mode", "webhook")
    monkeypatch.setattr(settings, "public_base_url", "https://hub.example.com")
    _patch_tg_error(client, monkeypatch, "setMyCommands", "Forbidden: the group chat was deleted")

    asyncio.run(runtime.register_commands([db.get_lane("back")]))

    gone = chat_gone("back")
    assert gone is not None
    assert gone["error"] == "Forbidden: the group chat was deleted"
    assert isinstance(gone["since"], int)

    card = _admin_lane(client, "back")
    assert card["chatGone"] == gone

    info = client.get("/back/info", headers=h).json()
    assert info["chatGone"] == gone
    assert any("Forbidden: the group chat was deleted" in w for w in info["warnings"])


def test_send_chat_not_found_sets_chat_gone_and_repeat_keeps_since(client, monkeypatch):
    from app import runtime as rt

    login(client)
    lane = make_lane(client, slug="back")
    h = {"X-Bridge-Token": lane["apiKey"]}

    _patch_tg_error(client, monkeypatch, "sendMessage", "Bad Request: chat not found")

    monkeypatch.setattr(rt.time, "time", lambda: 1_700_000_100)
    resp1 = client.post("/back/send", json={"text": "ping"}, headers=h)
    assert resp1.status_code == 502

    first = client.get("/back/info", headers=h).json()["chatGone"]
    assert first == {"error": "Bad Request: chat not found", "since": 1_700_000_100}

    # Repeated identical error later must NOT change `since`.
    monkeypatch.setattr(rt.time, "time", lambda: 1_700_000_999)
    resp2 = client.post("/back/send", json={"text": "ping again"}, headers=h)
    assert resp2.status_code == 502

    second = client.get("/back/info", headers=h).json()["chatGone"]
    assert second == first


@pytest.mark.parametrize(
    "description",
    [
        "Forbidden: bot was kicked from the supergroup chat",
        "Forbidden: bot is not a member of the group chat",
    ],
)
def test_send_kicked_or_not_member_sets_chat_gone(client, monkeypatch, description):
    login(client)
    lane = make_lane(client, slug="back")
    h = {"X-Bridge-Token": lane["apiKey"]}

    _patch_tg_error(client, monkeypatch, "sendMessage", description)
    assert client.post("/back/send", json={"text": "hi"}, headers=h).status_code == 502
    assert client.get("/back/info", headers=h).json()["chatGone"]["error"] == description


@pytest.mark.parametrize(
    "description,payload",
    [
        ("telegram unreachable: ReadError", None),
        ("Bad Request: group chat was upgraded to a supergroup chat", {"parameters": {"migrate_to_chat_id": -100999}}),
        ("Too Many Requests: retry after 12", {"error_code": 429}),
    ],
)
def test_non_chat_gone_errors_do_not_set_flag(client, monkeypatch, description, payload):
    login(client)
    lane = make_lane(client, slug="back")
    h = {"X-Bridge-Token": lane["apiKey"]}

    _patch_tg_error(client, monkeypatch, "sendMessage", description, payload=payload)
    assert client.post("/back/send", json={"text": "hi"}, headers=h).status_code == 502

    assert _admin_lane(client, "back")["chatGone"] is None
    assert client.get("/back/info", headers=h).json()["chatGone"] is None


def test_incoming_message_from_bound_chat_clears_chat_gone(client, monkeypatch):
    login(client)
    lane = make_lane(client, slug="back", chat_id="-100500")
    h = {"X-Bridge-Token": lane["apiKey"]}

    _patch_tg_error(client, monkeypatch, "sendMessage", "Bad Request: chat not found")
    assert client.post("/back/send", json={"text": "hi"}, headers=h).status_code == 502
    assert client.get("/back/info", headers=h).json()["chatGone"] is not None

    # A message from some other chat / DM must NOT clear the bound chat's flag.
    _push_update(client, "back", update_id=1, chat_id=99999, text="dm")
    assert client.get("/back/info", headers=h).json()["chatGone"] is not None

    # A message from the bound chat clears it.
    _push_update(client, "back", update_id=2, chat_id=-100500, text="we are back")
    assert client.get("/back/info", headers=h).json()["chatGone"] is None
    assert _admin_lane(client, "back")["chatGone"] is None


def test_successful_send_clears_chat_gone(client, monkeypatch):
    login(client)
    lane = make_lane(client, slug="back", chat_id="-100500")
    h = {"X-Bridge-Token": lane["apiKey"]}

    real = _patch_tg_error(client, monkeypatch, "sendMessage", "Forbidden: bot is not a member of the supergroup chat")
    assert client.post("/back/send", json={"text": "hi"}, headers=h).status_code == 502
    assert client.get("/back/info", headers=h).json()["chatGone"] is not None

    # Restore working Telegram sendMessage.
    monkeypatch.setattr("app.telegram.tg_call", types.MethodType(real, client.fake_tg))
    assert client.post("/back/send", json={"text": "recovered"}, headers=h).status_code == 200

    assert client.get("/back/info", headers=h).json()["chatGone"] is None
    assert _admin_lane(client, "back")["chatGone"] is None
