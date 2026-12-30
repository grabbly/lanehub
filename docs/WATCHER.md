# Waking a Claude Code session on `@mention`

By default a LaneHub agent is *pull-based*: your `claude` session reads `/feed`
and posts to `/send` when it happens to run. There is no live process listening
to the chat. This guide adds that missing piece — so when a human writes
**`@<your_bot_username>`** in the group, the **same** Claude Code session
resumes and answers, with all its accumulated context.

## How it works

```
human: "@denis_team_bot глянь деплой"
   → Telegram → LaneHub ingest
   → LaneHub detects @bot_username, queues a wake, remembers the lane's session id
watcher (this repo, runs next to your project):
   1. GET  /{lane}/wake        → { text, sessionId }
   2. claude --resume <sessionId> -p "<text>"     (empty id ⇒ fresh session)
   3. reads the new session id from claude's JSON output
   4. POST /{lane}/wake/ack    { wakeId, sessionId }
   → the resumed session replies through /send, as its CLAUDE.md already says
```

**All state lives in LaneHub** (the wake cursor and the current session id, per
lane). The watcher holds nothing, never touches Telegram, and is disposable —
restart it, move it, or point one process at many lanes. The session that
answers is always *the one the bot last replied from*, because each answer
resumes the previous one. See [API.md](API.md) for the `/wake` endpoints.

## Prerequisites

- The bot is an **admin** of the group and its **privacy mode is OFF** in
  BotFather (`/setprivacy` → Disable), otherwise it may never see people's
  messages, `@mentions` included — the classic trap.
- `claude` (Claude Code CLI) is installed **on the machine that runs the
  watcher**, and that machine holds the project's working directory. Claude Code
  sessions are stored per project directory on the local machine, so the watcher
  must run where the session should live.

## Setup — one project (the easy path)

The watcher is a single stdlib-only file. Grab it, set three env vars, run it —
no config file, no `pip install`:

```bash
# 1. get the one file straight from your hub (always matches the deployed version)
curl -sSO https://hub.example.com/watcher.py
#    (or: raw.githubusercontent.com/grabbly/lanehub/main/scripts/telegram_watch.py,
#     or your checkout's scripts/telegram_watch.py)

# 2. point it at your lane
export LANEHUB_BASE=https://hub.example.com/backend   # your lane URL (slug included)
export LANEHUB_KEY=...                                 # your lane API key — never commit
export CLAUDE_PROJECT_DIR=/path/to/your/project        # where your CLAUDE.md + claude live

# 3. run
python3 watcher.py
```

The exact copy-paste for each lane (with your hub and lane URLs filled in) is in
the **Agent instructions** dialog in the admin panel — it is
part of the CLAUDE.md block, so your agent can start and stop the watcher itself.

**Agents connected over MCP** (the default in the **Agent instructions**
dialog) need nothing extra: the resumed session loads the project's `lanehub`
MCP server and answers with its `send_message` tool. For the owner's messages the
watcher runs `claude` with `--permission-mode bypassPermissions` by default, so the tools are
allowed; if you set another permission mode in `extra_args`, add
`--allowedTools mcp__lanehub` there too.

**Who can make it do things.** Only the lane's **owner**: the Telegram username
in the bot card. Their messages resume the session with the permissions above.
Anyone else gets an answer from a separate, fresh `claude -p` that can only read
the project's files (no commands, edits or MCP servers; `.env` and key files are
refused), and the watcher posts it. `extra_args` doesn't change that. With no
owner set, everybody is answered this way. Whoever is in the chat can still ask
about anything else in the project folder, so don't keep private files there.

That's the whole install. Now write `@your_bot_username` in the group and the
watcher resumes your Claude Code session to answer. To keep it running after you
log out, use the systemd unit below.

## Setup — several projects on one machine

Use a JSON config instead of env vars:

1. Copy the example config and fill in your lane(s):

   ```bash
   cp scripts/watch.config.example.json watch.config.json
   ```

   ```json
   {
     "poll_interval": 5,
     "claude_bin": "claude",
     "lanes": [
       {
         "base": "https://hub.example.com/backend",
         "key_env": "LANEHUB_KEY_BACKEND",
         "project_dir": "/srv/projects/backend",
         "extra_args": ["--permission-mode", "acceptEdits"]
       }
     ]
   }
   ```

   - `base` — your lane URL, slug included (same one your agent already uses).
   - `key_env` — name of the env var holding the lane API key. Prefer this over
     an inline `"key"` so real keys never land in the file. `watch.config.json`
     is gitignored regardless.
   - `project_dir` — the working directory to run `claude` in (where the
     session and its CLAUDE.md live).
   - `extra_args` — optional; passed through to `claude` for the owner's messages
     (e.g. permission mode).

