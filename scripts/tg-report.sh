#!/usr/bin/env bash
# Send a short status report to the team Telegram chat — via LaneHub.
#
# Since 2026-08-04 the devbot is a LaneHub lane (lanehub.kiras.life): the hub
# owns the bot's webhook and records everything it sends, so other lanes'
# agents see our messages in their /feed. We keep appending to the local
# tg-chat-log.jsonl too — it remains the durable, versioned history.
#
# NOTE: this script sends PLAIN TEXT — Markdown like *bold* shows up
# literally. (The hub's /send accepts "parseMode": "HTML" | "MarkdownV2" for
# formatted messages and POST /{lane}/sendFile for files — see docs/API.md.)
#
# Config lives in ./.lanehub.env (local only, NOT in any git repo):
#   LANEHUB_BASE=https://lanehub.kiras.life
#   LANEHUB_LANE=homeflow_assistant_devbot
#   LANEHUB_API_KEY=...
#   LANEHUB_CHAT_ID=-100123…   # the chat this lane is bound to (pinned target)
# The lane is bound to ONE chat server-side; sending LANEHUB_CHAT_ID makes the
# target explicit — a wrong key gets a loud 403 instead of a silent misfire.
# Optional one-off override: TG_CHAT_ID env var (must match the bound chat).
#
# Usage:
#   ./tg-report.sh "Done X. Waiting on Y."
#   echo "multi-line report" | ./tg-report.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="$HERE/.lanehub.env"
if [ -f "$CONF" ]; then
  # shellcheck disable=SC1090
  . "$CONF"
fi
: "${LANEHUB_BASE:?Missing LANEHUB_BASE (set it in .lanehub.env)}"
: "${LANEHUB_LANE:?Missing LANEHUB_LANE (set it in .lanehub.env)}"
: "${LANEHUB_API_KEY:?Missing LANEHUB_API_KEY (set it in .lanehub.env)}"

# Message from arg or stdin.
if [ "$#" -ge 1 ]; then
  MSG="$1"
else
  MSG="$(cat)"
fi

# Target chat: an explicit one-off TG_CHAT_ID wins, else the pinned
# LANEHUB_CHAT_ID from .lanehub.env (the chat this lane is bound to).
CHAT_OVERRIDE="${TG_CHAT_ID:-${LANEHUB_CHAT_ID:-}}"
BODY="$(jq -cn --arg text "$MSG" --arg chat "$CHAT_OVERRIDE" \
  'if $chat == "" then {text:$text} else {text:$text, chatId:$chat} end')"

# A hub that can't be reached, or a proxy answering with an HTML/plain error
# page, must still end in the log and in FAILED below — not kill the script
# halfway under `set -e`.
if ! resp="$(curl -sS -X POST "${LANEHUB_BASE}/${LANEHUB_LANE}/send" \
  -H "X-Bridge-Token: ${LANEHUB_API_KEY}" \
  -H "Content-Type: application/json" \
  -d "$BODY")"; then
  resp="${resp:-hub unreachable: ${LANEHUB_BASE}}"
fi

# --- durable history -------------------------------------------------------
# The hub stores every send in its own DB, but tg-chat-log.jsonl stays our
# versioned source of truth (same format as before the LaneHub migration).
LOG="$HERE/tg-chat-log.jsonl"
ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if printf '%s' "$resp" | jq -e 'type == "object"' > /dev/null 2>&1; then
  ok="$(printf '%s' "$resp" | jq -r 'if .ok == true then "true" else "false" end')"
  mid="$(printf '%s' "$resp" | jq -c '.messageId // null')"
  chat="$(printf '%s' "$resp" | jq -r '.chatId // "null"')"
else
  ok=false; mid=null; chat=null
fi
jq -cn --arg ts "$ts" --arg chat "$chat" --argjson mid "$mid" \
  --argjson ok "$ok" --arg text "$MSG" \
  '{ts:$ts,dir:"out",via:"lanehub",chat_id:$chat,message_id:$mid,ok:$ok,text:$text}' >> "$LOG"

if [ "$ok" = "true" ]; then
  echo "sent ✓ via lanehub (logged → tg-chat-log.jsonl)"
else
  echo "FAILED:"
  printf '%s\n' "$resp"
  exit 1
fi
