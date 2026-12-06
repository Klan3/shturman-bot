"""Telegram Bot API без сторонних библиотек: getUpdates или вебхук → движок → sendMessage.

Кнопки — inline-клавиатура. Кнопка «отправить номер» в Telegram бывает только в
обычной клавиатуре под полем ввода, поэтому такое сообщение получает обычную
клавиатуру, а нажатия на её текстовые кнопки бот сопоставляет с действиями.
"""
from __future__ import annotations

import asyncio
import logging

from engine.dialog import Engine
from engine.ui import Contact, Document, Other, Press, Reply, Start, Text, UserRef

from .http import ApiError, Http

log = logging.getLogger(__name__)

COMMANDS = [
    ("start", "Выбрать режим (школьник / консультант)"), ("menu", "Главное меню"),
    ("new", "Новый проект"), ("check", "Проверить идею по базе"),
    ("code", "Открыть проект по коду"), ("projects", "Мои проекты"),
    ("ideas", "Идеи тем (603 работы)"), ("guide", "Давай помогу начать"),
    ("role", "Сменить режим"), ("help", "Как это работает"),
    ("profile", "Мои данные"), ("feedback", "Оставить отзыв"),
    ("about", "О боте"), ("cancel", "Выйти из шага"),
]


class TelegramChat:
    def __init__(self, bot: "TelegramBot", chat_id: int, user: UserRef, callback_id: str | None = None):
        self.bot, self.chat_id, self.user, self.callback_id = bot, chat_id, user, callback_id
        self.alerted = False

    def _markup(self, reply: Reply) -> dict | None:
        if not reply.buttons:
            return None
        flat = [b for row in reply.buttons for b in row]
        if any(b.contact for b in flat):                    # нужна обычная клавиатура
            mapping = {b.text: b.data for b in flat if b.data}
            self.bot.reply_maps[self.chat_id] = mapping
            keyboard = [[{"text": b.text, "request_contact": True} if b.contact else {"text": b.text}
                         for b in row] for row in reply.buttons]
            return {"keyboard": keyboard, "resize_keyboard": True, "one_time_keyboard": True}
        rows = []
        for row in reply.buttons:
            rows.append([{"text": b.text, "url": b.url} if b.url else {"text": b.text, "callback_data": b.data}
                         for b in row])
        return {"inline_keyboard": rows}

    async def send(self, reply: Reply) -> None:
        payload = {"chat_id": self.chat_id, "text": reply.text, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}}
        markup = self._markup(reply)
        if markup:
            payload["reply_markup"] = markup
        elif self.chat_id in self.bot.reply_maps:          # убрать клавиатуру с номером, если она была
            self.bot.reply_maps.pop(self.chat_id, None)
            payload["reply_markup"] = {"remove_keyboard": True}
        await self.bot.api("sendMessage", payload)

    async def send_document(self, doc: Document) -> None:
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        await self.bot.http.call("POST", "sendDocument", fields={"chat_id": self.chat_id, "caption": doc.caption},
                                 files={"document": (doc.filename, doc.data, mime)}, timeout=60)

    async def typing(self) -> None:
        try:
            await self.bot.api("sendChatAction", {"chat_id": self.chat_id, "action": "typing"})
        except ApiError:
            pass

    async def alert(self, text: str) -> None:
        if self.callback_id and not self.alerted:
            self.alerted = True
            await self.bot.api("answerCallbackQuery", {"callback_query_id": self.callback_id, "text": text,
                                                       "show_alert": True})