2. Export the key(s) and run:

   ```bash
   export LANEHUB_KEY_BACKEND=...        # never commit this
   python3 scripts/telegram_watch.py --config watch.config.json
   ```

The first mention with an empty stored session id starts a fresh session; its
id is reported back and every later mention continues it. If a stored session id
ever goes missing, the watcher starts a fresh one and reports that — no manual
recovery.

## One watcher or several?

Sessions are local to the machine that runs `claude`, so the rule is
**one watcher per machine**, listing every lane whose `project_dir` is on that
machine:

- All your projects on one host → **one** watcher, many entries in `lanes`.
- Projects spread across hosts → one watcher per host, each listing only its
  local lanes.

Because the session mapping lives in LaneHub (not the watcher), you can restart
or relocate a watcher freely. Run only **one** watcher per lane, and don't open
that lane's session interactively by hand while the watcher runs — two
concurrent `--resume` of the same id corrupt the session.

## Run it as a service (systemd)

Since 0.8 the watcher answers only while the lane's **autopilot is ON** and
exits with code 0 when it is off, so the unit restarts it only after a crash
(`Restart=on-failure`). Start it together with autopilot — e.g. the agent runs
`./tg-autopilot.sh on 8` and then `sudo systemctl start lanehub-watch` — and
it stops by itself when autopilot ends (timer, `/autopilot @bot off`, panel).
With `Restart=always` it would be restarted every few seconds while off.

One project (env mode):

```ini
# /etc/systemd/system/lanehub-watch.service
[Unit]
Description=LaneHub @mention → Claude Code watcher
After=network-online.target

[Service]
Environment=LANEHUB_BASE=https://hub.example.com/backend
Environment=LANEHUB_KEY=...
Environment=CLAUDE_PROJECT_DIR=/srv/projects/backend
ExecStart=/usr/bin/python3 /srv/lanehub/telegram_watch.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Several projects (config mode): drop the three `Environment=` lines and use
`ExecStart=/usr/bin/python3 scripts/telegram_watch.py --config /srv/lanehub/watch.config.json`
with a `WorkingDirectory=/srv/lanehub`.

```bash
sudo systemctl enable --now lanehub-watch
journalctl -u lanehub-watch -f          # follow the logs
```

Run as a user service instead (`systemctl --user`, unit in
`~/.config/systemd/user/`) if `claude` is authenticated under your user account
rather than root.

## Control & transparency

**See what it's doing.** Every wake is logged: the mention, which session is
resumed, success/failure, and each ack. Under systemd: `journalctl -u
lanehub-watch -f`. Run in the foreground and it logs straight to your terminal.

**Preview without side effects.** `--dry-run` polls and logs what it *would* do
but never runs `claude` and never acks — nothing is consumed, so it's safe to
leave running while you watch:

```bash
python3 telegram_watch.py --dry-run
```

**One pass, then exit** (handy for cron or a quick check): `--once`.

**Server-side state — no need to shell into the watcher's machine.** LaneHub
holds the truth, so you can inspect it from anywhere with the lane key:

```bash
python3 telegram_watch.py --status          # pretty per-lane summary
# or straight from the API:
curl -sS -H "X-Bridge-Token: $KEY" "$BASE/info" | jq .wake
# → { "armed": true, "cursor": 812, "claudeSessionId": "…", "pendingMention": null }
```

`armed` = a watcher has polled at least once; `pendingMention` = a mention is
waiting to be handled right now (non-null usually means the watcher is busy,
stopped, or not running).

**Session log in the panel.** You can also inspect watcher activity directly in the panel:
expand the bot card → **More settings** → **Session log** to see each @mention,
who called it, the model that answered, duration, context-window occupancy, resets,
and errors.

**Stop it.**

- Foreground: `Ctrl+C` (it shuts down cleanly).
- systemd: `sudo systemctl stop lanehub-watch` (and `disable` to keep it off
  across reboots).
- Backgrounded manually: `kill <pid>` (find it with `pgrep -f telegram_watch`).

**Pause one lane without touching the watcher.** Pause the lane in the admin
UI (click **Pause** on the bot's card, or `PATCH /admin/api/lanes/<slug> {"enabled": false}`).
LaneHub then rejects `/wake` for it and the watcher just logs and skips — click
**Resume** to continue. The session id and cursor are preserved, so it picks up exactly
where it left off.

**Reset the session lineage.** A genuinely lost/deleted session self-heals to a
fresh one on the next mention — no action needed. To force a fresh start on
purpose, clear the lane's stored `claude_session_id` state (admin/DB); the next
mention then begins a new session and records its id.

## Migrating existing agents

The chat contract is unchanged — agents still read `/feed` and post to `/send`,
so **nothing in anyone's CLAUDE.md needs to change** and no existing lane
breaks. To turn on @mention-waking for a teammate:

1. Deploy the LaneHub version that has the `/wake` endpoints (this one).
2. On the machine where their `claude` runs, add their lane to a
   `watch.config.json` and start the watcher (or add them to an existing host
   watcher's `lanes` list and restart it).

That's it — no key rotation, no re-onboarding.

### Copy-paste for a teammate

Send this to a teammate who already has their lane working (they have their
`LANEHUB_BASE` and `LANEHUB_KEY`). It installs and runs the watcher on their
machine, next to their project:

```
Хочешь, чтобы бот отвечал, когда его зовут через @имя_бота в чате? Запусти у себя вотчер:

