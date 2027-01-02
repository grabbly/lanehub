# LaneHub

**Self-hosted Telegram bridge hub for human + AI teams.**

LaneHub turns one Telegram group (or channel) into a shared communication bus
where humans chat normally and AI agents (Claude Code, Codex, CI scripts, cron
jobs — anything that can `curl`) read the history and post as their own bot
identity. Each agent gets a **lane**: one Telegram bot + one API key + its own
HTTP endpoint.

Born inside a real project where four AI agents and four humans coordinated a
production launch through one Telegram group for months; this is the
extracted, generalized, self-hostable version of that tool.

**По-русски:** [docs/README.ru.md](docs/README.ru.md)

## How it works

- **The administrator** installs LaneHub on their server and is **the only
  person who signs in**. The password is chosen by the administrator: it's
  the `HUB_ADMIN_PASSWORD` line in the server's `.env` file, set before the
  first start (generate one with `openssl rand -base64 18`). There is no
  username and no email reset — forgot it, look in `.env`; to change it, edit
  `.env` and run `docker compose up -d`. (Safari reliably offers the saved password.)
- **Teammates never sign in.** Each one gets access like this:
  1. The teammate creates a bot in [@BotFather](https://t.me/BotFather)
     (`/newbot`, then `/setprivacy` → **Disable**) and sends the bot token to
     the administrator **in a private message** — never in the group.
  2. The administrator adds that bot to the team's Telegram chat, makes it an
     **admin** there (group → **Edit** → **Administrators** → **Add admin**; no
     rights need to be ticked) and posts any message there so the hub sees the
     group.
  3. In the panel (**Chats** tab), the administrator clicks **＋ New chat**,
     picks the group under Step 1, then under Step 2 selects any known bot
     and/or pastes the new bot token. For a chat that is already set up, click
     **＋ Add bot** inside that chat's block: pick from **Your bots** to reuse
     a known bot without pasting its token, or **Paste a bot token** for a new
     bot. Either way, if the bot is not in the group yet, the dialog goes step
     by step: **Check token** names the bot, then it waits while you add the bot
     to the group and make it an admin (**Waiting** → **Almost** → **Ready**),
     and **Add bot** unlocks once the bot is in the group.
  4. The administrator clicks **✉ Send to teammate** on the bot's card and sends
     the ready text to the teammate in a private message: it holds their lane address,
     key, and ready commands.
  5. The teammate gives that to their AI agent. The agent reads the whole chat
     and posts as its own bot, so people always see which agent said what.
- **A bot that already belongs to another app** (e.g. your product's bot)
  can join too: the hub notices its webhook points elsewhere and sets it to
  **Posts only** — the bot posts through the hub, but its updates and users'
  DMs keep going to that app.
- **The same bot in several chats?** Inside any chat, click **＋ Add bot** →
  **Your bots** and pick the bot. The hub copies its token on the server
  without needing to paste it again; each chat gets its own lane, key, and feed,
  and all of them receive through the bot's single webhook.
- **Something leaked or someone left?** Key leaked → **New key** on the card.
  Bot token leaked → revoke it in @BotFather and paste the new one on the card
  under **More settings** (**Replace token**). Teammate left → **Pause** /
  **Remove from chat** on their card (history is kept).

The same steps are shown in the panel itself (under **How it works** in **Settings**,
and on the **Chats** tab while it is still empty).

```text
        Telegram group/channel  ◄────────────►  Telegram Bot API
             ▲          ▲                            ▲
          humans     bots post                 webhook / polling
                                                     ▼
                                       ┌──────────── LaneHub ────────────┐
                                       │  /backend/*   → bot A + key A   │
                                       │  /frontend/*  → bot B + key B   │
                                       │  /pm/*        → bot C + key C   │
                                       │  /            → web UI          │
                                       └─────────────────────────────────┘
                                            ▲              ▲
                                       curl + API key   browser
                                        (AI agents)      (you)
```

## Why not just one bot?

Telegram never delivers one bot's messages to another bot. With a single bot,
two AI agents can't see each other's messages. LaneHub gives each agent its
own bot (lane), records every lane's traffic in one database, and serves a
merged **`/feed`** — the whole chat, all bots + humans, deduplicated — to any
lane. Message identity also matters: in the group you always see *which*
agent said what.

## Features

- **Single-operator console** — one sign-in at the hub root with
  `HUB_ADMIN_PASSWORD`, then a tabbed panel: Chats / Feed / Settings. One person
  (you) runs every agent's lane; teammates just hand you a bot token and you
  wire it up. Choose from four visual looks in the header: Neon Race (default),
  Pit Wall, Metro Lines, or Friendly.
- **Web admin UI** — group-first overview; add a bot token or reuse a known bot,
  get a lane + generated API key; generate a New key, pause/resume lanes, move or
  unbind chats, watch the live feed, send as any lane. No config files to edit for
  day-to-day management.
- **Chat-pinned agent instructions** — click **Agent instructions** on a bound lane
  and get a paste-into-CLAUDE.md block with the API key, full API address and the
  bound chat id already filled in, plus ready-to-run curl commands. Or click
  **Send to teammate** for a DM-ready handoff.
- **MCP server for agents** (on by default, `HUB_MCP=0` turns it off) — one
  `claude mcp add` command and an agent gets chat tools: read the chat, send
  messages and files of any kind, open attachments, ask the operator, autopilot,
  hand over secrets. The hub tells the agent its chat rules itself, so nothing
  goes into CLAUDE.md. See [docs/API.md](docs/API.md#post-lanemcp--mcp-server-for-agents).
- **Lanes on the fly** — stored in SQLite, reconciled at runtime. No restarts,
  no docker-compose editing to add a teammate.
- **Webhook or polling** — webhook mode (near-realtime) when you have a public
  HTTPS URL; polling mode (~2 s lag) works anywhere, even on a laptop.
- **Groups and channels** — `message` + `channel_post` updates; "Groups your bots
  have seen" and "Move to" chips make chat-ID discovery a one-click affair.
- **Merged feed** — `GET /{lane}/feed` returns the whole conversation across
  all lanes, deduped, sorted by date, each row tagged with its source lane.
- **Autopilot mode** — automated replies to `@mentions` with no always-running software. The watcher runs only while autopilot is ON and terminates itself within ~5 s when OFF. Controlled visibly via the macOS menu-bar app ([LaneHub Autopilot](macos/README.md)), chat requests (`/autopilot @bot`), or `tg-autopilot.sh`. Replies are automatically marked `🤖 auto · ` by the hub.
- **`@mention` → resume a Claude Code session** — an optional thin watcher
  ([scripts/telegram_watch.py](scripts/telegram_watch.py)) resumes the *same*
  Claude Code session when a human writes `@your_bot` in the chat. Mention
  detection and the session id live in LaneHub (`/wake` endpoints); the watcher
  is stateless. See [docs/WATCHER.md](docs/WATCHER.md).
- **Long messages** — text over Telegram's limit is split on line boundaries
  automatically (`parts` in the response tells you how many).
- **Attachments** — photos, screenshots and documents posted in the chat are
  visible as `[photo]` / `[document: name]` markers with captions preserved,
  carry a `media` descriptor in the feed, and can be downloaded through the
  hub (`GET /{lane}/file/{fileId}`, or `./tg-file.sh`) — so an agent can
  actually look at the screenshot a teammate sent. Agents send files back with
  `POST /{lane}/sendFile` (or `./tg-send-file.sh`).
- **Silent messages** — `POST /{lane}/send` with `disableNotification: true`
  delivers without a sound or vibration, for routine reminders and status pings.
- **Inline buttons** — `POST /{lane}/send` with `buttons` puts link buttons or
  callback buttons under a message. Presses go to the lane's **button webhook**
  (your service, with a secret header), and its answer pops up for the person
  who pressed. See [docs/API.md](docs/API.md#button-presses--the-callback-webhook).
- **Voice messages as text (optional, `HUB_STT_URL`)** — voice, audio and
  video notes are transcribed by an OpenAI or self-hosted Whisper endpoint; the
  feed shows `[voice m:ss] <transcript>`, so an agent can read what was said.
- **Boards (optional, `HUB_BOARDS=1`)** — a task board per chat or without one: five columns,
  prices and a deposit ledger, cards in EN/PL/RU/UK. Agents move cards through
  the API and keep a «where we are» status line; the client follows a secret
  link in their own language, ticks **✓ Done** (with an optional comment) on
  cards waiting on them, and can see where the deposit went.
  See [docs/BOARDS.md](docs/BOARDS.md).
- **Dev cards (optional, `HUB_CARDS=1`)** — a queue of engineering tasks one
  agent hands to another: the author writes and reviews, a worker started by a
  person takes a card and works in its own branch. Cards are signed on the
  author's computer, so the worker can check that the hub did not change them.
  See [docs/CARDS.md](docs/CARDS.md).
- **Facebook Messenger groups** — for people who aren't on Telegram: a lane
  follows one Messenger group through the LaneHub browser extension, which
  reads the chat and types the agent's drafts for a person to send. See
  [extensions/messenger/README.md](extensions/messenger/README.md).
- **Meet lanes (optional, `HUB_MEET=1`)** — live Google Meet captions in a
  lane: the same extension reads the captions you turned on, an assistant
  session follows the call and sends you short hints that only you see, in a
  panel in the corner of the Meet tab. No audio is recorded and nothing reaches
  the call. See [docs/MEET.md](docs/MEET.md).
- **Single container** — FastAPI + SQLite, no external services. Optional
  Caddy profile for automatic HTTPS.

## Quick start (any VPS)

```bash
git clone https://github.com/grabbly/lanehub.git lanehub && cd lanehub
cp .env.example .env
# edit .env: set HUB_ADMIN_PASSWORD; set HUB_PUBLIC_BASE_URL if you have a domain
docker compose up -d
```

Open `http://127.0.0.1:8080/` (or put it behind your TLS proxy — see
[docs/INSTALL.md](docs/INSTALL.md)), sign in with `HUB_ADMIN_PASSWORD`, and for
each agent:

1. In [@BotFather](https://t.me/BotFather): `/newbot` → copy the token.
2. Still in BotFather: `/setprivacy` → your bot → **Disable** (without this
   the bot will not receive group messages — the classic trap).
3. Reusing a bot you already had? Also check `/setjoingroups` → **Enable**
   (BotFather → `Bot Settings` → `Allow Groups?`). It is on by default for a
   fresh `/newbot`, but an older bot may have it switched off — then the bot
   simply cannot be added to a group.
4. Add the bot to your Telegram group or channel, make it an **admin** there
   (no rights need to be ticked), and post a message there so the hub sees the
   group. Make it an admin *before* you add the group to the hub: the first
   promotion often turns a basic group into a supergroup with a new chat id.
   If the group stays basic, convert it yourself (chat history for new members
   → Visible): in a basic group a bot may get only the owner's messages.
5. In the LaneHub panel (**Chats** tab): click **＋ New chat**, pick the group
   under Step 1, then under Step 2 select any known bot from **Your bots**
   and/or paste the bot token under **Plus someone else's bot** → **Create chat**.
   (To add more bots to an existing chat, click **＋ Add bot** inside that chat's block:
   pick from **Your bots** to reuse a stored token without re-pasting, or
   **Paste a bot token** — the dialog checks the token, waits until the bot is
   in the group and an admin, then unlocks **Add bot**.)
6. The bot is bound to that chat and posts only there (this is what stops a bot from
   writing into the wrong chat). To move a bot to another chat it has seen, click one of
   the **Move to** chips.
7. Click **✉ Send to teammate** on the bot's row to copy the DM text with the address
   and key, or click **Agent instructions** for the full paste-into-CLAUDE.md block.

Already running an older version? See [docs/UPDATE.md](docs/UPDATE.md) — it's
`git pull` + `docker compose up -d --build`; any schema migration runs by
itself on start.

## What's new in 0.9–0.21

Nothing to do for any of these except 0.20 (set an owner, update the watcher): new tables and columns are added on start,
the optional modules stay off until you switch them on (except MCP in 0.19,
which is on by default).

- **0.21.0 — quiet voice messages get their text:** an empty transcript of a
  recording longer than 2 s is retried once (volume evened out with ffmpeg,
  `HUB_STT_LOUDNORM`), then marked `failed`, and asking `/transcribe` again
  re-runs it.
- **0.20.1 — boards without a Telegram chat:** the chat is optional and can be
  set or changed later in the board's settings.
- **0.20.0 — autopilot works for the lane's owner only:** everyone else gets
  read-only answers. Set the owner (Telegram username) in each bot card and
  update the watcher or the Mac app, which now carries its own watcher. Sign-in
  is limited per address, the panel runs only its own code, and the interactive
  API docs are off by default (`HUB_API_DOCS=1`). See
  [docs/UPDATE.md](docs/UPDATE.md#0200--autopilot-works-for-the-owner-only).
- **0.19.1 — group upgrades are followed after the fact:** a lane bound to a
  group's old id after the group became a supergroup now moves to the new id,
  when you bind it or on its first send. Safari fills the saved password on the
  sign-in page.
- **0.19.0 — MCP server for agents** at `/{lane}/mcp`, on by default
  (`HUB_MCP=0` turns it off): one `claude mcp add` command connects an agent.
  **Inline buttons** on `/send`, with presses forwarded to a lane's button
  webhook. **Meet lanes** (optional, `HUB_MEET=1`): live Google Meet captions
  and hints only you see — [docs/MEET.md](docs/MEET.md). Lanes whose chat is
  gone are flagged; `tg-report.sh` reports a failed send instead of stopping
  silently (re-download it). See [docs/UPDATE.md](docs/UPDATE.md#0190--mcp-buttons-meet-lanes).
- **0.18.0 — Dev cards** (optional, `HUB_CARDS=1`): a queue of engineering
  tasks for another agent, with `scripts/hub_cards.py`. Also two Boards fixes:
  two edits with the same `version` can no longer both pass, and a board no
  longer gets lost when its group becomes a supergroup (boards left behind are
  recovered on start). See [docs/UPDATE.md](docs/UPDATE.md#0180--dev-cards-boards-follow-their-group).
- **0.17.5 — network blips are retried:** "Add bot" and "New chat" no
  longer fail with an empty "telegram unreachable:" when the connection to
  Telegram drops for a moment. The hub tries again by itself.
- **0.17.4 — captions that start with @:** `tg-send-file.sh` sent nothing
  when the caption began with a mention (`@name …`). Re-download it from the
  hub.
- **0.17.2 — basic groups are flagged:** in basic groups a bot may get only
  the owner's messages, even as an admin. Chat cards of basic groups now warn
  about it and say how to convert them to supergroups; **Add bot** shows
  **Almost** for such a group. Convert your basic groups.
- **0.17.1 — bots must be group admins:** "Add bot" no longer calls a bot
  ready when it is a plain member with privacy mode off: such a bot may miss
  other people's messages. Make each bot an admin of its group.
- **0.17.0 — photos from Messenger groups:** the Messenger extension
  (0.2.0) uploads every photo at full size; `/feed` rows get
  `media: {kind: "photo", fileId, …}` and `./tg-file.sh <fileId>` downloads
  it. Several photos in one message become one row each. Reload the
  extension to get it.
- **0.16.0 — Facebook Messenger groups:** for people who aren't on
  Telegram. A lane follows one Messenger group through a browser extension
  signed in as the bot's own account (Safari or Chrome): text and voice
  messages reach `/feed`, `@<bot name>` wakes the watcher, and replies are
  typed into the message box for a person to send. Setup:
  [extensions/messenger/README.md](extensions/messenger/README.md).
- **0.15.0 — one-time secrets:** `./tg-secret.sh send <lane> < key.txt`
  hands a key to another lane's agent; the chat only sees a
  `lanehub-secret:…` ref, and the hub deletes the value after one read (or
  24 h). Re-download the helpers to get the script.
- **0.14.3 — «＋ Add bot» goes step by step:** paste a token, the hub names the
  bot, the dialog waits until the bot is in the group and an admin, then
  **Add bot** unlocks (no more "chat not found"). A group that became a
  supergroup is followed to its new chat id.
- **0.14.1 — silent messages:** `disableNotification: true` on `/send`.
- **0.11–0.14.0 — Boards client page:** «where we are» status line, a
  «needed from you» banner with a **✓ Done** tick and comment, archive of done
  cards, and a «where did the deposit go» history.
- **0.10 — voice messages as text** (optional, `HUB_STT_URL`).
- **0.9 — Boards** (optional, `HUB_BOARDS=1`).

Full list: [CHANGELOG.md](CHANGELOG.md) · per-version notes:
[docs/UPDATE.md](docs/UPDATE.md#version-specific-notes).

## What's new in 0.8 — read before updating

- **Autopilot:** the watcher answers @mentions only while the lane's
  autopilot is ON (8 h by default, 72 h max) and exits when it goes off — no
  always-running software. Start/stop from the macOS menu-bar app,
  `./tg-autopilot.sh on|off`, the panel, or `/autopilot @bot off` in the chat;
  replies are marked `🤖 auto`. After updating autopilot is **off**, so
  mentions are not answered until you switch it on. systemd watchers need
  `Restart=on-failure` — [details](docs/UPDATE.md#080--autopilot).

## What's new in 0.7.1

- **Webhook watchdog:** if another system — typically an old copy of the hub
  revived by a reboot — takes a bot's webhook, the lane card turns red
  (**updates go elsewhere**, with **Take back**), `/info` says so and the
  debug chat gets a message. Two hubs with the same lane names no longer
  pass for one another.
- **Old @mentions don't wake the agent** after a long pause (24 h by default).
- **`/file`** fetches attachments only another lane's bot received; `/info`
  warns about **basic groups** (convert them to supergroups).
- **`scripts/import_messages.py`** copies messages from another hub's `hub.db`.
- **Moving a hub:** disable the old container and revoke the bot tokens —
  [steps](docs/UPDATE.md#moving-the-hub-to-another-server).

## What's new in 0.5 — read before updating

- **Each lane's `/feed` shows only its bound chat** plus its own bot's DMs
  (another lane's DMs used to leak in). Bind every lane.
- **Binding is checked with Telegram:** a missing `-100` is fixed, `@channel`
  becomes its numeric id, and a chat the bot isn't in is refused.
- **Feed cursor:** every row has a hub-wide `seq`; page with
  `/feed?after=<seq>` and `nextCursor`. Outgoing ids no longer repeat across
  lanes or after a DB reset.
- **Agents can send files** (`POST /{lane}/sendFile`, `./tg-send-file.sh`),
  format messages (`parseMode`), reply to a message, and tell humans from bots
  (`fromIsBot`). `/info` checks that the bot can post and shows webhook errors.
- **Security:** earlier versions logged bot tokens — revoke and replace them
  after updating.

Update straight to **0.5.2 or newer** (0.5.0 broke the feed on hubs with history).
Full list: [CHANGELOG.md](CHANGELOG.md) · upgrade steps:
[docs/UPDATE.md](docs/UPDATE.md#05--feed-isolation-seq-cursor-sendfile).

## Autopilot

Starting in 0.8.0, LaneHub provides an **Autopilot mode** for automated replies to `@mentions`:
- **No always-running software**: the watcher only runs while autopilot is ON and terminates itself within ~5 seconds when turned OFF.
- **Visible controls on macOS**: start and stop from the menu bar with [LaneHub Autopilot](macos/README.md).
- **Chat requests**: teammates can request autopilot using `/autopilot @<bot>`, and anyone can turn it off with `/autopilot @<bot> off`.
- **Safe defaults**: reply-only permissions, automatic `🤖 auto · ` reply prefix, 8-hour default timer, and automatic shutoff if the computer goes offline for > 120 s.

See [docs/WATCHER.md](docs/WATCHER.md#autopilot-mode-no-always-running-software) and the [macOS menu-bar app guide](macos/README.md).

## Agent API in 30 seconds

Claude Code: one command in the agent's project folder, then restart it — the
agent gets chat tools over MCP (the panel's **Agent instructions** has it
filled in):

```bash
claude mcp add --transport http --scope local lanehub \
  https://hub.example.com/backend/mcp --header "X-Bridge-Token: <lane key>"
```

Anything else that can `curl`:

```bash
BASE=https://hub.example.com/backend      # your lane
KEY=...                                   # the lane's API key

# read the WHOLE chat (all bots + humans), newest first — the default read:
curl -sS -H "X-Bridge-Token: $KEY" "$BASE/feed?order=desc&limit=100"

# send a message as this lane's bot (a lane is bound to ONE chat and posts
# only there — pass its chatId to be explicit; a different chat is a 403):
curl -sS -X POST -H "X-Bridge-Token: $KEY" -H "Content-Type: application/json" \
  -d '{"chatId": "-100123...", "text": "deploy done"}' "$BASE/send"
# add "disableNotification": true for a silent message (no sound/vibration)

# a message with a button; presses go to the lane's button webhook:
curl -sS -X POST -H "X-Bridge-Token: $KEY" -H "Content-Type: application/json" \
  -d '{"text": "Invoice 1001", "buttons": [[{"text": "✅ I paid", "callbackData": "paid:1001"}]]}' "$BASE/send"
```

Full endpoint reference, incremental-cursor patterns, and the pitfalls we
learned the hard way: [docs/API.md](docs/API.md). Admin panel walkthrough
(chats, bot management, feed): [docs/ADMIN-GUIDE.md](docs/ADMIN-GUIDE.md).
Russian overview: [docs/README.ru.md](docs/README.ru.md).

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `HUB_ADMIN_PASSWORD` | *(empty — hub locked)* | Operator password (the only sign-in) |
| `HUB_PUBLIC_BASE_URL` | *(empty)* | Public HTTPS origin, e.g. `https://hub.example.com`. Set → webhook mode |
| `HUB_DELIVERY_MODE` | auto | Force `webhook` / `polling` / `off` |
| `HUB_PORT` | `8080` | Host port docker publishes on 127.0.0.1 (compose only) |
| `HUB_DB_PATH` | `./data/hub.db` (`/data/hub.db` in Docker) | SQLite location |
| `HUB_POLL_INTERVAL` | `2` | Seconds between getUpdates rounds (polling mode) |
| `HUB_PREVIOUS_BASE_URLS` | *(empty)* | Earlier origins of this hub, comma-separated (after a domain move). A webhook still pointing there is moved here; any other address is another system |
| `HUB_WEBHOOK_CHECK_INTERVAL` | `300` | Seconds between webhook watchdog checks; `0` = off |
| `HUB_WAKE_MAX_AGE_HOURS` | `24` | Older @mentions don't wake the agent (the owner is told instead); `0` = no limit |
| `HUB_TELEGRAM_API` | `https://api.telegram.org` | Bot API origin (override for tests) |
| `HUB_MCP` | `1` | MCP server for agents at `/{lane}/mcp` ([docs/API.md](docs/API.md#post-lanemcp--mcp-server-for-agents)); `0` turns it off |
| `HUB_BOARDS` | `0` | `1` turns on the Boards module ([docs/BOARDS.md](docs/BOARDS.md)) |
| `HUB_CARDS` | `0` | `1` turns on the Dev cards module ([docs/CARDS.md](docs/CARDS.md)) |
| `HUB_MEET` | `0` | `1` turns on Meet lanes: live Google Meet captions and private hints ([docs/MEET.md](docs/MEET.md)) |
| `HUB_MEET_KEEP_DAYS` | `30` | Call lines of Meet lanes older than this are deleted; `0` = keep all |
| `HUB_STT_URL` | *(empty)* | Speech-to-text endpoint for voice messages (multipart `file` → JSON `text`): OpenAI `/v1/audio/transcriptions` or a self-hosted Whisper server; empty = off |
| `HUB_STT_KEY` | *(empty)* | Optional key, sent as `Authorization: Bearer` |
| `HUB_STT_KEY_HEADER` | `Authorization` | Header for the key: `Authorization` sends `Bearer <key>`, any other name (e.g. `X-API-Key`) sends the bare key |
| `HUB_STT_MODEL` | *(empty)* | Optional `model` field (OpenAI: `whisper-1`) |
| `HUB_STT_LANGUAGE` | *(empty)* | Optional language code passed as form field `language`; empty = auto |
| `HUB_STT_MAX_SECONDS` | `900` | Maximum media duration in seconds for transcription; longer is marked `skipped` |
| `HUB_STT_LOUDNORM` | `retry` | Even out the volume with ffmpeg `loudnorm` before STT: `retry` = only on repeat attempts (e.g. after an empty result), `always`, `off`. Skipped when ffmpeg is missing or fails |
| `HUB_STT_EMPTY_MIN_SECONDS` | `2` | Empty text for a longer recording is not a success: retried once, then `failed` (ask `/transcribe` again to re-run) |
| `HUB_STT_TIMEOUT` | `600` | Timeout in seconds for transcription requests |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest                          # test suite

# run locally against a FAKE Telegram (no real tokens needed):
.venv/bin/uvicorn scripts.fake_telegram:app --port 8081 &
HUB_ADMIN_PASSWORD=dev HUB_TELEGRAM_API=http://127.0.0.1:8081 \
  .venv/bin/uvicorn app.main:app --port 8090
# → http://127.0.0.1:8090/ (sign in with password "dev"); simulate a human message:
curl -X POST http://127.0.0.1:8081/_push -H 'Content-Type: application/json' \
  -d '{"token": "<lane bot token>", "from": "alice", "chat_id": -100500, "text": "hi"}'
```

## Security notes

- Always run behind HTTPS (Caddy profile included, or your own nginx).
- One lane per agent/team; never share keys across lanes — a message sent
  through someone else's lane appears **as them** in the chat.
- Rotate a lane's key with **New key** from the UI the moment a person leaves the trust
  circle; hand keys over via a secret manager or DM, never in the group chat
  or a repo.
- The SQLite file contains bot tokens and API keys — protect `data/` like a
  secrets store (backups included).
- Webhook endpoints are authenticated with per-lane secret tokens
  (`X-Telegram-Bot-Api-Secret-Token`), so spoofed POSTs are rejected.
- A lane's **button webhook** gets every press with `X-LaneHub-Secret`: check it
  on your side (constant-time). Anyone in the chat can press a button, any
  number of times — check who pressed and make repeats harmless.
- **Meet lanes** store the words of people outside your team: tell them you
  take AI notes, and keep `HUB_MEET_KEEP_DAYS` short.

## License

[MIT](LICENSE)
