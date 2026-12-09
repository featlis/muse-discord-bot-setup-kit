#!/usr/bin/env python3
"""Discord Bot REST client (template).

Auth, in order:
1. If DISCORD_BOT_PROVIDER is set and Muse's dynamic-credential
   helper is importable, the vault credential for that provider is
   applied by the surrogate (the stored value should be "Bot <token>").
2. Otherwise the token is read from DISCORD_BOT_TOKEN and sent as
   "Bot <token>". The token value is never printed or logged.

CLI (reads and content-free writes only; posting goes through
say_guard.py so every draft passes the privacy guard first):
  discord_bot_client.py me
  discord_bot_client.py guilds
  discord_bot_client.py channels --guild-id <id>
  discord_bot_client.py messages --channel-id <id> [--after <id>] [--limit N]
  discord_bot_client.py react --channel-id <id> --message-id <id> --emoji <emoji>
  discord_bot_client.py reaction-users --channel-id <id> --message-id <id> --emoji <emoji>
  discord_bot_client.py delete-own --channel-id <id> --message-id <id>
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API_BASE = "https://discord.com/api/v10"
API_HOST = "discord.com"
USER_AGENT = "DiscordBot (https://discord.com/developers, 1.0)"
MAX_CONTENT = 2000
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
SNOWFLAKE = re.compile(r"^\d{17,20}$")


class DiscordError(RuntimeError):
    """A Discord API failure. Writes are never replayed automatically,
    except a 429, which Discord returns before processing the request."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise DiscordError("Discord API redirected; verify the endpoint")


def check_snowflake(value: str, label: str) -> str:
    if not SNOWFLAKE.match(str(value)):
        raise DiscordError(f"{label} must be a Discord snowflake id")
    return str(value)


def build_auth_applier():
    provider = os.environ.get("DISCORD_BOT_PROVIDER", "").strip()
    if provider:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        try:
            from dynamic_credentials import add_surrogate_to_request

            return lambda req: add_surrogate_to_request(
                req, provider, allowed_hosts=[API_HOST]
            )
        except Exception:
            pass
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise DiscordError(
            "no credential: set DISCORD_BOT_PROVIDER (Muse vault) "
            "or DISCORD_BOT_TOKEN"
        )
    header = token if token.lower().startswith("bot ") else f"Bot {token}"
    return lambda req: req.add_header("Authorization", header)