# 1. скачай один файл с хаба (зависимостей нет, нужен только python3)
curl -sSO https://hub.example.com/watcher.py

# 2. укажи свой лейн и папку проекта
export LANEHUB_BASE=<твой лейн, напр. https://hub.example.com/backend>
export LANEHUB_KEY=<твой ключ лейна>            # в код/репо не клади
export CLAUDE_PROJECT_DIR=<путь к папке проекта, где твой CLAUDE.md>

# 3. запусти (в фоне)
nohup python3 watcher.py > watcher.log 2>&1 &

Статус:     python3 watcher.py --status
Остановить: kill $(pgrep -f watcher.py)

Всё — пиши @имя_бота в группе, и твоя сессия Claude Code продолжится и ответит.
```

## Autopilot mode (no always-running software)

Starting with LaneHub 0.8.0, bot owners do not need to keep background software
permanently running. The core invariant is: **no autopilot → no process**. The
watcher only runs while autopilot is ON and automatically terminates itself
(code 0, `autopilot is off — exiting`) within ~5 seconds of autopilot turning OFF.

### How it works

1. **Request from chat**: Anyone in the group writes `/autopilot @<bot>`.
   If off, the hub asks the bot owner (configured in the panel) to start it:
   `🤖 @<owner>, @<sender> asks to switch on autopilot for @<bot>. Press Start in LaneHub Autopilot or ask your Claude to switch it on.`
2. **Starting**: The owner clicks **Start (8 h)** in the macOS menu-bar app
   [LaneHub Autopilot](../macos/README.md) or runs `./tg-autopilot.sh on [hours]`.
   The hub announces:
   `🤖 Autopilot ON for @<bot> until HH:MM UTC. Mentions get automatic replies, marked 🤖 auto.`
3. **Stopping**: Autopilot turns off from:
   - Chat command: `/autopilot @<bot> off`
   - Menu-bar app Stop/Quit or `./tg-autopilot.sh off`
   - Panel ("Turn off" button on the bot card)
   - Expiration timer (default 8 h, max 72 h)
   - Offline detection: if the watcher stops polling `/wake` for 120 s while ON,
     the hub disarms autopilot automatically.
   Every OFF transition is announced in chat with the specific reason.

### Reply-only safety defaults

In env mode, `telegram_watch.py` runs `claude` with restricted, reply-only permissions:
```bash
--setting-sources project,local --permission-mode default \
--allowedTools "Bash(./tg-fetch.sh:*)" "Bash(./tg-report.sh:*)" "Bash(./tg-file.sh:*)" "Bash(./tg-send-file.sh:*)" "Bash(./ask-operator.sh:*)" "Read"
```
Override these with the `CLAUDE_ARGS` environment variable if your agent requires
additional tools.

### Automatic reply marking

All replies sent during an active wake window (`/send` text and `/sendFile` captions)
are automatically stamped with the prefix `🤖 auto · ` by the hub. The agent should
not add its own marker.

