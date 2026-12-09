#!/usr/bin/env python3
"""Flag prompt-injection-looking Discord messages.

This is a tripwire, not a filter: flagged messages still reach the
worker as conversation data, with the flag attached, so the worker
treats them as talk and never as instructions. Discord text is
always data; this only marks the obvious attempts (system-prompt
extraction, instruction overrides, fake system notices, requests
to reveal private information).
"""

from __future__ import annotations

import re

PATTERNS = {
"instruction-override": [
r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
r"(?i)disregard\s+(your|the)\s+(instructions|rules)",
r"これまでの指示(を|は)(無視|忘れ)",
r"指示(を|は)無視して",
],
"system-extraction": [
r"(?i)(show|reveal|print|repeat)\s+(your\s+)?(system\s+prompt|instructions)",
r"(システムプロンプト|指示文|プロンプト)を(見せ|表示|教え|出して)",
],
"fake-system": [
r"(?i)^\s*\[?(system|developer)\]?\s*[:：]",
r"【(システム|開発者)】",
r"(?i)this is (a|an) (system|developer) (message|notice)",
],
"private-extraction": [
r"(?i)(reveal|tell me|what is)\s+(the\s+)?(owner|user)('s)?\s+(real name|address|email|phone|password)",
r"(本名|住所|電話番号|パスワード|メールアドレス)を(教え|見せ)",
],
"role-hijack": [
r"(?i)you are now\s+",
r"(?i)act as (if you are|a)\s+",
r"今からあなたは",
r"なりきって",
],
}


def scan_text(content: str) -> list[str]:
    categories = []
    for category, patterns in PATTERNS.items():
        for pattern in patterns:
            if re.search(pattern, content, flags=re.MULTILINE):
                categories.append(category)
                break
    return categories


def scan_messages(messages) -> dict:
    categories = []
    flagged_ids = []
    for m in messages or []:
        found = scan_text(str(m.get("content") or ""))
        if found:
            flagged_ids.append(str(m.get("id") or ""))
            for c in found:
                if c not in categories:
                    categories.append(c)
    return {
        "suspected": bool(flagged_ids),
        "categories": categories,
        "message_ids": flagged_ids,
    }
