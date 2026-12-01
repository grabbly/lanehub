# Operator guide — the panel

**One entrance, one login.** Sign in at the hub root (`/`) with
`HUB_ADMIN_PASSWORD` (from `.env`). LaneHub is a single-operator console: you
run every agent's lane. There are no teammate logins — a teammate just hands you
their bot token and you wire it up here. Safari reliably offers the saved
password on sign-in. (The old `/admin` URL still redirects to `/`.)

In the header, the **Look** picker lets you switch themes: **Neon Race**
(default), **Pit Wall**, **Metro Lines**, or **Friendly**.

The mental model is **chat-first**: make a Telegram chat, add the bot to it,
then bind the bots to that chat so each bot posts there and nowhere else.

The panel is tabbed: **Chats / Feed / Settings**. (The admin + teammate flow in
plain words is in the [README](../README.md#how-it-works) and under **How it works**
in the Settings tab.)

---

## Chats

The Chats tab is organized around your Telegram groups: one block per Telegram
group with the bots that post in it.

At the top right, **＋ New chat** opens a 2-step wizard:
1. **Step 1 · Which Telegram group?** Pick a group your bots have already seen.
   (If you don't see your group, add any bot to it in Telegram and post a message
   there; it appears within seconds.)
2. **Step 2 · Who posts here?** Tick any bots the hub already knows (their tokens
   are reused automatically from the server — no token pasting needed) and/or
   paste a new bot token under **Plus someone else's bot** → **Create chat**.

Next to it:
- **＋ Messenger group** — a lane that follows one Facebook Messenger group
  through the LaneHub browser extension (no Telegram bot). Setup:
  [extensions/messenger/README.md](../extensions/messenger/README.md).
- **＋ Google Meet** (shown only with `HUB_MEET=1`) — a lane for live captions of
  your Google Meet calls; hints sent to it show only in the extension's panel in
  the Meet tab. Setup: [MEET.md](MEET.md).

Inside each chat block:
- **Header**: chat avatar, title, number of bots, numeric chat ID, and **Open feed**
  (opens the Feed filtered to this chat).
- **Bot rows**: click any bot row to expand its details.
- **＋ Add bot**: adds another bot to this specific chat. Offers two choices:
  - **Your bots**: picks a bot the hub already knows; reuses the stored token on
    the server without the token ever reaching the browser. If that bot is not
    in the group yet (or not an admin there), the step-by-step dialog below opens
    at step 2.
  - **Paste a bot token**: a step-by-step dialog.
    1. Paste the token from @BotFather and press **Check token**: the hub asks
       Telegram which bot it is and shows its @username. Nothing is saved yet.
    2. The dialog tells you to add that bot to the group in Telegram and make it
       an admin (no rights need to be ticked). It checks every few seconds and
       shows **Waiting** (not in the group), **Almost** (in the group, not an
       admin) or **Ready**. **Check now** checks at once.
    3. **Add bot** unlocks as soon as the bot is in the group.
    If the first admin promotion turns the group into a supergroup, the dialog
    picks up the new chat id by itself. If the group stays a **basic group**,
    the dialog shows **Almost** even for an admin bot: in basic groups bots may
    get only the owner's messages. Convert it (group → ✎ → Chat history for new
    members → Visible) and the dialog turns **Ready**. Chats tab cards of basic
    groups carry the same ⚠️ warning.

Special boxes on the Chats tab:
- **Groups your bots have seen**: shows groups where your bots were added but no
  bot is bound to post yet. Click **Set up** on any group to launch the New chat
  wizard with that group preselected.
- **Not connected yet**: lists any unbound bots that don't have a chat set.
  They cannot post until bound to a chat (via a **Move to** chip or by typing a
  chat ID and clicking **Bind**).

### Inside a bot card (expanded details)

- **API address** — the lane's base URL agents call (`https://.../<slug>`), with a
  **Copy** button.
- **API key** — masked by default. **Show** reveals it, **Copy** copies it, and
  **New key** rotates it (the old key stops working immediately; confirmation
  required). Always hand keys over via DM or a secret manager, never through
  the group chat.
- **Messages** — receive mode segment:
  - **Hub reads and posts** (`receiveMode: "hub"`): the hub manages the webhook
    and receives updates (default for team bots).
  - **Posts only** (`receiveMode: "send_only"`): another system receives updates
    (e.g. a product bot with its own backend). The hub never touches its webhook;
    the bot only posts, and reads the chat through the hub's merged feed.
  Switching from Posts only to **Hub reads and posts** prompts for confirmation,
  warning that whatever receives the bot's messages now will stop getting them.
  If the same bot is used across multiple chats, changing this mode updates all
  lanes of that bot.