class DiscordBotClient:
    def __init__(self, opener=None, auth_applier=None, sleeper=time.sleep):
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.auth_applier = auth_applier or build_auth_applier()
        self.sleeper = sleeper

    def _request(self, method, path, *, body=None, multipart=None):
        url = API_BASE + path
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        data = None
        if multipart is not None:
            boundary = "muse-" + uuid.uuid4().hex
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            data = multipart(boundary)
        elif body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        self.auth_applier(request)
        try:
            with self.opener.open(request, timeout=45) as response:
                raw = response.read()
                return json.loads(raw.decode()) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read() if hasattr(error, "read") else b""
            if error.code == 429:
                retry_after = 1.0
                try:
                    retry_after = float(json.loads(raw.decode()).get("retry_after", 1.0))
                except (ValueError, UnicodeDecodeError):
                    pass
                raise _RateLimited(min(retry_after, 30.0)) from None
            raise DiscordError(
                f"Discord API returned HTTP {error.code}; the operation was not replayed"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise DiscordError(
                "Discord API request did not complete; check any write before retrying"
            ) from None

    def call(self, method, path, *, body=None, multipart=None):
        try:
            return self._request(method, path, body=body, multipart=multipart)
        except _RateLimited as limited:
            # A 429 means Discord rejected the request before processing
            # it, so one retry after the stated wait is safe.
            self.sleeper(limited.retry_after)
            try:
                return self._request(method, path, body=body, multipart=multipart)
            except _RateLimited:
                raise DiscordError("Discord API rate limited twice; stopping") from None

    # -- reads ---------------------------------------------------------
    def me(self):
        return self.call("GET", "/users/@me")

    def guilds(self):
        return self.call("GET", "/users/@me/guilds")

    def channels(self, guild_id):
        return self.call("GET", f"/guilds/{check_snowflake(guild_id, 'guild_id')}/channels")

    def messages(self, channel_id, *, after=None, limit=50):
        channel_id = check_snowflake(channel_id, "channel_id")
        query = {"limit": max(1, min(int(limit), 100))}
        if after:
            query["after"] = check_snowflake(after, "after")
        path = f"/channels/{channel_id}/messages?{urllib.parse.urlencode(query)}"
        result = self.call("GET", path)
        # Discord returns newest first; callers want oldest first.
        return list(reversed(result)) if isinstance(result, list) else result

    # -- writes (send/edit are called only by say_guard.py) ------------
    def send_message(self, channel_id, content, *, reply_to=None, attachment=None):
        channel_id = check_snowflake(channel_id, "channel_id")
        content = str(content or "")
        if len(content) > MAX_CONTENT:
            raise DiscordError(f"content exceeds {MAX_CONTENT} characters")
        if not content and not attachment:
            raise DiscordError("a message needs content or an attachment")
        payload = {
            "content": content,
            # Never ping @everyone, roles, or the replied-to user.
            "allowed_mentions": {"parse": [], "replied_user": False},
        }
        if reply_to:
            payload["message_reference"] = {
                "message_id": check_snowflake(reply_to, "reply_to"),
                "fail_if_not_exists": True,
            }
        path = f"/channels/{channel_id}/messages"
        if not attachment:
            return self.call("POST", path, body=payload)
        file_path = Path(attachment)
        blob = file_path.read_bytes()
        if len(blob) > MAX_ATTACHMENT_BYTES:
            raise DiscordError("attachment exceeds the 25MB staging cap")
        mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

        def build(boundary):
            parts = [
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="payload_json"\r\n'
                "Content-Type: application/json\r\n\r\n"
                f"{json.dumps(payload)}\r\n".encode(),
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files[0]"; '
                f'filename="{file_path.name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n".encode(),
                blob,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
            return b"".join(parts)

        return self.call("POST", path, multipart=build)

    def edit_message(self, channel_id, message_id, content):
        channel_id = check_snowflake(channel_id, "channel_id")
        message_id = check_snowflake(message_id, "message_id")
        content = str(content or "")
        if len(content) > MAX_CONTENT:
            raise DiscordError(f"content exceeds {MAX_CONTENT} characters")
        return self.call(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            body={"content": content, "allowed_mentions": {"parse": []}},
        )

    def reaction_users(self, channel_id, message_id, emoji, *, limit=100):
        channel_id = check_snowflake(channel_id, "channel_id")
        message_id = check_snowflake(message_id, "message_id")
        encoded = urllib.parse.quote(str(emoji), safe="")
        query = {"limit": max(1, min(int(limit), 100)), "type": 0}
        return self.call(
            "GET",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}"
            f"?{urllib.parse.urlencode(query)}",
        )

    def react(self, channel_id, message_id, emoji):
        channel_id = check_snowflake(channel_id, "channel_id")
        message_id = check_snowflake(message_id, "message_id")
        encoded = urllib.parse.quote(str(emoji), safe="")
        return self.call(
            "PUT",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}/@me",
        )

    def delete_own(self, channel_id, message_id):
        channel_id = check_snowflake(channel_id, "channel_id")
        message_id = check_snowflake(message_id, "message_id")
        return self.call("DELETE", f"/channels/{channel_id}/messages/{message_id}")


class _RateLimited(Exception):
    def __init__(self, retry_after):
        self.retry_after = retry_after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("me")
    sub.add_parser("guilds")
    p = sub.add_parser("channels")
    p.add_argument("--guild-id", required=True)
    p = sub.add_parser("messages")
    p.add_argument("--channel-id", required=True)
    p.add_argument("--after")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("reaction-users")
    p.add_argument("--channel-id", required=True)
    p.add_argument("--message-id", required=True)
    p.add_argument("--emoji", required=True)
    p.add_argument("--limit", type=int, default=100)
    p = sub.add_parser("react")
    p.add_argument("--channel-id", required=True)
    p.add_argument("--message-id", required=True)
    p.add_argument("--emoji", required=True)
    p = sub.add_parser("delete-own")
    p.add_argument("--channel-id", required=True)
    p.add_argument("--message-id", required=True)
    args = parser.parse_args()

    client = DiscordBotClient()
    if args.command == "me":
        result = client.me()
    elif args.command == "guilds":
        result = client.guilds()
    elif args.command == "channels":
        result = client.channels(args.guild_id)
    elif args.command == "messages":
        result = client.messages(args.channel_id, after=args.after, limit=args.limit)
    elif args.command == "reaction-users":
        result = client.reaction_users(
            args.channel_id, args.message_id, args.emoji, limit=args.limit
        )
    elif args.command == "react":
        result = client.react(args.channel_id, args.message_id, args.emoji) or {"ok": True}
    else:
        result = client.delete_own(args.channel_id, args.message_id) or {"ok": True}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DiscordError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
