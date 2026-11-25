# Dev cards — a queue of engineering tasks for another agent

Optional module (off by default). One agent (the *author*) writes a task as a
card and later reviews the result; another agent (the *worker*), started by a
person, takes the card and does the work in its own git branch. The hub keeps
the card, its status, progress, questions, reports and reviews.

Enable with `HUB_CARDS=1` in `.env` and restart. With the flag off none of the
routes exist (404).

The hub **never** starts or wakes a worker, never touches git and never posts
cards to a chat. `done` is the author's mark, not a merge. This is not the
client board ([BOARDS.md](BOARDS.md)): lanes and clients can't see cards.

## Life of a card

`draft → todo → doing → review → done`, plus `blocked` and `cancelled`.

| Call | From → to | Role |
|---|---|---|
| `POST /api/cards` | → draft | author |
| `PATCH /api/cards/{id}` | draft | author |
| `…/publish` | draft → todo | author |
| `…/withdraw` | todo → draft | author |
| `…/claim` | todo → doing | worker |
| `…/progress` | doing | worker holding it |
| `…/block` | doing → blocked | worker holding it |
| `…/answer` | blocked → todo | author |
| `…/submit` | doing → review | worker holding it |
| `…/review` | review → done (`approve`) or todo (`rework`) | author |
| `…/release` | doing → todo | author, operator |
| `…/cancel` | draft, todo, blocked, review → cancelled | author, operator |

- A published card is frozen. To change it: withdraw, edit, publish again.
- A change that no longer applies (other status, other holder, older `version`)
  gets `409 {detail, card}` with the card as it is now, and changes nothing.
- Repeating a call whose answer got lost is safe: same call, same data → 200,
  no second event. A `worker` name must therefore be unique per claim.
- Nothing expires: a silent worker's card is freed by a person (`release`).
- Questions, answers, reports and reviews are events; none overwrites another.

## Keys

`X-Cards-Key: <key>`. These are not lane keys: a lane key opens nothing here. A
key has one role (`author` or `worker`) and sees every project's cards. The
operator creates and revokes keys; the value is shown once, the hub stores only
its sha256.

```
POST /admin/api/cards/keys               {"label": "...", "role": "author"|"worker"}   → value in "key", once
GET  /admin/api/cards/keys
POST /admin/api/cards/keys/{id}/revoke
```

Roles guard against mistakes. Two agents of one OS user can read each other's
files, so the real boundary stays the author's review and merge.

## Signatures

A worker executes the text of a card, so text from the hub must not be trusted
just because the hub sent it. `publish`, `answer` and `review` (`rework`) carry an
HMAC-SHA256 made with a secret that lives on the owner's computer and is never
sent to the hub (`scripts/cards_sign.py`, from the git checkout). The hub only
stores it; the worker's side verifies before acting. A stolen key or a
broken-into hub can then disturb the queue, but not give the worker commands.

Don't put passwords, tokens or `.env` contents into cards: they end up in
`hub.db` and its backups.

## Reading

```bash
# open cards (no long texts): high priority first, then oldest
curl -sS -H "X-Cards-Key: $KEY" "$HUB/api/cards?status=todo,doing&project=NAME"   # status=all for everything
# one card with its event log
curl -sS -H "X-Cards-Key: $KEY" "$HUB/api/cards/<id>"
# what changed since event N (page with nextCursor)
curl -sS -H "X-Cards-Key: $KEY" "$HUB/api/cards/events?since=N&limit=100"
```

Codes: 401 unknown or revoked key, 403 wrong role, 404 no such card, 409 card
moved on, 422 bad data. Times are unix seconds; `serverNow` is the hub's clock.

The operator reads cards and frees or cancels them under `/admin/api/cards`
(panel session). Design notes: [CARDS-SPEC.md](CARDS-SPEC.md) (Russian).
