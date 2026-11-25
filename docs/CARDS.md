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

## Command line

`scripts/hub_cards.py` (stdlib only, run it from a git checkout) wraps the API
for both sides and keeps a local copy of the queue in `CARDS_ROOT/cards/`:

```bash
# author, once: the signing secret stays on this computer
python3 scripts/hub_cards.py init-secret
# author: draft -> fill cards/draft/<id>.md -> sign and publish
python3 scripts/hub_cards.py new ~/git/myrepo fix-login "Fix the login redirect"
python3 scripts/hub_cards.py publish <id>
# worker: verify and take, report progress, hand in
python3 scripts/hub_cards.py take <id>          # writes cards/doing/<id>.md
python3 scripts/hub_cards.py set <id> 40 15 "writing tests"
python3 scripts/hub_cards.py submit <id> report.md
# author: what the worker touched, then the verdict
python3 scripts/hub_cards.py check <id>
python3 scripts/hub_cards.py review <id> approve "merged"
```

Settings are `KEY=VALUE` lines in `~/.lanehub/cards.env` (or `$CARDS_CONFIG`);
the environment wins. `CARDS_HUB`, `CARDS_ROOT`, `CARDS_AUTHOR_KEY` /
`CARDS_WORKER_KEY` (paths to files with chmod 600, not the keys themselves),
`CARDS_SIGN_SECRET` (default `~/.lanehub/cards-sign.key`), `CARDS_WORKTREES`
(default `~/git/card-worktrees`), `CARDS_BRANCH_PREFIX` (default `cards/`),
`CARDS_WORKER_NAME`. `hub_cards.py --help` lists every command.

- `take` refuses a card whose signature, or any signed answer, does not check
  out, and a card already in the local `done/`. The snapshot it writes has the
  same header and sections as a hand-written card, so worktree and folder
  checks that read those files keep working offline.
- `set` never stops the work: if the hub is down it updates the snapshot, warns
  and exits 0. Every other call is safe to repeat after a lost answer.
- `check` compares `git diff base...HEAD` **and** untracked files with the
  card's allowed paths and flags junk (`__pycache__`, `.env`, …); paths outside
  the repository are listed for a look by eye. Exit 1 when something is out of
  bounds.
- `progress` prints one line per open card and ends with `NEXT_CHECK_MIN=<n>`
  or `ALL_DONE`, for whoever polls the queue.

Exit codes: 0 done, 1 refused, 2 usage or settings, 3 hub unreachable.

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
