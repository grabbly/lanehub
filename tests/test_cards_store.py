import threading

import pytest

from app.cards import store

SIG = "a" * 64
CARD = "20260101-1200-proj-slug"


@pytest.fixture(autouse=True)
def hub_db(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "hub.db")
    store.list_cards()  # create the file and the tables before any threads start


def make(card_id=CARD, **extra):
    fields = {"title": "Title", "repo": "/srv/repo", "base": "main", "branch": f"agent/{card_id}",
              "task": "Do it", "allowed": "- `a.py`", "checks": "- [ ] tests", **extra}
    return store.create_card(card_id, "proj", "author", **fields)


# How to bring a fresh card into every status.
def bring(status, card_id=CARD):
    make(card_id)
    if status == "draft":
        return
    if status == "cancelled":
        store.cancel(card_id, "author", "no need")
        return
    store.publish(card_id, "author", 1, SIG)
    if status == "todo":
        return
    store.claim(card_id, "worker", "w1")
    if status == "blocked":
        store.block(card_id, "worker", "w1", "which one?")
    if status in ("review", "done"):
        store.submit(card_id, "worker", "w1", "report", ["abc1234 done"])
    if status == "done":
        store.review(card_id, "author", store.get_card(card_id)["version"], "approve", "fine")


# action -> (allowed source statuses, target, call)
ACTIONS = {
    "publish": (("draft",), "todo", lambda i, v: store.publish(i, "author", v, "b" * 64)),
    "withdraw": (("todo",), "draft", lambda i, v: store.withdraw(i, "author")),
    "claim": (("todo",), "doing", lambda i, v: store.claim(i, "worker", "w2")),
    "progress": (("doing",), "doing", lambda i, v: store.set_progress(i, "worker", "w1", 10, 5, "x")),
    "block": (("doing",), "blocked", lambda i, v: store.block(i, "worker", "w1", "another question")),
    "answer": (("blocked",), "todo", lambda i, v: store.answer(i, "author", "this one", SIG)),
    "submit": (("doing",), "review", lambda i, v: store.submit(i, "worker", "w1", "another report")),
    "approve": (("review",), "done", lambda i, v: store.review(i, "author", v, "approve", "ok then")),
    "rework": (("review",), "todo", lambda i, v: store.review(i, "author", v, "rework", "fix it", SIG)),
    "release": (("doing",), "todo", lambda i, v: store.release(i, "author", "stuck")),
    "cancel": (("draft", "todo", "blocked", "review"), "cancelled", lambda i, v: store.cancel(i, "author", "stop")),
    "edit": (("draft",), "draft", lambda i, v: store.edit_card(i, "author", v, title="New")),
}


@pytest.mark.parametrize("status", store.STATUSES)
@pytest.mark.parametrize("action", ACTIONS)
def test_every_action_in_every_status(status, action):
    bring(status)
    before = store.get_card(CARD)
    allowed, target, call = ACTIONS[action]
    if status in allowed:
        after = call(CARD, before["version"])
        assert after["status"] == target and after["version"] == before["version"] + 1
        assert len(store.get_card(CARD)["events"]) == len(before["events"]) + 1
    else:
        with pytest.raises(store.Conflict) as err:
            call(CARD, before["version"])
        assert err.value.card["status"] == status
        assert store.get_card(CARD) == before  # untouched, nothing logged


def race(n, call):
    """Run call(0..n-1) at the same moment; returns (wins, conflicts)."""
    barrier, wins, conflicts, errors = threading.Barrier(n), [], [], []

    def run(i):
        barrier.wait()
        try:
            call(i)
            wins.append(i)
        except store.Conflict:
            conflicts.append(i)
        except Exception as exc:  # noqa: BLE001 — reported by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    return wins, conflicts


def test_parallel_claims_have_one_winner():
    for k in range(50):
        card_id = f"20260101-1200-proj-claim-{k}"
        bring("todo", card_id)
        wins, conflicts = race(20, lambda i: store.claim(card_id, "worker", f"w{i}"))
        assert len(wins) == 1 and len(conflicts) == 19
        assert store.get_card(card_id)["claimedBy"] == f"w{wins[0]}"


def test_parallel_edits_of_one_version_have_one_winner():
    for k in range(50):
        card_id = f"20260101-1200-proj-edit-{k}"
        make(card_id)
        wins, conflicts = race(20, lambda i: store.edit_card(card_id, "author", 1, title=f"t{i}"))
        assert len(wins) == 1 and len(conflicts) == 19
        assert store.get_card(card_id)["title"] == f"t{wins[0]}"


def test_only_the_holder_moves_the_card():
    bring("doing")
    for call in (lambda: store.set_progress(CARD, "worker", "w2", 10, 5, "x"),
                 lambda: store.block(CARD, "worker", "w2", "q"),
                 lambda: store.submit(CARD, "worker", "w2", "r")):
        with pytest.raises(store.Conflict):
            call()


