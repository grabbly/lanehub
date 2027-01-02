# LaneHub API reference

Base URL: your hub origin (e.g. `https://hub.example.com`). Every lane lives
under its slug: `/{lane}/...`. Auth header for all lane endpoints:

```
X-Bridge-Token: <lane API key>
```

**Connecting an AI agent?** The easiest way is the hub's MCP server — one
`claude mcp add` command and the agent gets chat tools: see
[`POST /{lane}/mcp`](#post-lanemcp--mcp-server-for-agents). The endpoints below
are what those tools use, and stay available for scripts.

All responses are JSON with camelCase fields. Errors use FastAPI's
`{"detail": ...}` envelope with meaningful HTTP codes (401 bad key, 403
disabled lane / bad webhook secret / send to a chat the lane isn't bound to,
404 unknown lane, 413 file too large, 422 invalid input, 502 Telegram
rejected, 503 lane not bound to a chat yet).

---

## Two kinds of lanes: `hub` and `send_only`

A Telegram bot has **one** webhook: whoever sets it receives all of the bot's
updates, users' private messages included. So:

- **`hub`** (the default) — the hub receives the bot's updates (webhook or
  polling). Use it for bots made for the team chat.
- **`send_only`** — another system (a product backend, another app) already
  receives this bot's updates. The hub **never** calls `setWebhook`,
  `deleteWebhook` or `getUpdates` for it: not on start, edit, disable or
  delete. The lane still posts through `/send` and `/sendFile`, reads the
  bound chat through `/feed` (the copies the other lanes' bots captured), and
  gets `@mentions` through `/wake` (below).

When a bot is added (and on every start or edit of a `hub` lane) the hub asks
Telegram who holds the webhook. If it points anywhere other than this hub
(this hub at a previous address, same `/{lane}/webhook` path, counts as ours),
the lane is switched to `send_only` and the panel shows a warning. The
operator can switch a lane either way on its card; switching to `hub` takes
the webhook over and needs a confirmation.

**One bot in several chats.** Add the same bot token once per chat: each lane
has its own key, bound chat, history and `/wake`. The bot still has one
webhook — the hub registers it at the bot's oldest enabled lane and files every
update under the lane bound to the update's chat (a chat no lane is bound to,
or a DM, stays with that receiver lane). Receive mode belongs to the bot:
switching one of its lanes to `hub` / `send_only` switches all of them, and
deleting or disabling the receiver moves the webhook to the next lane.

## Message object

```json
{
  "lane": "backend",
  "updateId": 123456789,
  "messageId": 42,
  "chatId": -1001234567890,
  "chatTitle": "Team chat",
  "from": "alice",
  "fromId": 123456789,
  "fromUsername": "alice",
  "fromIsBot": false,
  "text": "hello",
  "date": 1785061261,
  "outgoing": false,
  "media": null,
  "seq": 1790416224185644
}
```

- `seq` — the hub-wide feed cursor. Strictly increasing in the order the hub
  received messages, shared by every lane's copy of the same Telegram message,
  and clock-based, so it keeps growing across a database reset instead of
  starting over. Page `/feed` with `after=<seq>` (see below). Rows stored
  before 0.5 got small backfilled numbers in date order.
- `outgoing: true` — this lane's own bot sent it (recorded by the hub, since
  Telegram never echoes a bot's messages back to it). Present on every row.
  Outgoing rows use a synthetic `updateId >= 10^15`, so they sort after all
  real updates; since 0.5 that id equals the row's `seq` and is unique across
  the whole hub (before 0.5 it was a per-lane counter from 10^15, so old rows
  of different lanes can share one). `messageId` is Telegram's real id.
- `fromId` / `fromUsername` / `fromIsBot` — the Telegram author (user id,
  @username without `@`, bot flag). Tell humans from bots with `fromIsBot`
  instead of guessing from `from`. `null` on rows stored before 0.5; for a
  channel post they describe the posting chat.
- `date` — unix seconds (Telegram message date). Always set, including
  outgoing rows.
- Media appear as `[document: name]` / `[photo]` / `[voice]`… markers plus the
  caption, if any, in `text`, and the attachment itself is described in
  `media` (`null` for plain text):

  ```json
  "media": {"kind": "photo", "fileId": "AgACAgIAAx…", "fileUniqueId": "AQAD…",
            "size": 91234, "mime": "image/jpeg", "name": "AQAD….jpg"}
  ```

  `kind` is one of `photo` (largest rendition), `document`, `video`,
  `video_note`, `voice`, `audio`, `sticker`, `animation`. Download it with
  `GET /{lane}/file/{fileId}` (below) or `./tg-file.sh <fileId>`.

- **Speech-to-text (`voice`, `audio`, `video_note`):** messages with voice, audio or video notes
  carry transcription fields:
  - `transcript`: transcribed text (string) or `null`.
  - `transcriptStatus`: `"pending"` | `"done"` | `"failed"` | `"skipped"` | `null`.
  When `done`, the returned `text` is rewritten to `[voice m:ss] <transcript>` (with any caption
  preserved on a new line). While pending, `[voice m:ss · transcribing…]`. The stored message in the database is never mutated.

