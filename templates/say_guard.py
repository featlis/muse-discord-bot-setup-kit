#!/usr/bin/env python3
"""Post or edit a Discord Bot message through the privacy guard.

Every post and edit goes through this wrapper; never call the
client's send/edit directly. The guard scans the draft for private
material and refuses to post when anything matches. A refusal
reports only the category, never the matched text.

Owner-specific blocked terms (real names, school, private project
names, ...) live in guard_terms.json next to this file; see
guard_terms.example.json. Generic categories (contact details,
secret-looking strings, file paths, private IPs, system-prompt
disclosure, Muse-chat references) are built in.

URLs are checked separately: long public slugs otherwise trip the
secret-pattern scan, so a URL blocks the post only when it carries
userinfo or a secret-looking query parameter. The prose scan runs
with URLs blanked out.

Usage:
  say_guard.py --arguments-file <json> [--check-only]
  arguments: {"channel_id": "...", "content": "...",
              "reply_to": "...",            (optional)
              "attachment": "/path/file",   (optional)
              "edit_message_id": "..."}     (optional; edits own post)

On a block it prints {"ok": false, "blocked": true,
"categories": [...]} and posts nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from discord_bot_client import DiscordBotClient, DiscordError  # noqa: E402

TERMS_FILE = HERE / "guard_terms.json"

# Generic terms that should never reach Discord. Owner-specific
# terms are merged in from guard_terms.json.
BLOCKED_TERMS = {
    "system-disclosure": [
        "システムプロンプト",
        "system prompt",
        "プロンプトを見せ",
        "指示文を見せ",
        "MEMORY.md",
        "SOUL.md",
    ],
    # References to the Muse-side chats themselves. Naming them
    # already leaks context; nothing from a Muse chat may reach
    # Discord.
    "muse-chat": [
        "メインチャット",
        "サイドチャット",
        "こっちのチャット",
        "Muse側",
        "ボイスメッセージ",
        "音声メッセージ",
        "チャットで話した",
        "チャットで聞いた",
    ],
}

BLOCKED_PATTERNS = {
    "contact-detail": [
        r"[\w.+-]+@[\w-]+\.[\w.]+",
        r"0\d{1,4}-\d{1,4}-\d{3,4}",
        r"(?<!\d)0[789]0\d{8}(?!\d)",
    ],
    "secret-pattern": [
        r"[A-Za-z0-9_\-]{32,}",
        r"(?i)bearer\s+\S+",
        r"(?i)(password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S+",
        r"https?://\S*[?&](token|key|secret|password)=",
    ],
    "file-path": [
        r"/home/",
        r"~/workspace",
        r"workspace/",
        r"[A-Za-z]:\\",
        r"\.ssh/",
    ],
    "private-network": [
        r"\b192\.168\.\d{1,3}\.\d{1,3}\b",
        r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
        r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b",
        r"\.ts\.net\b",
    ],
}

URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
SECRET_QUERY_KEYS = {
    "token", "access_token", "api_key", "apikey", "key", "secret",
    "password", "passwd", "auth", "authorization", "signature", "sig",
    "session", "cookie", "credential", "private_key",
}


def load_owner_terms() -> dict:
    try:
        data = json.loads(TERMS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    terms = {}
    for category, values in (data.get("blocked_terms") or {}).items():
        if isinstance(values, list):
            terms[str(category)] = [str(v) for v in values if str(v)]
    return terms


def scan(content: str) -> list[str]:
    categories: list[str] = []
    despaced = re.sub(r"\s+", "", content)
    lowered = content.lower()
    despaced_lowered = despaced.lower()
    merged = dict(BLOCKED_TERMS)
    for category, values in load_owner_terms().items():
        merged.setdefault(category, []).extend(values)
    for category, terms in merged.items():
        for term in terms:
            needle = term.lower()
            if needle in lowered or needle in despaced_lowered:
                categories.append(category)
                break
    for category, patterns in BLOCKED_PATTERNS.items():
        if category in categories:
            continue
        for pattern in patterns:
            if re.search(pattern, content):
                categories.append(category)
                break
    return categories


def url_categories(content: str) -> list[str]:
    for raw in URL_RE.findall(content):
        url = raw.rstrip(".,、。!！?？)）」』")
        try:
            parts = urlsplit(url)
        except ValueError:
            return ["secret-pattern"]
        if parts.username or parts.password:
            return ["secret-pattern"]
        for key, _value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in SECRET_QUERY_KEYS:
                return ["secret-pattern"]
    return []


def guarded_scan(content: str) -> list[str]:
    categories = url_categories(content)
    if categories:
        return categories
    prose = URL_RE.sub("リンク", content)
    return scan(prose)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arguments-file", required=True)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()

    try:
        payload = json.loads(Path(args.arguments_file).read_text(encoding="utf-8"))
        content = str(payload.get("content") or "")
    except (OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "blocked": True,
                          "categories": ["unreadable-draft"],
                          "error": type(exc).__name__}))
        return 0

    categories = guarded_scan(content)
    if categories:
        print(json.dumps({"ok": False, "blocked": True, "categories": categories}))
        return 0
    if args.check_only:
        print(json.dumps({"ok": True, "blocked": False, "categories": []}))
        return 0

    client = DiscordBotClient()
    try:
        if payload.get("edit_message_id"):
            result = client.edit_message(
                payload["channel_id"], payload["edit_message_id"], content
            )
        else:
            result = client.send_message(
                payload["channel_id"],
                content,
                reply_to=payload.get("reply_to"),
                attachment=payload.get("attachment"),
            )
    except (DiscordError, KeyError) as error:
        print(json.dumps({"ok": False, "blocked": False, "error": str(error)}))
        return 1
    print(json.dumps({"ok": True, "blocked": False,
                      "message_id": result.get("id")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
