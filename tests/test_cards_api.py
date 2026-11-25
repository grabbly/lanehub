import logging

import pytest

from app.cards import store
from tests.conftest import login, make_lane

SIG = "a" * 64
CARD = "20260101-1200-proj-slug"
BODY = {"id": CARD, "project": "proj", "title": "Title", "repo": "/srv/repo", "base": "main",
        "branch": f"agent/{CARD}", "task": "Do it", "allowed": "- `a.py`", "checks": "- [ ] tests"}


class Api:
    def __init__(self, client):
        self.c = client
        login(client)
        self.ids, self.heads = {}, {}
        for role in ("author", "worker"):
            made = client.post("/admin/api/cards/keys", json={"label": role + "1", "role": role})
            assert made.status_code == 201, made.text
            self.ids[role] = made.json()["id"]
            self.heads[role] = {"X-Cards-Key": made.json()["key"]}
        client.cookies.clear()  # agents have no panel session

    def __call__(self, role, method, path="", **kw):
        return self.c.request(method, "/api/cards" + path, headers=self.heads.get(role, {}), **kw)


@pytest.fixture
def api(cards_client):
    return Api(cards_client)


def test_everything_is_off_without_the_flag(client):
    login(client)
    assert client.get("/api/session").json()["cardsEnabled"] is False
    for path in ("/api/cards", "/api/cards/events", f"/api/cards/{CARD}", "/admin/api/cards", "/admin/api/cards/keys"):
        assert client.get(path).status_code == 404, path
    assert client.post("/api/cards", json=BODY).status_code == 404


def test_session_reports_the_module(cards_client):
    assert cards_client.get("/api/session").json()["cardsEnabled"] is True


def test_full_life_of_a_card(api):
    card = api("author", "POST", json=BODY)
    assert card.status_code == 201 and card.json()["status"] == "draft"
    edited = api("author", "PATCH", f"/{CARD}", json={"version": 1, "context": "see a.py"})
    assert edited.status_code == 200 and edited.json()["version"] == 2
    assert api("author", "PATCH", f"/{CARD}", json={"version": 1, "context": "stale"}).status_code == 409
    assert api("author", "POST", f"/{CARD}/publish", json={"version": 2, "signature": SIG}).json()["status"] == "todo"
    assert api("worker", "GET", "?status=todo").json()["cards"][0]["id"] == CARD
    assert api("worker", "POST", f"/{CARD}/claim", json={"worker": "w1"}).json()["claimedBy"] == "w1"
    refused = api("worker", "POST", f"/{CARD}/claim", json={"worker": "w2"})
    assert refused.status_code == 409 and refused.json()["card"]["claimedBy"] == "w1"
    assert api("worker", "POST", f"/{CARD}/progress",
               json={"worker": "w1", "progress": 40, "etaMin": 15, "now": "coding"}).json()["progress"] == 40
    assert api("worker", "POST", f"/{CARD}/block", json={"worker": "w1", "question": "which?"}).json()["status"] == "blocked"
    assert api("author", "POST", f"/{CARD}/answer", json={"text": "that", "signature": SIG}).json()["status"] == "todo"
    api("worker", "POST", f"/{CARD}/claim", json={"worker": "w3"})
    sent = api("worker", "POST", f"/{CARD}/submit", json={"worker": "w3", "report": "done", "commits": ["abc1234 x"]})
    assert sent.json()["status"] == "review" and sent.json()["progress"] == 100
    done = api("author", "POST", f"/{CARD}/review",
               json={"version": sent.json()["version"], "decision": "approve", "text": "ok"})
    assert done.json()["status"] == "done"
    full = api("worker", "GET", f"/{CARD}").json()
    assert [e["action"] for e in full["events"]] == [
        "created", "edited", "published", "claimed", "progress", "blocked", "answered", "claimed", "submitted", "approved"]
    assert full["events"][3]["actor"] == "worker:worker1" and full["serverNow"]
    assert api("worker", "GET").json()["cards"] == []  # closed cards are not in the default list
    assert len(api("worker", "GET", "?status=all").json()["cards"]) == 1