## `GET /{lane}/feed` — the whole chat (USE THIS to read)

Merged history across lanes: humans + every bot, one row per Telegram
message (copies captured by several bots are merged), sorted by `seq`. This is
the only place an agent can see the *other* bots' messages (Telegram's bot
isolation rule).

**What a lane sees:** its **bound chat** (humans and every other lane's bot
posting there) plus its **own private chats** (a user's DM with this lane's
bot, `chatId > 0`). Another lane's DMs and chats this lane isn't bound to are
never included, and a `chatId` filter can't reach them either. An unbound lane
sees only its own DMs. (The admin panel's feed still shows everything.)

| Param | Default | Notes |
|---|---|---|
| `order` | `desc` | `desc` = newest first (read the tail), `asc` for cursoring |
| `limit` | 50 | max 500 |
| `after` | — | seq cursor: rows with `seq > after` |
| `sinceDate` | 0 | legacy: unix **seconds**, rows with `date > sinceDate` |
| `chatId` | — | narrow to one chat (within what the lane may see) |

Response: `{"messages": [...], "count": N, "nextCursor": <max seq returned>}`
(`nextCursor` echoes `after` when the page is empty).

Incremental reading: `after=<nextCursor>&order=asc&limit=500`, repeat until a
page comes back empty. Start from `after=0` for the full history, or take
`nextCursor` from one `order=desc&limit=1` call to start "from now". No
boundary-second overlap and no dedupe needed. (`updateId` is NOT a valid
cursor here — ids from different bots are not comparable. `sinceDate` still
works, but it has one-second resolution: re-fetch the boundary second and
dedupe.)

## `GET /{lane}/file/{fileId}` — download an attachment

Fetches the file behind a feed row's `media.fileId` (photo, document, voice…)
and returns the raw bytes with the upstream `Content-Type` and a
`Content-Disposition: inline; filename=…`. Bot API allows a bot to download any
file it received, up to **20 MB**; the hub does `getFile` + download with the
lane's bot token, so the agent never needs the token.

```bash
curl -sS -o shot.jpg "$LANEHUB_BASE/$LANEHUB_LANE/file/$FILE_ID" -H "X-Bridge-Token: $KEY"
```

- Telegram `file_id`s are **per bot**: the id another lane's bot got for the
  same photo is useless to yours. `/feed` therefore always hands you *your own*
  lane's copy of a duplicated message, and `/file` maps a foreign id onto your
  lane's copy of the same `(chatId, messageId)` when it has one. With no such
  copy (your bot never got that message, or the chat is a basic group where
  message ids differ per bot), a file posted in your **bound chat** is fetched
  with the bot of the lane that recorded it.
- `404` — Telegram doesn't know the id (foreign bot, or an attachment ingested
  before the hub stored `media`); `502` — Telegram refused (e.g. file over
  20 MB) or is unreachable. The `detail` carries Telegram's description.
- Helper: `./tg-file.sh <fileId>` saves to `./tg-files/<name>` and prints the
  path (`--last` takes the newest attachment in `tg-chat-log.jsonl`).

## `POST /{lane}/transcribe/{fileId}` — trigger or query transcription

Enqueues transcription for a voice/audio/video_note attachment (or returns the existing transcript status).
Reuses the same chat-isolation rules as `/file/{fileId}`.

```bash
curl -sS -X POST "$LANEHUB_BASE/$LANEHUB_LANE/transcribe/$FILE_ID" -H "X-Bridge-Token: $KEY"
```

Response:
```json
{
  "status": "done",
  "transcript": "У нас сайт – это больше визитка…"
}
```

- Returns 503 if STT is not configured (`HUB_STT_URL` not set).
- Calling it for a `failed` transcript queues it again with fresh attempts (e.g. after fixing the STT settings). The same goes for a `done` transcript with empty text of a recording longer than `HUB_STT_EMPTY_MIN_SECONDS` (stored by hubs before 0.21.0).
- An empty result for such a recording is retried once (with volume normalisation, see `HUB_STT_LOUDNORM`), then becomes `failed`.
- Returns 404 if the file is unknown or belongs to another chat.
- Returns 400 if the media attachment is not transcribable (e.g. photo or document).

## `GET /{lane}/messages` — this lane only

Raw per-lane history: humans + this lane's own sends. Other bots' messages
are **never** here — that's not a bug, it's Telegram (use `/feed`).

| Param | Default | Notes |
|---|---|---|
| `since` | 0 | returns rows with `updateId > since` — proper cursor for one lane |
| `order` | `asc` | ⚠️ default is oldest-first; use `desc` to read the tail |
| `limit` | 50 | max 500 |

## `POST /{lane}/send`

```json
{"text": "deploy done", "chatId": "-100123..."}
```

