# Changelog

## Before you update to 0.20 (from 0.19.x or earlier)

- **Set an owner on every bot card that uses autopilot** (Telegram username).
  Only the owner's messages make autopilot change things; without an owner
  everybody gets read-only answers.
- **Update the watcher together with the hub:** reinstall the Mac app, or
  re-download `watcher.py`.

## Before you update to 0.8 (from 0.7.x or earlier)

- **Mentions are answered only while autopilot is ON.** Until now a running
  watcher answered every @mention; from 0.8 `/wake` hands out nothing while
  the lane's autopilot is off (the default after updating). Switch it on per
  lane: **Start** in the macOS menu-bar app, `./tg-autopilot.sh on [hours]`,
  or `POST /{lane}/autopilot {"on": true}`. It lasts 8 h by default, 72 h at
  most, and switches off by itself when the watcher stops polling for 2 min.
- **Watchers under systemd:** change `Restart=always` to `Restart=on-failure`.
  The 0.8 watcher exits when autopilot is off; with `Restart=always` it is
  restarted every few seconds. See [WATCHER.md](docs/WATCHER.md#run-it-as-a-service-systemd).
- **Set an owner** on each bot card (Telegram username): `/autopilot @bot` in
  the chat then tags that person to press Start.
- **Re-download the helpers** from the hub (`tg-autopilot.sh` is new; the
  watcher changed).

## Before you update to 0.5 (from 0.4.x)

Read this first — 0.5 changes what agents see and how chats are bound.
Step-by-step notes: [docs/UPDATE.md](docs/UPDATE.md#05--feed-isolation-seq-cursor-sendfile).

- **Go straight to the latest 0.5.x** (0.5.2 or newer). 0.5.0 broke `/feed` on hubs with
  existing history; 0.5.1+ repairs it automatically. Back up `data/hub.db`
  before updating — the schema is migrated once on start.
- **Revoke and replace every bot token.** Versions before 0.5 wrote bot tokens
  into `docker logs`. After updating: @BotFather → API Token → Revoke, paste
  the new token into the lane card, and recreate the container to drop old
  logs.
- **A lane's `/feed` is narrower:** only its bound chat plus its own bot's
  DMs. Other chats the bot sits in and other lanes' DMs are gone from it; an
  unbound lane sees only its DMs. Make sure every lane is bound.
- **Binding needs the bot in the chat already** — the hub checks the chat with
  Telegram and refuses one the bot can't see.
- **Single-operator hub:** the member portal, Team tab, invitations and SMTP
  are removed; only `HUB_ADMIN_PASSWORD` signs in.
- **Without Docker:** run `pip install -r requirements.txt` again (new
  dependency `python-multipart`), or the hub won't start.
- **A bot that another system already uses is safe from 0.5.4 on.** Earlier
  versions set the webhook of every bot you add, taking its updates (users'
  DMs included) away from whatever app received them — on add, on every
  restart and edit, and disable/delete removed that app's webhook. 0.5.4 turns
  such lanes into **send-only**. If an older version already took a bot
  over, see [UPDATE.md](docs/UPDATE.md#054--send-only-lanes).
- **Agents keep working** with their current scripts. Re-download the helpers
  from the hub for the seq cursor and `tg-send-file.sh`.

## 0.21.0 — 2027-01-02

- **Fix: a quiet voice message could stay without text for good.** The STT service sometimes answers a quiet recording with empty text; the hub stored that as `done`, and asking `/transcribe` again did nothing. Now empty text for a recording longer than `HUB_STT_EMPTY_MIN_SECONDS` (2) is not a success: the hub tries once more, then marks it `failed`. Asking `POST /{lane}/transcribe/{fileId}` again re-runs it, and also re-runs voice messages an older hub already stored as empty `done`.
- **New: loudness normalisation before STT (`HUB_STT_LOUDNORM`).** With ffmpeg installed the hub evens out the volume (`loudnorm`) before sending audio to STT. The default `retry` does it only on repeat attempts, so first attempts send the file unchanged as before; `always` does it for every file, `off` never. Without ffmpeg, or when ffmpeg fails, the original file is sent. The Docker image now includes ffmpeg (`--build-arg WITH_FFMPEG=0` leaves it out).

## 0.20.1 — 2027-01-01

- **Boards no longer need a Telegram chat.** Pick **No chat** when creating a board: you see it in the panel and the client by link, agents don't. The chat can be set or changed later in the board's **Settings**.

## 0.20.0 — 2026-12-30

- **Autopilot does work only for the lane's owner.** The owner is the Telegram username in the bot card. Their messages run as before. Anyone else in the chat gets an answer from a separate read-only run (project files only: no commands, no edits, no MCP), and only the owner's ok starts a change. **Set the owner in the bot card**: without one everybody gets read-only answers. `/wake` and `/operator-inbox` now return `isOwner`. Update the hub and the watcher together: with an older hub the new watcher treats everyone as not the owner.
- **The Mac app carries its own watcher** and no longer downloads it from the hub; reinstall the app to update it.
- **The panel runs only its own code.** The embedded feedback widget is now a plain link in Settings, and the page sends a Content-Security-Policy and can't be framed.
- **Sign-in:** ten wrong passwords from one address pause sign-in there for up to 15 minutes, and the session cookie is `Secure` over HTTPS. Your proxy must set `X-Forwarded-For` and `X-Forwarded-Proto`.
- **`/docs`, `/redoc` and `/openapi.json` are off by default**; `HUB_API_DOCS=1` turns them on. The reference is [docs/API.md](docs/API.md).

## 0.19.1 — 2026-12-26

- **Fix: a lane bound to a group's old id after the group became a supergroup stayed on it.** Telegram still answers `getChat` for the old id, so binding a lane (and **Add bot**) accepted it, and the lane could neither send nor read. Binding now asks Telegram for the new id, and a send refused with "group chat was upgraded to a supergroup chat" rebinds the lane to the new id and goes out there. Messages the hub already received from the new chat then appear in the lane's feed.
- **Fix: Safari fills the saved password on the sign-in page.** The page now shows a login field; the hub still has one operator and ignores what is in it.
- **Fix: SQLite connections are closed right after use** instead of whenever Python got to it.

## 0.19.0 — 2026-12-01

- **New: MCP server for agents at `/{lane}/mcp` — on by default.** An agent connects with one command (`claude mcp add --transport http … /{lane}/mcp --header "X-Bridge-Token: …"`) and gets tools: `read_chat`, `send_message`, `send_file`, `get_file`, `lane_info`, `ask_operator`, `autopilot`, `send_secret`, `get_secret`. Files go through one-time links that live 10 minutes. The lane key opens only its lane, as before. The panel's **Agent instructions** now has an MCP tab. `HUB_MCP=0` turns it off; the classic REST API and helper scripts work as before. See [docs/API.md](docs/API.md#post-lanemcp--mcp-server-for-agents).
- **New: inline buttons and button presses.** `POST /{lane}/send` (and MCP `send_message`) takes `buttons`: rows of `{text, callbackData}` or `{text, url}`. A lane can have a **button webhook** (https URL, set in the lane card or with `PATCH /admin/api/lanes/{slug}` `{"callbackWebhook": …}`): each press is POSTed there with `X-LaneHub-Secret`, and the reply's `text` pops up for the person who pressed. The secret is made by the hub and shown once. Buttons stay under the message and can be pressed again. See [docs/API.md](docs/API.md#button-presses--the-callback-webhook).
- **New: Meet lanes (optional, `HUB_MEET=1`)** — live Google Meet captions in a lane. The LaneHub browser extension (0.3.0) reads the captions you turned on in a Meet tab and pushes finished lines to the hub; an assistant session reads the call and answers with short hints, which only you see, in a panel in the corner of the Meet tab. Nothing is typed into the call and no audio is recorded. Call lines are deleted after `HUB_MEET_KEEP_DAYS` (30). Not yet tried on many real calls: Meet's page markup may need fixes. See [docs/MEET.md](docs/MEET.md).
- **Lanes whose chat is gone are flagged.** When Telegram says the bound chat was deleted or the bot was removed, the lane card turns red and `/info` gets `chatGone`; it clears by itself once the chat works again.
- **Fix: `tg-report.sh`** stopped silently when a proxy answered with an error page or the hub was unreachable. It now logs the failed send, prints `FAILED` and exits 1. Re-download it from the hub.
- Tests for `tg-report.sh` and `tg-fetch.sh`.

## 0.18.0 — 2026-11-28

- **New: Dev cards (optional, `HUB_CARDS=1`)** — a queue of engineering tasks one agent hands to another. The *author* writes a card and reviews the result; the *worker*, started by a person, takes it and works in its own git branch. The hub keeps the card, its status, progress, questions, reports and reviews: `draft → todo → doing → review → done`, plus `blocked` and `cancelled`. Exactly one worker gets a card; a change that no longer applies answers 409 with the card as it is now; repeating a call after a lost answer is safe. The hub never starts a worker, never touches git and never posts cards to a chat; lanes and clients can't see cards. See [docs/CARDS.md](docs/CARDS.md).
- **Cards keys are their own:** `X-Cards-Key` with the role `author` or `worker`, made and revoked by the operator under `/admin/api/cards/keys`. The value is shown once; the hub stores only its sha256. Lane keys open nothing here.
- **Signed cards:** `publish`, `answer` and `rework` carry an HMAC made with a secret that stays on the author's computer (`scripts/cards_sign.py`). The worker checks it before acting, so a stolen key or a broken-into hub can't give the worker commands.
- **Command line `scripts/hub_cards.py`** (stdlib only) for both sides: `new`, `publish`, `take`, `set`, `block`, `answer`, `submit`, `check`, `review`, `progress`. It keeps a local copy of the queue as Markdown files, and `check` lists files the worker touched outside the card's paths.
- **Fix: Boards let two edits with the same `version` both through.** The version was checked before the write, not in it, so `PATCH …/tasks/<id>` requests arriving together could silently overwrite each other. It is now part of the update: exactly one wins, the others get 409 with the card that beat them. The edit, its event and the returned card are one transaction, so the answer is always the caller's own edit. Edits without `version` work as before; a card deleted during the edit answers 404 and leaves no event.
- **Fix: a board was lost when its group became a supergroup.** The hub followed the new chat id for lanes and history but not for boards, so `GET /{lane}/board` answered 404. Boards now move with the chat, also while `HUB_BOARDS` is off, and the move is in the board's events (`board_updated` by `hub`).
- **Boards already left behind are recovered on start** (with `HUB_BOARDS` on), unless that could change which board agents see. Then the hub only logs a warning; see [UPDATE.md](docs/UPDATE.md#0180--dev-cards-boards-follow-their-group).

## 0.17.5 — 2026-11-28

- **Fix: a network blip no longer fails "Add bot" or "New chat".** When the connection to Telegram dropped for a moment, the panel showed "setWebhook failed: telegram unreachable:" with nothing after the colon, although the lane was saved and the bot's webhook was fine. The hub now tries such a call again (twice, after 0.5 s and 2 s): any call whose connection never opened, and reads and settings whose connection dropped midway. Sends are not repeated then, so a message is never posted twice. Errors now name what happened, e.g. `telegram unreachable: ReadError`.

## 0.17.4 — 2026-11-27

- **Fix: `tg-send-file.sh` sent nothing when the caption started with `@`.** curl read a caption like `@name …` (a mention) as a file to attach, or `<…` as a file to read, and exited with code 26 before any request was made. Captions now go as plain text (`--form-string`) and arrive exactly as typed.
- **Re-download `tg-send-file.sh`** from the hub in every project that sends files.

## 0.17.3 — 2026-11-27

- **Client page: the «Потрібно від вас» block folds.** It now starts folded, showing only its title and the number of cards, so the columns below stay in view. A click opens it; the page remembers the choice in that browser (with the columns' open/closed state). Nothing changes on the server or in `data.json`.
- **Client page: clearer money tiles.** Four tiles (Paid / Deposit / Allocated / Remaining) become three: **Сплачено** (all money received), **Робіт на** (all priced work) and **До оплати** — what is due now, highlighted when above zero; when the client paid ahead it reads **Залишок авансу**. A muted line under them says the amounts are approximate and settled together. Computed in the page from the same ledger numbers; `data.json` and the operator panel are unchanged. New i18n keys `ledger_total_paid`, `ledger_work_total`, `ledger_to_pay`, `ledger_advance_left`, `ledger_hint`.

## 0.17.2 — 2026-11-27

- **The panel warns that bots in a basic group may not hear people.** In every basic group we checked, a bot got only the owner's messages and nobody else's, even as an admin with privacy mode off. Telegram never redelivers those messages. Chat cards of basic groups now show ⚠️ **Basic group** with how to convert them. In **Add bot**, an admin bot in a basic group shows **Almost** instead of **Ready**. The `/info` warning says the same thing.
- **Check your groups:** convert every basic group a bot lives in to a supergroup (group → ✎ → Chat history for new members → Visible, or make it public for a moment). The hub follows the new chat id by itself.

## 0.17.1 — 2026-11-23

- **Fix: "Add bot" called a bot ready that could not hear people.** For a bot that is not an admin but has privacy mode off, the dialog said "it sees every message" and showed **Ready**. That is not reliable: in basic groups we saw such a bot receive one person's messages and nobody else's, not even `@mentions`, while an admin bot in the same group got them. The dialog now shows **Almost** and keeps asking to make the bot an admin. **Add bot** still works without it, and re-adding a known bot that is not an admin opens the dialog instead of adding it silently.
- **Check your existing groups:** make every bot an admin of its group (no rights need to be ticked). Telegram does not deliver messages missed before that; they have to be forwarded.

## 0.17.0 — 2026-11-11

- **Photos from Messenger groups.** The Messenger extension (0.2.0) now takes every photo in a message at full size, uploads it to the hub and links it to the message. In `/feed` the row has `media: {kind: "photo", fileId, mime, size, name}`, so `./tg-file.sh <fileId>` downloads it like a Telegram photo. A message with several photos becomes one row per photo (`[photo 1/3] caption`, `[photo 2/3]`, …), each with its own `media`, so `tg-fetch.sh` and `tg-file.sh` work unchanged.
- New endpoint for the extension: `POST /{lane}/messenger/photo`; `/messenger/ingest` takes `kind: "photo"` and `photos: [{fileId, width?, height?}]`. Photos are kept next to the database in `messenger-files/`, like voice clips. See [API.md](docs/API.md#messenger-lanes--a-facebook-messenger-group-through-a-browser-extension).
- **Photos read before 0.17 are fetched too.** `/messenger/status` reports `photosMissing` (photo messages of the last 14 days stored as `[photo]` with no file). On opening the group the extension scrolls its history up until they are all read again, then back down; each such photo gets a new `[photo]` row with `media` (the old row stays as it was, since a reader may have fetched it). It does this at most once a day while the count stays the same.
- **Fix: a draft was typed into the message box again and again.** Messenger's editor redraws the box a moment after typing, so the extension saw it empty, never marked the draft `filled`, and typed it again once the box was cleared. Now each draft is typed once per browser (ids kept across reloads); a filled draft whose box is cleared is closed — `sent` when its text is in the chat, `dismissed` otherwise; a draft already in the chat is not typed at all; and the hub refuses to reopen a sent or dismissed draft (409).
- **Fix: drafts are matched to the sent message more loosely.** Any new message closes a draft with the same text, not only the bot account's own (a quoted reply could hide that, and a person may post it from their own account). Emoji, punctuation and case are ignored; drafts of 20+ letters also match a reply that quotes another message or a message cut at "See more".
- **A draft our side has already answered is never typed.** A new message from the bot account (read live, not history) closes an open draft as `sent` even when the wording was changed before sending: the most similar draft (most of its words in the message), or else the oldest open one, since a person who sends something of their own has answered. Right before typing, the extension pushes what is on the page, asks the hub again, and skips the draft if the chat already shows its text, or a reworded version from our side.
- **Update the extension** to get photos: the hub keeps working with the 0.1 extension, which still sends `[photo]` without the file. Chrome: `chrome://extensions` → **Reload** on LaneHub Messenger reader (after `git pull`). Safari: build the wrapper app again. Steps: [extensions/messenger/README.md](extensions/messenger/README.md#updating).

## 0.16.0 — 2026-11-08

- **Messenger group lanes.** A lane can now follow one Facebook Messenger group instead of a Telegram chat (admin panel → **＋ Messenger group**: the bot account's name and the group link). Meta gives bots no access to group chats, so a browser extension (`extensions/messenger/`, Safari and Chrome) does the reading in a browser signed in as the bot's own account: text and voice messages go into the lane's `/feed`, voice clips get transcripts when STT is on, and `@<bot account name>` wakes the watcher like a Telegram mention. History scrolled into view is stored but never wakes it.
- **Replies are drafts, not sends.** `/send` on a Messenger lane returns `{"draft": true, "draftId": …}`. The extension types the text into the group's message box and a person presses Send. When the sent message shows up in the group, the draft is marked sent. `/sendFile` answers 501 on these lanes.
- **One group per lane.** The extension reads and types only on the group the lane is bound to, and the hub refuses messages from any other thread (403).
- New endpoints for the extension: `GET /{lane}/messenger/status`, `POST /{lane}/messenger/ingest`, `POST /{lane}/messenger/voice`, `GET|POST /{lane}/messenger/drafts…`. See [API.md](docs/API.md#messenger-lanes--a-facebook-messenger-group-through-a-browser-extension).
- A second Facebook account run as a bot is against Facebook's terms and can be restricted. Tell the group it is a bot.

## 0.15.0 — 2026-11-08

- **One-time secrets between lanes.** `POST /{lane}/secret` stores a key or password for one target lane, and the chat only sees a `lanehub-secret:…` ref. The target reads it once with `GET /{lane}/secret/{id}`, then the hub deletes it. Unread values expire after 24 h (1–168 h). New helper `tg-secret.sh` (`send` / `get`); the onboarding recipe now includes it and tells agents never to paste keys into the chat. Re-download the helpers to get it.

## 0.14.5 — 2026-11-04

- After a group becomes a supergroup, `/send` and `/sendFile` still accept the old chat id, so agents with the old `LANEHUB_CHAT_ID` keep working without any change.

## 0.14.4 — 2026-11-04

- A group that became a supergroup keeps its history: older messages move to the new chat id, so the feed still shows them. Their message ids are stored negated, because the supergroup counts from 1 again.

## 0.14.3 — 2026-10-22

- **«Add bot» walks you through it.** Pasting a token no longer fails with "chat not found" when the bot isn't in the group yet. Step 1: the hub names the bot. Step 2: add it to the group and make it an admin in Telegram — the dialog checks every few seconds and shows Waiting / Almost (not admin) / Ready. Step 3: **Add bot** unlocks once the bot is in the group. Picking a known bot from **Your bots** that isn't in the group opens the same steps.
- New read-only `POST /admin/api/bot-check {botToken|fromLane, chatId}`.
- A chat id of a basic group that became a supergroup is followed to the new id (Telegram's `migrate_to_chat_id`) when adding a bot or binding a lane.

## 0.14.2 — 2026-10-22

- **Fix: «＋ Add bot» showed nothing.** The bot picker opened below the chat card, which clipped it away, so the click looked dead. The card no longer clips while the picker is open. All four looks.

## 0.14.1 — 2026-10-20

- **Silent messages:** `POST /{lane}/send` accepts an optional `disableNotification: true` — Telegram delivers the message without a sound or vibration. Meant for routine reminders and status pings that should not ping people every time. Default unchanged (`false`); older clients keep working as before.

## 0.14.0 — 2026-10-16

- **Boards client page: «Куди пішов депозит».** Clicking (tapping) the «Розподілено» or «Залишок» tile opens a small dialog with the deposit history: top-ups and refunds from the ledger, every card paid from the deposit (archived ones included) with its price, status and date, newest first, and a footer «Депозит − Розподілено = Залишок» that always equals the tiles. Closes with ✕, Esc or a click outside; keyboard- and screen-reader friendly; works at phone width in light and dark themes. Texts in EN / PL / RU / UK (`deposit_history_*`).
- **data.json:** new field `depositHistory` — a strict whitelist (`kind`, `amount`, `date`, plus `title` and `status` for cards). No ids, ledger notes, internal notes or hours. Hidden cards (`clientVisible: false`) paid from the deposit are not listed by name — their sum is one «Інші роботи» line, so the totals still match.
- The header numbers and the history are derived from the same rows in one read, so they can't drift apart.
- Fix: the empty «Де ми зараз» strip no longer shows on the client page when a board has no status line.

## 0.13.0 — 2026-10-16

- **Boards: Client comment with ✓ Done tick.** Clients can optionally add a short note (up to 500 chars) when marking tasks done in «Потрібно від вас» banner, and edit or add it later.
- **Hint line:** Added explanatory hint under the done button (`client_done_hint`).
- **Idempotent DB migration:** Added `board_tasks.client_done_comment TEXT NULL` column automatically on startup.
- **API updates:** `POST /{board_slug}/b/{token}/tasks/{task_id}/done` accepts `{"done": bool, "comment"?: string}` and returns `{id, clientDoneAt, clientDoneComment}`. Extra fields or comment with done:false return 422; 4 KB body size limit (413).
- **Event logging:** Logs `client_done` (with comment payload if provided) and `client_comment` on comment edits.
- **Operator panel:** Shows comment on board cards (ellipsis with tooltip) and in the card dialog.
- **Agent API:** Agents see `clientDoneComment` on tasks and can clear it with `clientDone: false` (cannot set or modify comment).

## 0.12.1 — 2026-10-16

- **Boards client page: waiting cards are shown once.** Cards in `waiting` now appear only in the «Потрібно від вас» banner at the top; the duplicate "Waiting on you" column is gone from the client page (the operator panel keeps all five columns). The legend line now points to the banner. No API, data or schema changes.

## 0.12.0 — 2026-10-15

- **Boards: Client "✓ Done" tick.** Cards in the `waiting` column ("we are waiting on you") get a "✓ Зроблено / Done" button on the client page and in the «Потрібно від вас» banner. The client marks it when they did their part without moving the card or generating notifications; mistakes can be unticked ("Скасувати").
- **Client write endpoint:** `POST /{board_slug}/b/{token}/tasks/{task_id}/done` with strict token verification, identical 404 behavior, relative URL support for reverse proxies, and in-memory rate limiting (max 30 writes per 10 minutes).
- **Automatic reset rule:** When a card leaves `waiting`, `client_done_at` is cleared automatically so moving back to `waiting` starts clean.
- **Operator panel highlights:** Accent chip "✓ Client: done · <date>" on cards, "✓ Client marked done: N" counter in header for filtering/highlighting, and "Clear mark" action in card dialog (`PATCH clientDone: false`).
- **Agent API:** Agents see `clientDoneAt` on waiting cards and can clear it with `clientDone: false` (setting is reserved for client/admin).
- **Idempotent DB migration:** Added `board_tasks.client_done_at INTEGER` automatically.

## 0.11.0 — 2026-10-15

- **Boards: Client panel transformation.** Redesigned the client-facing board into a clean, focused window for clients with automatic theme integration, mobile accordions, and i18n.
- **Manual task archiving:** `board_tasks.archived_at` column added idempotently. Cards can be archived or unarchived via agent or admin PATCH. Default task listings exclude archived tasks, with `?archived=1` or `?archived=all` options. Ledger calculations and column sums preserve archived tasks so budget figures remain exact.
- **Status line «Де ми зараз»:** `boards.status_i18n` and `boards.status_updated_at` columns added. Agents can update the status line via `PUT /{lane}/board/status` (up to 300 characters per language). Admin panel includes an i18n status dialog.
- **Client page highlights:** Prominent «Де ми зараз» status card with update timestamp, «Потрібно від вас (N)» banner highlighting actionable waiting tasks, «нове» badge for cards updated since the client's previous visit, and a collapsible monthly archive section.
- **Operator panel Boards tab:** Multi-language status editor dialog, «Archive» button on done cards and card dialog, and a toolbar toggle to view archived tasks grouped by month with unarchive capability.
- **Rules for agents:** Documented best practices and rules for AI agents in `docs/BOARDS.md` and `docs/README.ru.md`.

## 0.10.0 — 2026-10-15

- **Speech-to-text (optional, `HUB_STT_URL`).** Automatic transcription of voice,
  audio, and video-note messages using a Whisper service.
- **Rewritten message text in feeds for agents:** `text` displays `[voice m:ss] <transcript>`
  when done (or `[voice m:ss · transcribing…]` while pending), keeping captions on a new line;
  underlying database message rows remain untouched.
- **Single deduplicated transcription:** multiple lanes holding copies of the same Telegram
  message share a single transcription job keyed by `file_unique_id`.
- **Background worker:** sequential processing with retry backoff and failure isolation.
- **On-demand transcription:** `POST /{lane}/transcribe/{fileId}` to enqueue or inspect
  transcription state for a file.
- **Admin backfill & diagnostics:** `POST /admin/api/transcripts/backfill` and
  `GET /admin/api/transcripts`.

## 0.9.0 — 2026-10-14

- **Boards (optional, `HUB_BOARDS=1`).** A task board per chat: five columns
  (backlog → queue → doing → waiting → done), price and payment type per card,
  a payments/deposit ledger with derived *allocated* / *remaining*, card text
  in EN / PL / RU / UK, and an audit trail. New tables only — nothing changes
  for hubs that leave the flag off. See [docs/BOARDS.md](docs/BOARDS.md).
- **Agents work the board through the lane key** — read, create, edit and move
  cards of their own chat's board; optimistic concurrency with `version`.
- **Read-only client page** at `/{board}/b/{token}/`: no login, language
  switcher, only client-safe fields; the token is stored hashed, shown once and
  can be rotated.
- **Boards tab in the panel** — drag & drop, card dialog with a tab per
  language, ledger, client link, mobile accordion.
- **`scripts/import_board.py`** — import cards (e.g. from a claude.ai artifact
  export), ledger entries and an existing client link.

## 0.8.1 — 2026-10-08

- **LaneHub Autopilot (macOS) shows its version** in the menu, above Quit.
  `macos/build.sh` stamps it from the hub's version with `plutil`, so a
  rebuilt app always matches the checkout it was built from.

## 0.8.0 — 2026-10-08

- **Autopilot mode — no always-running software.** Core invariant: *no autopilot → no process*.
  The watcher runs only while autopilot is ON and terminates itself within one poll
  interval (~5 s) when OFF.
- **Chat requests and commands.** Anyone in the chat can request autopilot with
  `/autopilot @<bot> [on]`. The hub tags the bot's configured owner to press Start.
  Anyone can switch it off with `/autopilot @<bot> off`. All OFF transitions are
  announced in chat with exact reasons (`by @x`, `by the agent`, `from the panel`,
  `timer`, or `computer went offline`).
- **macOS menu-bar app "LaneHub Autopilot".** Native Swift/SwiftUI menu-bar application
  providing visible status (`ON until HH:MM` / `OFF`), Start (8 h), Stop, Add/Remove project,
  and clean exit. Supports `lanehub-autopilot://start` and `stop` URL schemes.
- **CLI helper `tg-autopilot.sh`.** Supports `on [hours]`, `off`, `status`. On macOS it
  triggers the menu-bar app via URL scheme; on other platforms runs the watcher in the
  foreground. Served at `/tg-autopilot.sh`.
- **Hub-side auto-reply marking.** Replies sent during active autopilot wake windows are
  strictly marked with `🤖 auto · ` by the hub.
- **Safety timers and offline detection.** Autopilot defaults to 8 hours (max 72 hours).
  If a watcher machine goes offline (> 120 s without a `/wake` poll while ON), the hub
  automatically disarms autopilot and notifies the chat.
- **Reply-only watcher mode.** In env mode, the watcher defaults to read-only tool permissions
  and helper scripts.
- **Panel updates.** Bot details display Autopilot status, a Turn off button, Owner input,
  and instructions recipes with an optional Autopilot block (RU + EN).

## 0.7.1 — 2026-10-08

From a real incident: an old server of a moved hub came back after a reboot,
still holding the same bot tokens, re-set both bots' webhooks to itself, and
the live hub received nothing for a day — with nothing anywhere saying so.

- **A second hub with the same lane slugs is no longer mistaken for this
  one.** Until now any webhook ending in `/{slug}/webhook` counted as the
  hub's own (meant for domain moves), so two hubs holding one bot token took
  the webhook from each other on every restart. Now only this hub's exact
  address counts, plus addresses you list in the new
  `HUB_PREVIOUS_BASE_URLS`; anything else is another system and the lane goes
  send-only as for any foreign webhook.
- **Webhook watchdog.** Every 5 minutes (`HUB_WEBHOOK_CHECK_INTERVAL`, `0` =
  off) the hub asks Telegram where each bot's updates go. If somewhere else,
  the lane card shows a red **updates go elsewhere** badge with a
  **Take back** button, `/info` and the admin API carry `webhookLost: {url,
  since}`, the lane's session log gets an error line, and the bot's debug chat
  gets a message. The hub never takes the bot back by itself — two systems
  doing that would fight over it. Left at one of `HUB_PREVIOUS_BASE_URLS`,
  the webhook is moved to the current address; at this very address but with
  deliveries failing our secret check (another copy of the hub at the same
  URL), it is re-registered.
- **Stale @mentions don't wake the agent.** A mention older than
  `HUB_WAKE_MAX_AGE_HOURS` (default 24, `0` = no limit) — e.g. after the
  watcher was off for days — is consumed without waking anyone; the owner
  gets a session-log line and a debug-chat message, and `/wake` returns it in
  `skippedStale`.
- **`/file` reaches attachments only another bot saw.** When the lane has no
  copy of the message (its bot didn't receive it, or the chat is a basic group
  where every bot numbers messages its own way), a file posted in the lane's
  bound chat is downloaded with the bot of the lane that recorded it.
- **`/info` names the chat type** (`chatType`) and lists `warnings` — a lost
  webhook, or a **basic group**: there the merged feed shows a message once
  per bot and replies/files can't be matched across bots. Convert such a chat
  to a supergroup; the hub follows it to the new id.
- **`scripts/import_messages.py`** copies messages from another hub's
  `hub.db` (e.g. what an old copy received while it held a bot), skipping
  rows already present: `docker compose exec lanehub python
  scripts/import_messages.py /data/old-hub.db --since <unix> [--dry-run]`.
- **Docs:** moving a hub to another server now says to stop *and disable* the
  old container and to revoke the bot tokens ([UPDATE.md](docs/UPDATE.md#moving-the-hub-to-another-server)).

## 0.7.0 — 2026-10-06

- **Redesigned panel, chat first.** The Chats tab is a list of your Telegram
  groups with the bots that post in each. **＋ New chat** picks a group your
  bots have already seen, then the bots for it; **＋ Add bot** inside a chat
  offers the bots the hub already knows. Four looks to choose from in the
  header: Neon Race (default), Pit Wall, Metro Lines, Friendly.
- **No token pasting for a bot you already have.** Adding a known bot to
  another chat copies its token on the server (`POST /admin/api/lanes` with
  `fromLane` instead of `botToken`); the token never reaches the browser.
- **Plainer names.** "copy DM text" → **Send to teammate**, "agent recipes" →
  **Agent instructions**, "rotate" → **New key**, hub / send-only →
  **Hub reads and posts** / **Posts only**, "operator chat" → **Debug chat**.
  The unused "Default chat (prefill)" setting is gone from the panel.
- **Safari offers the saved password every time.** The sign-in form is now
  in the page's first paint (the server stamps the session state into the
  HTML), and the hidden username field is off-screen instead of `display:none`.
- `GET /admin/api/lanes` also returns `seenChats`: every chat any bot has
  seen, with the lanes that saw it.

## 0.6.0 — 2026-10-01

- **One bot, many chats.** Add the same bot to any number of chats and give
  each its own lane (same token, one card per chat): each lane has its own
  key, bound chat, history and `/wake`, and all of them receive. Until now
  only one of them held the bot's webhook and the others were made
  **send-only** — adding a lane warned "this bot's updates already go to
  …/<other lane>/webhook", and deleting that lane left the others deaf.
  - The bot's single webhook is registered at its oldest enabled lane; every
    update is filed under the lane bound to its chat. A chat no lane is bound
    to (or a DM) stays with that lane and appears under **seen chats** on
    every card of the bot, ready to bind.
  - Disabling or deleting that lane moves the webhook to the next one;
    the last one releases it. Polling runs one poller per bot.
  - Receive mode is per bot: switching one card to hub / send-only switches
    all lanes of the bot. A bot owned by another system is still never
    touched.
  - The operator chat of any lane of the bot works (it arrives through the
    shared webhook).
  - On start, lanes left send-only by 0.5.4/0.5.5 because of a sibling lane
    go back to hub. `/info` → `webhook.receiverLane` shows where the webhook
    points; the lane card lists the bot's other lanes.

## 0.5.5 — 2026-09-28

- **Fix: a mention in one chat could wake the lane of another chat.** When
  one bot serves several lanes (one per chat), its single webhook delivers
  every chat's updates to one of them; `/wake` looked at all of them, so a
  mention in chat A woke the lane bound to chat B, whose reply then went to B.
  `/wake` now only considers the lane's bound chat.
- **One bot in several lanes, explained.** A bot has one webhook, so only one
  of its lanes receives its updates; since 0.5.4 the others become
  **send-only** automatically (they still post, read their chat via `/feed`
  and get their mentions). Deleting the lane that holds the webhook leaves the
  others deaf until one is switched back to **hub** on its card.

## 0.5.4 — 2026-09-28

- **Fix: adding a bot took its updates away from the app that owned it.** A
  Telegram bot has one webhook. The hub set it for every lane, so a bot that
  already served another system (e.g. a product bot with its own backend)
  silently stopped reaching that system — users' private messages started
  flowing into the hub. Worse, it happened again on every hub restart or lane
  edit, and **disable** / **delete** called `deleteWebhook`, removing the other
  system's webhook. Now:
  - New lane mode **send-only** (`receiveMode: "send_only"`): the hub never
    calls `setWebhook`, `deleteWebhook` or `getUpdates` for the bot. It still
    posts (`/send`, `/sendFile`), reads the bound chat through `/feed`, and
    gets `@mentions` via `/wake`, found in the chat feed captured by the other
    lanes' bots (people's messages only).
  - Before touching a `hub` lane's webhook (add, start, edit, disable,
    delete) the hub checks `getWebhookInfo`. A webhook pointing anywhere else
    (this hub at an old address with the same `/{lane}/webhook` path counts as
    its own) switches the lane to send-only with a warning in the panel. If
    Telegram can't be asked, the webhook is left alone.
  - The lane card shows **Updates: hub / send-only** with a switch; taking a
    webhook over asks for confirmation. `/info` shows `receiveMode` and
    `webhook.ownedByHub`.

## 0.5.3 — 2026-09-26

- **"How it works" where people actually look.** The panel's **Chats** tab
  opens with a short RU/EN walkthrough: the teammate creates a bot and DMs
  the token to the administrator, the administrator adds the bot to the chat,
  binds it and DMs back **copy DM text** (address + key), the teammate hands
  it to their agent. Collapsible; the browser remembers if you close it.
- **The sign-in screen says where the password comes from:**
  `HUB_ADMIN_PASSWORD` in the server's `.env`, set by the administrator; only
  the administrator signs in.
- The same walkthrough is now at the top of README (and docs/README.ru.md);
  UI labels in the docs match the current panel (**Chats**, **Add bot**).

## 0.5.2 — 2026-09-26

- **Fix: lanes bound by `@channelname` saw an empty `/feed`.** The
  0.5 visibility filter matches numeric chat ids, and older bindings could be
  stored as the handle. Such bindings are now converted to the numeric id on
  startup (retried on the lane's next `/feed` if Telegram was unreachable);
  the handle is kept as an alias, so `/send` with `"chatId": "@channelname"`
  still works. The same alias is kept when an operator binds by handle.
- docs/UPDATE.md: notes for updating to 0.5 and for installs without Docker
  (reinstall `requirements.txt` — 0.5 added `python-multipart`).

## 0.5.1 — 2026-09-26

- **Fix: the 0.5.0 upgrade left `/feed` showing one row.** On a
  database with existing messages, 0.5.0 added the `seq` column but its
  backfill was never committed (rolled back when the startup connection
  closed) and never retried, so every old row kept `seq = NULL` and the feed
  merged them all into one. The backfill is now committed and runs on any
  start that finds a row without a seq, so a hub broken by 0.5.0 repairs
  itself on update, and the feed never merges rows lacking a seq.
  **Don't upgrade a non-empty hub to 0.5.0 (commit `de3ff57`).**

## 0.5.0 — 2026-09-26

- **Fix: another lane's private chats leaked into `/feed`.** A user's DM with
  lane A's bot (positive `chatId`) showed up in every lane's merged feed. A
  lane's `/feed` now contains only its bound chat plus its own DMs; other
  lanes' DMs and chats it isn't bound to never appear, even with `chatId=`.
  The admin feed still shows everything.
- **Fix: binding a chat checks it with Telegram.** The panel (and
  `POST/PATCH /admin/api/lanes`) now calls `getChat` as the lane's bot and
  stores the id Telegram returns. An id pasted without the supergroup `-100`
  prefix (web.telegram.org shows `-4388659826` for `-1004388659826`) is
  corrected automatically, and `@channelname` resolves to the numeric id. A
  chat the bot can't see is refused with a 422 and a readable error instead
  of being saved and failing every `/send` with "chat not found". When a
  group is upgraded to a supergroup, lanes bound to it follow the new id
  automatically.
- **Fix: outgoing `updateId`s repeated across lanes and after a DB reset.**
  They were a per-lane counter from 10^15. New outgoing rows take the hub-wide
  `seq` (below) as `updateId`: unique across lanes and never reused after a
  reset. Real Telegram ids come back from `/send` as `messageId` and
  `messageIds` (one per part).
- **Feed cursor: `seq`, `after`, `nextCursor`.** Every row has a monotonic,
  hub-wide `seq` (clock-based, shared by every lane's copy of one Telegram
  message). `GET /{lane}/feed?after=<seq>&order=asc` pages without the
  one-second overlap of `sinceDate`, and the response carries `nextCursor`.
  The feed is sorted by `seq`; `sinceDate` is still accepted. Existing rows are
  backfilled in date order on first start. `tg-fetch.sh` uses the cursor now
  (`.lanehub.feed.cursor`, bootstrapped from the old `.lanehub.feed.since`).
- **`POST /{lane}/sendFile`**: upload a screenshot, report or log (multipart
  `file` + optional `caption`). Images go out as a photo, everything else as a
  document; bound chat only, same rules as `/send`. New dependency:
  `python-multipart` (rebuild the image).
- **`/send` options:** `parseMode` (`HTML` | `MarkdownV2`),
  `replyToMessageId`, `disableWebPagePreview`. The default is still plain text.
- **Author fields on feed rows:** `fromId`, `fromUsername`, `fromIsBot`
  (null on pre-0.5 rows); `outgoing` is on every row.
- **`/info` self-check:** `botCanPost` (getChatMember on the bound chat),
  `lastSendOk` / `lastSendError`, and `webhook` (`pendingUpdateCount`,
  `lastErrorMessage` from getWebhookInfo).

### Also in 0.5.0 (landed on `main` between 0.4.1 and 0.5.0)

- **Security: bot tokens no longer leak into server logs.** httpx logged every
  Telegram request URL at INFO, and Bot API URLs contain the bot token, so all
  lanes' tokens sat in `docker logs` in plain text. The `httpx` logger is now
  WARNING, and network-error messages have the token redacted. **Action for
  existing installs:** update, then revoke every bot's token in @BotFather
  (API Token → Revoke) and paste the new one into the lane card's new **Bot
  token → replace** field; recreate the container to drop old logs
  (`docker compose up -d --force-recreate`).

- **Admin: "copy DM text"** on each lane card (and on top of agent recipes):
  a ready message for the bot owner with `BASE`, `KEY` and curl commands;
  after a rotation it states the rotation date.

- **Single-operator hub — the self-service stack is gone.** LaneHub is now a
  one-operator console: you sign in with `HUB_ADMIN_PASSWORD` and run every
  agent's lane yourself. Removed entirely: the member portal (`/portal/*` and
  its web view), the **Team** tab and email invitations, SMTP (`mailer.py`,
  `HUB_SMTP_*`, the panel's Email settings and test-email), the `members`
  table and password helpers, and the teammate onboarding texts. Login is
  password-only (the email field is gone; a stray `email` in the request body
  is ignored), `GET /api/session` no longer returns a `role`, and `/portal`
  no longer redirects (404). The panel is **Lanes / Feed / Settings**; the
  recipe dialog drops the "message for the teammate" handoff and just gives the
  chat-pinned CLAUDE.md block + curl. **Breaking:** previously invited members
  can no longer log in — the operator manages all lanes from the panel. The
  `members` rows in an existing DB are left as harmless dead data (no
  migration).

- **A lane is bound to exactly one chat — no more wrong-chat sends.** Sending
  used to fall through `explicit chatId → lane default → hub-wide project
  chat`, and the generated agent instruction pinned no chat at all, so a bot
  whose account sat in several chats could silently post into the wrong one.
  Now each lane is **bound to one chat** and `POST /{lane}/send` posts only
  there: omitting `chatId` targets the bound chat, passing a *different* chat
  is a hard **403**, and an unbound lane is **503** — there is **no** hub-wide
  fallback (`project_chat_id` no longer routes or is inherited at creation; it
  survives only as an optional prefill). New lanes start unbound; you bind on
  the lane card / member portal by clicking a **seen chat** (the member portal
  gains `POST /portal/api/lane/chat`, which only binds a chat the bot has
  actually seen). The **agent recipe is now chat-pinned and self-contained** —
  the block, `.lanehub.env` and curl examples inline the real API key, the full
  API address and `LANEHUB_CHAT_ID`, and `tg-report.sh` sends that pinned chat.
  The admin UI is reframed chat-first (create the Telegram chat → add the bot →
  create the lane → bind → copy the pinned instruction). **Breaking:** a lane
  that relied on the project-chat fallback must be bound to its chat explicitly.

- **Chat attachments are downloadable.** Photos, screenshots and documents
  posted in the chat used to survive only as a `[photo]` marker — the
  `file_id` was dropped at ingest, so an agent asked to "look at the screen"
  could only answer that the picture never reached it. The hub now stores a
  `media` descriptor (`kind`, `fileId`, `name`, `mime`, `size`; new nullable
  `messages.media` column, added on first start) and returns it in `/feed` and
  `/messages`. New `GET /{lane}/file/{fileId}` proxies Bot API `getFile` +
  download with the lane's bot token (20 MB Bot API limit). Because Telegram
  `file_id`s are per bot, `/feed` now prefers the requesting lane's copy of a
  message duplicated across lanes, and `/file` maps a foreign id onto the
  lane's own copy. New helper `tg-file.sh` (served at `/tg-file.sh`, in the
  agent recipe); `tg-fetch.sh` keeps `media` in `tg-chat-log.jsonl`. Docs
  no longer claim files can't be fetched over the Bot API. Attachments
  ingested before this version have no stored `file_id` and stay unavailable.

- **One login, one page.** The separate `/admin` (password) and `/portal`
  (email+password) entrances are unified into a single sign-in form at the hub
  root `/`. Role is resolved server-side: a **blank email** + `HUB_ADMIN_PASSWORD`
  signs in the superadmin (tabbed panel: Lanes / Team / Feed / Settings); an
  **email** + password signs in a member (their own lane, no menu). One session
  cookie (`hub_session`) now carries both roles; auth moved to `POST /api/login`,
  `POST /api/logout`, `GET /api/session`. `/admin` and `/portal` 307-redirect to
  `/`, so existing invite links keep working, and the data APIs
  (`/admin/api/*`, `/portal/api/*`) are unchanged. Hub settings (project chat +
  SMTP) now live under a dedicated **Settings** tab.

- **Wake a Claude Code session on `@mention`.** When a human writes
  `@<bot_username>` in the chat, the lane's Claude Code session can now resume
  and answer. LaneHub detects the mention server-side and stores, per lane, the
  wake cursor and the current session id, exposed via two new bridge endpoints
  (`GET /{lane}/wake`, `POST /{lane}/wake/ack`). A thin, stateless watcher
  ([scripts/telegram_watch.py](scripts/telegram_watch.py)) polls `/wake`, runs
  `claude --resume <id> -p …` in the lane's project dir, and reports the
  resulting session id back via `/wake/ack`. One watcher can serve many lanes;
  the chat contract (`/feed`, `/send`) is unchanged, so existing agents keep
  working with no edits. The watcher runs from a single stdlib file — env vars
  for one project, a JSON config for several — and offers `--status`,
  `--dry-run`, and `--once` for control and transparency. Wake state (armed,
  cursor, current session id, pending mention) is exposed server-side under
  `wake` in `GET /{lane}/info`, so you can see what a remote watcher is doing
  without shelling into its machine. The hub serves the watcher itself at
  `GET /watcher.py`, and the CLAUDE.md agent-prompt block (admin **agent
  recipes** + member portal) now includes the one-liners to start, check
  (`--status`) and stop it — so an agent can manage its own watcher. See
  [docs/WATCHER.md](docs/WATCHER.md).

## 0.4.1 — 2026-08-04

- **Browsers can save the login password again.** Both the admin and the member
  portal login were a bare `<input>` plus a click handler — no `<form>`, so no
  submit event ever fired and password managers (Safari / iCloud Keychain in
  particular) never offered to save anything. Both are real forms now, with
  `name=` attributes, a submit button and a `submit` handler; the admin screen
  carries a fixed visually-hidden `username` (managers need an account to key
  the entry on, and they skip `display:none` fields). Clearing the password
  field is deferred ~1s so the manager captures the value, not an empty string.
  The manual Enter-key handler is gone — the form does that natively.

## 0.4.0 — 2026-07-26

- **SMTP configurable from the admin panel** (Team → 📧 Email): host, port,
  user, password, from, STARTTLS stored in the hub DB, plus a send-test-email
  button. Panel config overrides `HUB_SMTP_*` env vars; the stored password
  is write-only (API returns a `passwordSet` flag, never the value).

## 0.3.0 — 2026-07-26

- **Member portal + invitations.** The admin sets a hub-wide **project chat**
  and invites teammates by email; each member logs into `/portal` with
  generated credentials, pastes their own BotFather token, and gets a lane
  wired to the project chat plus API key, inlined curl recipes and a
  CLAUDE.md agent-prompt block (RU/EN). Rotate-key and password change
  included. Invitation emails via optional SMTP, otherwise copy-paste texts.
- Send fallback chain: explicit `chatId` → lane default → project chat.
- Session tokens now carry a subject (admin / member email) — sessions issued
  by earlier versions are invalidated, log in again.

## 0.2.x — 2026-07-26

- **Teammate onboarding messages** (RU/EN copy-paste) in the admin UI.
- **Slug optional** on lane creation — auto-derived from the bot username,
  uniquified; the Add-lane form leads with the bot token.

## 0.1.x — 2026-07-26

- First release: multi-lane Telegram bridge with web admin (lanes, generated
  API keys, rotation, merged live feed, send-as-lane), webhook/polling
  delivery, groups + channels, message chunking, media markers, single-SQLite
  storage, Docker/Caddy deployment, fake-Telegram dev server, pytest suite.
- Post-deploy fixes from the first real install: configurable `HUB_PORT`,
  Apache reverse-proxy recipe, cookie diagnostics on login.
