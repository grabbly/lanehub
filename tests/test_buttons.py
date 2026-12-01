"""Inline buttons on /send and forwarding of button presses to a lane's callback webhook."""
import asyncio
import json
import logging

import httpx
import pytest

from conftest import login, make_lane

HOOK = "https://billing.example.com/lanehub/press"


def _h(lane):
    return {"X-Bridge-Token": lane["apiKey"]}


def _sent(client):
    return [p for _, m, p in client.fake_tg.calls if m == "sendMessage"]


def _answers(client):
    return [p for _, m, p in client.fake_tg.calls if m == "answerCallbackQuery"]


def _set_hook(client, slug="backend", url=HOOK):
    resp = client.patch(f"/admin/api/lanes/{slug}", json={"callbackWebhook": url})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _press(client, slug="backend", data="paid:inv-1001", chat_id=-100500, message_id=777, cq_id="cq-1"):
    from app import db

    resp = client.post(
        f"/{slug}/webhook",
        json={
            "update_id": 9001,
            "callback_query": {
                "id": cq_id,
                "from": {"id": 42, "is_bot": False, "username": "alice", "first_name": "Alice", "last_name": "Doe"},
                "message": {"message_id": message_id, "chat": {"id": chat_id, "type": "supergroup"},
                            "date": 1_700_000_000, "text": "Invoice 1001"},
                "chat_instance": "1",
                "data": data,
            },
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": db.get_lane(slug)["webhook_secret"]},
    )
    assert resp.status_code == 200, resp.text


@pytest.fixture
def hook(monkeypatch):
    """The billing service: records each forwarded press, answers with `reply`."""
    state = {"requests": [], "reply": httpx.Response(200, json={"text": "Спасибо, отметили", "showAlert": False})}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("app.runtime._callback_transport", httpx.MockTransport(handler))
    return state


# --- /send buttons ------------------------------------------------------------------


def test_send_with_buttons_sets_reply_markup(client):
    login(client)
    lane = make_lane(client)
    buttons = [
        [{"text": "✅ I paid", "callbackData": "paid:inv-1001"}],
        [{"text": "Invoice", "url": "https://billing.example.com/inv/1001"},
         {"text": "Help", "callback_data": "help"}],
    ]
    resp = client.post("/backend/send", json={"text": "Invoice 1001: 10 EUR", "buttons": buttons}, headers=_h(lane))
    assert resp.status_code == 200, resp.text
    assert _sent(client)[-1]["reply_markup"] == {"inline_keyboard": [
        [{"text": "✅ I paid", "callback_data": "paid:inv-1001"}],
        [{"text": "Invoice", "url": "https://billing.example.com/inv/1001"},
         {"text": "Help", "callback_data": "help"}],
    ]}


def test_send_without_buttons_has_no_reply_markup(client):
    login(client)
    lane = make_lane(client)
    assert client.post("/backend/send", json={"text": "hi"}, headers=_h(lane)).status_code == 200
    assert "reply_markup" not in _sent(client)[-1]


def test_buttons_go_on_the_last_part_of_a_long_message(client):
    login(client)
    lane = make_lane(client)
    resp = client.post("/backend/send", headers=_h(lane), json={
        "text": "x" * 4500, "buttons": [[{"text": "OK", "callbackData": "ok"}]]})
    assert resp.status_code == 200 and resp.json()["parts"] == 2
    first, last = _sent(client)[-2:]
    assert "reply_markup" not in first
    assert last["reply_markup"]["inline_keyboard"] == [[{"text": "OK", "callback_data": "ok"}]]


@pytest.mark.parametrize("buttons", [
    [],                                                          # no rows
    [[]],                                                        # an empty row
    [[{"text": "A"}]],                                           # neither callbackData nor url
    [[{"text": "A", "callbackData": "a", "url": "https://example.com"}]],  # both
    [[{"text": "A", "callbackData": ""}]],                       # empty data
    [[{"text": "A", "callbackData": "x" * 65}]],                 # 65 bytes
    [[{"text": "A", "callbackData": "ж" * 33}]],                 # 66 bytes of UTF-8
    [[{"text": "A", "url": "javascript:alert(1)"}]],             # not http(s)
    [[{"text": "A", "url": "ftp://example.com/x"}]],
    [[{"text": "A", "url": "https://"}]],                        # no host
    [[{"text": "", "callbackData": "a"}]],                       # empty label
    [[{"text": "A", "callbackData": "a", "colour": "red"}]],     # unknown field
    [[{"text": "A", "callbackData": "a"}]] * 11,                 # too many rows
    [[{"text": "A", "callbackData": "a"}] * 9],                  # too many in a row
])
def test_bad_buttons_are_422(client, buttons):
    login(client)
    lane = make_lane(client)
    resp = client.post("/backend/send", json={"text": "hi", "buttons": buttons}, headers=_h(lane))
    assert resp.status_code == 422, resp.text
    assert _sent(client) == []


def test_callback_data_of_64_utf8_bytes_is_fine(client):
    login(client)
    lane = make_lane(client)
    resp = client.post("/backend/send", headers=_h(lane), json={
        "text": "hi", "buttons": [[{"text": "A", "callbackData": "ж" * 32}], [{"text": "B", "url": "http://example.com"}]]})
    assert resp.status_code == 200, resp.text


def test_messenger_lane_refuses_buttons(client):
    from tests.test_messenger import make_messenger_lane

    lane = make_messenger_lane(client)
    resp = client.post(f"/{lane['slug']}/send", headers=_h(lane), json={
        "text": "hi", "buttons": [[{"text": "A", "callbackData": "a"}]]})
    assert resp.status_code == 422
    assert "button" in resp.json()["detail"]


def test_mcp_send_message_passes_buttons(client):
    from tests.test_mcp import call, err, ok

    login(client)
    lane = make_lane(client)
    res = ok(call(client, "backend", lane["apiKey"], "send_message",
                  {"text": "Invoice", "buttons": [[{"text": "✅ I paid", "callbackData": "paid:1"}]]}))
    assert res["ok"] is True
    assert _sent(client)[-1]["reply_markup"] == {"inline_keyboard": [[{"text": "✅ I paid", "callback_data": "paid:1"}]]}
    assert "invalid input" in err(call(client, "backend", lane["apiKey"], "send_message",
                                       {"text": "x", "buttons": [[{"text": "A", "callbackData": "x" * 65}]]}))


# --- admin settings -------------------------------------------------------------------


def test_admin_sets_webhook_and_gets_the_secret_once(client):
    login(client)
    lane = make_lane(client)
    view = _set_hook(client)
    made = view["callbackSecret"]
    assert len(made) >= 32
    assert view["callbackWebhook"] == HOOK and view["callbackSecretSet"] is True

    listing = client.get("/admin/api/lanes")
    assert made not in listing.text
    lane_view = next(lv for lv in listing.json()["lanes"] if lv["slug"] == "backend")
    assert lane_view["callbackWebhook"] == HOOK and lane_view["callbackSecretSet"] is True
    assert "callbackSecret" not in lane_view

    # Saving the URL again keeps the secret and does not show it.
    again = _set_hook(client, url=HOOK + "?v=2")
    assert "callbackSecret" not in again
    from app import db
    assert db.get_lane("backend")["callback_secret"] == made

    # Other answers that show a lane don't carry it either.
    other = client.patch("/admin/api/lanes/backend", json={"title": "Billing"})
    assert made not in other.text
    info = client.get("/backend/info", headers=_h(lane))
    assert info.status_code == 200 and made not in info.text


def test_admin_rotates_and_clears_the_secret(client):
    from app import db

    login(client)
    make_lane(client)
    first = _set_hook(client)["callbackSecret"]
    rotated = client.patch("/admin/api/lanes/backend", json={"rotateCallbackSecret": True}).json()
    assert rotated["callbackSecret"] != first
    assert db.get_lane("backend")["callback_secret"] == rotated["callbackSecret"]

    cleared = client.patch("/admin/api/lanes/backend", json={"callbackWebhook": ""}).json()
    assert cleared["callbackWebhook"] == "" and cleared["callbackSecretSet"] is False
    assert "callbackSecret" not in cleared
    assert db.get_lane("backend")["callback_secret"] == ""
    assert client.patch("/admin/api/lanes/backend", json={"rotateCallbackSecret": True}).status_code == 422


@pytest.mark.parametrize("url", ["http://billing.example.com/hook", "ftp://example.com", "https://", "not a url"])
def test_admin_callback_webhook_must_be_https(client, url):
    login(client)
    make_lane(client)
    assert client.patch("/admin/api/lanes/backend", json={"callbackWebhook": url}).status_code == 422


def test_messenger_lane_has_no_callback_webhook(client):
    from tests.test_messenger import make_messenger_lane

    lane = make_messenger_lane(client)
    resp = client.patch(f"/admin/api/lanes/{lane['slug']}", json={"callbackWebhook": HOOK})
    assert resp.status_code == 422


# --- button presses -------------------------------------------------------------------


def test_press_is_forwarded_with_the_secret_and_the_reply_is_the_toast(client, hook):
    login(client)
    make_lane(client)
    made = _set_hook(client)["callbackSecret"]
    hook["reply"] = httpx.Response(200, json={"text": "Оплата отмечена", "showAlert": True})
    _press(client)

    [req] = hook["requests"]
    assert str(req.url) == HOOK and req.method == "POST"
    assert req.headers["X-LaneHub-Secret"] == made
    assert json.loads(req.content) == {
        "data": "paid:inv-1001", "chatId": -100500, "messageId": 777,
        "from": {"id": 42, "username": "alice", "name": "Alice Doe"},
    }
    assert req.extensions["timeout"]["read"] == pytest.approx(5.0)
    assert _answers(client) == [{"callback_query_id": "cq-1", "text": "Оплата отмечена", "show_alert": True}]
    # Reusable: the message is never edited, the button never removed.
    assert not [m for _, m, _ in client.fake_tg.calls if m.startswith("edit") or m == "deleteMessage"]


def test_press_reply_without_alert_is_a_plain_toast(client, hook):
    login(client)
    make_lane(client)
    _set_hook(client)
    _press(client)
    _press(client, cq_id="cq-2")  # the same button again
    assert _answers(client) == [{"callback_query_id": "cq-1", "text": "Спасибо, отметили"},
                                {"callback_query_id": "cq-2", "text": "Спасибо, отметили"}]


@pytest.mark.parametrize("reply", [
    httpx.ReadTimeout("timed out"),
    httpx.ConnectError("refused"),
    httpx.Response(500, json={"text": "boom"}),
    httpx.Response(403, text="forbidden"),
])
def test_press_failure_answers_with_the_fallback(client, hook, reply, caplog):
    from app.runtime import CALLBACK_FAILED

    login(client)
    make_lane(client)
    made = _set_hook(client)["callbackSecret"]
    hook["reply"] = reply
    with caplog.at_level(logging.INFO):
        _press(client)
    assert _answers(client) == [{"callback_query_id": "cq-1", "text": CALLBACK_FAILED}]
    assert CALLBACK_FAILED == "Не получилось, попробуйте ещё раз"
    assert made not in caplog.text and HOOK not in caplog.text


def test_press_without_webhook_is_answered_silently(client, hook):
    login(client)
    make_lane(client)
    _press(client)
    assert hook["requests"] == []
    assert _answers(client) == [{"callback_query_id": "cq-1", "text": ""}]


def test_press_in_a_chat_the_lane_is_not_bound_to_is_not_forwarded(client, hook):
    login(client)
    make_lane(client)
    _set_hook(client)
    _press(client, chat_id=-100999)
    assert hook["requests"] == []
    assert _answers(client) == [{"callback_query_id": "cq-1", "text": ""}]


def test_press_goes_to_the_lane_bound_to_the_buttons_chat(client, hook):
    """One bot, two chats: the receiver lane gets the update, the press goes
    to the webhook of the lane bound to the button's chat."""
    login(client)
    make_lane(client, slug="ops")  # receiver: the bot's oldest lane, chat -100500
    resp = client.post("/admin/api/lanes", json={"slug": "billing", "fromLane": "ops", "defaultChatId": "-100600"})
    assert resp.status_code == 201, resp.text
    _set_hook(client, slug="billing")
    _press(client, slug="ops", chat_id=-100600)
    [req] = hook["requests"]
    assert json.loads(req.content)["chatId"] == -100600


def test_press_is_not_stored_as_a_message(client, hook):
    login(client)
    lane = make_lane(client)
    _set_hook(client)
    _press(client)
    assert client.get("/backend/messages", headers=_h(lane)).json()["count"] == 0


def test_polling_lane_handles_presses(client, hook, monkeypatch):
    from app import telegram
    from app.runtime import runtime

    login(client)
    make_lane(client)
    _set_hook(client)
    seen = {}

    async def fake_tg_call(bot_token, method, payload=None, timeout=15):
        seen.update(payload or {})
        return []

    monkeypatch.setattr(telegram, "tg_call", fake_tg_call)
    asyncio.run(telegram.get_updates("backend-token:abc", None))
    assert "callback_query" in seen["allowed_updates"]
    monkeypatch.setattr(telegram, "tg_call", client.fake_tg)

    async def updates(bot_token, offset, poll_timeout=25):
        return [{"update_id": 5, "callback_query": {
            "id": "cq-p", "from": {"id": 7, "first_name": "Bob"}, "data": "paid:2",
            "message": {"message_id": 12, "chat": {"id": -100500}}}}]

    monkeypatch.setattr(telegram, "get_updates", updates)
    asyncio.run(runtime._poll_once("backend"))
    [req] = hook["requests"]
    assert json.loads(req.content)["from"] == {"id": 7, "username": None, "name": "Bob"}
    assert _answers(client) == [{"callback_query_id": "cq-p", "text": "Спасибо, отметили"}]
    from app import db
    assert db.get_lane_state("backend", "next_offset") == "6"
