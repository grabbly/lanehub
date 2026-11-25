"""A group with a board becomes a supergroup: Telegram gives it a new chat id,
and the board has to follow it like the lane and the history do."""
import sqlite3

from fastapi.testclient import TestClient

from app import db
from app.boards import store
from app.config import settings
from tests.conftest import login, make_lane

OLD, NEW = "-100500", "-1009998887776"  # OLD plays the basic group
OTHER = "-100777"


def _upgrade(client, slug="backend"):
    resp = client.post(
        f"/{slug}/webhook",
        json={"update_id": 3, "message": {"message_id": 9, "chat": {"id": int(OLD), "type": "group"},
                                          "date": 1, "migrate_to_chat_id": int(NEW)}},
        headers={"X-Telegram-Bot-Api-Secret-Token": db.get_lane(slug)["webhook_secret"]},
    )
    assert resp.status_code == 200, resp.text


def _restart():
    """Start the hub again on the same database."""
    from app.main import create_app

    with TestClient(create_app()):
        pass


def _moved_before_the_fix(slug="backend"):
    """What older versions left behind: the lane moved, its board did not."""
    db.update_lane(slug, {"default_chat_id": NEW})
    db.set_lane_state(slug, "chat_moved", f"{OLD} {NEW}")


def _chat_of(board):
    return store.get_board(board["id"])["chatId"]


def test_group_upgrade_moves_the_board(boards_client):
    c = boards_client
    login(c)
    h = {"X-Bridge-Token": make_lane(c, chat_id=OLD)["apiKey"]}
    board, _ = store.create_board(chat_id=OLD, slug="first")
    second, _ = store.create_board(chat_id=OLD, slug="second")
    foreign, _ = store.create_board(chat_id=OTHER, slug="foreign")
    task = store.create_task(board_id=board["id"], title_i18n={"en": "Card"})

    _upgrade(c)

    resp = c.get("/backend/board", headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["board"]["slug"] == "first"
    assert c.get("/backend/board?board=second", headers=h).status_code == 200
    assert c.patch(f"/backend/board/tasks/{task['id']}", headers=h, json={"price": 5}).status_code == 200
    assert (_chat_of(board), _chat_of(second), _chat_of(foreign)) == (NEW, NEW, OTHER)

    moves = [e for e in store.list_events(board["id"]) if e["action"] == "board_updated"]
    assert [(e["actor"], e["payload"]) for e in moves] == [("hub", {"chatId": NEW, "movedFrom": OLD})]


def test_group_upgrade_without_boards_tables(client):
    """HUB_BOARDS was never on: no boards table, the lane still moves and the
    upgrade creates nothing."""
    login(client)
    make_lane(client, chat_id=OLD)
    _upgrade(client)
    assert db.get_lane("backend")["default_chat_id"] == NEW
    raw = sqlite3.connect(settings.db_path)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    raw.close()
    assert not {t for t in tables if t.startswith("board")}


def test_group_upgrade_moves_boards_while_the_flag_is_off(client):
    """Boards were used and then switched off: they must be found again later."""
    login(client)
    make_lane(client, chat_id=OLD)
    board, _ = store.create_board(chat_id=OLD, slug="parked")
    _upgrade(client)
    assert _chat_of(board) == NEW


def test_start_recovers_a_board_left_on_the_old_id(boards_client):
    c = boards_client
    login(c)
    h = {"X-Bridge-Token": make_lane(c, chat_id=OLD)["apiKey"]}
    board, _ = store.create_board(chat_id=OLD, slug="left")
    foreign, _ = store.create_board(chat_id=OTHER, slug="foreign")
    _moved_before_the_fix()
    assert c.get("/backend/board", headers=h).status_code == 404

    _restart()
    assert c.get("/backend/board", headers=h).json()["board"]["slug"] == "left"
    assert _chat_of(foreign) == OTHER
    events = len(store.list_events(board["id"]))

    _restart()  # nothing left to do: no second event
    assert len(store.list_events(board["id"])) == events


def test_start_recovers_two_boards_and_two_lanes_of_one_chat(boards_client):
    c = boards_client
    login(c)
    make_lane(c, chat_id=OLD)
    make_lane(c, slug="frontend", chat_id=OLD)
    boards = [store.create_board(chat_id=OLD, slug=s)[0] for s in ("one", "two")]
    _moved_before_the_fix("backend")
    _moved_before_the_fix("frontend")
    _restart()
    assert [_chat_of(b) for b in boards] == [NEW, NEW]


def test_start_leaves_a_chat_that_already_got_a_new_board(boards_client):
    """The operator worked around it with a new board: agents take the oldest
    board of the chat, so the old one must not silently come back first."""
    c = boards_client
    login(c)
    h = {"X-Bridge-Token": make_lane(c, chat_id=OLD)["apiKey"]}
    old, _ = store.create_board(chat_id=OLD, slug="old-board")
    _moved_before_the_fix()
    store.create_board(chat_id=NEW, slug="replacement")
    _restart()
    assert _chat_of(old) == OLD
    assert c.get("/backend/board", headers=h).json()["board"]["slug"] == "replacement"


def test_start_leaves_a_chat_some_lane_is_still_bound_to(boards_client):
    c = boards_client
    login(c)
    make_lane(c, chat_id=OLD)
    make_lane(c, slug="frontend", chat_id=OLD)
    board, _ = store.create_board(chat_id=OLD, slug="in-use")
    _moved_before_the_fix("backend")
    _restart()
    assert _chat_of(board) == OLD


def test_start_ignores_a_broken_chat_moved_record(boards_client):
    c = boards_client
    login(c)
    make_lane(c, chat_id=NEW)
    board, _ = store.create_board(chat_id=OLD, slug="still-here")
    for value in ("", OLD, f"{OLD} {NEW} {OTHER}", f"{OLD} {OLD}"):
        db.set_lane_state("backend", "chat_moved", value)
        _restart()
        assert _chat_of(board) == OLD


def test_start_with_the_flag_off_changes_nothing(client):
    login(client)
    make_lane(client, chat_id=OLD)
    board, _ = store.create_board(chat_id=OLD, slug="parked")
    _moved_before_the_fix()
    _restart()
    assert _chat_of(board) == OLD
