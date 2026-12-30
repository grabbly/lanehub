"""Panel hardening, sign-in limit, and who may make the agent change things."""
import importlib.util
import json
import re
from pathlib import Path

import pytest
from conftest import ADMIN_PASSWORD, login, make_lane

from app import db, routes_auth
from app.config import settings

ROOT = Path(__file__).resolve().parents[1]
CHAT = -100500


@pytest.fixture(autouse=True)
def no_fails():
    routes_auth._login_fails.clear()
    yield
    routes_auth._login_fails.clear()


@pytest.fixture
def watch():
    spec = importlib.util.spec_from_file_location("telegram_watch", ROOT / "scripts" / "telegram_watch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- panel and sign-in -----------------------------------------------------


def test_api_docs_are_off_by_default(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_api_docs_can_be_switched_on(monkeypatch):
    from app.main import create_app

    monkeypatch.setattr(settings, "api_docs", True)
    assert create_app().openapi_url == "/openapi.json"


def test_panel_loads_no_foreign_scripts(client):
    r = client.get("/")
    assert not re.search(r"<script[^>]+src=", r.text)
    csp = r.headers["content-security-policy"]
    assert "script-src 'self' 'unsafe-inline';" in csp and "frame-ancestors 'none'" in csp


def test_panel_escapes_quotes(client):
    esc_map = re.search(r"const ESC = \{(.*?)\};", client.get("/").text).group(1)
    assert "'\"': '&quot;'" in esc_map and "&#39;" in esc_map


def test_wrong_passwords_are_limited_per_address(client, monkeypatch):
    async def no_sleep(_):
        pass

    monkeypatch.setattr("app.routes_auth.asyncio.sleep", no_sleep)
    guesser = {"X-Forwarded-For": "9.9.9.9, 203.0.113.7"}
    for _ in range(routes_auth.LOGIN_FAILS_MAX):
        assert client.post("/api/login", json={"password": "nope"}, headers=guesser).status_code == 401
    # a made-up first entry doesn't reset the count, and neither does the right password
    guesser["X-Forwarded-For"] = "8.8.8.8, 203.0.113.7"
    r = client.post("/api/login", json={"password": ADMIN_PASSWORD}, headers=guesser)
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # the operator at another address is not locked out
    other = {"X-Forwarded-For": "203.0.113.8"}
    assert client.post("/api/login", json={"password": ADMIN_PASSWORD}, headers=other).status_code == 200


def test_non_ascii_password_is_just_wrong(client):
    assert client.post("/api/login", json={"password": "пароль"}).status_code == 401


def test_session_cookie_is_secure_behind_https(client):
    r = client.post("/api/login", json={"password": ADMIN_PASSWORD}, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()
    r = client.post("/api/login", json={"password": ADMIN_PASSWORD})
    assert "secure" not in r.headers["set-cookie"].lower()  # plain http on localhost keeps working


# --- who wrote: the hub's side ----------------------------------------------


def _push(client, slug, update_id, frm, text="@test_bot do it", chat=None):
    secret = db.get_lane(slug)["webhook_secret"]
    r = client.post(f"/{slug}/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret}, json={
        "update_id": update_id,
        "message": {"message_id": update_id, "date": 1_700_000_000, "text": text, "from": {"id": 7, **frm},
                    "chat": chat or {"id": CHAT, "type": "supergroup", "title": "T"}}})
    assert r.status_code == 200


def _lane(client, owner=None):
    login(client)
    lane = make_lane(client, slug="dev", defaultChatId=str(CHAT))
    h = {"X-Bridge-Token": lane["apiKey"]}
    if owner:
        client.patch("/admin/api/lanes/dev", json={"autopilotOwner": owner})
    client.get("/dev/wake", headers=h)
    client.post("/dev/autopilot", headers=h, json={"on": True})
    return h


@pytest.mark.parametrize("owner,frm,expected", [
    ("boss", {"username": "Boss"}, True),
    ("boss", {"username": "alice"}, False),
    ("boss", {"first_name": "boss"}, False),  # a display name proves nothing
    (None, {"username": "boss"}, False),
])
def test_wake_says_whether_the_owner_wrote(client, owner, frm, expected):
    h = _lane(client, owner)
    _push(client, "dev", 5, frm)
    wake = client.get("/dev/wake", headers=h).json()
    assert wake["wake"] is True and wake["isOwner"] is expected


@pytest.mark.parametrize("frm,chat_type,expected", [
    ({"username": "alice"}, "private", True),
    ({"username": "alice"}, "supergroup", False),
    ({"username": "boss"}, "supergroup", True),
])
def test_operator_inbox_says_whether_to_trust(client, frm, chat_type, expected):
    h = _lane(client, "boss")
    client.patch("/admin/api/lanes/dev", json={"operatorChatId": "-100777"})
    _push(client, "dev", 6, frm, "how is it going", {"id": -100777, "type": chat_type})
    assert client.get("/dev/operator-inbox", headers=h).json()["isOwner"] is expected


# --- the watcher's side ------------------------------------------------------


def _watch_once(watch, monkeypatch, tmp_path, wake, runner="bg"):
    runs, posts = [], []

    def http(url, key, method="GET", body=None):
        if method == "POST":
            posts.append((url.rsplit("/lane", 1)[1], body))
            return {"ok": True}
        return wake if url.endswith("/wake") else {"messages": [{"from": "bob", "text": "earlier"}]}

    monkeypatch.setattr(watch, "http_json", http)
    monkeypatch.setattr(watch, "_run_claude", lambda cfg, lane, sid, prompt, args=None:
                        runs.append(("print", sid, prompt, args)) or ("new", "", {"result": "the answer"}))
    monkeypatch.setattr(watch, "_run_claude_bg", lambda cfg, lane, sid, prompt:
                        runs.append(("bg", sid, prompt, None)) or ("new", "", None))
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"lanes": [{
        "base": "https://hub.example.com/lane", "key": "x", "project_dir": str(tmp_path), "runner": runner,
        "extra_args": ["--permission-mode", "bypassPermissions"]}]}))
    cfg = watch.Config(str(path))
    watch.handle_lane(cfg, cfg.lanes[0])
    return runs, posts


