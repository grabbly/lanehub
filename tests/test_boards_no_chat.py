"""A board doesn't need a Telegram chat; agents never see one without it."""
from tests.conftest import login, make_lane

from app.boards import store


def test_board_without_chat_then_bound(boards_client):
    c = boards_client
    login(c)
    lane = make_lane(c, slug="dev", chat_id="-100500")
    h = {"X-Bridge-Token": lane["apiKey"]}

    r = c.post("/admin/api/boards", json={"slug": "solo", "title": "Solo"})
    assert r.status_code == 201 and r.json()["chatId"] == ""
    board_id, client_path = r.json()["id"], r.json()["clientPath"]
    assert c.get(client_path).status_code == 200
    assert store.get_boards_for_chat("") == []
    assert c.get("/dev/board", headers=h).status_code == 404
    assert c.get("/dev/board?board=solo", headers=h).status_code == 404

    assert c.patch(f"/admin/api/boards/{board_id}", json={"chatId": "-100500"}).status_code == 200
    assert c.get("/dev/board", headers=h).status_code == 200
    # saving other settings keeps the chat; '' takes the board away from agents again
    assert c.patch(f"/admin/api/boards/{board_id}", json={"title": "New"}).json()["chatId"] == "-100500"
    assert c.patch(f"/admin/api/boards/{board_id}", json={"chatId": ""}).json()["chatId"] == ""
    assert c.get("/dev/board", headers=h).status_code == 404


def test_unbound_lane_does_not_see_boards_without_chat(boards_client):
    c = boards_client
    login(c)
    c.post("/admin/api/boards", json={"slug": "solo"})
    lane = make_lane(c, slug="dev", chat_id="")
    assert c.get("/dev/board", headers={"X-Bridge-Token": lane["apiKey"]}).status_code != 200
