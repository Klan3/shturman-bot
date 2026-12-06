"""Адаптеры Telegram и MAX против имитаций их API (локальные HTTP-серверы).

Проверяется то, что уходит в мессенджер: методы, заголовки, клавиатуры, файлы,
ответы на нажатия, а также приём вебхуков с секретом.
Запуск: python -m tests.test_platforms
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.steps import STEPS                           # noqa: E402
from core.storage import Storage                       # noqa: E402
from engine import texts as T                          # noqa: E402
from engine.dialog import Engine                       # noqa: E402
from platforms.max import MaxBot, phone_from_contact   # noqa: E402
from platforms.telegram import TelegramBot             # noqa: E402
from platforms.webhook import WebhookServer            # noqa: E402

TG_TOKEN, MAX_TOKEN = "123:ABC", "max-secret-token"


def _multipart_filename(body: bytes) -> str | None:
    m = re.search(rb'filename="([^"]+)"', body)
    return urllib.parse.unquote(m.group(1).decode()) if m else None


class ApiMock(BaseHTTPRequestHandler):
    """Одна имитация на оба API: путь /bot<token>/<method> — Telegram, остальное — MAX."""
    calls: list[dict] = []
    tg_updates: list[dict] = []
    max_updates: list[dict] = []
    max_not_ready = 1                       # сколько раз ответить attachment.not.ready на файл

    def _send(self, code: int, payload):
        out = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def _read(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _record(self, method: str, body: bytes):
        url = urlparse(self.path)
        ctype = self.headers.get("Content-Type", "")
        payload = json.loads(body.decode()) if ctype.startswith("application/json") and body else None
        call = {"http": method, "path": url.path, "query": {k: v[0] for k, v in parse_qs(url.query).items()},
                "headers": dict(self.headers), "json": payload, "raw": body}
        ApiMock.calls.append(call)
        return call

    def _max_auth_ok(self, call) -> bool:
        if call["headers"].get("Authorization") == MAX_TOKEN:
            return True
        self._send(401, {"code": "verify.token", "message": "Invalid access_token"})
        return False

    def do_GET(self):  # noqa: N802
        call = self._record("GET", b"")
        if not self._max_auth_ok(call):
            return None
        if call["path"] == "/me":
            return self._send(200, {"user_id": 1, "name": "Штурман", "is_bot": True})
        if call["path"] == "/updates":
            updates, ApiMock.max_updates = ApiMock.max_updates, []
            return self._send(200, {"updates": updates, "marker": len(ApiMock.calls)})
        self._send(404, {})

    def do_PATCH(self):  # noqa: N802
        self._record("PATCH", self._read())
        self._send(200, {"user_id": 1, "name": "Штурман"})

    def do_POST(self):  # noqa: N802
        call = self._record("POST", self._read())
        path = call["path"]
        if path.startswith(f"/bot{TG_TOKEN}/"):
            method = path.rsplit("/", 1)[1]
            if method == "getUpdates":
                updates, ApiMock.tg_updates = ApiMock.tg_updates, []
                return self._send(200, {"ok": True, "result": updates})
            if method == "sendMessage":
                return self._send(200, {"ok": True, "result": {"message_id": len(ApiMock.calls)}})
            return self._send(200, {"ok": True, "result": True})
        if path.startswith("/bot"):
            return self._send(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        if not path.startswith("/upload-target/") and not self._max_auth_ok(call):
            return None
        if path == "/uploads":
            host = self.headers["Host"]
            return self._send(200, {"url": f"http://{host}/upload-target/1"})
        if path.startswith("/upload-target/"):
            return self._send(200, {"token": "file-token-1"})
        if path == "/messages":
            atts = (call["json"] or {}).get("attachments") or []
            if any(a.get("type") == "file" for a in atts) and ApiMock.max_not_ready:
                ApiMock.max_not_ready -= 1
                return self._send(400, {"code": "attachment.not.ready",
                                        "message": "Key: errors.process.attachment.file.not.processed"})
            return self._send(200, {"message": {"body": {"mid": "m1"}}})
        if path in ("/answers", "/subscriptions") or path.startswith("/chats/"):
            return self._send(200, {"success": True})
        self._send(404, {"code": "not.found"})

    def log_message(self, *a):
        pass


def start_mock():
    ApiMock.calls, ApiMock.tg_updates, ApiMock.max_updates, ApiMock.max_not_ready = [], [], [], 1
    server = ThreadingHTTPServer(("127.0.0.1", 0), ApiMock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


# ---------- Telegram ----------

class TgUser:
    def __init__(self, bot: TelegramBot, uid: int):
        self.bot, self.uid, self.n = bot, uid, 0

    def _id(self):
        self.n += 1
        return self.uid * 1000 + self.n

    def _from(self):
        return {"id": self.uid, "is_bot": False, "first_name": "Анна"}

    async def say(self, text: str):
        ApiMock.tg_updates = [{"update_id": self._id(), "message": {
            "message_id": self.n, "from": self._from(), "chat": {"id": self.uid, "type": "private"}, "text": text}}]
        await self.bot.poll_once(timeout=0, wait=True)

    async def send_contact(self, phone: str, owner: int | None = None):
        ApiMock.tg_updates = [{"update_id": self._id(), "message": {
            "message_id": self.n, "from": self._from(), "chat": {"id": self.uid, "type": "private"},
            "contact": {"phone_number": phone, "user_id": owner or self.uid}}}]
        await self.bot.poll_once(timeout=0, wait=True)

    def messages(self) -> list[dict]:
        return [c["json"] for c in ApiMock.calls if c["path"].endswith("/sendMessage")
                and c["json"]["chat_id"] == self.uid]

    async def press(self, label: str):
        for msg in reversed(self.messages()):
            for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
                for b in row:
                    if label in b["text"]:
                        ApiMock.tg_updates = [{"update_id": self._id(), "callback_query": {
                            "id": f"cb{self.n}", "from": self._from(), "data": b["callback_data"],
                            "message": {"message_id": 1, "chat": {"id": self.uid, "type": "private"}}}}]
                        await self.bot.poll_once(timeout=0, wait=True)
                        return
        raise AssertionError(f"нет кнопки «{label}»")


async def scenario_telegram(tmp: str) -> None:
    server, url = start_mock()
    store = Storage(str(Path(tmp) / "db.sqlite3"))
    try:
        await store.init()
        engine = Engine(store)
        bot = TelegramBot(TG_TOKEN, engine, api_base=url)
        await bot.setup("Штурман", "кратко", "описание")
        methods = [c["path"].rsplit("/", 1)[1] for c in ApiMock.calls]
        assert methods == ["getMe", "setMyCommands", "setMyName", "setMyShortDescription", "setMyDescription"]
        tg_cmds = [c["command"] for c in ApiMock.calls[1]["json"]["commands"]]
        assert "diff" not in tg_cmds and "code" in tg_cmds and "role" in tg_cmds

        u = TgUser(bot, 501)
        await u.say("/start")
        first = u.messages()[-1]
        assert first["parse_mode"] == "HTML" and "Штурман" in first["text"]
        assert first["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "rl:student"
        assert first["reply_markup"]["inline_keyboard"][1][0]["callback_data"] == "rl:consultant"
        await u.press("Я школьник")
        assert u.messages()[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "m:new"

        # группы бот игнорирует
        ApiMock.tg_updates = [{"update_id": 1, "message": {"message_id": 1, "from": {"id": 9}, "text": "/start",
                                                           "chat": {"id": -100, "type": "group"}}}]
        await bot.poll_once(timeout=0, wait=True)
        assert not [c for c in ApiMock.calls if (c["json"] or {}).get("chat_id") == -100]

        await u.press("Новый проект")
        answered = [c for c in ApiMock.calls if c["path"].endswith("/answerCallbackQuery")]
        assert answered and answered[-1]["json"] == {"callback_query_id": f"cb{u.n}"}, "нажатие подтверждается"
        await u.say("Дедлайн")
        await u.press("Чат-бот")
        await u.press("Есть идея")
        for step in STEPS:
            await u.say(step.example)
        assert T.ALL_DONE in u.messages()[-2]["text"] or T.ALL_DONE in " ".join(m["text"] for m in u.messages()[-4:])
        await u.press("Передать консультанту")
        share_match = re.search(r"<code>([A-Z0-9]{6})</code>", u.messages()[-1]["text"])
        assert share_match
        consultant = TgUser(bot, 502)
        await consultant.say(f"/start p_{share_match.group(1)}")
        assert "Разбор к консультации" in consultant.messages()[-1]["text"]
        # Заметка консультанта уходит ученику отдельным сообщением в Telegram
        await consultant.press("Заметка для команды")
        await consultant.say("Уточнить выбор библиотеки к пятнице")
        assert "Уточнить выбор библиотеки к пятнице" in u.messages()[-1]["text"]
        # Отзыв доступа во время ввода заметки отвечает текстовым сообщением (а не молчаливым alert без callback_id)
        await consultant.press("Заметка для команды")
        await u.press("Сменить код доступа")
        await consultant.say("Ещё одна заметка после отзыва")
        assert T.NOT_FOUND in consultant.messages()[-1]["text"]

        await u.press("К проекту")
        await u.press("Скачать Word")
        for _ in range(4):
            await u.press("Пропустить")
        doc = [c for c in ApiMock.calls if c["path"].endswith("/sendDocument")][-1]
        assert _multipart_filename(doc["raw"]) == "Дедлайн.docx" and b'name="chat_id"' in doc["raw"]

        # предложение оставить контакт — обычная клавиатура с запросом номера
        offer = u.messages()[-1]
        kb = offer["reply_markup"]["keyboard"]
        assert kb[0][0] == {"text": T.B_PHONE, "request_contact": True} and kb[1][0]["text"] == T.B_NO_CONTACT
        await u.send_contact("79001234567", owner=999)      # чужой контакт не принимается
        assert not (await store.find_user("tg", "501"))["phone"]
        await u.say("/profile")
        await u.press("Контакт")
        await u.send_contact("79001234567")
        assert (await store.find_user("tg", "501"))["phone"] == "+79001234567"
        assert u.messages()[-1]["reply_markup"].get("inline_keyboard"), "после контакта — снова кнопки меню"

        # «⏭ Не нужно» на обычной клавиатуре приходит текстом и превращается в нажатие
        await u.say("/profile")
        await u.press("Контакт")
        await u.say(T.B_NO_CONTACT)
        assert T.CONTACT_SKIPPED in u.messages()[-1]["text"]

        # всплывающее окно на устаревшую кнопку
        ApiMock.tg_updates = [{"update_id": 99999, "callback_query": {"id": "old", "from": {"id": 501},
                                                                      "data": "p:open:999",
                                                                      "message": {"chat": {"id": 501}}}}]
        await bot.poll_once(timeout=0, wait=True)
        alert = [c for c in ApiMock.calls if c["path"].endswith("/answerCallbackQuery")][-1]["json"]
        assert alert == {"callback_query_id": "old", "text": T.NOT_FOUND, "show_alert": True}
    finally:
        store.close()
        server.shutdown()


# ---------- MAX ----------

class MaxUser:
    def __init__(self, bot: MaxBot, uid: int):
        self.bot, self.uid, self.n = bot, uid, 0

    def _user(self):
        return {"user_id": self.uid, "name": "Борис", "is_bot": False}

    async def push(self, update: dict):
        ApiMock.max_updates = [update]
        await self.bot.poll_once(timeout=0, wait=True)

    async def start(self):
        await self.push({"update_type": "bot_started", "timestamp": 1, "chat_id": 70000 + self.uid,
                         "user": self._user(), "payload": None})

    async def say(self, text: str, attachments: list | None = None):
        self.n += 1
        await self.push({"update_type": "message_created", "timestamp": self.n, "message": {
            "sender": self._user(), "recipient": {"chat_id": 70000 + self.uid, "chat_type": "dialog"},
            "body": {"mid": f"m{self.n}", "seq": self.n, "text": text, "attachments": attachments or []}}})

    def messages(self) -> list[dict]:
        return [c for c in ApiMock.calls if c["path"] == "/messages" and c["query"].get("user_id") == str(self.uid)]

    async def press(self, label: str):
        for call in reversed(self.messages()):
            for att in (call["json"] or {}).get("attachments") or []:
                if att["type"] != "inline_keyboard":
                    continue
                for row in att["payload"]["buttons"]:
                    for b in row:
                        if label in b["text"] and b["type"] == "callback":
                            self.n += 1
                            await self.push({"update_type": "message_callback", "timestamp": self.n,
                                             "callback": {"callback_id": f"cb-{self.n}", "payload": b["payload"],
                                                          "user": self._user(), "timestamp": self.n},
                                             "message": {"recipient": {"chat_id": 70000 + self.uid}}})
                            return
        raise AssertionError(f"нет кнопки «{label}»")


async def scenario_max(tmp: str) -> None:
    server, url = start_mock()
    store = Storage(str(Path(tmp) / "db.sqlite3"))
    try:
        await store.init()
        engine = Engine(store)
        bot = MaxBot(MAX_TOKEN, engine, api_base=url)
        await bot.setup()
        assert ApiMock.calls[0]["path"] == "/me" and ApiMock.calls[0]["http"] == "GET"
        me = [c for c in ApiMock.calls if c["http"] == "PATCH"][0]
        assert me["path"] == "/me" and {"name": "new", "description": "Новый проект"} in me["json"]["commands"]
        max_cmds = [c["name"] for c in me["json"]["commands"]]
        assert "diff" not in max_cmds and "code" in max_cmds and "role" in max_cmds

        u = MaxUser(bot, 42)
        await u.start()
        get = [c for c in ApiMock.calls if c["path"] == "/updates"][-1]
        assert get["query"]["types"] == "message_created,message_callback,bot_started"
        first = u.messages()[-1]["json"]
        assert first["format"] == "html" and "Штурман" in first["text"]
        kb = first["attachments"][0]
        assert kb["type"] == "inline_keyboard"
        assert kb["payload"]["buttons"][0][0] == {"type": "callback", "text": T.B_ROLE_STUDENT, "payload": "rl:student"}
        assert kb["payload"]["buttons"][1][0] == {"type": "callback", "text": T.B_ROLE_CONSULTANT, "payload": "rl:consultant"}
        await u.press("Я школьник")
        menu_kb = u.messages()[-1]["json"]["attachments"][0]
        assert menu_kb["payload"]["buttons"][0][0] == {"type": "callback", "text": T.B_NEW, "payload": "m:new"}

        # в групповых чатах бот молчит
        before = len(ApiMock.calls)
        await u.push({"update_type": "message_created", "message": {
            "sender": u._user(), "recipient": {"chat_id": 5, "chat_type": "chat"}, "body": {"text": "/start"}}})
        assert not [c for c in ApiMock.calls[before:] if c["path"] == "/messages"]

        await u.press("Новый проект")
        await u.say("Чистый район")
        await u.press("Сайт")
        await u.press("Нужна тема")
        await u.press("Доступная среда")
        await u.press("Взять направление")
        await u.press("Дальше")
        for step in STEPS[1:]:
            await u.say(step.example)
        await u.press("Скачать Word")
        for _ in range(4):
            await u.press("Пропустить")
        upload = [c for c in ApiMock.calls if c["path"] == "/uploads"][-1]
        assert upload["query"] == {"type": "file"}
        target = [c for c in ApiMock.calls if c["path"].startswith("/upload-target/")][-1]
        assert _multipart_filename(target["raw"]) == "Чистый_район.docx" and b'name="data"' in target["raw"]
        files = [c for c in u.messages() if any(a.get("type") == "file"
                                                for a in (c["json"] or {}).get("attachments") or [])]
        assert len(files) == 2, "после attachment.not.ready бот повторяет отправку"
        assert files[-1]["json"]["attachments"] == [{"type": "file", "payload": {"token": "file-token-1"}}]

        # контакт в MAX — кнопка request_contact и вложение contact с vCard
        offer = u.messages()[-1]["json"]
        assert offer["attachments"][0]["payload"]["buttons"][0][0] == {"type": "request_contact", "text": T.B_PHONE}
        vcf = "BEGIN:VCARD\nVERSION:3.0\nTEL;TYPE=cell:79161234567\nFN:Борис\nEND:VCARD"
        await u.say("", attachments=[{"type": "contact", "payload": {"vcf_info": vcf}}])
        assert (await store.find_user("max", "42"))["phone"] == "+79161234567"

        # устаревшая кнопка → уведомление через /answers
        await u.push({"update_type": "message_callback", "callback": {
            "callback_id": "old-cb", "payload": "p:open:999", "user": u._user()}, "message": {}})
        answer = [c for c in ApiMock.calls if c["path"] == "/answers"][-1]
        assert answer["query"] == {"callback_id": "old-cb"} and answer["json"] == {"notification": T.NOT_FOUND}
    finally:
        store.close()
        server.shutdown()
    assert phone_from_contact({"max_info": {"phone": "79990001122"}}) == "79990001122"


# ---------- запуск с неверным токеном ----------

async def scenario_bad_tokens(tmp: str) -> None:
    import run
    from config import Settings
    server, url = start_mock()
    try:
        store = Storage(str(Path(tmp) / "db.sqlite3"))
        engine = Engine(store)
        settings = Settings(telegram_token="0:wrong", max_token="wrong")
        for bot, name in ((TelegramBot("0:wrong", engine, api_base=url), "TELEGRAM_TOKEN"),
                          (MaxBot("wrong", engine, api_base=url), "MAX_TOKEN")):
            try:
                await run.setup_bot(bot, settings)
            except SystemExit as exc:
                assert name in str(exc) and "401" in str(exc), exc
            else:
                raise AssertionError(f"{bot.platform}: неверный токен не остановил запуск")
        # сервер недоступен — только предупреждение, запуск продолжается
        await run.setup_bot(TelegramBot(TG_TOKEN, engine, api_base="http://127.0.0.1:9"), settings)
        store.close()
    finally:
        server.shutdown()


# ---------- вебхуки ----------

def _post(url: str, body: dict, headers: dict | None = None) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


async def scenario_webhooks(tmp: str) -> None:
    server, url = start_mock()
    try:
        store = Storage(str(Path(tmp) / "db.sqlite3"))
        await store.init()
        engine = Engine(store)
        tg = TelegramBot(TG_TOKEN, engine, api_base=url)
        mx = MaxBot(MAX_TOKEN, engine, api_base=url)
        hooks = WebhookServer("127.0.0.1", 0)
        for bot in (tg, mx):
            hooks.route(f"/{bot.platform}/webhook", lambda b, h, bot=bot: bot.on_webhook(b, h, "s3cret"))
            await bot.set_webhook(f"https://goals.example.ru/{bot.platform}/webhook", "s3cret")
        await hooks.start()
        base = f"http://127.0.0.1:{hooks.port}"
        sub = [c for c in ApiMock.calls if c["path"] == "/subscriptions"][-1]["json"]
        assert sub == {"url": "https://goals.example.ru/max/webhook",
                       "update_types": ["message_created", "message_callback", "bot_started"], "secret": "s3cret"}
        tg_hook = [c for c in ApiMock.calls if c["path"].endswith("/setWebhook")][-1]["json"]
        assert tg_hook["secret_token"] == "s3cret"

        tg_update = {"update_id": 1, "message": {"message_id": 1, "from": {"id": 7, "first_name": "Ира"},
                                                 "chat": {"id": 7, "type": "private"}, "text": "/start"}}
        assert await asyncio.to_thread(_post, f"{base}/tg/webhook", tg_update) == 403, "без секрета — отказ"
        assert await asyncio.to_thread(_post, f"{base}/tg/webhook", tg_update,
                                       {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}) == 200
        max_update = {"update_type": "bot_started", "user": {"user_id": 8, "name": "Олег"}, "chat_id": 80}
        assert await asyncio.to_thread(_post, f"{base}/max/webhook", max_update,
                                       {"X-Max-Bot-Api-Secret": "s3cret"}) == 200
        def health():
            with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
                return json.loads(resp.read())
        assert await asyncio.to_thread(health) == {"ok": True}
        for _ in range(50):                                   # ответы уходят в фоне
            await asyncio.sleep(0.05)
            tg_sent = [c for c in ApiMock.calls if c["path"].endswith("/sendMessage")]
            max_sent = [c for c in ApiMock.calls if c["path"] == "/messages"]
            if tg_sent and max_sent:
                break
        assert tg_sent[-1]["json"]["chat_id"] == 7 and max_sent[-1]["query"]["user_id"] == "8"
        assert {u["platform"] for u in [await store.find_user("tg", 7), await store.find_user("max", 8)]} == {"tg", "max"}
        await hooks.stop()
        store.close()
    finally:
        server.shutdown()


def main() -> int:
    failed = 0
    cases = [("telegram", scenario_telegram), ("max", scenario_max), ("bad_tokens", scenario_bad_tokens),
             ("webhooks", scenario_webhooks)]
    for name, fn in cases:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                asyncio.run(fn(tmp))
                print(f"  ok   {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"  FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(cases) - failed}/{len(cases)} passed")
    return failed


def test_platforms():   # для pytest
    assert main() == 0


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