class TelegramBot:
    platform = "tg"

    def __init__(self, token: str, engine: Engine, *, api_base: str = "https://api.telegram.org",
                 ca_bundle: str | None = None, proxy: str | None = None):
        self.engine = engine
        self.http = Http(f"{api_base.rstrip('/')}/bot{token}", ca_bundle=ca_bundle, proxy=proxy)
        self.offset = 0
        self.reply_maps: dict[int, dict[str, str]] = {}
        self._tasks: set[asyncio.Task] = set()
        engine.register_sender(self.platform, self.send_to)

    async def api(self, method: str, payload: dict | None = None, timeout: float | None = None):
        data = await self.http.call("POST", method, json_body=payload or {}, timeout=timeout)
        if isinstance(data, dict) and data.get("ok") is False:
            raise ApiError(400, data)
        return data.get("result") if isinstance(data, dict) else data

    async def send_to(self, ext_id: str, reply: Reply) -> None:
        await TelegramChat(self, int(ext_id), UserRef(self.platform, ext_id)).send(reply)

    async def setup(self, name: str, short: str, description: str) -> None:
        """Проверка токена, затем команды, имя и описание. Ошибки оформления не мешают запуску
        (Telegram ограничивает частую смену имени), а неверный токен — ApiError 401."""
        await self.api("getMe")
        calls = [("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]}),
                 ("setMyName", {"name": name}), ("setMyShortDescription", {"short_description": short}),
                 ("setMyDescription", {"description": description})]
        for method, payload in calls:
            try:
                await self.api(method, payload)
            except ApiError as exc:
                log.warning("Telegram %s: %s", method, exc)

    # ---------- получение обновлений ----------

    async def handle_update(self, upd: dict) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            msg = cq.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id") or cq["from"]["id"]
            chat = TelegramChat(self, chat_id, self._user(cq["from"]), callback_id=cq["id"])
            await self.engine.handle(chat, Press(cq.get("data") or ""))
            if not chat.alerted:
                try:
                    await self.api("answerCallbackQuery", {"callback_query_id": cq["id"]})
                except ApiError:
                    pass
            return
        msg = upd.get("message")
        if not msg or (msg.get("chat") or {}).get("type") != "private" or "from" not in msg:
            return                                          # бот работает только в личных сообщениях
        chat_id = msg["chat"]["id"]
        chat = TelegramChat(self, chat_id, self._user(msg["from"]))
        text = msg.get("text")
        if text is not None:
            mapped = self.reply_maps.get(chat_id, {}).get(text)
            if text.startswith("/start"):
                parts = text.split(maxsplit=1)
                event = Start(parts[1] if len(parts) > 1 else None)
            elif mapped:
                self.reply_maps.pop(chat_id, None)
                event = Press(mapped)
            else:
                event = Text(text)
        elif msg.get("contact"):
            contact = msg["contact"]
            own = contact.get("user_id") in (None, msg["from"]["id"])
            event = Contact(contact.get("phone_number", "")) if own else Other()
            self.reply_maps.pop(chat_id, None)
        else:
            event = Other()
        await self.engine.handle(chat, event)

    def _user(self, u: dict) -> UserRef:
        name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or u.get("username")
        return UserRef(self.platform, str(u["id"]), name)

    def _spawn(self, upd: dict) -> asyncio.Task:
        task = asyncio.create_task(self._safe(upd))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _safe(self, upd: dict) -> None:
        try:
            await self.handle_update(upd)
        except Exception:                                   # noqa: BLE001
            log.exception("Telegram: ошибка обработки обновления")

    async def poll_once(self, timeout: int = 25, wait: bool = False) -> int:
        updates = await self.api("getUpdates", {"offset": self.offset, "timeout": timeout,
                                                "allowed_updates": ["message", "callback_query"]},
                                 timeout=timeout + 10) or []
        tasks = []
        for upd in updates:
            self.offset = max(self.offset, upd["update_id"] + 1)
            tasks.append(self._spawn(upd))
        if wait and tasks:
            await asyncio.gather(*tasks)
        return len(updates)

    async def run_polling(self) -> None:
        await self.api("deleteWebhook", {"drop_pending_updates": False})
        log.info("Telegram: получаю обновления (long polling)")
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:                        # noqa: BLE001 — сеть, сбой API
                log.warning("Telegram getUpdates: %s", exc)
                await asyncio.sleep(5)

    async def set_webhook(self, url: str, secret: str | None) -> None:
        payload = {"url": url, "allowed_updates": ["message", "callback_query"]}
        if secret:
            payload["secret_token"] = secret
        await self.api("setWebhook", payload)
        log.info("Telegram: вебхук %s", url)

    async def on_webhook(self, body: dict, headers: dict, secret: str | None) -> bool:
        if secret and headers.get("x-telegram-bot-api-secret-token") != secret:
            return False
        self._spawn(body)
        return True
