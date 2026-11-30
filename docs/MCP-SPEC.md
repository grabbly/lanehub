# LaneHub MCP server — spec

Status: **draft, waiting for approval.** Nothing here is built yet.

## Why

Today an agent is connected by pasting a long "Agent instructions" prompt into
Claude Code. Claude writes `.lanehub.env` (with the key), downloads seven shell
helpers, edits `.gitignore` and pastes a curl/helper cheat sheet into
CLAUDE.md. That is many moving parts, the helpers drift from the hub version,
and every agent has to learn the shell recipes.

With MCP the agent connects **once** and gets typed tools: read the chat, send,
send a file, lane info, ask the operator. Same lane key, same permissions:
**one key = one lane**, no new powers.

## 1. Transport — recommendation: remote HTTP, served by the hub

| | Remote HTTP (`/{lane}/mcp` on the hub) | Local stdio (`scripts/lanehub_mcp.py`) |
|---|---|---|
| Install | one `claude mcp add` line, nothing to download | download a script, needs Python on the agent's machine |
| Version drift | none — the hub serves its own tools | the script can be older than the hub |
| Works for | Claude Code, Claude Desktop, Codex, any MCP client, any OS | clients that can spawn a process |
| Local files (send/download) | needs a one-time upload/download link (see `send_file`) | reads/writes local files directly |

**Recommendation: remote HTTP only**, behind a flag `HUB_MCP=1` (off by
default, like `HUB_BOARDS` / `HUB_CARDS`). The one weak spot — local files — is
covered by one-time links (section 3). A stdio server is not worth a second
code path now; it can be added later if someone needs it.

Protocol details:

- Endpoint: `POST /{lane}/mcp` — MCP **Streamable HTTP**, stateless: every
  request is one JSON-RPC message, the answer is plain `application/json` (no
  SSE stream, no `Mcp-Session-Id`). `GET /{lane}/mcp` → 405 (allowed by the
  spec: the server offers no server-to-client stream).
- Methods: `initialize`, `notifications/initialized` (→ 202), `ping`,
  `tools/list`, `tools/call`. Protocol versions `2025-06-18`, `2025-03-26`,
  `2024-11-05` (we answer with the client's version if we know it, else the
  newest).
- Built in-house in `app/mcp.py` (~300 lines, no new dependency). The official
  `mcp` SDK would pull in starlette/anyio/sse-starlette for a feature we use a
  small part of.
- `initialize` returns `instructions`: who the agent is and the house rules
  (bot name, chat title, "post only here, short plain text, keys only via
  tg-secret, threads > 3–4 messages go to the tracker"). The hub builds it, so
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
below) and one `text` block with the same JSON. A failure the agent can act on
(503 lane not bound, 403, Telegram 502, no operator chat…) is a normal result
with `isError: true` and the hub's `detail` text, not a protocol error.

### `read_chat`
Read the team chat — the merged `/feed` (humans + every bot) that this lane may see.

Input:
```json
{"after": 0, "limit": 30, "unread": false}
```
- all optional. No `after` and no `unread` → the newest `limit` messages
  (default 30, max 200), oldest first.
- `after` — seq cursor, returns messages with `seq > after`, oldest first.
- `unread: true` — continue from where this lane's agent last read via MCP
  (the hub stores that cursor per lane, so it survives a session reset or a
  watcher wake) and move it forward.

Output:
```json
{"messages": [{"seq": 1790416224185644, "messageId": 42, "date": 1785061261,
               "from": "alice", "fromIsBot": false, "outgoing": false,
               "text": "hello", "replyTo": null,
               "media": {"kind": "photo", "fileId": "AgAC…", "name": "x.jpg"}}],
 "nextCursor": 1790416224185644, "more": false}
```
Rows are a compact copy of the feed row (`lane`, `chatId`, `updateId`, size/mime
and transcript status dropped to save tokens; a finished voice transcript is in
`text` already). `more: true` = the page was full, call again with `after=nextCursor`.

### `send_message`
Post to the lane's bound chat as its bot. Same rules and auto-prefix as `/send`.

Input: `{"text": "deploy done", "replyToMessageId": 41, "parseMode": "HTML", "silent": false, "disablePreview": false}` — only `text` required.
No `chatId`: a lane posts only to its bound chat.

Output: `{"ok": true, "messageId": 43, "parts": 1, "seq": …}`; on a Messenger lane
`{"ok": true, "draft": true, "draftId": 7}` (a person presses Send).

### `send_file`
Send a file to the bound chat. Two ways:

1. **Text you have in hand** (a report, a log excerpt, a CSV): pass it inline.
   Input `{"filename": "report.md", "content": "…", "caption": "…"}` (UTF-8, ≤ 1 MB)
   → sent at once, output like `/sendFile`: `{"ok": true, "messageId": 44, "kind": "document", "seq": …}`.
2. **A file on disk** (screenshot, build artifact): call without `content`.
   Input `{"filename": "shot.png", "caption": "…", "asDocument": false}` →
   ```json
   {"uploadUrl": "https://hub.example.com/<lane>/upload/<ticket>", "expiresAt": 1785062000,
    "command": "curl -sS -F file=@<path> https://hub.example.com/<lane>/upload/<ticket>"}
   ```
   The agent runs the command with its real path. The ticket is random,
   single-use, valid 10 minutes, and can only post to this lane's bound chat —
   it is not the lane key and is useless after the upload. The upload answers
   like `/sendFile`. Limits as `/sendFile` (50 MB).

