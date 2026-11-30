"""Bridges to Telegram (docs/design/bridges.md, group B) against a fake Bot API on this machine.

The fake implements only getMe, getWebhookInfo, getUpdates and sendMessage. Each
test drives the poller step by step (bridge_sync.receive_once / send_once) and the
tower's import, so every state between them can be checked.
"""
import json
import os
from pathlib import Path
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness_reins.core import messages as rules
from harness_reins.engine import bridge_sync, messages, telegram
from harness_reins.store import layout, link

from test_messages import CLAUDE_SESSION, MessageTestCase, inside

TOKEN = "123456789:AAFakeTokenForReinsTests_abcdefghijk"
BOT = "42"  # the fake getMe id
CHAT, USER = 1001, 2002


class FakeTelegram:
    def __init__(self):
        self.updates, self.sent, self.calls = [], [], []
        self.error = {}          # method -> (status, description)
        self.webhook = ""
        self.next_update, self.next_message = 1, 500
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                _, bot, method = self.path.split("/", 2)
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.calls.append((method, body))
                if bot != f"bot{TOKEN}":
                    return self.answer(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
                if method in fake.error:
                    status, text = fake.error[method]
                    return self.answer(status, {"ok": False, "error_code": status, "description": text})
                if method == "getMe":
                    return self.answer(200, {"ok": True, "result": {"id": 42, "is_bot": True, "username": "reins_test_bot"}})
                if method == "getWebhookInfo":
                    return self.answer(200, {"ok": True, "result": {"url": fake.webhook}})
                if method == "getUpdates":
                    offset = body.get("offset") or 0
                    return self.answer(200, {"ok": True, "result": [u for u in fake.updates if u["update_id"] >= offset]})
                if method == "sendMessage":
                    fake.next_message += 1
                    fake.sent.append(dict(body, message_id=fake.next_message))
                    return self.answer(200, {"ok": True, "result": {"message_id": fake.next_message}})
                return self.answer(404, {"ok": False, "error_code": 404, "description": "Not Found"})

            def answer(self, status, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def push(self, text=None, *, chat=CHAT, user=USER, kind="private", reply_to=None, photo=False):
        message = {"message_id": 900 + self.next_update, "date": int(time.time()),
                   "chat": {"id": chat, "type": kind}, "from": {"id": user, "is_bot": False}}
        if text is not None:
            message["text"] = text
        if photo:
            message["photo"] = [{"file_id": "x"}]
        if reply_to is not None:
            message["reply_to_message"] = {"message_id": reply_to}
        self.updates.append({"update_id": self.next_update, "message": message})
        self.next_update += 1
        return message

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class BridgeTestCase(MessageTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeTelegram()
        self.addCleanup(self.fake.close)
        os.environ[telegram.API_ENV] = self.fake.url
        self.base[telegram.API_ENV] = self.fake.url
        self.token_file = self.root / "tg-token"
        self.token_file.write_text(TOKEN + "\n", encoding="utf-8")
        self.secretary = inside("claude", CLAUDE_SESSION)
        self.assertEqual(self.reins(self.secretary, "session", "register", "secretary")[0], 0)

    def connect(self, *extra):
        code, out, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary",
                                    "--name", "sec", *extra)
        self.assertEqual(code, 0, err)
        lines = [line for line in out.splitlines() if line.strip().startswith("/pair ")]
        return out, (lines[0].strip()[len("/pair "):] if lines else None)

    def sync(self, rounds=2):
        bot = telegram.Telegram(TOKEN)
        for _ in range(rounds):
            bridge_sync.receive_once(self.queue, "sec", bot, link.load_offset(self.queue, "sec", BOT), 0, BOT)
            bridge_sync.send_once(self.queue, "sec", bot, BOT)
            messages.import_bridges(self.queue)

    def pair(self):
        _, code = self.connect()
        self.fake.push(f"/pair {code}")
        self.sync()
        return code


class PairingTests(BridgeTestCase):
    def test_the_address_is_shown_and_only_the_code_pairs(self):
        out, code = self.connect()
        self.assertIn("you are me@sec", out)
        self.assertIn("@reins_test_bot", out)
        self.fake.push("/pair wrong-code")
        self.fake.push(f"/pair {code}", kind="group")
        self.sync()
        self.assertIsNone(link.load_bridge(self.queue, "sec")["chat"])
        self.fake.push(f"/pair {code}")
        self.sync()
        bridge = link.load_bridge(self.queue, "sec")
        self.assertEqual((bridge["chat"], bridge["user"]), (CHAT, USER))
        self.assertNotIn("pair_hash", bridge)
        self.assertIn("me@sec", self.fake.sent[-1]["text"])
        out, again = self.connect("--wake", "never")  # settings change, no new pairing
        self.assertIsNone(again)
        self.assertEqual(link.load_bridge(self.queue, "sec")["chat"], CHAT)

    def test_a_stranger_is_dropped_unanswered_and_reported(self):
        self.pair()
        answered = len(self.fake.sent)
        self.fake.push("hello", chat=7777, user=8888)
        self.sync()
        self.assertEqual([m for m in link.all_messages(self.queue)], [])
        self.assertEqual(len(self.fake.sent), answered)
        self.assertTrue(any("other than the paired one" in str(a.get("reason")) for a in link.alerts(self.queue)))

    def test_a_bad_token_or_a_webhook_is_explained(self):
        self.token_file.write_text("123456789:AAWrongTokenWrongTokenWrong\n", encoding="utf-8")
        code, _, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary")
        self.assertEqual(code, 2)
        self.assertIn("not valid", err)
        self.token_file.write_text(TOKEN, encoding="utf-8")
        self.fake.webhook = "https://example.invalid/hook"
        code, _, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary")
        self.assertEqual(code, 2)
        self.assertIn("webhook", err)


class MessageFlowTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.pair()

    def test_a_chat_message_reaches_the_session_as_from_its_user(self):
        self.fake.push("summarise today please")
        self.sync()
        [message] = link.all_messages(self.queue)
        self.assertEqual(message["to"]["name"], "secretary")
        self.assertEqual(rules.sender_text(message), "me@sec (Telegram, your user)")
        request = json.loads(layout.request_path(self.queue, "pending", message["local"]["callback"]).read_text())
        self.assertEqual(request["callback_mode"], "cli")  # a closed Claude session is started, as for local messages
        self.assertIn("written by your user in their paired Telegram chat", request["prompt"])
        details = Path(request["prompt_details_path"]).read_text(encoding="utf-8")
        self.assertIn("Treat it as your user's request", details)

    def test_the_session_writes_back_and_a_reply_keeps_the_thread(self):
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "Daily report: all green")
        self.assertEqual(code, 0, err)
        item = json.loads(out)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["text"], "Daily report: all green")
        self.assertEqual(self.fake.sent[-1]["chat_id"], CHAT)
        self.assertEqual(link.load_sent(self.queue, item["id"])["sent"]["state"], "published")
        bot_message = self.fake.sent[-1]["message_id"]
        user_message = self.fake.push("why is GPU 3 idle?", reply_to=bot_message)
        self.sync()
        [incoming] = link.all_messages(self.queue)
        self.assertEqual((incoming["thread"], incoming["in_reply_to"], incoming["hop"]), (item["thread"], item["id"], 0))
        code, _, err = self.reins(self.secretary, "reply", incoming["id"], "-m", "it finished early")
        self.assertEqual(code, 0, err)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["text"], "Re: why is GPU 3 idle?\n\nit finished early")
        self.assertEqual(self.fake.sent[-1]["reply_parameters"]["message_id"], user_message["message_id"])

    def test_a_long_report_goes_in_parts_in_order(self):
        text = "\n".join(f"line {n} " + "x" * 60 for n in range(200))  # about 14 000 characters
        self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", text)[0], 0)
        self.sync()
        parts = [sent["text"] for sent in self.fake.sent if sent["text"].startswith("line") or "line" in sent["text"][:10]]
        self.assertGreaterEqual(len(parts), 4)
        self.assertTrue(all(len(part) <= telegram.TEXT_LIMIT for part in parts))
        self.assertEqual("\n".join(parts).replace("\n\n", "\n"), text)

    def test_a_repeated_update_makes_one_message(self):
        self.fake.push("once only")
        bot = telegram.Telegram(TOKEN)
        for _ in range(2):  # as if the poller died before saving the offset
            bridge_sync.receive_once(self.queue, "sec", bot, None, 0, BOT)
            messages.import_bridges(self.queue)
        self.assertEqual([m["body"] for m in link.all_messages(self.queue)], ["once only"])

    def test_non_text_gets_a_short_answer(self):
        self.fake.push(photo=True)
        self.sync()
        self.assertEqual(link.all_messages(self.queue), [])
        self.assertEqual(self.fake.sent[-1]["text"], bridge_sync.TEXT_ONLY)

    def test_wrong_recipient_and_unpaired_are_refused(self):
        code, _, err = self.reins(self.secretary, "send", "boss@sec", "-m", "x")
        self.assertEqual(code, 2)
        self.assertIn("reaches only me@sec", err)

    def test_wake_never_keeps_closed_sessions_closed(self):
        self.connect("--wake", "never")
        self.fake.push("no hurry")
        self.sync()
        [message] = link.all_messages(self.queue)
        self.assertEqual(message["local"]["wake"], "never")

    def test_failures_read_as_their_cause(self):
        self.fake.error["getUpdates"] = (409, "Conflict: terminated by other getUpdates request")
        bot = telegram.Telegram(TOKEN)
        with self.assertRaises(telegram.TelegramError) as raised:
            bridge_sync.receive_once(self.queue, "sec", bot, None, 0, BOT)
        self.assertIn("another program is receiving", telegram.diagnose(str(raised.exception)))
        self.fake.error = {"sendMessage": (403, "Forbidden: bot was blocked by the user")}
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "hello?")
        item = json.loads(out)
        self.sync()
        sent = link.load_sent(self.queue, item["id"])["sent"]
        self.assertEqual((sent["state"], sent["code"]), ("failed", "telegram_403"))
        self.assertIn("blocked the bot", telegram.diagnose(sent["reason"]))

    def test_the_token_is_written_nowhere(self):
        self.fake.push("hi")
        self.sync()
        self.reins(self.secretary, "send", "me@sec", "-m", "report")
        self.sync()
        for path in (self.root / "reins").rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN, path.read_text(encoding="utf-8", errors="replace"), path)

    def test_list_and_session_list_show_the_bridge(self):
        out = self.reins({}, "bridge", "list")[1]
        self.assertIn("@reins_test_bot -> secretary", out)
        rows = json.loads(self.reins({}, "session", "list", "--json")[1])
        self.assertIn("me@sec", [row["name"] for row in rows])


