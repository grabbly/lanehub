"""tg_call against a fake network: blips are retried only when that is safe."""
import asyncio

import httpx
import pytest

from app import telegram

TOKEN = "123:" + "x" * 35


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def net(monkeypatch):
    """A fake Telegram whose first answers fail as told; records every request."""
    state = {"fail": [], "requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request.url.path.rsplit("/", 1)[-1])
        if state["fail"]:
            raise state["fail"].pop(0)(request=request, message="")
        return httpx.Response(200, json={"ok": True, "result": True})

    monkeypatch.setattr(telegram, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(telegram, "RETRY_DELAYS", (0, 0))
    return state


def test_a_connection_that_never_opened_is_tried_again(net):
    net["fail"] = [httpx.ConnectError]
    assert run(telegram.tg_call(TOKEN, "sendMessage", {"chat_id": 1, "text": "hi"})) is True
    assert net["requests"] == ["sendMessage", "sendMessage"]


def test_a_dropped_setting_call_is_tried_again(net):
    net["fail"] = [httpx.ReadError, httpx.RemoteProtocolError]
    assert run(telegram.tg_call(TOKEN, "setWebhook", {"url": "https://hub.example.com"})) is True
    assert net["requests"] == ["setWebhook"] * 3


def test_a_dropped_send_is_not_repeated(net):
    # the message may already be in the chat: sending again could post it twice
    net["fail"] = [httpx.ReadError]
    with pytest.raises(telegram.TelegramError) as err:
        run(telegram.tg_call(TOKEN, "sendMessage", {"chat_id": 1, "text": "hi"}))
    assert net["requests"] == ["sendMessage"]
    assert str(err.value) == "telegram unreachable: ReadError"


def test_timeouts_are_not_repeated(net):
    net["fail"] = [httpx.ReadTimeout]
    with pytest.raises(telegram.TelegramError):
        run(telegram.tg_call(TOKEN, "getUpdates", {"timeout": 25}))
    assert net["requests"] == ["getUpdates"]


def test_gives_up_after_the_last_retry_and_names_the_error(net):
    net["fail"] = [httpx.ConnectError] * 3
    with pytest.raises(telegram.TelegramError) as err:
        run(telegram.tg_call(TOKEN, "getWebhookInfo"))
    assert len(net["requests"]) == 3
    assert str(err.value) == "telegram unreachable: ConnectError"
    assert TOKEN not in str(err.value)


def test_error_text_keeps_details_without_the_token():
    exc = httpx.ConnectError(f"failed for https://api.telegram.org/bot{TOKEN}/getMe")
    text = telegram._redact(exc, TOKEN)
    assert text.startswith("ConnectError: failed for") and TOKEN not in text and "<token>" in text