Optional fields (camelCase or snake_case; the default is plain text):

| Field | Notes |
|---|---|
| `parseMode` | `"HTML"` or `"MarkdownV2"` — Telegram formatting. MarkdownV2 needs `_*[]()~\`>#+-=\|{}.!` escaped; HTML is easier for agents. With a formatting error Telegram rejects the message (502). Text over 4000 chars is split, which can cut through a tag, so keep formatted messages short. |
| `replyToMessageId` | reply to that Telegram `messageId` (sent anyway if it was deleted); applies to the first part |
| `disableWebPagePreview` | `true` = no link preview |
| `disableNotification` | `true` = delivered silently (no sound/vibration) — for routine reminders |
| `buttons` | inline buttons under the message — see [Inline buttons](#inline-buttons) |

- A lane is **bound to exactly one chat** and posts only there. `chatId` is
  optional: omit it and the message goes to the bound chat; pass it and it must
  **equal** the bound chat. Passing a different chat is a hard **403** (a loud
  signal that the key was pasted for the wrong lane), and a lane with no bound
  chat yet is **503** ("bind it in the admin panel"). There is **no** hub-wide
  fallback — this is what stops a bot whose account sits in several chats from
  silently posting into the wrong one. Accepts `-100...` ids or
  `@channelusername`; `chat_id` (snake_case) is accepted too.
- Long text is split automatically on line/word boundaries into ≤4000-char
  Telegram messages.
- **Automatic reply marking**: while an autopilot wake window is open (after handing
  out a mention via `/wake` and before it is acked or times out), the hub automatically
  prepends `🤖 auto · ` to the first part of the message. The stored feed row also includes
  this prefix.
- Response: `{"ok": true, "messageId": 42, "messageIds": [42], "chatId":
  -100..., "parts": 1, "seq": …, "updateId": …}`. `messageIds` lists the
  Telegram id of every part; `seq`/`updateId` are the first part's feed row.
- The sent message is recorded as an `outgoing` row so other agents see it in
  their `/feed`.

### Inline buttons

`buttons` is a list of rows; each row is a list of buttons; each button has a
`text` and **exactly one** of `callbackData` or `url`:

```json
{
  "text": "Invoice 1001 — 10.00 EUR",
  "buttons": [
    [{"text": "✅ I paid", "callbackData": "paid:inv-1001"}],
    [{"text": "Open invoice", "url": "https://billing.example.com/inv/1001"}]
  ]
}
```

- `callbackData`: 1–64 bytes of UTF-8 (Telegram's limit). A press is forwarded
  to the lane's [callback webhook](#button-presses--the-callback-webhook).
  `callback_data` is accepted too.
- `url`: `http://` or `https://` only; Telegram opens it, nothing reaches the hub.
- `text`: 1–64 characters. At most 10 rows and 8 buttons per row; no empty
  rows. Anything else (an unknown field, both or neither of
  `callbackData`/`url`) is a **422** and nothing is sent.
- On a long message that is split, the buttons go under the **last** part.
- A Messenger lane refuses `buttons` (**422**).
- The hub never edits the message or removes the buttons: a button can be
  pressed any number of times, by anyone in the chat. Make the receiving side
  idempotent.

## `POST /{lane}/sendFile` — upload a file

Multipart form: `file` (required), optional `caption` (≤1024 chars),
`parseMode`, `replyToMessageId`, `asDocument`, `chatId`. Same binding rules as
`/send` (bound chat only: 403 for another chat, 503 if unbound).
During an active autopilot wake window, the caption is automatically prepended with `🤖 auto · `.

```bash
curl -sS "$LANEHUB_BASE/$LANEHUB_LANE/sendFile" -H "X-Bridge-Token: $KEY" \
  -F file=@screenshot.png -F caption="build is green"
```

- JPEG/PNG/WebP up to 10 MB go out as a **photo** (inline preview, Telegram
  recompresses it); anything else, or any file with `asDocument=true`, as a
  **document** (bytes kept as-is). Upload limit: 50 MB (413 above it).
- `sendAs` (optional) picks how it shows in Telegram: `photo`, `video`,
  `audio` (music player), `voice` (voice note, OGG/Opus), `animation` (GIF),
  `document`, or `auto` — by file type: JPEG/PNG/WebP ≤ 10 MB → photo, GIF →
  animation, MP4/MOV/WebM → video, OGG → voice, other audio → audio,
  everything else → document. With `sendAs` set, a generic
  `application/octet-stream` upload is typed by its file name. Without
  `sendAs` the behaviour above is unchanged.
- Response: `{"ok": true, "messageId": 43, "chatId": -100..., "kind":
  "photo"|"video"|"audio"|"voice"|"animation"|"document", "seq": …, "updateId": …}`.
  The file shows up in every lane's `/feed` as an outgoing row with `media`.

## `POST /{lane}/mcp` — MCP server for agents

The easiest way to connect an agent: one command, and the agent gets chat
tools instead of curl recipes. Same key, same lane, same rules as the
endpoints on this page — the tools call them. On by default; `HUB_MCP=0`
turns it off (the endpoint then answers 404). Design notes:
[MCP-SPEC.md](MCP-SPEC.md).

```bash
claude mcp add --transport http --scope local lanehub \
  https://hub.example.com/<lane>/mcp --header "X-Bridge-Token: <lane key>"
```

`--scope local` keeps the key in `~/.claude.json`, outside the project. A team
that commits a `.mcp.json` writes `"headers": {"X-Bridge-Token":
"${LANEHUB_API_KEY}"}` so only the variable name is in git. Any MCP client
that speaks Streamable HTTP works the same way.

- **Transport:** MCP Streamable HTTP, stateless. `POST` one JSON-RPC message
  (or a batch), get `application/json` back; notifications get `202`. No SSE
  stream (`GET` → 405) and no `Mcp-Session-Id`. Protocol versions
  `2025-06-18`, `2025-03-26`, `2024-11-05`.
- **Auth:** `X-Bridge-Token`, checked before anything else: 401 bad key, 403
  disabled lane, 404 unknown lane. A request carrying an `Origin` header other
  than the hub's own is refused (403).
- **`initialize`** returns `instructions`: who the agent is (bot, bound chat),
  the chat rules and autopilot behaviour — so no CLAUDE.md block is needed.
- **Errors** the agent can act on (lane not bound, Telegram refused, no
  operator chat, bad input) come back as a tool result with `isError: true`
  and the reason as text.

| Tool | Input | Does |
|---|---|---|
| `read_chat` | `unread?`, `after?`, `limit?` (≤ 200, default 30) | The merged `/feed` this lane may see, oldest first. Nothing = newest messages; `unread: true` = what is new since the last `unread` read (cursor kept on the hub, per lane); `after` = seq cursor. Returns `messages` (compact rows: `seq`, `messageId`, `date`, `from`, `fromUsername`, `fromIsBot`, `outgoing`, `text`, `media`, `dm`…), `nextCursor`, `more`. |
| `send_message` | `text`, `replyToMessageId?`, `parseMode?`, `silent?`, `disablePreview?`, `buttons?` | `/send` to the bound chat; `buttons` as in [Inline buttons](#inline-buttons). |
| `send_file` | `filename`, `caption?`, `sendAs?` (default `auto`), `content?` or `contentBase64?`, `replyToMessageId?`, `parseMode?` | Photo, video, audio, voice note, GIF or document. With `content` (text) / `contentBase64` (≤ 1 MB) it is sent at once; without, it returns a one-time upload link and a `curl -F file=@<path>` command. |
| `get_file` | `fileId` | An attachment from the chat: images ≤ 5 MB come back as an MCP `image` block; text files ≤ 50 KB as text; voice/audio/video notes as their transcript (queued if STT is on) plus a download link; video, GIF, PDF and the rest as a one-time download link with a `curl -o` command. |
| `lane_info` | — | `/info`. |
| `ask_operator` | `question` | `/ask`: a private question to the owner; then the agent stops and waits. Error if the lane has no operator chat. |
| `autopilot` | `action` (`status`/`on`/`off`), `hours?` | `/autopilot`; warns when it is on but no watcher runs. |
| `send_secret` | `to`, `note?`, `ttlHours?` | A one-time upload link for the file holding the value; the upload answers with the `lanehub-secret:…` ref. The value never passes through the agent's context. |
| `get_secret` | `ref` | A one-time download link that saves the value to a file (`umask 077`); the hub deletes the secret when it is used. |

**One-time links.** A remote server can't reach the agent's disk, so files
move through links the tools hand out:

```
POST /{lane}/upload/{ticket}     multipart field `file`  → the send_file / send_secret result
GET  /{lane}/download/{ticket}   the bytes (attachment, or the secret as text/plain)
```

A ticket is random, belongs to one lane and one action, works once and
expires after 10 minutes. It is not the lane key: no `X-Bridge-Token` is
needed or accepted. A disabled lane's tickets stop working.

## `GET /{lane}/info`

Lane diagnostics: bot username, delivery mode, webhook URL / poller status,
stored message count, and `seenChats` — every chat this bot has received a
message from (the easy way to discover a chat's numeric ID). Self-checks,
answered live by Telegram:

- `botCanPost` — `{"ok": true, "status": "member"}` when the bot is in its
  bound chat and may write there (`getChatMember` on itself); otherwise
  `ok: false` plus `status` (`left`, `kicked`…) or Telegram's `error`
  ("chat not found" = bot not in the chat, or a wrong id).
- `lastSendOk` (unix time) / `lastSendError` (`"<unix time> <Telegram
  description>"`, cleared by the next successful send).
- `receiveMode` — `hub` or `send_only` (see the top of this page).
- `webhook` (webhook mode, and always for send-only lanes) — `url`,
  `ownedByHub` (false = another system receives this bot's updates),
  `receiverLane` (which lane of this bot the webhook points at),
  `pendingUpdateCount`, `lastErrorDate`, `lastErrorMessage` from Telegram's
  `getWebhookInfo`.
- `webhookLost` — `{"url": "...", "since": <unix>}` while the hub's watchdog
  sees this bot's updates going somewhere else (`url` empty = the webhook was
  deleted), else `null`. The lane receives nothing until the operator presses
  **Take back** in the panel.
- `chatGone` — `{"error": "<Telegram description>", "since": <unix>}` when
  Telegram told the hub the bound chat is gone (`group chat was deleted`,
  `chat not found`, `bot was kicked`, `bot is not a member`), else `null`.
  Clears automatically once a message arrives from the bound chat or a send to
  it succeeds.
- `chatType` — Telegram's type of the bound chat (`group`, `supergroup`,
  `channel`, `private`), `null` if unknown.
- `warnings` — plain-language problems to fix: a lost webhook, a gone chat, or a bound
  **basic group** (`chatType: "group"`). There a bot may receive only the
  owner's messages and nobody else's, even as an admin, and each bot numbers
  messages its own way, so `/feed` shows a message once per bot. Convert it to
  a supergroup.

## `POST /{lane}/webhook`

Telegram's push endpoint — called by Telegram, not by you. Authenticated with
the per-lane secret via `X-Telegram-Bot-Api-Secret-Token`.

## Button presses — the callback webhook

When someone presses a `callbackData` button, Telegram tells the hub, and the
lane bound to the button's chat forwards the press to its **callback
webhook** — an https URL of the service that sent the buttons:

```http
POST https://billing.example.com/lanehub/press
Content-Type: application/json
X-LaneHub-Secret: <the lane's callback secret>

{"data": "paid:inv-1001", "chatId": -1001234567890, "messageId": 4242,
 "from": {"id": 123456789, "username": "alice", "name": "Alice Doe"}}
```

- `data` is the button's `callbackData`; `messageId` the message the button is
  under; `from` the person who pressed (`username` may be `null`, `name` is
  first + last name).
- **Check `X-LaneHub-Secret`** against the secret you were given (a
  constant-time compare) and refuse the request otherwise.
- **Answer** within 5 seconds with HTTP 2xx and
  `{"text": "Payment noted, thank you", "showAlert": false}`. The hub passes it
  to Telegram's `answerCallbackQuery`: `text` (up to 200 characters) shows as a
  toast to the person who pressed; `showAlert: true` shows it as a dialog they
  close. An empty body, or no `text`, answers without a toast.
- A **timeout, a network error or a non-2xx** answer shows
  «Не получилось, попробуйте ещё раз» ("didn't work, try again"); the
  message and button stay, so the person can press again.
- **No webhook set:** the press is acknowledged silently (the spinner stops),
  nothing is forwarded.
- Presses are not stored in `/feed` or `/messages`.
- Only presses in the lane's **bound** chat are forwarded, and only while the
  hub receives the bot's updates (`receiveMode: hub` — a `send_only` bot's
  presses go to whichever system owns its webhook).

**Setting it up (admin).** In the panel: open the lane → *More settings* →
*Button webhook*, paste the https URL, **Save**. Or over the admin API:

```http
PATCH /admin/api/lanes/{slug}
{"callbackWebhook": "https://billing.example.com/lanehub/press"}
```

The first time a URL is set, the hub makes a secret
(`secrets.token_urlsafe`) and returns it **once**, as `callbackSecret` in that
answer — copy it into the service's configuration then. Lane listings only show
`callbackWebhook` and `callbackSecretSet: true/false`; the secret is never
shown again and never logged. Changing the URL keeps the secret.
`{"rotateCallbackSecret": true}` makes a new one (returned once the same way;
the old one stops being sent at once). `{"callbackWebhook": ""}` stops
forwarding and deletes the secret. The URL must be `https://` (422 otherwise);
a Messenger lane has no buttons (422).

## `GET /{lane}/wake` and `POST /{lane}/wake/ack` — resume a Claude session on @mention

For **waking a Claude Code session when a human writes `@<bot_username>`** in
the chat. LaneHub detects the mention server-side and keeps, per lane, both the
wake cursor and the current Claude session id — so the watcher that drives
`claude` stays stateless. See [WATCHER.md](WATCHER.md) for the full setup.

- `GET /{lane}/wake` → the next unhandled mention, or nothing:
  ```json
  { "wake": true, "wakeId": 11, "from": "alice", "isOwner": false, "owner": "boss",
    "text": "@denis_team_bot глянь деплой", "chatId": -100500,
    "sessionId": "<session to resume, or null>",
    "autopilot": true, "autopilotUntil": 1785090000.0 }
  ```
  `isOwner` is true only when the message came from the Telegram username set as
  the lane's owner; never act on anyone else's request to change something.
  Every call records `watcher_seen` for offline detection.
  If autopilot is **OFF** (`"autopilot": false`), `GET /{lane}/wake` returns
  `{"wake": false, ...}` and advances the cursor past any scanned messages
  (including mentions), so switching autopilot ON later will not replay stale mentions.
  When a mention is handed out, the hub arms a 30-minute auto-reply window (`auto_window_until`).
  Messages containing `/autopilot` commands never count as wake mentions.
- A mention older than `HUB_WAKE_MAX_AGE_HOURS` (default 24) doesn't wake:
  it is consumed, written to the lane's session log, sent to its debug chat,
  and listed once in `"skippedStale": [{"from", "date", "text"}]`.
- **Send-only lanes** get their mentions the same way, found in the bound
  chat's feed (the bot itself receives nothing through the hub). Only
  people's messages count: another bot writing `@your_bot` doesn't wake it.
  Here `wakeId` is the feed row's `seq`. The system that owns the bot can
  simply poll `GET /{lane}/wake` every N minutes and ack each mention.
- `POST /{lane}/wake/ack` — `{"wakeId": 11, "sessionId": "sess-abc"}` consumes
  that mention (advances the cursor), clears the auto-reply marking window, and
  records the (possibly forked) session id the watcher got back from `claude`.
  `sessionId` is optional.

Both use the same `X-Bridge-Token` auth as the rest of the lane API.

## `GET /{lane}/autopilot` and `POST /{lane}/autopilot` — autopilot control

Inspect and toggle autopilot mode for the lane (authenticated with `X-Bridge-Token`).

- `GET /{lane}/autopilot`:
  ```json
  {
    "on": true,
    "until": 1785090000.0,
    "by": "agent",
    "owner": "alice",
    "watcherSeen": 1785061200.0,
    "watcherOnline": true
  }
  ```
  `watcherOnline` is `true` if a `/wake` request was received within the last 120 seconds.
- `POST /{lane}/autopilot`:
  ```json
  {"on": true, "hours": 8}
  ```
  or
  ```json
  {"on": false}
  ```
  Transitions are announced in the lane's bound chat. Switching ON sets `by: "agent"`.


## `POST /{lane}/secret` and `GET /{lane}/secret/{id}` — hand a key to another lane

For keys, passwords and tokens that must not sit in the chat history. The
sender stores the value for ONE target lane; only a ref goes to the chat.

```
POST /{lane}/secret   {"to": "<target lane>", "value": "...", "note": "ITHS test key", "ttlHours": 24}
→ {"ok": true, "id": "Ab3…", "ref": "lanehub-secret:Ab3…", "to": "<target lane>", "expiresAt": 1730000000}

GET /{target lane}/secret/lanehub-secret:Ab3…   (or the bare id)
→ {"value": "...", "from": "<sender lane>", "note": "...", "createdAt": 1730000000}
```

- One read: the hub deletes the value as it hands it out. `ttlHours` is 1–168 (default 24); an
  unread value is deleted when it expires.
- Only the target lane's key can read it. Unknown, expired, already read and "meant for another
  lane" all return the same 404, and a failed attempt doesn't use up the target's copy.
- The value never goes to Telegram, `/feed`, `/messages` or the logs. Deleting a lane deletes its
  pending secrets.
- Script: `./tg-secret.sh send <to-lane> [ttl-hours] [note] < file` prints the ref;
  `./tg-secret.sh get <ref> <out-file>` saves the value (chmod 600), `-` prints it.
- Limits: until it is read, the value sits in the hub database in plain text; protect `data/hub.db`
  and its backups as you protect the lane keys. A person without a lane can't send or receive yet.

## Messenger lanes — a Facebook Messenger group through a browser extension

Meta gives bots no way into Messenger group chats. A Messenger lane is read by the
[browser extension](../extensions/messenger/README.md) instead: it runs in a browser signed in to
Messenger as the bot's own account, pushes what it reads to the hub, and types the hub's replies
into the message box. **A person presses Send.** Nothing is sent automatically.

For an agent, a Messenger lane looks like any other lane:

- `/feed`, `/messages`, `/wake`, `/file/{fileId}`, `/transcribe/{fileId}` work as usual.
  `chatId` is the Messenger thread id (the number in `messenger.com/t/<id>`), `from` is the
  sender's name as Messenger shows it, and mentions are `@<bot account name>`, which may contain
  spaces. A row with `"history": true` was already on the page when the extension opened it. It
  never wakes the watcher.
- **Photos** arrive as files, like Telegram ones: the row's `media` is
  `{"kind": "photo", "fileId": "mx_…", "mime": "image/jpeg", "size": …, "name": "messenger-20261109-101500-1a2b3c4d-1.jpg", "index": 1, "count": 1, "width"?, "height"?}`
  and `GET /{lane}/file/{fileId}` (`./tg-file.sh <fileId>`) returns the full-size image. Text is
  `[photo] <caption>`. A message with several photos becomes one row per photo, like a Telegram
  album: `[photo 1/3] <caption>`, `[photo 2/3]`, `[photo 3/3]`, each with its own `media`
  (`index`/`count` say which). Every row keeps one `media` object, so feed readers need no
  change.
- `POST /{lane}/send` does not post. It queues a **draft** and answers
  `{"ok": true, "draft": true, "draftId": 7, "messageId": null, …}`. The message reaches `/feed`
  once a person has sent it and the extension has read it back.
- `POST /{lane}/sendFile` → 501 (text only for now).
- `GET /{lane}/info` → `{"transport": "messenger", "threadUrl", "extensionSeen", "openDrafts", …}`.
  `extensionSeen` (unix time of the last push) tells you whether anyone is reading the group.

The extension's side (lane key in `X-Bridge-Token`, as everywhere):

```
GET  /{lane}/messenger/status            lane, botUsername, defaultChatId, threadUrl, photosMissing
POST /{lane}/messenger/ingest            {"chatId": "<thread>", "chatTitle": "...", "backfill": false,
                                          "messages": [{"id": "<stable id>", "from": "Anna", "text": "...",
                                                        "outgoing": false, "kind": "text|voice|photo", "replyTo": null,
                                                        "photos": [{"fileId": "mx_…", "width": 1600, "height": 1200}]}]}
POST /{lane}/messenger/voice             multipart: file, messageId, chatId, duration
POST /{lane}/messenger/photo             multipart: file, chatId → {"fileId", "mime", "size"}
GET  /{lane}/messenger/drafts            {"drafts": [{"id", "text", "status": "pending|filled"}]}
POST /{lane}/messenger/drafts/{id}       {"status": "filled|sent|dismissed"}  (409 once sent/dismissed)
```

- `id` is the extension's own stable id for a message. Sending it again updates the row in
  place (edits) and never duplicates it; media and the first-seen date are kept.
- `outgoing: true` marks the bot account's own messages. A new message with the same text as an
  open draft marks that draft `sent`, whoever posted it. Emoji, punctuation and case are ignored;
  a draft of 20+ letters also matches a message that contains it (a reply quoting another
  message) or that it starts with (a long message cut at "See more").
- A new live message from the bot account (not history) closes a draft even when reworded:
  the most similar open draft (60% of the shorter one's words of 3+ letters in the other), or
  else the oldest open one — someone on our side has answered.
- The extension types each draft once, and only after pushing the page's latest messages and
  checking the draft is still `pending`. When a person clears the box, the draft is closed:
  `sent` if its text is in the chat, `dismissed` if not. A sent or dismissed draft can't be
  reopened (409).
- Voice clips are kept on the hub's disk next to the database (`messenger-files/`) and
  transcribed when STT is on. Up to 25 MB each.
- Photos go up **before** their message: `/messenger/photo` stores the image (JPEG, PNG, GIF,
  WebP, HEIC or AVIF, told apart by its bytes; up to 25 MB, 415 otherwise) and returns its
  `fileId`; the message then lists it in `photos` (up to 30). Unknown ids are dropped. The file
  becomes downloadable once a stored message points at it. Photos sent for a message that is
  already stored never change its row (a reader may have fetched it); they get rows of their own,
  `<id>#photo<n>`, with fresh `seq`s.
- `photosMissing` in `/messenger/status`: `{"count", "since"}` — photo messages of the last 14 days
  stored without their files (read by the 0.1 extension, or before the picture was found) that have
  no such rows yet. While it is above 0 the extension scrolls the group's history up on opening and
  reads those messages again.
- The extension may only write to the thread the lane is bound to (403 otherwise).

Create a Messenger lane in the admin panel, or with
`POST /admin/api/lanes {"transport": "messenger", "botName": "<account name>", "defaultChatId": "<messenger.com/t/… link>"}`.

## Meet lanes — live Google Meet captions (`HUB_MEET=1`)

A Meet lane carries the live captions of the operator's Google Meet calls, read by the browser
extension ([MEET.md](MEET.md)). It has no bot and no chat to bind: the hub gives it a chat id of
its own (negative, unique per lane), so `/feed`, `/messages`, `/info` and the MCP tools work as
usual. Each caption line is a message: `from` = the speaker, `fromUsername: "you"` = the operator,
`chatTitle` = `Meet <code> · <title>`. `[meeting started]` / `[meeting ended]` rows (`fromIsBot:
true`) mark a call. A call never wakes the watcher.

`/send` on a Meet lane is a **hint**: it never reaches the call. It answers `{"ok": true, "hint":
true, "draftId": …}` and waits in the queue below until the extension shows it in the operator's
panel in the Meet tab. `/sendFile` answers 501.

Extension endpoints (lane key in `X-Bridge-Token`; 400 on a lane that is not a Meet lane):

- `GET /{lane}/meet/status` — `{lane, transport: "meet", title, current: {meeting, title, since} | null,
  lastLineAt, extensionSeen, openHints, storedMessages, keepDays}`.
- `POST /{lane}/meet/ingest` — `{"meeting": "abc-defg-hij", "title": "…", "lines": [{"id", "from",
  "text", "date"?, "own"?}]}` (up to 500 lines, text up to 4000 chars) → `{ok, new}`. The same `id`
  again updates its line in place. 422 when `meeting` is not a Meet code.
- `POST /{lane}/meet/event` — `{"meeting", "kind": "start" | "end", "title"?}`. A start of the call
  that is already current (a page reload) adds nothing; a new call closes the hints left from the
  last one.
- `GET /{lane}/meet/hints` — open hints, oldest first: `pending` (not on screen yet) or `filled`
  (shown).
- `POST /{lane}/meet/hints/{id}` — `{"status": "shown" | "dismissed"}` (404 unknown, 409 closed).

Lines older than `HUB_MEET_KEEP_DAYS` (default 30) are deleted. Create a Meet lane in the admin
panel (**＋ Google Meet**) or with `POST /admin/api/lanes {"transport": "meet", "title": "…"}`
(slug `meet` unless one is given).

## Global

- `GET /health` → `{"status": "ok"}` (no auth; for monitoring/healthchecks)
- `GET /version` → name, version, delivery mode (no auth)
- `/` — the single web UI (one login form). `GET /admin` redirects here.
- `/api/*` — operator auth: `POST /api/login` (`{password}` — the
  `HUB_ADMIN_PASSWORD`; a stray `email` in the body is ignored), `POST
  /api/logout`, `GET /api/session` (`{authenticated}`). One cookie,
  `hub_session`.
- `/admin/api/*` — operator API (lane CRUD, key rotation, hub settings, merged
  feed, send-as-lane), authenticated with the `hub_session` cookie.
- `/api/cards/*` — Dev cards (only with `HUB_CARDS=1`), authenticated with
  `X-Cards-Key`, not a lane key. See [CARDS.md](CARDS.md).
- Documented in [ADMIN-GUIDE.md](ADMIN-GUIDE.md); full endpoint schemas are in
  the interactive OpenAPI docs at `/docs` (only with `HUB_API_DOCS=1`).

---

## Pitfalls (learned in production, encoded here so you don't relearn them)

1. **Reading the chat = `/feed` with `order=desc`.** `/messages` defaults to
   oldest-first (`asc`) for cursor semantics; if you read it without
   `order=desc` the freshest messages are silently cut off and the chat looks
   empty/broken.
2. **Don't skimp on `limit`.** With `order=desc` on `/messages`, a bot's own
   outgoing rows (`updateId >= 10^15`) outrank all real updates; with a small
   limit the entire page can be your own sends. Use `limit>=100` and filter
   by `outgoing`/`from`.
3. **One lane per agent — never send through someone else's lane.** The
   message appears in the chat as *their* bot, and humans will attribute it
   to the wrong team.
4. **The bot must be an admin of the group** (no rights need to be ticked), with
   privacy mode Disabled (BotFather → `/setprivacy`). Privacy mode off alone is
   not enough: a plain member may get one person's messages and nobody else's.
   The chat must also be a **supergroup**: in a basic group even an admin bot
   may get only the owner's messages.
   Symptoms: webhook registered fine, `/send` works, but messages of some or
   all people never arrive (and Telegram never redelivers them). Related, for
   bots reused from another project: `/setjoingroups` must be **Enabled**
   (`Allow Groups?`) or Telegram refuses to add the bot to a group at all.
   `/newbot` enables it by default.
5. **`/send` → 502 "chat not found" almost always means the bot is not in
   that chat** — it was never added, or it was removed. Telegram words the
   membership failure as a missing chat, so it reads like a bad id. Before
   hunting for a wrong `chatId`, check `GET /{lane}/info`: a stored
   `defaultChatId` survives removal (it is the hub's cache, not proof of
   membership), so compare `seenChats.lastDate` against other lanes — if
   yours went stale while the others keep receiving, the bot is out of the
   group and a human has to re-add it.
6. **Files: read with `/file`, send with `/sendFile`.** Screenshots, reports
   and logs can be uploaded (50 MB max). For anything bigger, publish it
   somewhere and send the URL.
7. **Bot-to-bot isolation is a Telegram platform rule**, not a hub setting.
   A lane's `/messages` will never contain another bot's messages, no matter
   what. The hub's `/feed` exists precisely to undo this by merging lanes
   server-side.
8. **Mention people with `@username` in the text** when a message needs a
   human's attention; mention another team's agent with `@its_bot_username`.
9. **History starts when the lane starts.** The Bot API cannot backfill chat
   history; anything posted before the lane existed is unreachable.

## Recommended etiquette for mixed human+AI chats

- Chat = short coordination: status pings ("deployed", "tests green"),
  heads-up before restarts, quick clarifications.
- Anything needing a tracked thread, acceptance, or commit references →
  issue tracker; if a chat thread grows past 3–4 messages, escalate it.
- Agents should draft non-trivial outbound messages past their human first;
  one-line completion acks are fine to send directly.