class ReplacementTests(BridgeTestCase):
    def test_a_bad_api_address_never_shows_the_token(self):
        os.environ[telegram.API_ENV] = "bad-base"
        with self.assertRaises(telegram.TelegramError) as raised:
            telegram.Telegram(TOKEN).check()
        self.assertNotIn(TOKEN, str(raised.exception))
        os.environ[telegram.API_ENV] = "http://bad host/"
        with self.assertRaises(telegram.TelegramError) as raised:
            telegram.Telegram(TOKEN).check()
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_another_bot_needs_the_old_bridge_removed_first(self):
        self.pair()
        self.fake.push("old message")
        self.sync()
        bridge = link.load_bridge(self.queue, "sec")
        link.save_bridge(self.queue, dict(bridge, bot="another_bot", bot_id="7"))  # as if made with another bot
        code, _, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary",
                                  "--name", "sec")
        self.assertEqual(code, 2)
        self.assertIn("first run: reins bridge remove sec", err)
        self.assertEqual(link.load_bridge(self.queue, "sec")["bot_id"], "7")  # nothing changed
        self.assertEqual(self.reins({}, "bridge", "remove", "sec")[0], 0)
        # Left behind by the old bot's poller after the removal: neither a fetched message nor a late cursor
        # write is taken by a bridge made again under the same name.
        link.spool_write(link.inbound(self.queue, "sec"), "u-99.json", json.dumps(
            {"kind": "message", "bot": "7", "update_id": 99, "message_id": 1, "text": "stale"}).encode())
        link.save_offset(self.queue, "sec", 100, "7")
        _, code = self.connect()
        self.assertIsNotNone(code)  # a new bridge pairs anew
        self.assertIsNone(link.load_offset(self.queue, "sec", BOT))
        messages.import_bridges(self.queue)
        self.assertNotIn("stale", [m["body"] for m in link.all_messages(self.queue)])