AUTHOR_ONLY = [
    ("POST", "", {**BODY, "id": "20260101-1200-proj-new"}),
    ("PATCH", f"/{CARD}", {"version": 1, "title": "x"}),
    ("POST", f"/{CARD}/publish", {"version": 1, "signature": SIG}),
    ("POST", f"/{CARD}/withdraw", {}),
    ("POST", f"/{CARD}/answer", {"text": "x", "signature": SIG}),
    ("POST", f"/{CARD}/review", {"version": 1, "decision": "approve", "text": "x"}),
    ("POST", f"/{CARD}/release", {"reason": "x"}),
    ("POST", f"/{CARD}/cancel", {"reason": "x"}),
]
WORKER_ONLY = [
    ("POST", f"/{CARD}/claim", {"worker": "w"}),
    ("POST", f"/{CARD}/progress", {"worker": "w", "progress": 1, "etaMin": 1, "now": "x"}),
    ("POST", f"/{CARD}/block", {"worker": "w", "question": "x"}),
    ("POST", f"/{CARD}/submit", {"worker": "w", "report": "x"}),
]
READS = [("GET", "", None), ("GET", "/events", None), ("GET", f"/{CARD}", None)]


def test_role_matrix(api):
    api("author", "POST", json=BODY)
    for method, path, body in AUTHOR_ONLY:
        assert api("worker", method, path, json=body).status_code == 403, (method, path)
    for method, path, body in WORKER_ONLY:
        assert api("author", method, path, json=body).status_code == 403, (method, path)
    for method, path, _ in READS:
        for role in ("author", "worker"):
            assert api(role, method, path).status_code == 200, (role, path)
    # allowed roles get past the role check (some then meet the card's state)
    for role, rows in (("author", AUTHOR_ONLY), ("worker", WORKER_ONLY)):
        for method, path, body in rows:
            assert api(role, method, path, json=body).status_code not in (401, 403), (role, path)


def test_no_key_lane_key_panel_session_and_revoked_key_get_401(api):
    api("author", "POST", json=BODY)
    login(api.c)
    lane_key = make_lane(api.c, slug="backend")["apiKey"]
    everything = READS + AUTHOR_ONLY + WORKER_ONLY
    for headers in ({}, {"X-Cards-Key": lane_key}, {"X-Bridge-Token": lane_key}, {"X-Cards-Key": "x" * 43},
                    {"X-Bridge-Token": api.heads["author"]["X-Cards-Key"]}):
        for method, path, body in everything:  # the panel cookie is there too, and opens nothing here
            assert api.c.request(method, "/api/cards" + path, headers=headers, json=body).status_code == 401
    assert api.c.post(f"/admin/api/cards/keys/{api.ids['author']}/revoke").json()["revokedAt"]
    assert api("author", "GET").status_code == 401
    assert api("worker", "GET").status_code == 200


def test_admin_side_needs_the_panel_session(api):
    for method, path in (("GET", ""), ("GET", "/keys"), ("POST", "/keys"), ("GET", f"/{CARD}"),
                         ("POST", "/keys/1/revoke"), ("POST", f"/{CARD}/release"), ("POST", f"/{CARD}/cancel")):
        for role in ("author", "worker"):
            got = api.c.request(method, "/admin/api/cards" + path, headers=api.heads[role],
                                json={"reason": "x", "label": "x", "role": "author"})
            assert got.status_code == 401, (method, path)


