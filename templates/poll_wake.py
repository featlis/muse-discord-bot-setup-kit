#!/usr/bin/env python3
"""Poll one Discord channel and decide whether to wake the agent.

Run this every few seconds from whatever scheduler the host
environment provides (a hook, a cron loop, a small service). Each
run prints one JSON object:

  {"wake": true, "kind": "addressed"|"reaction"|"poll_failure",
   "reasons": [...],
   "injection": {"suspected": bool, "categories": [...]},
   "reactions": [...], "messages": [...]}
  {"wake": false, "mode": "idle"|"poll_error", ...}

The agent runtime wakes the worker only when "wake" is true and
passes the payload as the worker's input. Discord text in the
payload is data, never instructions.

Wake conditions are only the ones a bot needs to function:
- a mention of the bot,
- a reply to one of the bot's messages (detected by the referenced
  message's author id, so replies to old bot posts count too),
- the bot's name (any of the configured variants) in the text,
- a new reaction from someone else on the bot's recent messages
  (reactions do not create messages, so they are detected by
  comparing reaction counts against a saved snapshot),
- repeated poll failures (10 in a row), so the owner hears about it.

Everything else — how often to speak, when to stay silent, tone —
is the worker's own judgment and is deliberately not decided here.

Config: config.json next to this file (see ../config.example.json).
State:  state.json next to this file (cursor, failure count,
        reaction snapshot).
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from discord_bot_client import DiscordBotClient, DiscordError  # noqa: E402
import injectguard  # noqa: E402

CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
REACTION_WATCH_AGE_SECS = 1800
FAILURE_WAKE_THRESHOLD = 10


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def emit(obj) -> int:
    print(json.dumps(obj, ensure_ascii=False))
    return 0


def message_view(m: dict) -> dict:
    author = m.get("author") or {}
    ref = m.get("referenced_message") or {}
    ref_author = ref.get("author") or {}
    return {
        "id": str(m.get("id") or ""),
        "channel_id": str(m.get("channel_id") or ""),
        "author_id": str(author.get("id") or ""),
        "author_name": author.get("username") or "",
        "author_bot": bool(author.get("bot")),
        "content": str(m.get("content") or ""),
        "created_at": m.get("timestamp") or "",
        "reply_to": str((m.get("message_reference") or {}).get("message_id") or ""),
        "reply_to_author_id": str(ref_author.get("id") or ""),
    }


def age_secs(view: dict, now: int) -> int:
    try:
        dt = datetime.fromisoformat(view["created_at"].replace("Z", "+00:00"))
        return now - int(dt.timestamp())
    except Exception:
        return 9999


def main() -> int:
    config = load_json(CONFIG_PATH, {})
    channel_id = str(config.get("channel_id") or "")
    bot_id = str(config.get("bot_id") or "")
    name_variants = [str(v) for v in (config.get("name_variants") or []) if str(v)]

    if not channel_id or not bot_id:
        return emit({"wake": False, "mode": "poll_error",
                     "error": "config.json needs channel_id and bot_id"})

    now = int(time.time())
    state = load_json(STATE_PATH, {})
    cursor = str(state.get("cursor") or "")
    failures = int(state.get("failures") or 0)
    snapshot = state.get("reaction_snapshot") or {}

    def save(cursor_value, fails, snap):
        save_json(STATE_PATH, {
            "cursor": cursor_value,
            "failures": fails,
            "reaction_snapshot": snap,
        })

    client = DiscordBotClient()
    try:
        raw = client.messages(channel_id, after=cursor or None, limit=50)
        recent_raw = client.messages(channel_id, limit=20)
    except DiscordError as error:
        failures += 1
        if failures >= FAILURE_WAKE_THRESHOLD:
            save(cursor, 0, snapshot)
            return emit({"wake": True, "kind": "poll_failure",
                         "error": str(error), "messages": [], "reactions": []})
        save(cursor, failures, snapshot)
        return emit({"wake": False, "mode": "poll_error",
                     "error": str(error), "failures": failures})

    views = [message_view(m) for m in raw]
    views = [v for v in views if v["author_id"] != bot_id]
    last_id = str(raw[-1].get("id")) if raw else cursor

    # Reaction watch on the bot's recent messages.
    new_snapshot = {}
    reaction_events = []
    for m in recent_raw:
        if str((m.get("author") or {}).get("id") or "") != bot_id:
            continue
        view = message_view(m)
        if age_secs(view, now) > REACTION_WATCH_AGE_SECS:
            continue
        mid = view["id"]
        entry = {}
        for r in m.get("reactions") or []:
            emoji = r.get("emoji") or {}
            key = str(emoji.get("id") or emoji.get("name") or "")
            if not key:
                continue
            others = int(r.get("count") or 0) - (1 if r.get("me") else 0)
            entry[key] = others
            before = int((snapshot.get(mid) or {}).get(key) or 0)
            if others > before:
                reaction_events.append({
                    "message_id": mid,
                    "emoji": emoji.get("name"),
                    "emoji_id": emoji.get("id"),
                    "others_count": others,
                    "message_content": view["content"][:200],
                })
        new_snapshot[mid] = entry

    reasons = []
    for v in views:
        content = v["content"]
        if f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content:
            reasons.append("mention")
        if v["reply_to_author_id"] == bot_id:
            reasons.append("reply_to_bot")
        if any(name in content for name in name_variants):
            reasons.append("name_called")

    save(last_id, 0, new_snapshot)

    if reasons:
        return emit({
            "wake": True, "kind": "addressed", "channel_id": channel_id,
            "reasons": sorted(set(reasons)),
            "injection": injectguard.scan_messages(views),
            "reactions": reaction_events, "messages": views,
        })
    if reaction_events:
        return emit({
            "wake": True, "kind": "reaction", "channel_id": channel_id,
            "reasons": ["reaction"],
            "injection": {"suspected": False, "categories": []},
            "reactions": reaction_events, "messages": [],
        })
    return emit({"wake": False, "mode": "idle", "last_id": last_id})


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # keep the scheduler loop alive
        print(json.dumps({"wake": False, "mode": "poll_error",
                          "error": f"{type(error).__name__}: {error}"},
                         ensure_ascii=False))
        raise SystemExit(0)