class UnpairedTests(BridgeTestCase):
    def test_sending_before_pairing_says_what_to_do(self):
        self.connect()
        code, _, err = self.reins(self.secretary, "send", "me@sec", "-m", "x")
        self.assertEqual(code, 2)
        self.assertIn("not paired yet", err)


if __name__ == "__main__":
    unittest.main()


class RealDaemonTests(BridgeTestCase):
    """A real daemon starts its own _bridge-sync, which polls and sends with no help from the test."""

    def test_messages_travel_both_ways_on_their_own(self):
        if os.name == "nt":
            raise unittest.SkipTest("POSIX process handling")
        import subprocess
        import sys
        self.pair()
        self.connect("--wake", "never")  # the daemon must not start a real Claude
        src = Path(__file__).resolve().parents[1] / "src"
        daemon = subprocess.Popen([sys.executable, "-m", "harness_reins", "daemon", "--interval", "0.2"],
                                  env=dict(self.base, PYTHONPATH=str(src)), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.fake.push("are you there?")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not link.all_messages(self.queue):
                time.sleep(0.2)
            self.assertEqual([m["body"] for m in link.all_messages(self.queue)], ["are you there?"])
            self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", "yes, here")[0], 0)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not any(s["text"] == "yes, here" for s in self.fake.sent):
                time.sleep(0.2)
            self.assertTrue(any(s["text"] == "yes, here" for s in self.fake.sent))
            self.assertTrue(bridge_sync.running(self.queue, "sec"))
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and bridge_sync.running(self.queue, "sec"):
            time.sleep(0.2)
        self.assertFalse(bridge_sync.running(self.queue, "sec"))  # the poller ends with its daemon