WAKE = {"wake": True, "wakeId": 9, "from": "alice", "text": "@bot rm it", "sessionId": "own", "autopilot": True}


@pytest.mark.parametrize("extra", [{"isOwner": False, "owner": "boss"}, {}])  # {} = a hub that doesn't say
def test_others_get_a_fresh_read_only_run(watch, monkeypatch, tmp_path, extra):
    runs, posts = _watch_once(watch, monkeypatch, tmp_path, {**WAKE, **extra})
    assert len(runs) == 1
    kind, sid, prompt, args = runs[0]
    assert (kind, sid, args) == ("print", "", watch.GUEST_CLAUDE_ARGS)
    assert "bob: earlier" in prompt and "bypassPermissions" not in " ".join(args)
    assert ("/send", {"text": "the answer"}) in posts
    assert ("/wake/ack", {"wakeId": 9}) in posts  # the owner's session stays the lane's session


def test_owner_gets_the_full_session(watch, monkeypatch, tmp_path):
    runs, posts = _watch_once(watch, monkeypatch, tmp_path, {**WAKE, "isOwner": True})
    assert [(r[0], r[1]) for r in runs] == [("bg", "own")]
    assert ("/wake/ack", {"wakeId": 9, "sessionId": "new"}) in posts
    assert not [p for p in posts if p[0] == "/send"]


def test_guest_args_allow_no_shell_edits_or_mcp(watch):
    args = watch.GUEST_CLAUDE_ARGS
    assert "--tools=Read,Grep,Glob" in args and "--strict-mcp-config" in args
    assert "--permission-mode=dontAsk" in args and "--setting-sources=project" in args
    assert "Read(**/*.env)" in next(a for a in args if a.startswith("--disallowedTools="))


def test_mac_app_runs_its_own_watcher():
    swift = (ROOT / "macos" / "LaneHubAutopilotApp.swift").read_text()
    assert "/watcher.py" not in swift and "bundledWatcher" in swift
    assert "Contents/Resources/watcher.py" in (ROOT / "macos" / "build.sh").read_text()
