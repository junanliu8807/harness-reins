"""The Telegram Bot API, the four calls a bridge needs (docs/design/bridges.md, section 9).

Only outbound HTTPS: getMe and getWebhookInfo when pairing, long-polled getUpdates
to receive, sendMessage to send. urllib takes the proxy from the environment, which
the tower fills from service-proxy.env. The token is part of every URL, so no text
this module produces ever contains it.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Optional, Sequence

API_ENV = "REINS_TELEGRAM_API"  # another API base, for tests
DEFAULT_API = "https://api.telegram.org"
TEXT_LIMIT = 4096               # characters in one Telegram message
POLL_TIMEOUT = 50               # seconds one getUpdates may wait
SLACK = 20.0                    # seconds of network time on top of a call's own wait
PERMANENT = (400, 401, 403, 404)


class TelegramError(RuntimeError):
    """A failed call: ``status`` is Telegram's error code, or None when it was not reached at all."""

    def __init__(self, status: Optional[int], text: str) -> None:
        super().__init__(text)
        self.status = status

    @property
    def permanent(self) -> bool:
        """Will not get better by retrying: a bad token, a blocked bot, a malformed request."""
        return self.status in PERMANENT


class Telegram:
    def __init__(self, token: str) -> None:
        token = token.strip()
        if not re.fullmatch(r"[0-9]{3,20}:[A-Za-z0-9_-]{20,100}", token):
            raise TelegramError(401, "that is not a Telegram bot token (BotFather gives one like 123456:ABC...)")
        self._token = token
        self._base = (os.environ.get(API_ENV, "").strip() or DEFAULT_API).rstrip("/")
        if not re.match(r"https?://[^/\s]+", self._base):
            raise TelegramError(None, f"{API_ENV} must be an http(s) address")

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    def call(self, method: str, params: Optional[dict[str, object]] = None, *, wait: float = 0) -> object:
        try:  # the URL holds the token: even building the request is inside, so no error can show it
            request = urllib.request.Request(f"{self._base}/bot{self._token}/{method}",
                                             data=json.dumps(params or {}).encode("utf-8"),
                                             headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=wait + SLACK) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                answer = json.loads(exc.read().decode("utf-8"))
            except (OSError, ValueError, UnicodeError):
                raise TelegramError(exc.code, self._scrub(f"Telegram answered HTTP {exc.code}")) from None
        except Exception as exc:  # noqa: BLE001 - urllib and http.client raise several kinds, some with the URL
            reason = getattr(exc, "reason", exc)
            raise TelegramError(None, self._scrub(f"cannot reach the Telegram API: {reason}")) from None
        if not isinstance(answer, dict):
            raise TelegramError(None, "the Telegram API answered something that is not JSON")
        if not answer.get("ok"):
            status = answer.get("error_code")
            raise TelegramError(status if isinstance(status, int) else None,
                                self._scrub(f"Telegram {status}: {answer.get('description')}"))
        return answer.get("result")

    def me(self) -> tuple[str, str]:
        """(the bot's numeric id, which never changes, and its username); fails when the token is not valid."""
        me = self.call("getMe")
        if not isinstance(me, dict) or not me.get("is_bot") or not isinstance(me.get("id"), int):
            raise TelegramError(401, "that token does not belong to a bot")
        return str(me["id"]), str(me.get("username") or me["id"])

    def check(self) -> str:
        """The bot's username; fails when the token is not valid."""
        return self.me()[1]

    def webhook(self) -> str:
        """The bot's webhook URL, empty when it has none (a webhook and getUpdates cannot both work)."""
        info = self.call("getWebhookInfo")
        return str(info.get("url") or "") if isinstance(info, dict) else ""

    def poll(self, offset: Optional[int], timeout: int = POLL_TIMEOUT) -> list[dict[str, object]]:
        params: dict[str, object] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        updates = self.call("getUpdates", params, wait=timeout)
        return [update for update in updates if isinstance(update, dict)] if isinstance(updates, list) else []

    def send(self, chat: int, text: str, reply_to: Optional[int] = None) -> list[int]:
        """Send ``text`` as plain text, in parts when it is long; the message ids, in order."""
        sent: list[int] = []
        for number, part in enumerate(split(text)):
            params: dict[str, object] = {"chat_id": chat, "text": part}
            if reply_to is not None and number == 0:
                params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            message = self.call("sendMessage", params)
            if isinstance(message, dict) and isinstance(message.get("message_id"), int):
                sent.append(int(message["message_id"]))
        return sent


def split(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Parts of at most ``limit`` characters, cut at a line break where one is near."""
    text = text if text.strip() else "(empty)"
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", limit // 2, limit)
        cut = cut if cut > 0 else limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts


# What a Telegram failure means, in words that need no digging. First match wins.
_CAUSES: Sequence[tuple[str, str]] = (
    (r"Telegram 401|not a Telegram bot token|does not belong to a bot",
     "the bot token is not valid (reset in BotFather?); get it again and run `reins bridge telegram` once more"),
    (r"Telegram 409", "another program is receiving this bot's messages (Claude Code's Telegram plugin, say); "
                      "one bot can have only one receiver"),
    (r"bot was blocked by the user", "you blocked the bot in Telegram; unblock it there"),
    (r"chat not found", "the paired chat is gone; pair again with `reins bridge telegram`"),
    (r"Telegram 429", "Telegram is rate-limiting this bot; it continues by itself"),
    (r"cannot reach the Telegram API|timed out|Connection|Name or service|proxy",
     "the Telegram API cannot be reached; check this machine's network and the proxy in the Reins service "
     "(service-proxy.env)"),
)


def diagnose(text: str, where: str = "") -> str:
    for pattern, cause in _CAUSES:
        if re.search(pattern, text):
            return cause
    return "the last call to Telegram failed (the error is below); the bridge keeps retrying"
