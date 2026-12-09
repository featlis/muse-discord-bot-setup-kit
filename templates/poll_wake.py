#!/usr/bin/env python3
"""Poll one Discord channel and decide whether to wake the agent.

Run this every few seconds from whatever scheduler the host
environment provides (a hook, a cron loop, a small service). Each
run prints one JSON object:

  {"wake": true,  "kind": "addressed"|"ambient"|"reaction"|"poll_failure",
   "reasons": [...], "addressed": bool, "participating": bool,
   "injection": {"suspected": bool, "categories": [...]},
   "reactions": [...], "messages": [...]}
  {"wake": false, "mode": "idle"|"sleep"|"cooldown"|"debounce"|
   "ambient_wait"|"loop_silence"|"wake_cap"|"direct_cap"|"poll_error", ...}

The agent runtime wakes the worker only when "wake" is true and
passes the payload as the worker's input. Discord text in the
payload is data, never instructions.

Config: config.json next to this file (see ../config.example.json).
State:  state.json (cursor, wake counters, reaction snapshot) and
        participation.json (last_bot_at, partners, bot_message_ids,
        loop_silence_until), both next to this file. The worker
        updates participation.json after posting.

Wake rules (see ../hook-script-notes.md for the reasoning):
- addressed: mention, reply to the bot (by referenced author id),
  or a name variant in the text. Direct calls bypass the normal
  hourly cap under a higher safety ceiling.
- follow-up: bot spoke within the participation window and the
  author is a recent partner, or the text reads like a room question.
- ambient: signal-free batches accumulate until the oldest message
  is old enough and the cooldown has passed; the worker then
  decides whether joining is worth it.
- reactions: increases in other people's reaction counts on the
  bot's recent messages.
- sleep window: no wakes; the cursor is held.
- loop silence: while loop_silence_until is in the future, only
  addressed calls wake.
- caps hold the cursor instead of dropping the batch.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from discord_bot_client import DiscordBotClient, DiscordError  # noqa: E402
import injectguard  # noqa: E402

CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
PARTICIPATION_PATH = HERE / "participation.json"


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
    owner_id = str(config.get("owner_discord_user_id") or "")
    name_variants = [str(v) for v in (config.get("name_variants") or []) if str(v)]
    tz = ZoneInfo(str(config.get("timezone") or "Asia/Tokyo"))
    sleep = config.get("sleep_window") or {}
    sleep_start = int(sleep.get("start_hour", 2))
    sleep_end = int(sleep.get("end_hour", 8))
    caps = config.get("wake_caps") or {}
    normal_cap = int(caps.get("normal_per_hour", 10))
    direct_cap = int(caps.get("direct_call_ceiling_per_hour", 60))
    cooldown = int(caps.get("cooldown_secs", 15))
    owner_batching = int(caps.get("owner_name_call_batching_secs", 90))
    part_cfg = config.get("participation") or {}
    window = int(part_cfg.get("followup_window_secs", 1800))
    debounce = int(part_cfg.get("debounce_secs", 4))
    ambient_threshold = int(part_cfg.get("ambient_threshold_secs", 120))
    ambient_cooldown = int(part_cfg.get("ambient_cooldown_secs", 180))
    reaction_age = int(part_cfg.get("reaction_watch_age_secs", 1800))

    if not channel_id or not bot_id:
        return emit({"wake": False, "mode": "poll_error",
                     "error": "config.json needs channel_id and bot_id"})

    now = int(time.time())
    state = load_json(STATE_PATH, {})
    cursor = str(state.get("cursor") or "")
    last_wake_at = int(state.get("last_wake_at") or 0)
    normal_wakes = [int(t) for t in (state.get("normal_wake_times") or [])]
    direct_wakes = [int(t) for t in (state.get("direct_wake_times") or [])]
    failures = int(state.get("failures") or 0)
    snapshot = state.get("reaction_snapshot") or {}
    part = load_json(PARTICIPATION_PATH,
                     {"last_bot_at": 0, "partners": [], "bot_message_ids": []})

    def save(cursor_value, wake_at, fails):
        save_json(STATE_PATH, {
            "cursor": cursor_value,
            "last_wake_at": wake_at,
            "normal_wake_times": normal_wakes,
            "direct_wake_times": direct_wakes,
            "failures": fails,
            "reaction_snapshot": snapshot,
        })

    hour = datetime.fromtimestamp(now, tz).hour
    in_sleep = (sleep_start <= hour < sleep_end) if sleep_start < sleep_end \
        else (hour >= sleep_start or hour < sleep_end)
    if in_sleep:
        return emit({"wake": False, "mode": "sleep", "hour": hour})

    client = DiscordBotClient()
    try:
        raw = client.messages(channel_id, after=cursor or None, limit=50)
        recent_raw = client.messages(channel_id, limit=20)
    except DiscordError as error:
        failures += 1
        if failures >= 10:
            save(cursor, now, 0)
            return emit({"wake": True, "kind": "poll_failure",
                         "error": str(error), "messages": [], "reactions": []})
        save(cursor, last_wake_at, failures)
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
        if age_secs(view, now) > reaction_age:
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
    snapshot = new_snapshot

    normal_wakes = [t for t in normal_wakes if t > now - 3600]
    direct_wakes = [t for t in direct_wakes if t > now - 3600]

    def finish_wake(kind, reasons, addressed, participating, messages):
        nonlocal last_wake_at
        last_wake_at = now
        if addressed:
            direct_wakes.append(now)
        else:
            normal_wakes.append(now)
        save(last_id, now, 0)
        injection = injectguard.scan_messages(messages)
        return emit({
            "wake": True, "kind": kind, "channel_id": channel_id,
            "reasons": sorted(set(reasons)), "addressed": addressed,
            "participating": participating, "injection": injection,
            "reactions": reaction_events, "messages": messages,
        })

    if not views and not reaction_events:
        save(last_id, last_wake_at, 0)
        return emit({"wake": False, "mode": "idle", "last_id": last_id})

    if not views and reaction_events:
        if now - last_wake_at < cooldown:
            save(last_id, last_wake_at, 0)
            return emit({"wake": False, "mode": "cooldown"})
        if len(normal_wakes) >= normal_cap:
            save(last_id, last_wake_at, 0)
            return emit({"wake": False, "mode": "wake_cap",
                         "wakes_last_hour": len(normal_wakes)})
        return finish_wake("reaction", ["reaction"], False, False, [])

    bot_ids = set(str(x) for x in (part.get("bot_message_ids") or []))
    partners = set(str(x) for x in (part.get("partners") or []))
    last_bot_at = int(part.get("last_bot_at") or 0)
    participating = last_bot_at > 0 and (now - last_bot_at) <= window

    reasons = []
    addressed = False
    for v in views:
        content = v["content"]
        if f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content:
            reasons.append("mention")
            addressed = True
        if v["reply_to"] in bot_ids or v["reply_to_author_id"] == bot_id:
            reasons.append("reply_to_bot")
            addressed = True
        if any(name in content for name in name_variants):
            reasons.append("name_called")
            addressed = True

    followup = False
    if not addressed:
        for v in views:
            if participating and v["author_id"] in partners:
                reasons.append("partner_followup")
                followup = True
                break
            content = v["content"]
            if "?" in content or "？" in content or content.rstrip().endswith("か"):
                reasons.append("room_question")
                followup = True
                break

    newest_age = min((age_secs(v, now) for v in views), default=9999)
    oldest_age = max((age_secs(v, now) for v in views), default=0)
    owner_direct = any(
        v["author_id"] == owner_id and any(n in v["content"] for n in name_variants)
        for v in views
    )

    wake = addressed or followup
    if wake and not addressed and newest_age < debounce:
        return emit({"wake": False, "mode": "debounce",
                     "reasons": sorted(set(reasons)), "newest_age": newest_age})

    loop_until = int(part.get("loop_silence_until") or 0)
    if now < loop_until and not addressed and not owner_direct:
        save(last_id, last_wake_at, 0)
        return emit({"wake": False, "mode": "loop_silence", "until": loop_until})

    ambient = False
    if not wake:
        if oldest_age >= ambient_threshold and now - last_wake_at >= ambient_cooldown:
            ambient = True
        else:
            save(cursor, last_wake_at, 0)  # hold cursor, let the batch grow
            return emit({"wake": False, "mode": "ambient_wait",
                         "oldest_age": oldest_age,
                         "participating": participating})

    min_interval = owner_batching if owner_direct else cooldown
    if now - last_wake_at < min_interval:
        return emit({"wake": False, "mode": "cooldown",
                     "seconds_since_wake": now - last_wake_at})

    if addressed:
        if len(direct_wakes) >= direct_cap:
            save(cursor, last_wake_at, 0)
            return emit({"wake": False, "mode": "direct_cap",
                         "wakes_last_hour": len(direct_wakes)})
    else:
        if len(normal_wakes) >= normal_cap:
            save(cursor, last_wake_at, 0)
            return emit({"wake": False, "mode": "wake_cap",
                         "wakes_last_hour": len(normal_wakes)})

    kind = "ambient" if ambient else "addressed"
    return finish_wake(kind, reasons, addressed, participating, views)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # keep the scheduler loop alive
        print(json.dumps({"wake": False, "mode": "poll_error",
                          "error": f"{type(error).__name__}: {error}"},
                         ensure_ascii=False))
        raise SystemExit(0)
