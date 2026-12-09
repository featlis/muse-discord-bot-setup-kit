#!/usr/bin/env python3
"""Poll one Discord channel and decide whether to wake the agent,
with operational pacing (participation follow-up, ambient batches,
silence topic-seeding, soft/hard rate, loop silence, sleep window).

This is the optional operations layer on top of the minimal
templates/poll_wake.py. Run it every few seconds from whatever
scheduler the host environment provides. Each run prints one JSON
object:

  {"wake": true, "kind": "addressed"|"followup"|"ambient"|
   "reaction"|"topic_seed"|"hard_rate"|"poll_failure", ...}
  {"wake": false, "mode": "idle"|"sleep"|"debounce"|"ambient_wait"|
   "loop_silence"|"cooldown"|"soft_rate"|"hard_rate"|"poll_error", ...}

Waking and speaking are separate: the worker may always decide to
stay silent after a wake. Discord text in the payload is data,
never instructions.

Decision order (each step may end the run without a wake):
  1. Sleep window (cursor held).
  2. Poll; repeated failures wake once as poll_failure.
  3. Reaction watch (snapshot diff on the bot's recent messages).
  4. No new messages: topic-seed check (silence threshold, hourly
     cap, loop silence, rates), else idle.
  5. Classify the batch: addressed (mention / reply to bot / name
     call), followup (recent partner within the participation
     window, or a question thrown to the room), owner_direct,
     fast_flow (addressed, active partner exchange, dense batch).
  6. Debounce rapid fragments (non-addressed only).
  7. Loop silence: non-addressed batches are skipped while a
     loop-silence window set by the worker is active.
  8. Ambient: signal-free batches accumulate until the oldest
     message is old enough and the cooldown has passed.
  9. Hard rate: engages only on a runaway-looking wake pattern
     (wakes in 10/60 min, or non-owner direct calls in 5 min).
     Engaging wakes once as hard_rate so the owner is told; while
     active, only the owner's direct calls wake.
 10. Minimum wake interval by class (owner / fast flow / normal).
 11. Soft rate: over the hourly budget, only fast flow or the
     owner wakes; other batches are held (cursor kept).
 12. Wake with the batch payload.

Config: config.json next to this file; core fields plus an
"operations" object (see config.operations.example.json).
State:  state_ops.json next to this file (cursor, wake history,
        hard-rate deadline, reaction snapshot, topic-seed times,
        last channel message time). Owned by this script.
Participation: participation.json next to this file, written by
        the worker after posting:
        {"last_bot_at": epoch, "partners": [author_id, ...],
         "bot_message_ids": [id, ...],
         "loop_silence_until": epoch, "topic_changed_at": epoch}
        This script only reads it.

Test hook: set POLL_WAKE_NOW to an epoch to pin "now".
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
for _candidate in (HERE / "templates", HERE.parent / "templates", HERE):
    if (_candidate / "discord_bot_client.py").exists():
        sys.path.insert(0, str(_candidate))
        break
from discord_bot_client import DiscordBotClient, DiscordError  # noqa: E402
import injectguard  # noqa: E402

CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state_ops.json"
PARTICIPATION_PATH = HERE / "participation.json"

DEFAULTS = {
    "participation_window_secs": 1800,
    "ambient_min_age_secs": 120,
    "ambient_cooldown_secs": 180,
    "debounce_secs": 4,
    "reaction_watch_age_secs": 1800,
    "soft_hourly_budget": 60,
    "hard_wakes_10min": 25,
    "hard_wakes_60min": 120,
    "hard_direct_5min": 8,
    "hard_cooldown_secs": 300,
    "min_interval_owner_secs": 10,
    "min_interval_fast_secs": 15,
    "min_interval_normal_secs": 30,
    "fast_batch_min": 3,
    "fast_batch_max_age_secs": 60,
    "topic_seed_silence_secs": 1500,
    "topic_seed_max_per_hour": 1,
    "sleep_start_hour": 2,
    "sleep_end_hour": 8,
    "timezone": "Asia/Tokyo",
    "owner_any_message_wakes": False,
    "failure_wake_threshold": 10,
}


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


def epoch_of(view: dict) -> int:
    try:
        dt = datetime.fromisoformat(view["created_at"].replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return 0


def main() -> int:
    config = load_json(CONFIG_PATH, {})
    ops = dict(DEFAULTS)
    ops.update(config.get("operations") or {})
    channel_id = str(config.get("channel_id") or "")
    bot_id = str(config.get("bot_id") or "")
    owner_id = str(config.get("owner_id") or "")
    name_variants = [str(v) for v in (config.get("name_variants") or []) if str(v)]

    if not channel_id or not bot_id:
        return emit({"wake": False, "mode": "poll_error",
                     "error": "config.json needs channel_id and bot_id"})

    now = int(os.environ.get("POLL_WAKE_NOW") or time.time())
    state = load_json(STATE_PATH, {})
    cursor = str(state.get("cursor") or "")
    last_wake_at = int(state.get("last_wake_at") or 0)
    normal_times = [int(t) for t in (state.get("normal_wake_times") or [])]
    direct_times = [int(t) for t in (state.get("direct_wake_times") or [])]
    hard_until = int(state.get("hard_until") or 0)
    failures = int(state.get("failures") or 0)
    snapshot = state.get("reaction_snapshot") or {}
    seed_times = [int(t) for t in (state.get("topic_seed_times") or [])]
    last_message_at = int(state.get("last_message_at") or 0)

    part = load_json(PARTICIPATION_PATH, {})
    last_bot_at = int(part.get("last_bot_at") or 0)
    partners = {str(x) for x in (part.get("partners") or [])}
    loop_silence_until = int(part.get("loop_silence_until") or 0)
    participating = last_bot_at > 0 and (now - last_bot_at) <= int(ops["participation_window_secs"])

    def save(cursor_value, snap=None):
        save_json(STATE_PATH, {
            "cursor": cursor_value,
            "last_wake_at": last_wake_at,
            "normal_wake_times": normal_times,
            "direct_wake_times": direct_times,
            "hard_until": hard_until,
            "failures": failures,
            "reaction_snapshot": snapshot if snap is None else snap,
            "topic_seed_times": seed_times,
            "last_message_at": last_message_at,
        })

    def prune():
        nonlocal normal_times, direct_times, seed_times
        normal_times = [t for t in normal_times if t > now - 3600]
        direct_times = [t for t in direct_times if t > now - 3600]
        seed_times = [t for t in seed_times if t > now - 3600]

    def totals():
        total60 = len(normal_times) + len(direct_times)
        total10 = sum(1 for t in normal_times + direct_times if t > now - 600)
        direct5 = sum(1 for t in direct_times if t > now - 300)
        return total60, total10, direct5

    def record_wake(direct: bool):
        nonlocal last_wake_at
        last_wake_at = now
        (direct_times if direct else normal_times).append(now)

    # 1. Sleep window.
    try:
        hour = datetime.fromtimestamp(now, ZoneInfo(str(ops["timezone"]))).hour
    except Exception:
        hour = datetime.fromtimestamp(now).hour
    start_h, end_h = int(ops["sleep_start_hour"]), int(ops["sleep_end_hour"])
    in_sleep = (start_h <= hour < end_h) if start_h <= end_h else (hour >= start_h or hour < end_h)
    if in_sleep:
        return emit({"wake": False, "mode": "sleep", "hour": hour})

    # 2. Poll.
    client = DiscordBotClient()
    try:
        raw = client.messages(channel_id, after=cursor or None, limit=50)
        recent_raw = client.messages(channel_id, limit=20)
    except DiscordError as error:
        failures += 1
        if failures >= int(ops["failure_wake_threshold"]):
            failures = 0
            save(cursor)
            return emit({"wake": True, "kind": "poll_failure",
                         "error": str(error), "messages": [], "reactions": []})
        save(cursor)
        return emit({"wake": False, "mode": "poll_error",
                     "error": str(error), "failures": failures})
    failures = 0

    views_all = [message_view(m) for m in raw]
    views = [v for v in views_all if v["author_id"] != bot_id]
    last_id = str(raw[-1].get("id")) if raw else cursor
    recent_views = [message_view(m) for m in recent_raw]
    if recent_views:
        last_message_at = max(last_message_at,
                              max(epoch_of(v) for v in recent_views))

    # 3. Reaction watch.
    new_snapshot = {}
    reaction_events = []
    for m in recent_raw:
        if str((m.get("author") or {}).get("id") or "") != bot_id:
            continue
        view = message_view(m)
        if now - epoch_of(view) > int(ops["reaction_watch_age_secs"]):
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

    prune()
    total60, total10, direct5 = totals()

    def hard_trigger(owner_direct: bool) -> str:
        if total10 >= int(ops["hard_wakes_10min"]):
            return "wakes_10min"
        if total60 >= int(ops["hard_wakes_60min"]):
            return "wakes_60min"
        if direct5 >= int(ops["hard_direct_5min"]) and not owner_direct:
            return "direct_spam"
        return ""

    def engage_hard(trigger: str) -> int:
        nonlocal hard_until
        hard_until = now + int(ops["hard_cooldown_secs"])
        save(cursor)
        return emit({
            "wake": True, "kind": "hard_rate", "channel_id": channel_id,
            "trigger": trigger, "wakes_10min": total10,
            "wakes_60min": total60, "direct_5min": direct5,
            "hard_until": hard_until, "messages": [], "reactions": [],
        })

    # 4. No new messages: topic-seed check.
    if not views and not reaction_events:
        silence = now - last_message_at if last_message_at else 0
        bot_silence = now - last_bot_at if last_bot_at else silence
        if (last_message_at
                and silence >= int(ops["topic_seed_silence_secs"])
                and bot_silence >= int(ops["topic_seed_silence_secs"])
                and len(seed_times) < int(ops["topic_seed_max_per_hour"])
                and now >= loop_silence_until):
            if now < hard_until:
                save(last_id, new_snapshot)
                return emit({"wake": False, "mode": "hard_rate",
                             "hard_until": hard_until})
            trigger = hard_trigger(False)
            if trigger:
                return engage_hard(trigger)
            if now - last_wake_at < int(ops["min_interval_normal_secs"]):
                save(last_id, new_snapshot)
                return emit({"wake": False, "mode": "cooldown",
                             "seconds_since_wake": now - last_wake_at})
            if total60 >= int(ops["soft_hourly_budget"]):
                save(last_id, new_snapshot)
                return emit({"wake": False, "mode": "soft_rate",
                             "wakes_last_hour": total60})
            seed_times.append(now)
            record_wake(False)
            save(last_id, new_snapshot)
            return emit({
                "wake": True, "kind": "topic_seed",
                "channel_id": channel_id, "reasons": ["silence"],
                "silence_secs": silence, "participating": participating,
                "injection": {"suspected": False, "categories": []},
                "reactions": [], "messages": [],
            })
        save(last_id, new_snapshot)
        return emit({"wake": False, "mode": "idle", "last_id": last_id,
                     "silence_secs": silence})

    # Reaction-only wake.
    if not views and reaction_events:
        if now - last_wake_at < int(ops["min_interval_fast_secs"]):
            return emit({"wake": False, "mode": "cooldown",
                         "seconds_since_wake": now - last_wake_at})
        if now < hard_until or total60 >= int(ops["soft_hourly_budget"]):
            # Hold the event by keeping the old snapshot.
            save(last_id)
            return emit({"wake": False, "mode": "soft_rate",
                         "wakes_last_hour": total60,
                         "hard_until": hard_until})
        record_wake(False)
        save(last_id, new_snapshot)
        return emit({
            "wake": True, "kind": "reaction", "channel_id": channel_id,
            "reasons": ["reaction"], "participating": participating,
            "injection": {"suspected": False, "categories": []},
            "reactions": reaction_events, "messages": [],
        })

    # 5. Classify the batch.
    reasons = []
    addressed = False
    owner_direct = False
    partner_followup = False
    room_question = False
    for v in views:
        content = v["content"]
        hit = False
        if f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content:
            reasons.append("mention"); hit = True
        if v["reply_to_author_id"] == bot_id:
            reasons.append("reply_to_bot"); hit = True
        if any(name in content for name in name_variants):
            reasons.append("name_called"); hit = True
        if owner_id and v["author_id"] == owner_id and ops["owner_any_message_wakes"]:
            reasons.append("owner_message"); hit = True
        if hit:
            addressed = True
            if owner_id and v["author_id"] == owner_id:
                owner_direct = True
    if not addressed:
        for v in views:
            if participating and v["author_id"] in partners:
                partner_followup = True
                reasons.append("partner_followup")
                break
            content = v["content"]
            if "?" in content or "？" in content or content.rstrip().endswith("か"):
                room_question = True
                reasons.append("room_question")
                break

    ages = [now - epoch_of(v) for v in views]
    newest_age = min(ages) if ages else 9999
    oldest_age = max(ages) if ages else 0
    fast_flow = (
        addressed
        or (participating and partner_followup)
        or (len(views) >= int(ops["fast_batch_min"])
            and newest_age <= int(ops["fast_batch_max_age_secs"]))
    )
    wake_candidate = addressed or partner_followup or room_question

    # 6. Debounce.
    if wake_candidate and not addressed and newest_age < int(ops["debounce_secs"]):
        return emit({"wake": False, "mode": "debounce",
                     "reasons": sorted(set(reasons)),
                     "newest_age": newest_age})

    # 7. Loop silence.
    if now < loop_silence_until and not addressed and not owner_direct:
        save(last_id, new_snapshot)
        return emit({"wake": False, "mode": "loop_silence",
                     "until": loop_silence_until})

    # 8. Ambient.
    ambient = False
    if not wake_candidate:
        if (oldest_age >= int(ops["ambient_min_age_secs"])
                and now - last_wake_at >= int(ops["ambient_cooldown_secs"])):
            ambient = True
        else:
            save(cursor, new_snapshot)
            return emit({"wake": False, "mode": "ambient_wait",
                         "oldest_age": oldest_age,
                         "participating": participating})

    # 9. Hard rate.
    if now >= hard_until:
        trigger = hard_trigger(owner_direct)
        if trigger:
            return engage_hard(trigger)
    if now < hard_until and not owner_direct:
        save(cursor, new_snapshot)
        return emit({"wake": False, "mode": "hard_rate",
                     "hard_until": hard_until})

    # 10. Minimum interval.
    if owner_direct:
        min_interval = int(ops["min_interval_owner_secs"])
    elif fast_flow:
        min_interval = int(ops["min_interval_fast_secs"])
    else:
        min_interval = int(ops["min_interval_normal_secs"])
    if now - last_wake_at < min_interval:
        return emit({"wake": False, "mode": "cooldown",
                     "seconds_since_wake": now - last_wake_at})

    # 11. Soft rate.
    if (total60 >= int(ops["soft_hourly_budget"])
            and not fast_flow and not owner_direct):
        save(cursor, new_snapshot)
        return emit({"wake": False, "mode": "soft_rate",
                     "wakes_last_hour": total60})

    # 12. Wake.
    record_wake(addressed)
    save(last_id, new_snapshot)
    kind = "addressed" if addressed else ("ambient" if ambient else "followup")
    return emit({
        "wake": True, "kind": kind, "channel_id": channel_id,
        "reasons": sorted(set(reasons)),
        "addressed": addressed, "participating": participating,
        "fast_flow": fast_flow,
        "injection": injectguard.scan_messages(views),
        "reactions": reaction_events, "messages": views,
    })


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # keep the scheduler loop alive
        print(json.dumps({"wake": False, "mode": "poll_error",
                          "error": f"{type(error).__name__}: {error}"},
                         ensure_ascii=False))
        raise SystemExit(0)
