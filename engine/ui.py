"""Сообщения, кнопки и события — общие для всех мессенджеров.

Движок отвечает объектами Reply и Document, а адаптер мессенджера превращает их
в вызовы своего API. Текст — HTML из тегов <b>, <i>, <code>: его понимают и
Telegram (parse_mode=HTML), и MAX (format=html).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Button:
    text: str
    data: str | None = None        # что придёт боту при нажатии (до 64 байт)
    url: str | None = None         # кнопка-ссылка
    contact: bool = False          # запрос номера телефона


@dataclass
class Reply:
    text: str
    buttons: list[list[Button]] = field(default_factory=list)


@dataclass
class Document:
    filename: str
    data: bytes
    caption: str = ""


@dataclass(frozen=True)
class UserRef:
    platform: str                  # tg | max
    ext_id: str                    # id пользователя в мессенджере
    name: str | None = None        # имя из профиля мессенджера


class Chat(Protocol):
    user: UserRef

    async def send(self, reply: Reply) -> None: ...

    async def send_document(self, doc: Document) -> None: ...

    async def typing(self) -> None: ...

    async def alert(self, text: str) -> None: ...      # всплывающее окно после нажатия кнопки


# ---------- события от мессенджера ----------

@dataclass
class Start:
    payload: str | None = None


@dataclass
class Text:
    text: str


@dataclass
class Press:
    data: str


@dataclass
class Contact:
    phone: str


@dataclass
class Other:
    """Стикер, фото, голосовое — то, что бот не разбирает."""


Event = Start | Text | Press | Contact | Other