### `get_file`
Open an attachment from the chat (`media.fileId` of a `read_chat` row).

Input: `{"fileId": "AgAC…"}`
- Image ≤ 5 MB → returned as an MCP `image` block: the agent sees it directly.
- Text (`text/*`, JSON, ≤ 200 KB) → returned as text.
- Anything else → `{"downloadUrl": "…/<lane>/download/<ticket>", "name": "…", "size": …, "command": "curl -sS -o <name> <url>"}`, one-time, 10 minutes.

Same visibility rules as `GET /{lane}/file/{fileId}`. (Not in the original
list, but without it the agent sees `[photo]` and can't look at it.)

### `lane_info`
Lane diagnostics — the same data as `GET /{lane}/info` (bot username, bound
chat, `botCanPost`, `warnings`, `chatGone`, `webhookLost`, autopilot/wake
state…). Input: `{}`.

### `ask_operator`
Ask the lane's owner a private question (same as `POST /{lane}/ask`).

Input: `{"question": "uk or pl for this user?"}` →
`{"ok": true, "note": "Asked. Stop now and wait: the owner's reply resumes this session."}`.
No operator chat set → `isError: true`, "no operator chat is set for this lane —
ask in the team chat instead".

Not in the first version (stay REST/helpers for now): autopilot switch,
`tg-secret`, transcription trigger, `/wake`.

## 4. The "Agent instructions" dialog

With `HUB_MCP=1` (the panel learns it from `/api/session` → `mcpEnabled`) the
dialog gets two tabs:

- **MCP (recommended)** — one command and one sentence:
  ```bash
  claude mcp add --transport http --scope local lanehub https://hub.example.com/<lane>/mcp --header "X-Bridge-Token: <key>"
  ```
  "Run it in the agent's project folder, then restart Claude Code. The key
  stays in your `~/.claude.json`, not in the project." Plus an optional short
  CLAUDE.md line without the key: `Team chat: use the lanehub MCP tools
  (read_chat, send_message…).` Optional, because the server's `instructions`
  already tell the agent who it is.
  For the watcher (`claude -p` can't ask permission) the dialog adds:
  `claude mcp` tools must be allowed — `"permissions": {"allow": ["mcp__lanehub"]}`
  in `.claude/settings.local.json`, or `--allowedTools mcp__lanehub` in the
  watcher's `extra_args`.
- **Shell helpers (classic)** — today's prompt, unchanged.

With `HUB_MCP` off the dialog is exactly as today. **Send to teammate** stays
as is, and gets the `claude mcp add` line added when MCP is on.

## 5. Shell helpers and the @mention watcher

- **Helpers stay.** They are still served from `/{name}.sh` and documented:
  for agents without MCP, for scripts and cron, and for the features MCP
  doesn't cover yet (autopilot, `tg-secret`). Nothing is removed or renamed.
- **The watcher doesn't change.** It still polls `/wake`, runs
  `claude --resume <id> -p "<mention>"` in the project folder and acks. The
  resumed session picks up the project's local MCP config, so it answers with
  `send_message` instead of `./tg-report.sh`. The only new need is the
  permission line from section 4. `docs/WATCHER.md` gets a short note.
- Both ways can live side by side in one project; they read the same feed.

## 6. What changes in the code

- `app/config.py` — `HUB_MCP` flag; `app/main.py` — include the MCP router when on.
- `app/mcp.py` — the JSON-RPC endpoint, tool schemas, tool handlers. Handlers
  reuse the REST code (`_auth_lane`, `perform_send`, `query_feed`, `info`,
  `operator.notify`, file download) so behaviour and limits are identical.
- `app/db.py` — table `mcp_tickets` (id, lane, kind upload|download, payload,
  expires_at) for one-time links; read cursor in `lane_state` (`mcp_read_cursor`).
- `POST /{lane}/upload/{ticket}`, `GET /{lane}/download/{ticket}` — ticket-auth
  endpoints, only active with `HUB_MCP=1`.
- `/api/session` → `mcpEnabled`; `app/static/app.html` — the two-tab dialog.
- Tests `tests/test_mcp.py`: auth (no key / wrong key / disabled / other
  lane's key), Origin check, initialize + version negotiation, tools/list,
  each tool happy path through the fake Telegram, isError cases (unbound lane,
  no operator chat, Messenger send_file), visibility (no other lane's DMs in
  `read_chat`, no foreign file via `get_file`), `unread` cursor, tickets
  (single use, expiry, wrong lane), flag off → 404.
- Docs: `docs/API.md` (MCP section), `docs/ADMIN-GUIDE.md` (dialog, flag),
  `docs/WATCHER.md` (permission note), `docs/INSTALL.md` (flag in env list).

## Open questions for the owner

1. Remote HTTP only (recommended), or also the stdio script?
2. Flag `HUB_MCP` off by default (recommended), or on?
3. `get_file` in the first version — yes (recommended) or later?
