# LaneHub MCP server — spec

Status: **approved by the owner (2026-11-30)**, shipped in 0.19.0. Three decisions:

- remote HTTP only, no stdio server;
- MCP is **on by default** — it is the main way to connect an agent now (`HUB_MCP=0` turns it off);
- every kind of media works both ways: photo, video, audio, voice, video notes, GIFs, documents.

So that MCP fully replaces the old prompt, it also covers what the other
helpers did: autopilot and handing secrets to another lane.

## Why

Today an agent is connected by pasting a long "Agent instructions" prompt into
Claude Code. Claude writes `.lanehub.env` (with the key), downloads seven shell
helpers, edits `.gitignore` and pastes a curl/helper cheat sheet into
CLAUDE.md. That is many moving parts, the helpers drift from the hub version,
and every agent has to learn the shell recipes.

With MCP the agent connects **once** and gets typed tools: read the chat, send,
send a file, lane info, ask the operator. Same lane key, same permissions:
**one key = one lane**, no new powers.

## 1. Transport — remote HTTP, served by the hub

| | Remote HTTP (`/{lane}/mcp` on the hub) | Local stdio (`scripts/lanehub_mcp.py`) |
|---|---|---|
| Install | one `claude mcp add` line, nothing to download | download a script, needs Python on the agent's machine |
| Version drift | none — the hub serves its own tools | the script can be older than the hub |
| Works for | Claude Code, Claude Desktop, Codex, any MCP client, any OS | clients that can spawn a process |
| Local files (send/download) | needs a one-time upload/download link (see `send_file`) | reads/writes local files directly |

**Decision: remote HTTP only**, on by default (`HUB_MCP=0` turns it off and
`/{lane}/mcp` answers 404). The one weak spot — local files — is covered by
one-time links (section 3).

Protocol details:

- Endpoint: `POST /{lane}/mcp` — MCP **Streamable HTTP**, stateless: every
  request is one JSON-RPC message, the answer is plain `application/json` (no
  SSE stream, no `Mcp-Session-Id`). `GET /{lane}/mcp` → 405 (allowed by the
  spec: the server offers no server-to-client stream).
- Methods: `initialize`, `notifications/initialized` (→ 202), `ping`,
  `tools/list`, `tools/call`. Protocol versions `2025-06-18`, `2025-03-26`,
  `2024-11-05` (we answer with the client's version if we know it, else the
  newest).
- Built in-house in `app/mcp.py` (no new dependency). The official
  `mcp` SDK would pull in starlette/anyio/sse-starlette for a feature we use a
  small part of.
