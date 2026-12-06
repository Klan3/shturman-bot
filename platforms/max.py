"""MAX Bot API (dev.max.ru) без сторонних библиотек.

Адрес API — https://platform-api2.max.ru (с 19.07.2026). Ему нужен корневой
сертификат НУЦ Минцифры — тот же файл, что и для GigaChat. Токен передаётся в
заголовке Authorization. Обновления — GET /updates (long polling, для разработки)
или вебхук POST /subscriptions (рекомендуется в работе).

Что используется:
  * POST /messages?user_id=…  — текст (format=html) и inline-клавиатура;
  * POST /answers?callback_id=… — всплывающее уведомление после нажатия кнопки;
  * POST /uploads?type=file → загрузка файла → вложение {"type": "file", "payload": {"token": …}};
  * события message_created, message_callback, bot_started.
"""
from __future__ import annotations

import asyncio
import logging
import re

from engine.dialog import Engine
from engine.ui import Contact, Document, Other, Press, Reply, Start, Text, UserRef

from .http import ApiError, Http

log = logging.getLogger(__name__)

UPDATE_TYPES = ["message_created", "message_callback", "bot_started"]
COMMANDS = [("start", "Начать и выбрать режим"), ("menu", "Главное меню"), ("new", "Новый проект"),
            ("check", "Проверить идею по базе"), ("code", "Открыть проект по коду"), ("projects", "Мои проекты"),
            ("ideas", "Идеи тем"), ("guide", "Давай помогу начать"), ("role", "Сменить режим"),
            ("help", "Как это работает"), ("cancel", "Выйти из шага")]


def keyboard(reply: Reply) -> list[dict]:
    if not reply.buttons:
        return []
    rows = []
    for row in reply.buttons:
        out = []
        for b in row:
            if b.contact:
                out.append({"type": "request_contact", "text": b.text})
            elif b.url:
                out.append({"type": "link", "text": b.text, "url": b.url})
            else:
                out.append({"type": "callback", "text": b.text, "payload": b.data})
        rows.append(out)
    return [{"type": "inline_keyboard", "payload": {"buttons": rows}}]


def phone_from_contact(payload: dict) -> str | None:
    """Номер из вложения contact: vcf_info (vCard с TEL) или поля max_info/tam_info."""
    vcf = payload.get("vcf_info") or ""
    m = re.search(r"TEL[^:\n]*:([+\d][\d\s()+-]{6,})", vcf)
    if m:
        return m.group(1).strip()
    for key in ("max_info", "tam_info"):
        info = payload.get(key) or {}
        if isinstance(info, dict) and info.get("phone"):
            return str(info["phone"])
    return None


class MaxChat:
    def __init__(self, bot: "MaxBot", user: UserRef, chat_id: int | None = None, callback_id: str | None = None):
        self.bot, self.user, self.chat_id, self.callback_id = bot, user, chat_id, callback_id
        self.alerted = False

    async def send(self, reply: Reply) -> None:
        body = {"text": reply.text, "format": "html"}
        attachments = keyboard(reply)
        if attachments:
            body["attachments"] = attachments
        await self.bot.http.call("POST", "messages", params={"user_id": self.user.ext_id}, json_body=body)

    async def send_document(self, doc: Document) -> None:
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        upload = await self.bot.http.call("POST", "uploads", params={"type": "file"})
        url, token = upload.get("url"), upload.get("token")
        result = await self.bot.http.call("POST", url, files={"data": (doc.filename, doc.data, mime)}, timeout=120)
        token = (result or {}).get("token") or token
        if not token:
            raise ApiError(500, f"MAX не вернул token файла: {result}")
        body = {"text": doc.caption, "attachments": [{"type": "file", "payload": {"token": token}}]}
        delay = 0.5
        for attempt in range(6):                            # файл обрабатывается не сразу
            try:
                await self.bot.http.call("POST", "messages", params={"user_id": self.user.ext_id}, json_body=body)
                return
            except ApiError as exc:
                if "attachment.not.ready" not in str(exc.payload) or attempt == 5:
                    raise
                await asyncio.sleep(delay)
                delay *= 2

    async def typing(self) -> None:
        if not self.chat_id:
            return
        try:
            await self.bot.http.call("POST", f"chats/{self.chat_id}/actions", json_body={"action": "typing_on"})
        except ApiError:
            pass

    async def alert(self, text: str) -> None:
        if self.callback_id and not self.alerted:
            self.alerted = True
            await self.bot.http.call("POST", "answers", params={"callback_id": self.callback_id},
                                     json_body={"notification": text})


