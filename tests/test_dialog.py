"""Сценарии диалога через движок: тест «пишет» и «нажимает кнопки по подписи».

Каждое сообщение бота проверяется: HTML, который примут Telegram и MAX, длина,
ограничения на кнопки (64 байта данных, до 7 кнопок в ряду, до 30 рядов).
Запуск: python -m tests.test_dialog
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import topics                                # noqa: E402
from core.formats import FORMATS                       # noqa: E402
from core.llm import LLMClient                         # noqa: E402
from core.steps import STEPS                           # noqa: E402
from core.storage import Storage                       # noqa: E402
from engine import texts as T                          # noqa: E402
from engine.dialog import Engine, extract_share_code   # noqa: E402
from engine.ui import Contact, Other, Press, Reply, Start, Text, UserRef   # noqa: E402
from tests.test_core import GigaMock, giga_env, giga_server            # noqa: E402

TAGS = {"b", "i", "u", "s", "code", "pre", "a"}
BANNED = re.compile(r"сформулир|учител|преподава|руководител|наставник", re.I)
EVALUATIVE = re.compile(r"неправил|правильн|ошибк|ошибочн|не является|это не проблема|недопустим|запрещ|обязан", re.I)


class HtmlCheck(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack, self.errors = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in TAGS:
            self.errors.append(f"тег <{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"лишний </{tag}>")

    def handle_data(self, data):
        if any(ch in data for ch in "<>&"):
            self.errors.append(f"неэкранированный символ: {data[:40]!r}")

    @classmethod
    def errors_in(cls, text: str) -> list[str]:
        p = cls()
        p.feed(text)
        p.close()
        return p.errors + [f"не закрыт <{t}>" for t in p.stack]


class FakeChat:
    def __init__(self, world: "World", user: UserRef):
        self.world, self.user = world, user

    async def send(self, reply: Reply) -> None:
        errors = HtmlCheck.errors_in(reply.text)
        assert not errors, f"HTML: {errors}\n{reply.text}"
        assert len(reply.text) <= 3900, "длиннее лимита мессенджера"
        assert len(reply.buttons) <= 30
        for row in reply.buttons:
            assert 1 <= len(row) <= 7, "MAX: до 7 кнопок в ряду"
            numeric_picker = all(b.text.isdigit() for b in row)
            if not numeric_picker:
                assert len(row) <= 2, f"слишком много кнопок в ряду (обрежется на телефоне): {[b.text for b in row]}"
                if len(row) == 2:
                    assert all(len(b.text) <= 12 for b in row), f"длинные кнопки в 2 столбца: {[b.text for b in row]}"
            for b in row:
                assert b.text and len(b.text) <= 30, f"слишком длинная кнопка для узкого экрана ({len(b.text)}): {b.text}"
                if b.contact:
                    assert b.data is None
                else:
                    assert b.data and len(b.data.encode()) <= 64, f"callback_data: {b.data}"
        self.world.sent.append((self.user.ext_id, reply))

    async def send_document(self, doc) -> None:
        self.world.docs.append((self.user.ext_id, doc))

    async def typing(self) -> None:
        pass

    async def alert(self, text: str) -> None:
        self.world.alerts.append(text)


class World:
    def __init__(self, tmp: str, llm: LLMClient | None = None, admins=frozenset()):
        self.store = Storage(str(Path(tmp) / "db.sqlite3"))
        self.engine = Engine(self.store, llm, admins=admins)
        self.sent: list[tuple[str, Reply]] = []
        self.docs: list = []
        self.alerts: list[str] = []

    async def init(self):
        await self.store.init()

    def chat(self, uid: str, platform: str = "tg") -> FakeChat:
        return FakeChat(self, UserRef(platform, uid, f"Пользователь {uid}"))

    async def say(self, uid: str, text: str, platform: str = "tg"):
        await self.engine.handle(self.chat(uid, platform), Text(text))

    async def press(self, uid: str, label: str, platform: str = "tg"):
        for ext, reply in reversed(self.sent):
            if ext != uid:
                continue
            for row in reply.buttons:
                for b in row:
                    if label in b.text and b.data:
                        await self.engine.handle(self.chat(uid, platform), Press(b.data))
                        return
        raise AssertionError(f"нет кнопки «{label}»:\n{self.last(uid, 2)}")

    def last(self, uid: str, n: int = 1) -> str:
        return "\n---\n".join([r.text for e, r in self.sent if e == uid][-n:])

    def last_buttons(self, uid: str) -> list[str]:
        reply = [r for e, r in self.sent if e == uid][-1]
        return [b.text for row in reply.buttons for b in row]

    async def answer_all(self, uid: str, start: int = 0):
        for i in range(start, 10):
            await self.say(uid, STEPS[i].example)


# ---------- тексты ----------

def test_texts_simple_and_neutral():
    """Без «сформулировать проект», без «учитель/руководитель/наставник», без DeepSeek и оценок; короткие предложения."""
    text_consts = [v for k, v in vars(T).items() if k.isupper() and isinstance(v, str)]
    strings = list(text_consts) + [v for v in T.MODE_INTRO.values()]
    for s in STEPS:
        strings += [s.question, s.hint, s.question_decompose or "", *s.subquestions]
    strings += [t.tip for t in topics.THEMES.values()] + [t.question for t in topics.THEMES.values()]
    strings += [t.seed for t in topics.THEMES.values()]
    strings += [f.label for f in FORMATS.values()]
    bad = [s for s in strings if BANNED.search(s)]
    assert not bad, bad
    assert not [s for s in text_consts if "deepseek" in s.lower()], "экрана сравнения с DeepSeek не должно быть"
    eval_bad = [s for s in text_consts if EVALUATIVE.search(s)]
    assert not eval_bad, f"оценочные слова в texts.py: {eval_bad}"
    for s in strings:
        plain = re.sub(r"<[^>]+>|\{[^}]+\}", "", s)
        for sentence in re.split(r"(?<=[.!?…])\s+|\n", plain):
            words = re.findall(r"[А-Яа-яЁёA-Za-z0-9-]+", sentence)
            assert len(words) <= 20, f"длинное предложение ({len(words)} слов): {sentence}"


# ---------- сценарии ----------

async def scenario_idea_mode(w: World) -> None:
    U = "1"
    await w.engine.handle(w.chat(U), Start())
    first = w.last(U)
    assert "Штурман" in first and "консультации" in first
    assert "телефон" not in first.lower() and "фио" not in first.lower(), "в начале ничего личного не спрашиваем"
    assert w.last_buttons(U) == [T.B_ROLE_STUDENT, T.B_ROLE_CONSULTANT]
    await w.press(U, "Я школьник")
    assert "🆕 Новый проект" in w.last_buttons(U)

    await w.press(U, "Новый проект")
    await w.say(U, "Бот-напоминалка на Python")
    assert T.TITLE_TECH in w.last(U, 2), "мягкая подсказка про технологию в названии"
    await w.press(U, "Чат-бот")
    await w.press(U, "Есть идея")
    pid = (await w.store.user_projects((await w.store.find_user("tg", U))["id"]))[0]["id"]
    assert "Шаг 1 из 10" in w.last(U)

    await w.say(U, STEPS[0].example)
    await w.say(U, "Нет удобного приложения")             # слабый ответ принимается без навязчивых вопросов
    assert "Шаг 3 из 10" in w.last(U)
    await w.say(U, "ок")
    assert T.TOO_SHORT in w.last(U)
    await w.press(U, "Наводящие вопросы")                 # только по кнопке
    assert "Наводящие вопросы" in w.last(U) and "Какой возраст или класс?" in w.last(U)
    await w.press(U, "Пример")
    assert "Ученики 8–11 классов" in w.last(U)
    await w.answer_all(U, start=2)
    shown = w.last(U, 6)
    assert T.ALL_DONE in shown and "<b>Задачи</b>" in shown
    assert "Что можно уточнить" not in shown, "вопросы для обсуждения — только по кнопке"
    await w.press(U, "Что обсудить")
    assert "Проблема:" in w.last(U) and "неудобно людям" in w.last(U)

    # правка шага: 🧭 показывает вопросы к ответу, «Дополнить» дописывает
    await w.press(U, "К проекту")
    await w.press(U, "Ответы")
    await w.press(U, "2. Проблема")
    await w.press(U, "Наводящие вопросы")
    assert "неудобно людям" in w.last(U)
    await w.press(U, "Дополнить")
    await w.say(U, "Ученики забывают задания и получают двойки")
    project = await w.store.get_project(pid)
    assert project["answers"]["problem"]["text"] == "Нет удобного приложения. Ученики забывают задания и получают двойки"
    assert "для решения проблемы: ученики забывают задания" in w.last(U, 6)

    # Word: титульный лист — только сейчас, всё можно пропустить
    await w.press(U, "Скачать Word")
    assert T.TP_START in w.last(U, 2) and T.TP_AUTHORS in w.last(U)
    await w.say(U, "Аня, Борис, Вера, Глеб")
    assert T.TP_AUTHORS_MANY in w.last(U)
    await w.say(U, "Анна Смирнова, Борис Петров")
    await w.say(U, "10 «А»")
    assert T.TP_CONSULTANT in w.last(U) and len(w.last_buttons(U)) == 1, "имени в профиле нет — только «Пропустить»"
    await w.press(U, "Пропустить")
    await w.press(U, "Пропустить")                         # школа
    assert len(w.docs) == 1
    from docx import Document
    body = "\n".join(p.text for p in Document(BytesIO(w.docs[-1][1].data)).paragraphs)
    for part in ("«БОТ-НАПОМИНАЛКА НА PYTHON»", "Анна Смирнова", "ученики 10 «А» класса", "Консультант:"):
        assert part in body, part
    assert w.docs[-1][1].filename == "Бот-напоминалка_на_Python.docx"

    # контакт — один раз и по желанию
    assert T.CONTACT_OFFER in w.last(U)
    await w.engine.handle(w.chat(U), Contact("89991234567"))
    user = await w.store.find_user("tg", U)
    assert user["phone"] == "+79991234567" and T.CONTACT_SAVED in w.last(U)
    await w.press(U, "Мои проекты")
    await w.press(U, "Бот-напоминалка")
    await w.press(U, "Скачать Word")
    assert len(w.docs) == 2 and T.CONTACT_OFFER not in w.last(U), "второй раз ничего не спрашиваем"


async def scenario_skip_everything(w: World) -> None:
    """Можно пройти всё без единого личного данного и без названия проекта."""
    U = "2"
    await w.engine.handle(w.chat(U), Start())
    await w.press(U, "Я школьник")
    await w.press(U, "Новый проект")
    await w.press(U, "Придумаю потом")
    await w.press(U, "Сайт")
    await w.press(U, "Есть идея")
    await w.answer_all(U)
    assert "Проект без названия" in w.last(U, 6)
    await w.press(U, "Скачать Word")
    assert T.TP_TITLE in w.last(U), "название спросим в конце, если его не было"
    for _ in range(5):
        await w.press(U, "Пропустить")
    assert len(w.docs) == 1
    await w.press(U, "Не нужно")
    user = await w.store.find_user("tg", U)
    assert not (user["phone"] or user["email"] or user["name"])


async def scenario_topic_mode_and_ideas(w: World) -> None:
    U = "3"
    await w.engine.handle(w.chat(U), Start())
    await w.press(U, "Я школьник")
    await w.press(U, "Идеи тем")
    assert "429 IT-работ" in w.last(U) and "🔥" in " ".join(w.last_buttons(U))
    await w.press(U, "Доступная среда")
    assert "Редкое направление" in w.last(U) and "Примеры" in w.last(U)
    await w.press(U, "Все направления")
    await w.press(U, "Анализ")
    text = w.last(U)
    assert "Чаще всего" in text and "Реже всего" in text and "труднее показать новизну" in text
    assert "Технологии:" not in text and "Python" not in text
    await w.press(U, "Находки")
    assert "Telegram" not in w.last(U)

    await w.say(U, "/new")
    await w.say(U, "Чистый район")
    await w.press(U, "Сайт")
    await w.press(U, "Нужна тема")
    assert "Шаг 1 из 10 · Тема" in w.last(U)
    assert any("🌱" in b for b in w.last_buttons(U))
    await w.press(U, "Помощь людям и экология")
    assert "Так уже делали" in w.last(U)
    assert T.B_AI_IDEAS not in w.last_buttons(U), "без GigaChat кнопки идей нет"
    await w.press(U, "Взять направление")
    await w.say(U, "Карта мест, где принимают батарейки в нашем районе")
    pid = (await w.store.user_projects((await w.store.find_user("tg", U))["id"]))[0]["id"]
    project = await w.store.get_project(pid)
    assert project["answers"]["idea"]["text"].endswith("в нашем районе")
    assert set(project["suggestions"]) == {"research", "stack", "data", "timeline"}
    assert "Шаг 2 из 10" in w.last(U)


async def scenario_profile_feedback_stats(w: World) -> None:
    U, ADMIN = "4", "77"
    await w.engine.handle(w.chat(U), Start())
    await w.press(U, "Я консультант")
    await w.press(U, "Мои данные")
    assert "всё по желанию" in w.last(U) and "Консультант" in w.last(U)
    await w.press(U, "Имя")
    await w.say(U, "Ольга Николаевна")
    await w.press(U, "Контакт")
    await w.say(U, "olga@school.ru")
    user = await w.store.find_user("tg", U)
    assert user["name"] == "Ольга Николаевна" and user["email"] == "olga@school.ru"

    # в режиме консультанта имя из профиля предлагается для строки «Консультант»
    await w.say(U, "/new")
    await w.say(U, "Проект")
    await w.press(U, "Чат-бот")
    await w.press(U, "Есть идея")
    await w.answer_all(U)
    await w.press(U, "Скачать Word")
    await w.press(U, "Пропустить")                         # авторы
    await w.press(U, "Пропустить")                         # класс
    assert "✅ Ольга Николаевна" in w.last_buttons(U)
    await w.press(U, "Ольга Николаевна")
    await w.press(U, "Пропустить")                         # школа
    from docx import Document
    body = "\n".join(p.text for p in Document(BytesIO(w.docs[-1][1].data)).paragraphs)
    assert "Ольга Николаевна" in body

    # в режиме школьника имя из профиля предлагается для строки «Автор», а не «Консультант»
    S = "4s"
    await w.engine.handle(w.chat(S), Start())
    await w.press(S, "Я школьник")
    await w.press(S, "Мои данные")
    await w.press(S, "Имя")
    assert "Автор" in w.last(S)
    await w.say(S, "Иван Орлов")
    await w.say(S, "/new")
    await w.say(S, "Трекер")
    await w.press(S, "Чат-бот")
    await w.press(S, "Есть идея")
    await w.answer_all(S)
    await w.press(S, "Скачать Word")
    assert "✅ Иван Орлов" in w.last_buttons(S)
    await w.press(S, "Иван Орлов")
    await w.press(S, "Пропустить")                         # класс
    assert "✅ Иван Орлов" not in w.last_buttons(S), "школьнику не подставляем своё имя в строку «Консультант»"
    await w.press(S, "Пропустить")
    await w.press(S, "Пропустить")
    s_body = "\n".join(p.text for p in Document(BytesIO(w.docs[-1][1].data)).paragraphs)
    assert "Иван Орлов" in s_body

    # стереть данные
    await w.press(U, "Меню")
    await w.press(U, "Мои данные")
    await w.press(U, "Стереть")
    await w.press(U, "Да, стереть")
    user = await w.store.find_user("tg", U)
    assert not (user["name"] or user["email"])

    # отзыв уходит админу в другой мессенджер
    got = []

    async def max_sender(ext_id, reply):
        got.append((ext_id, reply.text))
    w.engine.register_sender("max", max_sender)
    w.engine.admins = frozenset({("max", ADMIN)})
    await w.press(U, "Отзыв")
    await w.say(U, "Хочется видеть пример черновика до начала")
    assert T.FEEDBACK_THANKS in w.last(U)
    assert got and got[0][0] == ADMIN and "пример черновика" in got[0][1]
    await w.say(U, "/stats")
    assert T.STATS_DENIED in w.last(U)
    await w.engine.handle(w.chat(ADMIN, "max"), Text("/stats"))
    assert "Отзывов: 1" in w.last(ADMIN) and "MAX: 1" in w.last(ADMIN)


async def scenario_robustness(w: World, tmp: str) -> None:
    A, B = "5", "6"
    await w.engine.handle(w.chat(A), Start())
    await w.say(A, "/new")
    await w.engine.handle(w.chat(A), Other())                      # в текстовом состоянии ждём текст
    assert T.WAIT_TEXT in w.last(A)
    await w.say(A, "Проект А")
    await w.engine.handle(w.chat(A), Other())                      # в new.format ждём кнопку, а не текст
    assert w.last(A) == T.WAIT_BUTTON
    await w.press(A, "Игра")
    await w.engine.handle(w.chat(A), Other())                      # в new.mode тоже ждём кнопку
    assert w.last(A) == T.WAIT_BUTTON
    await w.say(A, "текст вместо режима")
    assert w.last(A) == T.WAIT_BUTTON
    await w.press(A, "Есть идея")
    await w.say(A, STEPS[0].example)
    pid = (await w.store.user_projects((await w.store.find_user("tg", A))["id"]))[0]["id"]

    # перезапуск бота: новый движок продолжает с того же шага
    store2 = Storage(str(Path(tmp) / "db.sqlite3"))
    try:
        engine2 = Engine(store2)
        await engine2.handle(w.chat(A), Text(STEPS[1].example))
        assert (await w.store.get_project(pid))["answers"]["problem"]["text"] == STEPS[1].example
    finally:
        store2.close()

    await w.engine.handle(w.chat(B), Press(f"p:open:{pid}"))       # чужой проект
    assert w.alerts[-1] == T.NOT_FOUND
    await w.engine.handle(w.chat(B), Press("zz:1"))
    assert w.alerts[-1] == T.STALE
    await w.engine.handle(w.chat(A), Other())
    assert T.WAIT_TEXT in w.last(A)
    await w.say(A, "/cancel")
    assert T.CANCELLED in w.last(A)
    await w.engine.handle(w.chat(A), Other())                      # вне состояния показываем меню
    assert T.UNKNOWN in w.last(A) and T.B_NEW in w.last_buttons(A)
    await w.say(A, "просто текст")
    assert T.UNKNOWN in w.last(A)
    await w.engine.handle(w.chat(A), Contact("+79990000000"))      # контакт без запроса не сохраняем
    assert not (await w.store.find_user("tg", A))["phone"]
    await w.say(A, "/profile")
    await w.press(A, "Контакт")
    await w.engine.handle(w.chat(A), Other())                      # в состоянии contact принимается и текст → WAIT_TEXT
    assert w.last(A) == T.WAIT_TEXT
    await w.say(A, "/cancel")


async def scenario_gigachat(tmp: str) -> None:
    server, url = giga_server()
    w = World(tmp, LLMClient.from_env(giga_env(url)))
    try:
        await w.init()
        U = "7"
        GigaMock.replies = [
            json.dumps({"ideas": [{"title": "Карта шума района", "problem": "Жители не знают, где тихо"},
                                  {"title": "Бот о свободных площадках", "problem": "Нет данных о загрузке"}]},
                       ensure_ascii=False),
            json.dumps({s.key: s.example for s in STEPS if s.key != "idea"}, ensure_ascii=False),
            json.dumps({"questions": ["Кто живёт рядом с шумными местами?", "Как вы измерите шум?"]},
                       ensure_ascii=False),
            json.dumps({"relevance": "Абзац.", "goal": "Разработать карту шума.", "result": "Итог.",
                        "tasks": [f"Выполнить этап {i}" for i in range(1, 9)], "keywords": ["шум"],
                        "remarks": ["Уточнить аудиторию"]}, ensure_ascii=False),
        ]
        await w.engine.handle(w.chat(U), Start())
        await w.press(U, "Я школьник")
        await w.press(U, "Мои данные")
        await w.press(U, "Имя")
        await w.say(U, "Пётр Петров")
        await w.say(U, "/new")
        await w.press(U, "Придумаю потом")
        await w.press(U, "Сайт")
        await w.press(U, "Нужна тема")
        await w.press(U, "Город и путешествия")
        await w.press(U, "Идеи от GigaChat")
        assert "Карта шума района" in w.last(U) and "1" in w.last_buttons(U)
        await w.press(U, "1")
        assert T.VARIANTS_AI in w.last(U, 2) and "🤖" in w.last(U)
        await w.press(U, "Наводящие вопросы")
        assert "Вопросы от GigaChat" in w.last(U) and "Как вы измерите шум?" in w.last(U)
        for _ in range(1, 10):
            await w.press(U, "Оставить вариант")
        assert "Ответов взято из вариантов бота: 10 из 10" in w.last(U, 6)
        await w.press(U, "Улучшить текст")
        assert "Текст поправил GigaChat" in w.last(U, 6)
        await w.press(U, "Без правок ИИ")
        bodies = " ".join(e["body"] for e in GigaMock.log)
        for private in ("Пётр", "Петров", "Пользователь 7"):
            assert private not in bodies, f"{private} не должно уходить в GigaChat"
        assert sum(e["path"] == "/oauth" for e in GigaMock.log) == 1, "токен кешируется"
    finally:
        w.store.close()
        server.shutdown()


async def scenario_newcomer_guide_check_and_criteria(w: World) -> None:
    """Интерфейс для новичков («Давай помогу»), сверка с 603 работами, отсутствие DeepSeek, 7 критериев."""
    U = "8"
    await w.engine.handle(w.chat(U), Start())
    welcome = w.last(U)
    assert "603" in welcome and "ГОСТ 7.32-2017" in welcome and "7 критериям" in welcome
    assert "deepseek" not in welcome.lower()
    assert w.last_buttons(U) == [T.B_ROLE_STUDENT, T.B_ROLE_CONSULTANT]
    await w.press(U, "Я школьник")
    start_btns = w.last_buttons(U)
    assert T.B_GUIDE in start_btns and T.B_CHECK_IDEA in start_btns
    assert not any("deepseek" in b.lower() for b in start_btns), "кнопки про DeepSeek быть не должно"

    # «Новый проект» и «Давай помогу начать» стоят первыми в меню школьника
    assert start_btns[:2] == [T.B_NEW, T.B_GUIDE]
    await w.press(U, "Давай помогу")
    assert "Давай помогу разобраться" in w.last(U)
    assert not any("deepseek" in b.lower() for b in w.last_buttons(U))
    await w.press(U, "Пример готового черновика")
    assert "Дедлайн" in w.last(U) and "ГОСТ 7.32-2017" in w.last(U)
    await w.press(U, "Нет идеи")
    assert T.NEW_FORMAT in w.last(U), "для «Нет идеи» сразу спрашиваем формат, не мучая названием"
    await w.say(U, "текст вместо кнопки")
    assert T.WAIT_BUTTON in w.last(U), "при ожидании кнопки не говорим «Жду ответ текстом»"
    await w.engine.handle(w.chat(U), Other())
    assert w.last(U) == T.WAIT_BUTTON, "на нетекстовое событие в new.format тоже просим кнопку"
    await w.press(U, "Сайт")
    assert "Шаг 1 из 10 · Тема" in w.last(U)
    # пустой проект без идеи и названия: сверка с базой просит сначала заполнить идею
    await w.press(U, "Пауза")
    await w.press(U, "Мои проекты")
    await w.press(U, "0/10")
    await w.press(U, "Похожие работы в базе")
    assert "У проекта пока нет названия и описания идеи" in w.last(U)
    assert "нестандартно" not in w.last(U)

    # /diff больше не открывает экран сравнения с DeepSeek
    await w.say(U, "/diff")
    assert "deepseek" not in w.last(U).lower()

    # «Проверить идею по базе» + создание проекта из проверенной идеи
    await w.press(U, "Проверить идею по базе")
    await w.say(U, "я")
    assert T.CHECK_IDEA_BAD in w.last(U)
    await w.say(U, "123456")
    assert T.CHECK_IDEA_BAD in w.last(U)
    await w.say(U, "!!!???")
    assert T.CHECK_IDEA_BAD in w.last(U)
    await w.say(U, "Чат-бот для подготовки к ЕГЭ по математике")
    nov = w.last(U)
    assert "Учёба и экзамены" in nov and "Похожие работы прошлых лет" in nov
    # проверяем улучшенный поиск на финансах, слепой печати (WORDGUARD) и редкой теме с ориентирами
    await w.say(U, "Приложение для учёта финансов и карманных денег")
    fin_nov = w.last(U)
    assert "Сервисы на каждый день" in fin_nov and "университет" not in fin_nov.lower()
    await w.say(U, "Тренажёр слепой печати")
    assert "WORDGUARD" in w.last(U) or "вслепую" in w.last(U).lower()
    await w.say(U, "Бот для школьной столовой чтобы заказывать еду без очереди")
    assert "Прямых совпадений в базе не нашлось" in w.last(U) and "Для ориентира" in w.last(U)
    # можно сразу написать другую идею без повторного нажатия кнопки
    await w.say(U, "Карта раздельного сбора батареек и мусора в районе")
    assert "Помощь людям и экология" in w.last(U)
    await w.press(U, "Создать проект по идее")
    await w.press(U, "Чат-бот")
    assert T.SEED_SAVED in w.last(U, 2) and "Шаг 2 из 10 · Проблема" in w.last(U)

    # проверка по 7 критериям работает даже для частично заполненного проекта и не показывает «из вариантов бота: 0»
    await w.say(U, "Нет удобного приложения")
    await w.press(U, "Пауза")
    await w.press(U, "Мои проекты")
    # безымянный проект с идеей различим в списке по фрагменту идеи
    assert any("Карта раздельного" in b for b in w.last_buttons(U)), w.last_buttons(U)
    await w.press(U, "2/10")
    assert "Идея:" in w.last(U) and "батареек" in w.last(U)
    await w.press(U, "Проверка по критериям")
    crit = w.last(U)
    assert "Проверка по критериям" in crit and "Своих ответов команды: 2 из 10" in crit
    assert "все написаны самостоятельно" in crit
    assert "вариантов бота: 0" not in crit
    assert "🟡" in crit and "⚪" in crit
    await w.press(U, "Похожие работы в базе")
    assert "Сверка с базой 603" in w.last(U)

    # имя бота настраивается через BOT_NAME без жёстко вшитого «Штурман»
    custom_engine = Engine(w.store, bot_name="Компас")
    U2 = "9"
    await custom_engine.handle(w.chat(U2), Start())
    assert "Компас" in w.last(U2) and "Штурман" not in w.last(U2)
    await custom_engine.handle(w.chat(U2), Text("/about"))
    assert "Компас" in w.last(U2) and "Штурман" not in w.last(U2)


async def scenario_student_consultant_handoff(w: World) -> None:
    """Полный цикл совместной консультации: школьник -> код -> разбор консультанта -> заметка -> отзыв доступа."""
    STUDENT, CONSULTANT, CONSULTANT2 = "s1", "c1", "c2"

    # 1. Школьник выбирает режим, проходит проект в режиме «Нужна тема» с 1 заготовкой бота (Технологии)
    await w.engine.handle(w.chat(STUDENT), Start())
    await w.press(STUDENT, "Я школьник")
    await w.press(STUDENT, "Новый проект")
    await w.say(STUDENT, "Дедлайн")
    await w.press(STUDENT, "Чат-бот")
    await w.press(STUDENT, "Нужна тема")
    await w.say(STUDENT, STEPS[0].example)
    # шаги 2..6 пишем сами, шаг 7 (stack) берём из заготовки бота, шаги 8..10 пишем сами
    for i in range(1, 6):
        await w.say(STUDENT, STEPS[i].example)
    await w.press(STUDENT, "Оставить вариант")              # stack -> source="suggested"
    for i in range(7, 10):
        await w.say(STUDENT, STEPS[i].example)

    # В проверке критериев понятно указано, какой именно шаг из заготовок бота
    await w.press(STUDENT, "Проверка по критериям")
    s_crit = w.last(STUDENT)
    assert "Своих ответов команды: 9 из 10" in s_crit and "Технологии" in s_crit
    assert "вариантов бота: 0" not in s_crit

    # Школьник передаёт проект консультанту и получает 6-значный код
    await w.press(STUDENT, "Передать консультанту")
    share_msg = w.last(STUDENT)
    m = re.search(r"<code>([A-Z0-9]{6})</code>", share_msg)
    assert m, f"ожидался 6-значный код доступа:\n{share_msg}"
    code1 = m.group(1)
    student_pid = (await w.store.user_projects((await w.store.find_user("tg", STUDENT))["id"]))[0]["id"]

    # 2. Консультант выбирает режим консультанта, смотрит справочник и открывает проект по коду
    await w.engine.handle(w.chat(CONSULTANT), Start())
    await w.press(CONSULTANT, "Я консультант")
    c_menu = w.last_buttons(CONSULTANT)
    assert T.B_OPEN_CODE in c_menu and T.B_TEAM_PROJECTS in c_menu and T.B_RUBRIC in c_menu
    await w.press(CONSULTANT, "7 критериев и анализ тем")
    assert "7 критериев «Инженеров будущего»" in w.last(CONSULTANT)
    await w.press(CONSULTANT, "Анализ 603 работ")
    assert "Анализ IT-тем" in w.last(CONSULTANT)
    await w.say(CONSULTANT, "/menu")
    await w.press(CONSULTANT, "Открыть проект по коду")
    await w.say(CONSULTANT, "BAD999")
    assert T.CODE_NOT_FOUND in w.last(CONSULTANT)
    # ввод в нижнем регистре с дефисом и из пересланного текста работает
    await w.say(CONSULTANT, f"Код проекта: {code1.lower()}")
    brief = w.last(CONSULTANT)
    assert "Разбор к консультации" in brief and "Дедлайн" in brief
    assert "Из заготовок бота без правок: 1 (Технологии)" in brief
    assert "Архив 603 работ" in brief

    # Консультант смотрит ответы, критерии, архив и скачивает Word без поломки данных ученика
    await w.press(CONSULTANT, "Ответы команды")
    ans_view = w.last(CONSULTANT, 2)
    assert "Технологии" in ans_view and "[заготовка бота]" in ans_view
    await w.press(CONSULTANT, "К разбору")
    await w.press(CONSULTANT, "Разбор по 7 критериям")
    assert "Проверка по критериям" in w.last(CONSULTANT)
    await w.press(CONSULTANT, "Похожие работы в базе")
    assert "Вопрос на консультацию" in w.last(CONSULTANT) or "Сверка с базой 603" in w.last(CONSULTANT)
    await w.press(CONSULTANT, "К разбору")
    docs_before = len(w.docs)
    await w.press(CONSULTANT, "Скачать Word")
    assert len(w.docs) == docs_before + 1 and w.docs[-1][1].filename == "Дедлайн.docx"

    # Консультант оставляет заметку — школьник сразу видит её в своей карточке и получает уведомление
    notified: list[tuple[str, Reply]] = []

    async def tg_notify(ext_id, reply):
        notified.append((ext_id, reply))

    w.engine.register_sender("tg", tg_notify)
    await w.press(CONSULTANT, "Заметка для команды")
    await w.engine.handle(w.chat(CONSULTANT), Other())
    assert w.last(CONSULTANT) == T.WAIT_TEXT
    # Нажатие inline-кнопки сбрасывает состояние ввода заметки (защита от «залипания» состояния)
    await w.press(CONSULTANT, "Разбор по 7 критериям")
    await w.say(CONSULTANT, "Случайный текст не должен попасть в заметку")
    assert T.UNKNOWN_CONSULTANT in w.last(CONSULTANT)
    assert (await w.store.get_project(student_pid))["consultant_note"] == ""

    await w.press(CONSULTANT, "Заметка для команды")
    await w.say(CONSULTANT, "Обсудим обоснование Python и план опроса на встрече")
    assert T.NOTE_SAVED in w.last(CONSULTANT, 2)
    assert "Обсудим обоснование Python" in w.last(CONSULTANT)
    assert notified and notified[-1][0] == STUDENT and "Обсудим обоснование Python" in notified[-1][1].text

    await w.press(STUDENT, "К проекту")
    assert "Заметка консультанта" in w.last(STUDENT) and "Обсудим обоснование Python" in w.last(STUDENT)

    # Консультант может очистить заметку через «-», а затем снова записать
    await w.press(CONSULTANT, "Заметка для команды")
    await w.say(CONSULTANT, "-")
    assert T.NOTE_CLEARED in w.last(CONSULTANT, 2)
    assert "Ваша заметка команде" not in w.last(CONSULTANT)

    # Проверка извлечения кода из пересланных сообщений с английскими словами, «код Python» и дефисами
    assert extract_share_code("Проект Python\nКод проекта: k7m-9p2") == "K7M9P2"
    assert extract_share_code("Изучаем код Python. Код проекта: K7M9P2") == "K7M9P2"
    assert extract_share_code("Python бот K7M9P2") == "K7M9P2"
    assert extract_share_code("   ") is None

    # /code BAD999 сохраняет состояние consult.code для повторного ввода, а лишний токен VER202 не мешает найти реальный код
    await w.say(CONSULTANT, "/code BAD999")
    assert T.CODE_NOT_FOUND in w.last(CONSULTANT)
    await w.say(CONSULTANT, f"Версия VER202, проект команды: {code1}")
    assert "Разбор к консультации" in w.last(CONSULTANT) and "Идея:" in w.last(CONSULTANT)
    await w.say(CONSULTANT, "/about")
    assert "Проектов в работе: 1" in w.last(CONSULTANT)

    # Очный проект, начатый самим консультантом на встрече, плюс проверка «Дополнить» без преждевременного сохранения
    await w.say(CONSULTANT, "/menu")
    await w.press(CONSULTANT, "Проект на консультации")
    await w.say(CONSULTANT, "Школьный трекер <бета>")
    await w.press(CONSULTANT, "Сайт")
    await w.press(CONSULTANT, "Нужна тема")
    await w.say(CONSULTANT, STEPS[0].example)
    # На шагах 2..5 (без заготовок) отвечаем сами, на шаге 6 («Что изучить») есть заготовка бота
    for i in range(1, 5):
        await w.say(CONSULTANT, STEPS[i].example)
    await w.press(CONSULTANT, "Дополнить")
    await w.say(CONSULTANT, "/cancel")
    own_pid = (await w.store.user_projects((await w.store.find_user("tg", CONSULTANT))["id"]))[0]["id"]
    assert "research" not in (await w.store.get_project(own_pid))["answers"], "отмена «Дополнить» не сохраняет заготовку"
    await w.press(CONSULTANT, "Проекты команд")
    await w.press(CONSULTANT, "Школьный трекер")
    assert "Разбор к консультации" in w.last(CONSULTANT) and "Продолжить шаги" in " ".join(w.last_buttons(CONSULTANT))
    await w.press(CONSULTANT, "Продолжить шаги")
    await w.press(CONSULTANT, "Дополнить")
    await w.say(CONSULTANT, "Опросим 15 одноклассников.")
    res_ans = (await w.store.get_project(own_pid))["answers"]["research"]
    assert res_ans["source"] == "student" and "Опросим 15 одноклассников" in res_ans["text"]
    await w.press(CONSULTANT, "Пауза")

    # Консультант не может удалить или переименовать чужой проект через owner-кнопки
    await w.engine.handle(w.chat(CONSULTANT), Press(f"p:del:{student_pid}"))
    assert w.alerts[-1] == T.NOT_FOUND
    await w.engine.handle(w.chat(CONSULTANT), Press(f"p:open:{student_pid}"))
    assert w.alerts[-1] == T.NOT_FOUND

    # Школьник меняет код доступа, пока у консультанта открыт ввод заметки — консультант получает текстовый ответ NOT_FOUND
    await w.engine.handle(w.chat(CONSULTANT), Press(f"c:note:{student_pid}"))
    await w.press(STUDENT, "Передать консультанту")
    await w.press(STUDENT, "Сменить код доступа")
    assert T.CODE_ROTATED in w.last(STUDENT, 2)
    m2 = re.search(r"<code>([A-Z0-9]{6})</code>", w.last(STUDENT))
    assert m2 and m2.group(1) != code1
    code2 = m2.group(1)
    await w.say(CONSULTANT, "Заметка после отзыва доступа")
    assert T.NOT_FOUND in w.last(CONSULTANT), "при текстовом вводе после отзыва кода отвечаем сообщением, а не молчаливым alert"
    await w.engine.handle(w.chat(CONSULTANT), Press(f"c:open:{student_pid}"))
    assert w.alerts[-1] == T.NOT_FOUND

    # Пользователь в роли школьника, открывший чужой проект по /start p_CODE, переходит в режим консультанта
    await w.engine.handle(w.chat(CONSULTANT2), Start())
    await w.press(CONSULTANT2, "Я школьник")
    assert (await w.store.find_user("tg", CONSULTANT2))["role"] == "student"
    await w.engine.handle(w.chat(CONSULTANT2), Start(f"p_{code2}"))
    assert "Разбор к консультации" in w.last(CONSULTANT2) and "Дедлайн" in w.last(CONSULTANT2)
    assert (await w.store.find_user("tg", CONSULTANT2))["role"] == "consultant"
    await w.press(CONSULTANT2, "Убрать из списка")
    assert T.UNLINKED in w.last(CONSULTANT2, 2)
    assert await w.store.get_project(student_pid) is not None

    # Переключение роли через кнопку меню и /role сохраняется в БД
    await w.press(CONSULTANT, "Меню")
    await w.press(CONSULTANT, "Режим школьника")
    assert (await w.store.find_user("tg", CONSULTANT))["role"] == "student"
    assert T.B_GUIDE in w.last_buttons(CONSULTANT)
    await w.say(CONSULTANT, "/role")
    await w.press(CONSULTANT, "Я консультант")
    assert (await w.store.find_user("tg", CONSULTANT))["role"] == "consultant"
    assert T.B_OPEN_CODE in w.last_buttons(CONSULTANT)


def main() -> int:
    failed = 0
    try:
        test_texts_simple_and_neutral()
        print("  ok   texts_simple_and_neutral")
    except AssertionError as exc:
        failed += 1
        print(f"  FAIL texts_simple_and_neutral: {exc}")

    async def with_world(fn, tmp):
        w = World(tmp)
        try:
            await w.init()
            if fn is scenario_robustness:
                await fn(w, tmp)
            else:
                await fn(w)
        finally:
            w.store.close()

    cases = [("idea_mode", lambda t: with_world(scenario_idea_mode, t)),
             ("skip_everything", lambda t: with_world(scenario_skip_everything, t)),
             ("topic_mode_and_ideas", lambda t: with_world(scenario_topic_mode_and_ideas, t)),
             ("profile_feedback_stats", lambda t: with_world(scenario_profile_feedback_stats, t)),
             ("robustness", lambda t: with_world(scenario_robustness, t)),
             ("newcomer_guide_check_and_criteria",
              lambda t: with_world(scenario_newcomer_guide_check_and_criteria, t)),
             ("student_consultant_handoff", lambda t: with_world(scenario_student_consultant_handoff, t)),
             ("gigachat", scenario_gigachat)]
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
    print(f"{len(cases) + 1 - failed}/{len(cases) + 1} passed")
    return failed


def test_dialog():   # для pytest
    assert main() == 0


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