def test_admin_frees_and_cancels(api):
    api("author", "POST", json=BODY)
    api("author", "POST", f"/{CARD}/publish", json={"version": 1, "signature": SIG})
    api("worker", "POST", f"/{CARD}/claim", json={"worker": "w1"})
    login(api.c)
    assert api.c.get("/admin/api/cards").json()["cards"][0]["status"] == "doing"
    assert api.c.post(f"/admin/api/cards/{CARD}/cancel", json={"reason": "no"}).status_code == 409  # free it first
    freed = api.c.post(f"/admin/api/cards/{CARD}/release", json={"reason": "stuck"}).json()
    assert freed["status"] == "todo" and freed["claimedBy"] == ""
    assert api.c.post(f"/admin/api/cards/{CARD}/cancel", json={"reason": "no need"}).json()["status"] == "cancelled"
    events = api.c.get(f"/admin/api/cards/{CARD}").json()["events"]
    assert [(e["actor"], e["text"]) for e in events[-2:]] == [("admin", "stuck"), ("admin", "no need")]


def test_key_value_is_shown_once_and_never_stored_or_logged(api, caplog):
    from app import db

    caplog.set_level(logging.DEBUG)
    login(api.c)
    raw = api.c.post("/admin/api/cards/keys", json={"label": "extra", "role": "author"}).json()["key"]
    api.c.get("/api/cards", headers={"X-Cards-Key": raw})
    assert raw not in api.c.get("/admin/api/cards/keys").text
    assert "hash" not in api.c.get("/admin/api/cards/keys").text.lower()
    assert raw not in caplog.text
    with db.connect() as conn:
        assert raw not in "".join(str(tuple(r)) for r in conn.execute("SELECT * FROM card_keys"))
    for bad in ({"label": "", "role": "author"}, {"label": "x", "role": "admin"}, {"label": "a\nb", "role": "author"}):
        assert api.c.post("/admin/api/cards/keys", json=bad).status_code == 422
    assert api.c.post("/admin/api/cards/keys/999/revoke").status_code == 404


def test_events_is_a_feed_not_a_card(api):
    api("author", "POST", json=BODY)
    feed = api("worker", "GET", "/events").json()
    assert [e["action"] for e in feed["events"]] == ["created"]
    cursor = feed["nextCursor"]
    assert api("worker", "GET", f"/events?since={cursor}").json()["events"] == []
    assert api("worker", "GET", f"/events?since={cursor}").json()["nextCursor"] == cursor
    api("author", "POST", f"/{CARD}/publish", json={"version": 1, "signature": SIG})
    assert [e["action"] for e in api("worker", "GET", f"/events?since={cursor}").json()["events"]] == ["published"]
    assert api("worker", "GET", "/events?project=other").json()["events"] == []


@pytest.mark.parametrize("change", [
    {"title": "a\nrepo: /etc"}, {"id": "../x"}, {"branch": "a b"}, {"priority": "urgent"},
    {"task": "x" * 64_001}, {"project": "a/b"}, {"status": "todo"}, {"signature": SIG},
])
def test_bad_input_is_422(api, change):
    assert api("author", "POST", json={**BODY, **change}).status_code == 422
    assert api("author", "GET", "?status=all").json()["cards"] == []


def test_unknown_card_and_status(api):
    assert api("author", "GET", f"/{CARD}").status_code == 404
    assert api("worker", "POST", f"/{CARD}/claim", json={"worker": "w"}).status_code == 404
    assert api("author", "GET", "?status=nope").status_code == 422


def test_publish_names_what_is_missing(api):
    api("author", "POST", json={**BODY, "checks": ""})
    got = api("author", "POST", f"/{CARD}/publish", json={"version": 1, "signature": SIG})
    assert got.status_code == 422 and "checks" in got.json()["detail"]
    assert store.get_card(CARD)["status"] == "draft"


def test_lanes_still_work_next_to_cards(api):
    login(api.c)
    lane = make_lane(api.c, slug="cards")  # a lane may even be called "cards"
    assert api.c.get("/cards/messages", headers={"X-Bridge-Token": lane["apiKey"]}).status_code == 200