class MaxBot:
    platform = "max"

    def __init__(self, token: str, engine: Engine, *, api_base: str = "https://platform-api2.max.ru",
                 ca_bundle: str | None = None):
        self.engine = engine
        self.http = Http(api_base, headers={"Authorization": token}, ca_bundle=ca_bundle)
        self.marker: int | None = None
        self._tasks: set[asyncio.Task] = set()
        engine.register_sender(self.platform, self.send_to)

    async def send_to(self, ext_id: str, reply: Reply) -> None:
        await MaxChat(self, UserRef(self.platform, ext_id)).send(reply)

    async def setup(self) -> None:
        """Проверка токена и список команд в меню бота. Описание и аватар задаются в MasterBot."""
        await self.http.call("GET", "me")                  # неверный токен — ApiError 401
        try:
            await self.http.call("PATCH", "me", json_body={"commands": [{"name": c, "description": d}
                                                                        for c, d in COMMANDS]})
        except ApiError as exc:
            log.warning("MAX: не удалось задать команды: %s", exc)

    @staticmethod
    def _user(u: dict) -> UserRef:
        name = u.get("name") or " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or None
        return UserRef("max", str(u["user_id"]), name)

    async def handle_update(self, upd: dict) -> None:
        kind = upd.get("update_type")
        if kind == "bot_started":
            user = self._user(upd["user"])
            await self.engine.handle(MaxChat(self, user, upd.get("chat_id")), Start(upd.get("payload")))
        elif kind == "message_callback":
            cb = upd.get("callback") or {}
            user = self._user(cb.get("user") or {})
            chat_id = (((upd.get("message") or {}).get("recipient")) or {}).get("chat_id")
            chat = MaxChat(self, user, chat_id, callback_id=cb.get("callback_id"))
            await self.engine.handle(chat, Press(cb.get("payload") or ""))
        elif kind == "message_created":
            msg = upd.get("message") or {}
            sender = msg.get("sender") or {}
            recipient = msg.get("recipient") or {}
            if sender.get("is_bot") or recipient.get("chat_type") not in (None, "dialog"):
                return                                      # только личные диалоги
            user = self._user(sender)
            body = msg.get("body") or {}
            text = body.get("text")
            event = Other()
            for att in body.get("attachments") or []:
                if att.get("type") == "contact":
                    phone = phone_from_contact(att.get("payload") or {})
                    event = Contact(phone) if phone else Other()
            if text:
                event = Start(text.split(maxsplit=1)[1] if " " in text else None) if text.startswith("/start") \
                    else Text(text)
            await self.engine.handle(MaxChat(self, user, recipient.get("chat_id")), event)

    def _spawn(self, upd: dict) -> asyncio.Task:
        task = asyncio.create_task(self._safe(upd))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _safe(self, upd: dict) -> None:
        try:
            await self.handle_update(upd)
        except Exception:                                   # noqa: BLE001
            log.exception("MAX: ошибка обработки обновления")

    async def poll_once(self, timeout: int = 30, wait: bool = False) -> int:
        params = {"timeout": timeout, "types": ",".join(UPDATE_TYPES), "marker": self.marker}
        data = await self.http.call("GET", "updates", params=params, timeout=timeout + 15)
        updates = data.get("updates") or []
        if data.get("marker") is not None:
            self.marker = data["marker"]
        tasks = [self._spawn(u) for u in updates]
        if wait and tasks:
            await asyncio.gather(*tasks)
        return len(updates)

    async def run_polling(self) -> None:
        log.info("MAX: получаю обновления (long polling)")
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:                        # noqa: BLE001
                log.warning("MAX /updates: %s", exc)
                await asyncio.sleep(5)

    async def set_webhook(self, url: str, secret: str | None) -> None:
        body = {"url": url, "update_types": UPDATE_TYPES}
        if secret:
            body["secret"] = secret
        await self.http.call("POST", "subscriptions", json_body=body)
        log.info("MAX: вебхук %s", url)

    async def on_webhook(self, body: dict, headers: dict, secret: str | None) -> bool:
        if secret and headers.get("x-max-bot-api-secret") != secret:
            return False
        self._spawn(body)
        return True