def test_two_rounds_keep_every_report_and_review():
    bring("review")
    store.review(CARD, "author", store.get_card(CARD)["version"], "rework", "fix the header", SIG)
    card = store.get_card(CARD)
    assert card["status"] == "todo" and card["claimedBy"] == "" and card["branch"] == f"agent/{CARD}"
    store.claim(CARD, "worker", "w2")
    assert store.get_card(CARD)["progress"] == 0
    store.submit(CARD, "worker", "w2", "second report")
    store.review(CARD, "author", store.get_card(CARD)["version"], "approve", "good now")
    card = store.get_card(CARD)
    texts = [(e["action"], e["text"]) for e in card["events"] if e["action"] in ("submitted", "rework", "approved")]
    assert texts == [("submitted", "report"), ("rework", "fix the header"),
                     ("submitted", "second report"), ("approved", "good now")]
    assert card["progress"] == 100 and card["etaMin"] == 0 and card["doneAt"]


def test_repeating_a_lost_request_is_harmless():
    make()
    first = store.publish(CARD, "author", 1, SIG)
    assert store.publish(CARD, "author", 1, SIG) == first
    store.claim(CARD, "worker", "w1")
    store.set_progress(CARD, "worker", "w1", 10, 5, "working")
    again = store.claim(CARD, "worker", "w1")  # progress in between doesn't matter, and isn't reset
    assert again["status"] == "doing" and again["progress"] == 10
    store.submit(CARD, "worker", "w1", "report")
    store.submit(CARD, "worker", "w1", "report")
    with pytest.raises(store.Conflict):
        store.submit(CARD, "worker", "w1", "a different report")
    version = store.get_card(CARD)["version"]
    store.review(CARD, "author", version, "approve", "ok")
    store.review(CARD, "author", version, "approve", "ok")
    actions = [e["action"] for e in store.get_card(CARD)["events"]]
    assert actions == ["created", "published", "claimed", "progress", "submitted", "approved"]


def test_publish_needs_a_filled_card_and_leaves_it_alone_otherwise():
    for field in ("task", "allowed", "checks"):
        card_id = f"20260101-1200-proj-{field}"
        make(card_id, **{field: "  \n"})
        before = store.get_card(card_id)
        with pytest.raises(ValueError, match=field):
            store.publish(card_id, "author", 1, SIG)
        assert store.get_card(card_id) == before
    make()
    for bad in ("", "short", "Z" * 64, "a" * 64 + "\n\n" + "b"):
        with pytest.raises(ValueError):
            store.publish(CARD, "author", 1, bad)


def test_withdraw_drops_the_signature():
    bring("todo")
    assert store.get_card(CARD)["signature"] == SIG
    assert store.withdraw(CARD, "author")["signature"] == ""


@pytest.mark.parametrize("fields", [
    {"title": "a\nrepo: /etc"}, {"title": "a b"}, {"title": ""}, {"title": "x" * 301},
    {"repo": "/a\rb"}, {"branch": "-rf"}, {"branch": "a/../b"}, {"branch": "a b"}, {"branch": "a;rm"},
    {"branch": "a.lock"}, {"base": "x//y"}, {"base": "main\n"+"x"}, {"priority": "urgent"},
    {"task": "x" * 64_001}, {"task": "a\x00b"}, {"status": "done"},
])
def test_bad_fields_are_refused(fields):
    with pytest.raises(ValueError):
        make(**fields)
    with pytest.raises(store.NotFound):
        store.get_card(CARD)


@pytest.mark.parametrize("card_id", ["", "x", "20260101-1200-", "20260101-1200-A", "20260101-1200-a/b",
                                     "../../20260101-1200-a", "20260101-1200-" + "a" * 81, "20260101-1200-a\nb"])
def test_bad_ids_are_refused(card_id):
    with pytest.raises(ValueError):
        make(card_id)


def test_same_id_twice_is_a_conflict():
    make()
    with pytest.raises(store.Conflict):
        make()


@pytest.mark.parametrize("progress,eta", [(-1, 0), (101, 0), (5, -1), (True, 0), ("5", 0), (5.5, 0)])
def test_bad_progress_is_refused(progress, eta):
    bring("doing")
    with pytest.raises(ValueError):
        store.set_progress(CARD, "worker", "w1", progress, eta, "x")


def test_list_order_filters_and_no_long_texts():
    make("20260101-1200-proj-low", priority="low")
    make("20260101-1200-proj-mid")
    make("20260101-1200-proj-top", priority="high")
    store.cancel("20260101-1200-proj-mid", "author", "no")
    listed = store.list_cards()
    assert [c["id"][-3:] for c in listed] == ["top", "low"]
    assert "task" not in listed[0] and "signature" not in listed[0]
    assert len(store.list_cards(store.STATUSES)) == 3
    assert store.list_cards(project="other") == []
    with pytest.raises(ValueError):
        store.list_cards(("nope",))


def test_event_cursor_neither_loses_nor_repeats():
    bring("done")
    make("20260101-1200-proj-two")
    everything = store.list_events(limit=1000)
    paged, cursor = [], 0
    while page := store.list_events(cursor, limit=2):
        paged += page
        cursor = page[-1]["id"]
    assert paged == everything and len({e["id"] for e in paged}) == len(paged)


def test_migrating_an_existing_hub_adds_the_tables(tmp_path, monkeypatch):
    from app import db
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "old.db")
    db.create_lane("backend", "t", "tok", "bot", "-100500")
    make()
    assert db.get_lane("backend") and store.get_card(CARD)["status"] == "draft"