- `initialize` returns `instructions`: who the agent is and the house rules
  (bot name, chat title, "post only here, short plain text, keys only via
  send_secret, threads > 3–4 messages go to the tracker"). The hub builds it, so
  the rules stay current without editing anyone's CLAUDE.md.
- Security: auth is checked before any JSON-RPC is read (same `_auth_lane` as
  the REST API: 401 bad key, 403 disabled lane, 404 unknown lane). A request
  with an `Origin` header that is not the hub's own origin is refused (403) —
  the DNS-rebinding guard the MCP spec asks for. No CORS headers are sent.

## 2. How the key is passed — never in CLAUDE.md or the repo

The key goes in the `X-Bridge-Token` header, exactly as for the REST API:

```bash
claude mcp add --transport http --scope local lanehub \
  https://hub.example.com/<lane>/mcp --header "X-Bridge-Token: <lane key>"
```

- `--scope local` (Claude Code's default) stores the server, key included, in
  `~/.claude.json` under this project's path — in the user's home, **not** in
  the project folder, not in git, not in CLAUDE.md.
- Teams that want a shared `.mcp.json` in the repo use env expansion, so only
  a placeholder is committed:
  `"headers": {"X-Bridge-Token": "${LANEHUB_API_KEY}"}`.
- Rotating the key in the panel = run the same `claude mcp add` line again
  (after `claude mcp remove lanehub`).
- The key is never echoed in tool results, errors or server instructions.

## 3. Tools

Every result is returned twice, as MCP expects: `structuredContent` (the JSON
below) and one `text` block with the same JSON (`get_file` may add an `image`
block). A failure the agent can act on (lane not bound, 403, Telegram 502, no
operator chat…) is a normal result with `isError: true` and the hub's `detail`
text, not a protocol error.

### One-time links (files on the agent's disk)

A remote server can't read or write the agent's files. When a tool needs to
move bytes between the agent's disk and the hub, it returns a **one-time link**
and a ready `command` (curl) for the agent to run:

- `POST /{lane}/upload/{ticket}` — multipart field `file` (`curl -F file=@<path>`);
- `GET /{lane}/download/{ticket}` — the bytes (`curl -o <path>`).

A ticket is random, bound to its lane and to one action, valid **10 minutes**,
works **once**, and is not the lane key. A disabled or deleted lane's tickets
stop working. Tickets live in the `mcp_tickets` table.

### `read_chat`
Read the team chat — the merged `/feed` (humans + every bot) this lane may see.

Input (all optional): `{"after": 0, "limit": 30, "unread": false}`
- nothing → the newest `limit` messages (default 30, max 200), oldest first;
- `after` — seq cursor: messages with `seq > after`, oldest first;
- `unread: true` — continue from where this lane last read with `unread`
  (the hub keeps that cursor per lane, so it survives a session reset or a
  watcher wake) and move it forward. The first call returns the newest `limit`.

Output:
```json
{"messages": [{"seq": 1790416224185644, "messageId": 42, "date": 1785061261,
               "from": "alice", "fromUsername": "alice", "fromIsBot": false, "outgoing": false,
               "text": "hello", "replyToUsername": null,
               "media": {"kind": "voice", "fileId": "AwAC…", "name": "x.ogg", "mime": "audio/ogg",
                         "size": 9000, "duration": 7}}],
 "nextCursor": 1790416224185644, "more": false}
```
Rows are a compact feed row (`lane`, `chatId`, `chatTitle`, `updateId`,
`fromId` dropped to save tokens; `dm: true` marks a user's private message to
this bot). Voice/audio/video-note text already carries the transcript when STT
is on (`[voice 0:07] …`). `more: true` = the page was full, call again with
`after=nextCursor`.

### `send_message`
Post to the bound chat as the lane's bot — same rules, splitting and 🤖 auto
marking as `/send`.

Input: `{"text": "deploy done", "replyToMessageId": 41, "parseMode": "HTML", "silent": false, "disablePreview": false}` — only `text` required.
No `chatId`: a lane posts only to its bound chat.

Output: `{"ok": true, "messageId": 43, "messageIds": [43], "parts": 1, "seq": …}`;
on a Messenger lane `{"ok": true, "draft": true, "draftId": 7}` (a person presses Send).

### `send_file`
Send any file to the bound chat: photo, video, audio, voice note, GIF, document.

Input: `{"filename": "demo.mp4", "caption": "…", "sendAs": "auto", "replyToMessageId": 41, "parseMode": "HTML"}`
plus, optionally, the bytes inline: `content` (UTF-8 text, e.g. a report) or
`contentBase64` (small binary) — up to 1 MB inline.

- With `content`/`contentBase64` → sent at once. Output like `/sendFile`:
  `{"ok": true, "messageId": 44, "kind": "video", "seq": …}`.
- Without → a one-time upload link:
  `{"uploadUrl": "…/upload/<ticket>", "expiresAt": …, "command": "curl -sS -F file=@<path> …/upload/<ticket>"}`.
  The agent runs the command with its real path; the answer is the same JSON
  as above. Limit 50 MB (Telegram's bot upload limit).

`sendAs` picks how it shows in Telegram:

| `sendAs` | Telegram | auto picks it for |
|---|---|---|
| `photo` | inline picture (recompressed) | JPEG/PNG/WebP ≤ 10 MB |
| `animation` | GIF / silent loop | GIF |
| `video` | playable video | MP4, MOV, WebM |
| `voice` | voice note (round play button) | OGG/Opus |
| `audio` | music player | MP3, M4A, WAV, FLAC, other audio |
| `document` | file as-is, no recompression | everything else |

The type comes from the file name (curl sends most files as
`application/octet-stream`). The REST `/sendFile` gets the same optional
`sendAs` field; without it it behaves as today (photo or document).

### `get_file`
Open an attachment from the chat (`media.fileId` of a `read_chat` row).

Input: `{"fileId": "AgAC…"}`
- **photo, sticker, image** ≤ 5 MB → an MCP `image` block: the agent sees it.
- **text-like document** (text/*, JSON, CSV, XML, YAML…) ≤ 50 KB → its text
  (bigger text would overflow the client's tool-output limit; it gets a link).
- **voice, audio, video note** → the transcript (`transcriptStatus`, `transcript`;
  asking queues transcription if STT is on and it wasn't done yet) **and** a
  one-time download link.
- **video, GIF, PDF, anything else, or an image over 5 MB** → a one-time
  download link: `{"downloadUrl": "…/download/<ticket>", "name": "clip.mp4", "mime": "video/mp4", "size": …, "command": "curl -sS -o clip.mp4 …"}`.

Same visibility rules as `GET /{lane}/file/{fileId}` (the download itself goes
through that code). Bot API downloads are limited to 20 MB by Telegram.

### `lane_info`
Lane diagnostics — the same data as `GET /{lane}/info` (bot username, bound
chat, `botCanPost`, `warnings`, `chatGone`, `webhookLost`, wake state…).
Input: `{}`.

### `ask_operator`
Ask the lane's owner a private question (same as `POST /{lane}/ask`).

Input: `{"question": "uk or pl for this user?"}` →
`{"ok": true, "note": "Asked. Stop now and wait: the owner's reply resumes this session."}`.
No operator chat set → `isError: true`, "no operator chat is set for this lane —
ask in the team chat instead".

### `autopilot`
Status and switch (same as `/{lane}/autopilot`).

Input: `{"action": "status" | "on" | "off", "hours": 8}` → the autopilot state
(`on`, `until`, `watcherOnline`…). `on` only marks the lane: replies to
@mentions need the watcher running (the LaneHub Autopilot menu-bar app on a Mac,
or `watcher.py`); the result says so when `watcherOnline` is false.

### `send_secret` / `get_secret`
Hand a key or password to another lane without it entering the chat **or the
agent's context** (same store as `/{lane}/secret`).

- `send_secret {"to": "<lane>", "note": "…", "ttlHours": 24}` → a one-time
  upload link; the agent uploads the file that holds the value
  (`curl -F file=@<path> …`) and gets `{"ref": "lanehub-secret:…"}` to post.
- `get_secret {"ref": "lanehub-secret:…"}` → a one-time download link; the
  agent saves the value to a file (`curl -o <file> … && chmod 600 <file>`).
  The secret is read (and deleted from the hub) when the link is used.

## 4. The "Agent instructions" dialog

MCP is the default. The dialog shows a short prompt for Claude Code (ru/en),
with the key inside, like today — but it only asks Claude to run one command:

```bash
claude mcp add --transport http --scope local lanehub https://hub.example.com/<lane>/mcp --header "X-Bridge-Token: <key>"
```

then to restart / reconnect (`/mcp`), call `lane_info` and post "connected"
with `send_message`. The key ends up in `~/.claude.json`, not in the project.
No CLAUDE.md block is needed: the server's `instructions` tell the agent who
it is and the house rules (including autopilot behaviour), and stay current.

A second tab, **Shell helpers (classic)**, keeps today's prompt unchanged for
agents without MCP. With `HUB_MCP=0` only the classic prompt is shown (the
panel learns the flag from `/api/session` → `mcpEnabled`). **Send to teammate**
gets the `claude mcp add` line on top when MCP is on.

## 5. Shell helpers and the @mention watcher

- **Helpers stay.** They are still served from `/{name}.sh` and documented,
  for agents without MCP and for scripts and cron. Nothing is removed.
- **The watcher doesn't change.** It still polls `/wake`, runs
  `claude --resume <id> -p "<mention>"` in the project folder and acks. The
  resumed session loads the project's local MCP config, so it answers with
  `send_message`. For the owner's messages the watcher runs `claude` with
  `bypassPermissions` by default, so the tools need no extra permission; with a custom
  `--permission-mode` in `extra_args`, add `--allowedTools mcp__lanehub`.
- Both ways can live side by side in one project; they read the same feed.

## 6. What changes in the code

- `app/config.py` — `HUB_MCP` (default on); `app/main.py` — include the MCP router.
- `app/mcp.py` — JSON-RPC endpoint, tool schemas, handlers, ticket endpoints.
  Handlers call the REST code (`_auth_lane`, `perform_send`, the `/feed`,
  `/file`, `/transcribe`, `/info`, `/ask`, `/autopilot`, `/secret` handlers),
  so behaviour and limits are identical.
- `app/telegram.py` — `send_file(..., send_as=…)`: sendVideo / sendAudio /
  sendVoice / sendAnimation besides sendPhoto / sendDocument; the `/sendFile`
  body moves into a shared `perform_send_file()`.
- `app/db.py` — table `mcp_tickets`; read cursor in `lane_state` (`mcp_read_cursor`).
- `/api/session` → `mcpEnabled`; `app/static/app.html` — the dialog.
- Tests `tests/test_mcp.py`: auth (no key / wrong key / disabled / other
  lane's key), Origin check, initialize + version negotiation, tools/list,
  every tool through the fake Telegram, every `sendAs` kind and auto-pick,
  every `get_file` branch (image block, text, voice + transcript, video link),
  isError cases, visibility (no other lane's DMs, no foreign file), `unread`
  cursor, tickets (single use, expiry, wrong lane, disabled lane), flag off → 404.
- Docs: `docs/API.md` (MCP section, `sendAs`), `docs/ADMIN-GUIDE.md` (dialog,
  flag), `docs/WATCHER.md` (note), `docs/INSTALL.md` (flag in env list).