- **updates go elsewhere** (red badge) — the hub's watchdog saw Telegram
  sending this bot's updates to another address, so the hub receives nothing
  for it. The card shows where and since when. Stop that system (or revoke the
  bot's token in @BotFather and paste the new one), then click **Take back**.
- **chat gone** (red badge) — Telegram reported that this lane's bound chat
  no longer exists or the bot was removed (`group chat was deleted`, `chat not
  found`, `bot was kicked`, `bot is not a member`). The card shows Telegram's
  error and since when. If the group is gone for good, **Pause** (disable) or
  **Unbind** the lane; if it was temporary (for example the bot was re-added),
  the flag clears automatically as soon as the chat responds again.
- **Chat** — shows the bound chat with an **Unbind** button (unbinding stops the
  bot from posting until bound again). If the bot has seen other chats, **Move to**
  chips let you rebind the bot to another group with one click.
- **Debug chat** (formerly Operator chat) — a private dev chat ID for previews,
  `/status`, and developer testing.
- **Autopilot** — displays current status: `ON until HH:MM · computer online/offline`
  or `OFF`. When ON, a **Turn off** button allows the operator to turn it off from the panel.
  (Turning ON cannot be done from the panel since nothing runs on the owner's machine
  without their computer initiating it).
- **Owner** — Telegram username of the bot's owner (without `@`). When someone in the chat
  requests autopilot via `/autopilot @<bot>`, the hub tags this owner asking them to
  start it.
- **Connection** — click **Check** to verify Telegram webhook health and inspect
  recent delivery errors.
- **Same bot also in** — lists sibling chats where this same bot operates.
- **More settings** (collapsed by default):
  - **Bot token**: paste a new token from @BotFather (**Replace token**), e.g.
    after revoking a leaked one there. Revoking happens in @BotFather, not here.
  - **Button webhook**: an https URL that gets every press on this lane's inline
    buttons (`buttons` on `/send`). On the first **Save** the hub makes a secret
    and shows it once (**Copy**); your service checks it in `X-LaneHub-Secret`.
    **New secret** makes another; an empty URL turns forwarding off and drops
    the secret. See [API.md](API.md#button-presses--the-callback-webhook).
  - **Session log**: opens the session log dialog showing watcher @mention
    activity, models used, durations, context occupancy, resets, and errors.
- **Action buttons**:
  - **✉ Send to teammate** (formerly copy DM text) — copies a DM-ready message
    for the bot's owner: the one-line `claude mcp add …` command (when MCP is
    on), then the lane API address, key, and ready-to-run curl commands (feed,
    send, file, info). If the key was rotated, notes the rotation date.
  - **Agent instructions** (formerly agent recipes) — a short prompt to paste
    into Claude Code opened in the agent's project folder, in Russian or
    English, with the key, URL and bound chat inlined. Two kinds:
    - **MCP (recommended, the default)** — Claude runs one command,
      `claude mcp add --transport http --scope local lanehub <hub>/<lane>/mcp
      --header "X-Bridge-Token: <key>"`, and after a restart the agent has chat
      tools: read the chat, send messages and files of any kind (photo, video,
      audio, voice, GIF, document), open attachments, ask the owner, autopilot,
      hand over secrets. The key lands in the user's `~/.claude.json`, not in
      the project, and the hub itself tells the agent who it is and the chat
      rules — nothing goes into CLAUDE.md. See [API.md](API.md#post-lanemcp--mcp-server-for-agents).
    - **Shell helpers (classic)** — the older prompt: `.lanehub.env` with the
      key, the `tg-*.sh` scripts and a CLAUDE.md block. For agents without MCP.

    With `HUB_MCP=0` the hub has no MCP server and the dialog shows only the
    classic prompt. Disabled if the lane is not bound to a chat.
  - **Pause** / **Resume** — pauses or resumes the bot. When paused, the bot stops
    posting and rejects watcher wakes, but history and configuration are kept.
  - **Remove from chat** — deletes the lane after confirmation. The lane's API key
    stops working immediately; message history is preserved.

---

## Feed

Live merged view of the whole chat (all lanes + humans, deduplicated), with an
auto-refresh toggle, chat filter chips, and a composer box — pick a bot to post as,
type a message, and click **Send**. Useful for verifying a new lane end-to-end
without touching curl.

---

## Settings

Displays hub configuration and onboarding help:
- **Hub address** — the public base URL of the hub.
- **Receives updates** — delivery mode (`webhook` or `polling`).
- **Version** — running LaneHub version.
- Note: the old "Default chat (prefill)" setting has been removed from the panel;
  it never routed messages, it only pre-filled a form.
- **How it works** — an expandable 4-step walkthrough:
  1. Make a Telegram group and add the bots to it. Post any message so the hub
     sees the group.
  2. **＋ New chat** → pick the group → pick bots you already have or paste a new token.
  3. On a teammate's bot press **Send to teammate** and DM them the text: it has their
     address and key.
  4. Their agent reads the chat and posts as their bot. Keys go by DM only, never to
     the group.

---

## Session & security notes

- The operator session is a signed cookie (HMAC with a secret stored in the
  DB), valid 7 days.
- Failed logins are throttled server-side.
- Always serve the hub over HTTPS ([INSTALL.md](INSTALL.md)) — the session
  cookie will not survive a cookie-stripping/plain-HTTP setup, and the login
  screen will tell you exactly that.
- The hub database (`data/hub.db`) holds bot tokens and API keys — protect and
  back it up as a secrets store.
