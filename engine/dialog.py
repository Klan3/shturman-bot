"""Движок диалога: что ответить на сообщение или нажатие кнопки.

Не знает про Telegram и MAX — получает событие (ui.Start/Text/Press/Contact/Other)
и отвечает через объект Chat. Состояние диалога хранится в базе (таблица sessions),
поэтому перезапуск бота не сбивает пользователя с шага.

Главное по сценарию:
  * при старте пользователь выбирает режим: школьник / команда или консультант;
  * персональные данные не обязательны; имена для титульного листа — только в конце, перед Word;
  * команда передаёт проект консультанту по 6-значному коду, консультант видит разбор и может оставить заметку;
  * наводящие вопросы показываются по кнопке «🧭», по желанию;
  * в режиме «Нужна тема» — направления IT-проектов «Инженеров будущего» и идеи от GigaChat.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import date

from core import checks, topics
from core.composer import answers_text, compose, join_sentences, progress, render_plain
from core.export_docx import build_docx
from core.formats import FORMATS, get_format, template_suggestions
from core.llm import LLMClient
from core.steps import STEPS, TOTAL_STEPS
from core.storage import MAX_TEAM, ROLES, Storage, has_contact

from . import texts as T
from . import views as V
from .ui import Button, Chat, Contact, Document, Event, Other, Press, Reply, Start, Text

log = logging.getLogger(__name__)
esc = html.escape

MAX_ANSWER = 2000
EMAIL = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
_CODE_CHARS = frozenset("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
_SHARE_CODE_IN_TEXT = re.compile(r"\bкод(?:\s+проекта)?\s*[:—–-]?\s*([A-Za-z0-9]{3}[\s\-–—]?[A-Za-z0-9]{3})\b", re.I)
_SHARE_CODE_TOKEN = re.compile(r"\b([A-Za-z0-9]{6})\b")


def normalize_phone(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    if not 10 <= len(digits) <= 15 or re.search(r"[^\d\s()+\-]", text.strip()):
        return None
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    return "+" + digits


def parse_names(text: str) -> list[str]:
    names = [re.sub(r"\s+", " ", n).strip(" .") for n in re.split(r"[,;\n]", text)]
    return [n[:60] for n in names if n]


def extract_share_codes(text: str) -> list[str]:
    """Кандидаты на 6-значный код проекта в порядке приоритета (поддерживает пересланные сообщения)."""
    raw = (text or "").strip()
    if not raw:
        return []
    compact = re.sub(r"[\s\-–—]+", "", raw)
    if re.fullmatch(r"[A-Za-z0-9]{6}", compact):
        return [compact.upper()]
    explicit = [re.sub(r"[\s\-–—]+", "", m.group(1)).upper() for m in _SHARE_CODE_IN_TEXT.finditer(raw)]
    tokens = [t.upper() for t in _SHARE_CODE_TOKEN.findall(raw)]

    def _valid(c: str) -> bool:
        return all(ch in _CODE_CHARS for ch in c)

    def _mixed(c: str) -> bool:
        return any(ch.isdigit() for ch in c) and any(ch.isalpha() for ch in c)

    ranked = (
        [c for c in explicit if _valid(c) and _mixed(c)]
        + [c for c in explicit if _valid(c)]
        + explicit
        + [c for c in tokens if _valid(c) and _mixed(c)]
        + [c for c in tokens if any(ch.isdigit() for ch in c)]
        + [c for c in tokens if _valid(c)]
        + tokens
    )
    out: list[str] = []
    for c in ranked:
        if c not in out:
            out.append(c)
    return out


def extract_share_code(text: str) -> str | None:
    """Извлекает наиболее вероятный 6-значный код проекта из ввода («K7M-9P2») или пересланного сообщения."""
    codes = extract_share_codes(text)
    return codes[0] if codes else None


def first_unanswered(project: dict, after: int = -1) -> int | None:
    answers = answers_text(project["answers"])
    for i in range(after + 1, TOTAL_STEPS):
        if not answers.get(STEPS[i].key):
            return i
    return None


class Ctx:
    """Один ход диалога: пользователь, его состояние и способ ответить."""

    def __init__(self, engine: "Engine", chat: Chat, user: dict):
        self.engine, self.chat, self.user = engine, chat, user
        self.uid: int = user["id"]
        self.state: str | None = None
        self.data: dict = {}

    @property
    def role(self) -> str | None:
        return self.user.get("role")

    @property
    def is_consultant(self) -> bool:
        return self.user.get("role") == "consultant"

    async def load(self) -> None:
        self.state, self.data = await self.engine.store.get_session(self.uid)

    async def go(self, state: str | None, data: dict | None = None) -> None:
        self.state, self.data = state, dict(data or {})
        await self.engine.store.set_session(self.uid, state, self.data)

    async def clear(self) -> None:
        await self.go(None, {})

    async def say(self, text: str, buttons: list[list[Button]] | None = None) -> None:
        await self.chat.send(Reply(text, buttons or []))

    async def reply(self, reply: Reply) -> None:
        await self.chat.send(reply)


class Engine:
    def __init__(self, store: Storage, llm: LLMClient | None = None, *, bot_name: str = T.DEFAULT_NAME,
                 city: str = "Москва", admins: frozenset[tuple[str, str]] = frozenset()):
        self.store = store
        self.llm = llm or LLMClient()
        self.bot_name = bot_name
        self.city = city
        self.admins = admins
        self._locks: dict[int, asyncio.Lock] = {}
        self._senders: dict[str, object] = {}           # платформа → async fn(ext_id, Reply)

    def register_sender(self, platform: str, fn) -> None:
        """Мессенджер сообщает, как написать пользователю по id (нужно для отзывов админу)."""
        self._senders[platform] = fn

    # ---------- вход ----------

    async def handle(self, chat: Chat, event: Event) -> None:
        user = await self.store.ensure_user(chat.user.platform, chat.user.ext_id, chat.user.name)
        lock = self._locks.setdefault(user["id"], asyncio.Lock())
        async with lock:                                   # события одного человека — по очереди
            ctx = Ctx(self, chat, user)
            await ctx.load()
            try:
                await self._dispatch(ctx, event)
            except Exception:                              # noqa: BLE001 — пользователь не должен застрять
                log.exception("ошибка при обработке %s", event)
                await ctx.say(T.ERROR)

    async def _dispatch(self, ctx: Ctx, event: Event) -> None:
        if isinstance(event, Start):
            await ctx.clear()
            await self.welcome(ctx, payload=event.payload)
        elif isinstance(event, Press):
            await self.on_press(ctx, event.data)
        elif isinstance(event, Contact):
            await self.on_contact(ctx, event.phone)
        elif isinstance(event, Text):
            text = event.text.strip()
            if text.startswith("/"):
                await self.on_command(ctx, text)
            elif ctx.state:
                await self.on_text(ctx, text)
            else:
                await ctx.reply(V.menu(T.UNKNOWN_CONSULTANT if ctx.is_consultant else T.UNKNOWN, role=ctx.role))
        elif isinstance(event, Other):
            if not ctx.state:
                await ctx.reply(V.menu(T.UNKNOWN_CONSULTANT if ctx.is_consultant else T.UNKNOWN, role=ctx.role))
            elif self._text_handler(ctx.state):
                await ctx.say(T.WAIT_TEXT)
            else:
                await ctx.say(T.WAIT_BUTTON)

    async def _find_project_in_text(self, text: str) -> dict | None:
        for code in extract_share_codes(text):
            project = await self.store.find_project_by_code(code)
            if project:
                return project
        return None

    async def welcome(self, ctx: Ctx, payload: str | None = None) -> None:
        if payload:
            raw = payload.strip()
            code = raw[2:] if raw.lower().startswith("p_") else raw
            project = await self._find_project_in_text(code)
            if project:
                is_owner = project["owner_id"] == ctx.uid
                if not is_owner:
                    if ctx.role != "consultant":
                        await self.store.update_user(ctx.uid, role="consultant")
                        ctx.user["role"] = "consultant"
                    await self.store.link_consultant_project(ctx.uid, project["id"])
                    await ctx.reply(V.consultant_project_card(project, is_owner=False))
                elif ctx.is_consultant:
                    await ctx.reply(V.consultant_project_card(project, is_owner=True))
                else:
                    await ctx.reply(V.project_card(project))
                return
            if raw.lower().startswith("p_"):
                await ctx.say(T.CODE_NOT_FOUND)
        await ctx.reply(V.role_picker(T.WELCOME.format(name=esc(self.bot_name)), current_role=ctx.role))

    # ---------- команды и меню ----------

    async def on_command(self, ctx: Ctx, text: str) -> None:
        parts = text.split(maxsplit=1)
        cmd = parts[0][1:].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else None
        if cmd == "cancel":
            had = ctx.state
            await ctx.clear()
            await ctx.reply(V.menu(T.CANCELLED if had else T.NOTHING_TO_CANCEL, role=ctx.role))
            return
        if cmd == "stats":
            await self.stats(ctx)
            return
        if cmd == "about":
            await ctx.clear()
            projects = (await self.store.consultant_projects(ctx.uid) if ctx.is_consultant
                        else await self.store.user_projects(ctx.uid))
            ai = f"{self.llm.label}" if self.llm.enabled else "не подключён, работают правила"
            await ctx.say(T.ABOUT.format(name=esc(self.bot_name), projects=len(projects), ai=esc(ai)), V.back_to_menu())
            return
        if cmd == "start":
            await ctx.clear()
            await self.welcome(ctx, payload=arg)
            return
        if cmd == "role":
            await ctx.clear()
            await ctx.reply(V.role_picker(T.ROLE_ASK, current_role=ctx.role))
            return
        if cmd == "code":
            if arg:
                await ctx.go("consult.code")
                await self.consult_open_code(ctx, arg)
            else:
                await self.consult_action(ctx, "code")
            return
        menu_cmd = {"menu": "menu", "new": "new", "guide": "guide", "check": "check",
                    "projects": "list", "ideas": "ideas", "help": "help",
                    "profile": "profile", "feedback": "fb"}.get(cmd)
        await self.on_menu(ctx, menu_cmd or "menu")

    async def on_menu(self, ctx: Ctx, item: str) -> None:
        await ctx.clear()
        if item == "new":
            await ctx.go("new.title")
            await ctx.say(T.NEW_TITLE, V.skip("sk", T.B_LATER))
        elif item == "guide":
            await ctx.reply(V.guide_menu())
        elif item == "check":
            await ctx.go("check.idea")
            await ctx.say(T.CHECK_IDEA_ASK, [[Button(T.B_IDEAS, "m:ideas")], [Button(T.B_MENU, "m:menu")]])
        elif item == "list":
            if ctx.is_consultant:
                await ctx.reply(V.consultant_projects_list(await self.store.consultant_projects(ctx.uid)))
            else:
                await ctx.reply(V.projects_list(await self.store.user_projects(ctx.uid)))
        elif item == "ideas":
            await ctx.reply(V.ideas_menu())
        elif item == "help":
            await ctx.say(T.HELP_CONSULTANT if ctx.is_consultant else T.HELP_STUDENT, V.back_to_menu())
        elif item == "profile":
            await self.profile(ctx)
        elif item == "fb":
            await ctx.go("feedback")
            await ctx.say(T.FEEDBACK_ASK, V.back_to_menu())
        else:
            await ctx.reply(V.menu(role=ctx.role))

    # ---------- кнопки ----------

    async def on_press(self, ctx: Ctx, data: str) -> None:
        kind, _, rest = data.partition(":")
        if kind == "rl":
            await self.role_action(ctx, rest)
        elif kind == "m":
            await self.on_menu(ctx, rest)
        elif kind == "c":
            await self.consult_action(ctx, rest)
        elif kind == "g":
            await self.guide_action(ctx, rest)
        elif kind == "ck":
            await self.check_action(ctx, rest)
        elif kind == "sk":
            await self.on_skip(ctx)
        elif kind == "keep":
            await self.on_keep(ctx)
        elif kind == "nf":
            await self.new_format(ctx, rest)
        elif kind == "nm":
            await self.new_mode(ctx, rest)
        elif kind == "s":
            await self.step_action(ctx, rest)
        elif kind == "p":
            await self.project_action(ctx, rest)
        elif kind in {"th", "iv"}:
            await self.ideas_action(ctx, kind, rest)
        elif kind in {"tt", "tk", "ta", "tai", "tl"}:
            await self.topic_action(ctx, kind, rest)
        elif kind == "pr":
            await self.profile_action(ctx, rest)
        else:
            await ctx.chat.alert(T.STALE)

    async def role_action(self, ctx: Ctx, role: str) -> None:
        if role not in ROLES:
            await ctx.chat.alert(T.STALE)
            return
        await self.store.update_user(ctx.uid, role=role)
        ctx.user["role"] = role
        await ctx.clear()
        intro = T.MENU_CONSULTANT if role == "consultant" else T.MENU_STUDENT
        await ctx.reply(V.menu(intro, role=role))

    async def _own(self, ctx: Ctx, pid: str | int, *, from_text: bool = False) -> dict | None:
        try:
            project = await self.store.get_project(int(pid))
        except (TypeError, ValueError):
            project = None
        if not project or project["owner_id"] != ctx.uid:
            if from_text:
                await ctx.clear()
                await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            else:
                await ctx.chat.alert(T.NOT_FOUND)
            return None
        return project

    async def _consultable(self, ctx: Ctx, pid: str | int, *, from_text: bool = False) -> tuple[dict | None, bool]:
        """Проект доступен консультанту, если он владелец или открыл проект по коду."""
        try:
            project = await self.store.get_project(int(pid))
        except (TypeError, ValueError):
            project = None
        if not project:
            if from_text:
                await ctx.clear()
                await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            else:
                await ctx.chat.alert(T.NOT_FOUND)
            return None, False
        is_owner = project["owner_id"] == ctx.uid
        if not is_owner and not await self.store.is_consultant_linked(ctx.uid, project["id"]):
            if from_text:
                await ctx.clear()
                await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            else:
                await ctx.chat.alert(T.NOT_FOUND)
            return None, False
        return project, is_owner

    # ---------- текст в состоянии ----------

    def _text_handler(self, state: str | None):
        return {
            "new.title": self.new_title,
            "check.idea": self.check_idea_text,
            "check.done": self.check_idea_text,
            "consult.code": self.consult_open_code,
            "consult.note": self.consult_save_note,
            "step": self.step_answer,
            "tasks": self.custom_tasks,
            "rename": self.rename,
            "tp.title": self.tp_text, "tp.authors": self.tp_text, "tp.grade": self.tp_text,
            "tp.consultant": self.tp_text, "tp.school": self.tp_text,
            "contact": self.contact_text,
            "profile.name": self.profile_name,
            "feedback": self.feedback,
        }.get(state or "")

    async def on_text(self, ctx: Ctx, text: str) -> None:
        handler = self._text_handler(ctx.state)
        if handler:
            await handler(ctx, text)
        else:                                               # кнопка выбора (формат, режим) ждёт нажатия
            await ctx.say(T.WAIT_BUTTON)

    async def on_skip(self, ctx: Ctx) -> None:
        if ctx.state == "new.title":
            await self.new_title(ctx, "", skipped=True)
        elif ctx.state and ctx.state.startswith("tp."):
            await self.tp_next(ctx)
        elif ctx.state == "contact":
            await ctx.clear()
            await ctx.reply(V.menu(T.CONTACT_SKIPPED, role=ctx.role))
        else:
            await ctx.chat.alert(T.STALE)

    async def on_keep(self, ctx: Ctx) -> None:
        name = self_name(ctx.user)
        if not name:
            await ctx.chat.alert(T.STALE)
            return
        if ctx.state == "tp.consultant" and ctx.role != "student":
            await self.tp_save(ctx, "consultant", name)
        elif ctx.state == "tp.authors" and ctx.role == "student":
            await self.tp_save(ctx, "authors", [name])
        else:
            await ctx.chat.alert(T.STALE)

    # ---------- гид для новичков и проверка идеи по базе ----------

    async def guide_action(self, ctx: Ctx, action: str) -> None:
        if action == "idea":
            await ctx.go("new.title", {"preset_mode": "idea"})
            await ctx.say(T.NEW_TITLE, V.skip("sk", T.B_LATER))
        elif action == "topic":
            await ctx.go("new.format", {"title": "", "preset_mode": "decompose"})
            await ctx.say(T.NEW_FORMAT, V.formats_kb())
        elif action == "sample":
            await ctx.clear()
            await ctx.reply(V.sample_preview())
        else:
            await ctx.chat.alert(T.STALE)

    async def check_idea_text(self, ctx: Ctx, text: str) -> None:
        idea = " ".join(text.split())
        if not 3 <= len(idea) <= 500 or len(re.findall(r"[А-Яа-яЁёA-Za-z]", idea)) < 2:
            await ctx.say(T.CHECK_IDEA_BAD, V.back_to_menu())
            return
        report = topics.novelty_report(idea)
        await ctx.go("check.done", {"checked_idea": idea})
        await ctx.reply(V.novelty_card(report, consultant_view=ctx.is_consultant))

    async def check_action(self, ctx: Ctx, action: str) -> None:
        if action == "start":
            seed = (ctx.data or {}).get("checked_idea")
            if seed:
                await ctx.go("new.format", {"title": "", "preset_mode": "idea", "seed_idea": seed})
                await ctx.say(T.NEW_FORMAT, V.formats_kb())
            else:
                await self.on_menu(ctx, "new")
        else:
            await ctx.chat.alert(T.STALE)

    # ---------- режим консультанта: код, разбор, ответы, заметки ----------

    async def consult_action(self, ctx: Ctx, rest: str) -> None:
        action, _, pid_str = rest.partition(":")
        if action == "code":
            await ctx.go("consult.code")
            await ctx.say(T.CODE_ASK, V.back_to_menu())
            return
        if action == "list":
            await ctx.clear()
            await ctx.reply(V.consultant_projects_list(await self.store.consultant_projects(ctx.uid)))
            return
        if action == "rubric":
            await ctx.clear()
            await ctx.reply(V.consultant_rubric())
            return

        project, is_owner = await self._consultable(ctx, pid_str)
        if not project:
            return
        pid = project["id"]
        done = progress(project["answers"])
        if action in {"draft", "docx"} and done < TOTAL_STEPS:
            await ctx.chat.alert(T.STEPS_FIRST.format(done=done, total=TOTAL_STEPS))
            return

        if action == "open":
            await ctx.clear()
            await ctx.reply(V.consultant_project_card(project, is_owner=is_owner))
        elif action == "crit":
            await ctx.clear()
            await ctx.reply(V.criteria_card(project, consultant_view=True))
        elif action == "ans":
            await ctx.clear()
            for reply in V.consultant_answers_replies(project):
                await ctx.reply(reply)
        elif action == "nov":
            await ctx.clear()
            ans = answers_text(project["answers"])
            query = topics.project_search_query(project.get("title", ""), ans)
            await ctx.reply(V.novelty_card(topics.novelty_report(query), project_id=pid, consultant_view=True))
        elif action == "note":
            await ctx.go("consult.note", {"pid": pid})
            note_prompt = T.NOTE_ASK
            if project.get("consultant_note"):
                note_prompt += f"\n\n<i>Сейчас:</i> {esc(project['consultant_note'])}"
            await ctx.say(note_prompt, [[Button(T.B_TO_REVIEW, f"c:open:{pid}")]])
        elif action == "draft":
            await ctx.clear()
            for reply in V.draft_replies(project, self.llm.enabled, consultant_view=True, is_owner=is_owner):
                await ctx.reply(reply)
        elif action == "docx":
            await ctx.clear()
            if is_owner and not (project["title_page"] or {}).get("done"):
                await ctx.say(T.TP_START)
                await self.tp_begin(ctx, project, then="docx")
            else:
                await self.send_docx(ctx, project, consultant_view=True, is_owner=is_owner)
        elif action == "unlink":
            if is_owner:
                await ctx.chat.alert(T.STALE)
                return
            await self.store.unlink_consultant_project(ctx.uid, pid)
            await ctx.clear()
            await ctx.say(T.UNLINKED)
            await ctx.reply(V.consultant_projects_list(await self.store.consultant_projects(ctx.uid)))
        else:
            await ctx.chat.alert(T.STALE)

    async def consult_open_code(self, ctx: Ctx, text: str) -> None:
        project = await self._find_project_in_text(text)
        if not project:
            await ctx.say(T.CODE_NOT_FOUND, V.back_to_menu())
            return
        is_owner = project["owner_id"] == ctx.uid
        if not is_owner:
            if ctx.role != "consultant":
                await self.store.update_user(ctx.uid, role="consultant")
                ctx.user["role"] = "consultant"
            await self.store.link_consultant_project(ctx.uid, project["id"])
        await ctx.clear()
        await ctx.reply(V.consultant_project_card(project, is_owner=is_owner))

    async def consult_save_note(self, ctx: Ctx, text: str) -> None:
        project, is_owner = await self._consultable(ctx, ctx.data.get("pid"), from_text=True)
        if not project:
            return
        value = " ".join(text.split())
        if not value:
            await ctx.say(T.WAIT_TEXT)
            return
        saved_note = ""
        if value in {"-", "—"}:
            await self.store.update_consultant_note(project["id"], "")
            msg = T.NOTE_CLEARED
        else:
            saved_note = value[:600]
            await self.store.update_consultant_note(project["id"], saved_note)
            msg = T.NOTE_SAVED
        await ctx.clear()
        await ctx.say(msg)
        updated = await self.store.get_project(project["id"])
        if not updated:
            await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            return
        await ctx.reply(V.consultant_project_card(updated, is_owner=is_owner))
        if saved_note and not is_owner:
            await self._notify_student_note(updated, saved_note)

    async def _notify_student_note(self, project: dict, note: str) -> None:
        owner = await self.store.get_user(project["owner_id"])
        if not owner:
            return
        sender = self._senders.get(owner["platform"])
        if not sender:
            return
        title_part = f" «{esc(project['title'])}»" if project.get("title") else ""
        reply = Reply(
            f"💬 <b>Заметка консультанта к проекту{title_part}:</b>\n{esc(note)}",
            [[Button(T.B_TO_PROJECT, f"p:open:{project['id']}")]],
        )
        try:
            await sender(owner["ext_id"], reply)
        except Exception as exc:                      # noqa: BLE001 — заметка уже сохранена
            log.info("не удалось отправить заметку ученику %s:%s: %s", owner["platform"], owner["ext_id"], exc)

    # ---------- новый проект ----------

    async def new_title(self, ctx: Ctx, text: str, skipped: bool = False) -> None:
        title = "" if skipped else " ".join(text.split()).strip("«»\"' ")
        if not skipped and not 2 <= len(title) <= 100:
            await ctx.say(T.TITLE_BAD, V.skip("sk", T.B_LATER))
            return
        if title and topics.mentions_tech(title):
            await ctx.say(T.TITLE_TECH)
        next_data = {"title": title}
        if ctx.data.get("preset_mode"):
            next_data["preset_mode"] = ctx.data["preset_mode"]
        await ctx.go("new.format", next_data)
        await ctx.say(T.NEW_FORMAT, V.formats_kb())

    async def new_format(self, ctx: Ctx, fmt: str) -> None:
        if ctx.state != "new.format" or fmt not in FORMATS:
            await ctx.chat.alert(T.STALE)
            return
        preset = ctx.data.get("preset_mode")
        if preset in T.MODE_INTRO:
            pid = await self.store.create_project(ctx.uid, ctx.data.get("title", ""), fmt, preset)
            seed = ctx.data.get("seed_idea")
            if seed:
                await self.store.save_answer(pid, "idea", seed, "student")
                await ctx.say(T.SEED_SAVED)
                await self.ask_step(ctx, await self.store.get_project(pid), 1)
            else:
                if preset == "idea":
                    await ctx.say(T.MODE_INTRO[preset])
                await self.ask_step(ctx, await self.store.get_project(pid), 0)
            return
        await ctx.go("new.mode", {**ctx.data, "fmt": fmt})
        await ctx.say(T.NEW_MODE, [[Button(T.B_IDEA, "nm:idea")], [Button(T.B_TOPIC, "nm:decompose")]])

    async def new_mode(self, ctx: Ctx, mode: str) -> None:
        if ctx.state != "new.mode" or mode not in T.MODE_INTRO:
            await ctx.chat.alert(T.STALE)
            return
        pid = await self.store.create_project(ctx.uid, ctx.data.get("title", ""), ctx.data["fmt"], mode)
        if mode == "idea":
            await ctx.say(T.MODE_INTRO[mode])
        await self.ask_step(ctx, await self.store.get_project(pid), 0)

    # ---------- шаги ----------

    async def ask_step(self, ctx: Ctx, project: dict, idx: int, single: bool = False) -> None:
        step = STEPS[idx]
        pid = project["id"]
        current = answers_text(project["answers"]).get(step.key)
        suggestion = (project["suggestions"] or {}).get(step.key)
        s = int(single)
        await ctx.go("step", {"pid": pid, "idx": idx, "single": single, "mode": "answer"})

        if idx == 0 and project["mode"] == "decompose" and not current:
            text = T.TOPIC_HEAD.format(total=TOTAL_STEPS) + "\n" + T.TOPIC_ASK
            kb = V.theme_buttons(f"tt:{pid}:")
            kb.append([Button(T.B_LEADING, f"s:q:{pid}:{idx}:{s}")])
            kb.append([Button(T.B_PAUSE, f"s:pause:{pid}:{idx}:{s}")])
            await ctx.say(text, kb)
            return

        lines = [T.STEP_HEAD.format(n=idx + 1, total=TOTAL_STEPS, title=step.title),
                 esc(step.question_for(project["mode"]))]
        kb = []
        if current:
            lines += ["", T.CURRENT.format(text=esc(current))]
            kb.append([Button(T.B_KEEP, f"s:next:{pid}:{idx}:{s}")])
        elif suggestion:
            lines += ["", T.VARIANT.format(text=esc(suggestion))]
            kb.append([Button(T.B_ACCEPT, f"s:ok:{pid}:{idx}:{s}")])
            kb.append([Button(T.B_ADD, f"s:add:{pid}:{idx}:{s}")])
        kb.append([Button(T.B_LEADING, f"s:q:{pid}:{idx}:{s}")])
        kb.append([Button(T.B_EXAMPLE, f"s:ex:{pid}:{idx}:{s}"), Button(T.B_PAUSE, f"s:pause:{pid}:{idx}:{s}")])
        await ctx.say("\n".join(lines), kb)

    async def step_answer(self, ctx: Ctx, text: str) -> None:
        pid, idx = ctx.data.get("pid"), ctx.data.get("idx")
        project = await self._own(ctx, pid, from_text=True)
        if not project or idx is None:
            await ctx.clear()
            return
        step = STEPS[idx]
        if len(text) > MAX_ANSWER:
            await ctx.say(T.TOO_LONG.format(limit=MAX_ANSWER))
            return
        current = answers_text(project["answers"]).get(step.key, "")
        base = current or ctx.data.get("base", "")
        if ctx.data.get("mode") == "append" and base:
            new_text = join_sentences(base, text)
        elif len(text) < 3:
            await ctx.say(T.TOO_SHORT)
            return
        else:
            new_text = text
        await self.store.save_answer(pid, step.key, new_text, "student")
        await self.advance(ctx, pid, idx, bool(ctx.data.get("single")))

    async def advance(self, ctx: Ctx, pid: int, idx: int, single: bool) -> None:
        project = await self.store.get_project(pid)
        if not project:
            await ctx.clear()
            return
        if idx == 0 and project["mode"] == "decompose" and not project["suggestions"]:
            await self.prepare_suggestions(ctx, project)
            project = await self.store.get_project(pid)
            if not project:
                await ctx.clear()
                return
        if single:
            await ctx.clear()
            if V.is_complete(project):
                await ctx.say(T.SAVED)
                for reply in V.draft_replies(project, self.llm.enabled, consultant_view=ctx.is_consultant, is_owner=True):
                    await ctx.reply(reply)
            elif ctx.is_consultant:
                await ctx.reply(V.consultant_project_card(project, is_owner=True))
            else:
                await ctx.reply(V.project_card(project))
            return
        nxt = first_unanswered(project, after=idx)
        if nxt is None:
            nxt = first_unanswered(project)
        if nxt is not None:
            await self.ask_step(ctx, project, nxt)
            return
        await ctx.clear()
        await ctx.say(T.ALL_DONE)
        for reply in V.draft_replies(project, self.llm.enabled, consultant_view=ctx.is_consultant, is_owner=True):
            await ctx.reply(reply)

    async def prepare_suggestions(self, ctx: Ctx, project: dict) -> None:
        """Режим «Нужна тема»: заготовки ответов на шаги 2–10."""
        fmt = get_format(project["format"])
        idea = answers_text(project["answers"]).get("idea", "")
        suggestions = None
        if self.llm.enabled:
            await ctx.say(T.PREPARING)
            await ctx.chat.typing()
            suggestions = await self.llm.suggest_answers(project["title"], fmt.label, idea)
        note = T.VARIANTS_AI
        if not suggestions:
            suggestions, note = template_suggestions(fmt), T.VARIANTS_TEMPLATE
        await self.store.set_suggestions(project["id"], suggestions)
        await ctx.say("🧩 " + note)

    async def step_action(self, ctx: Ctx, rest: str) -> None:
        try:
            action, pid, idx, single = rest.split(":")
            idx, single = int(idx), bool(int(single))
        except ValueError:
            await ctx.chat.alert(T.STALE)
            return
        project = await self._own(ctx, pid)
        if not project or not 0 <= idx < TOTAL_STEPS:
            return
        pid = project["id"]
        step = STEPS[idx]
        current = answers_text(project["answers"]).get(step.key, "")
        suggestion = (project["suggestions"] or {}).get(step.key)

        if action == "q":
            await self.show_leading(ctx, project, idx, single)
        elif action == "ex":
            await ctx.say(T.EXAMPLE.format(text=esc(step.example)))
        elif action == "ok":
            if suggestion:
                await self.store.save_answer(pid, step.key, suggestion, "suggested")
            await self.advance(ctx, pid, idx, single)
        elif action == "add":
            step_data = {"pid": pid, "idx": idx, "single": single, "mode": "append"}
            if suggestion and not current:
                step_data["base"] = suggestion
            await ctx.go("step", step_data)
            await ctx.say(T.APPEND_ASK)
        elif action == "next":
            if not current:
                await ctx.chat.alert(T.TOO_SHORT)
                return
            await self.advance(ctx, pid, idx, single)
        elif action == "rw":
            await ctx.go("step", {"pid": pid, "idx": idx, "single": single, "mode": "answer"})
            await ctx.say(T.REWRITE_ASK)
        elif action == "pause":
            await ctx.clear()
            await ctx.reply(V.menu(T.PAUSED, role=ctx.role))
        elif action == "edit":
            await self.ask_step(ctx, project, idx, single=True)
        else:
            await ctx.chat.alert(T.STALE)

    async def show_leading(self, ctx: Ctx, project: dict, idx: int, single: bool) -> None:
        """Наводящие вопросы — только по кнопке. С GigaChat — под конкретный проект."""
        step = STEPS[idx]
        pid = project["id"]
        answers = answers_text(project["answers"])
        current = answers.get(step.key, "")
        questions: list[str] = []
        head = T.LEADING_HEAD
        if self.llm.enabled:
            await ctx.chat.typing()
            ai = await self.llm.leading_questions(step.title, step.question_for(project["mode"]), current, answers)
            if ai:
                questions, head = ai, T.LEADING_AI
        if not questions:
            questions = checks.leading_questions(step.key, current, answers) if current else []
            for q in step.subquestions:
                if q not in questions:
                    questions.append(q)
            questions = questions[:4]
        body = "\n".join(f"• {esc(q)}" for q in questions)
        text = f"{head}\n{body}\n\n💡 {esc(step.hint)}"
        kb = None
        if current:
            text += "\n\n" + T.LEADING_TAIL
            kb = [[Button(T.B_ADD, f"s:add:{pid}:{idx}:{int(single)}")],
                  [Button(T.B_NEXT, f"s:next:{pid}:{idx}:{int(single)}")]]
        await ctx.say(text, kb)
        if ctx.state != "step" or ctx.data.get("pid") != pid or ctx.data.get("idx") != idx:
            await ctx.go("step", {"pid": pid, "idx": idx, "single": single, "mode": "answer"})

    # ---------- выбор темы (режим «Нужна тема») ----------

    async def topic_action(self, ctx: Ctx, kind: str, rest: str) -> None:
        parts = rest.split(":")
        project = await self._own(ctx, parts[0])
        if not project:
            return
        pid = project["id"]
        if kind == "tl":
            await self.ask_step(ctx, project, 0)
            return
        if kind == "tai":
            ideas = ctx.data.get("ai_ideas") or []
            try:
                idea = ideas[int(parts[1])]
            except (IndexError, ValueError):
                await ctx.chat.alert(T.STALE)
                return
            text = idea["title"] + (f". {idea['problem']}" if idea.get("problem") else "")
            await self.store.save_answer(pid, "idea", text, "suggested")
            await self.advance(ctx, pid, 0, False)
            return
        theme = topics.THEMES.get(parts[1]) if len(parts) > 1 else None
        if not theme:
            await ctx.chat.alert(T.STALE)
            return
        if kind == "tt":
            examples = "\n".join(f"• {esc(e)}" for e in topics.examples(theme.key, 3))
            kb = [[Button(T.B_TAKE_THEME, f"tk:{pid}:{theme.key}")]]
            if self.llm.enabled:
                kb.append([Button(T.B_AI_IDEAS, f"ta:{pid}:{theme.key}")])
            kb.append([Button(T.B_THEMES, f"tl:{pid}")])
            await ctx.go("step", {"pid": pid, "idx": 0, "single": False, "mode": "answer"})
            await ctx.say(T.THEME_IN_PROJECT.format(title=esc(theme.title), examples=examples, tip=esc(theme.tip)), kb)
        elif kind == "tk":
            await self.store.save_answer(pid, "idea", theme.seed, "suggested")
            await ctx.go("step", {"pid": pid, "idx": 0, "single": False, "mode": "append"})
            await ctx.say(T.THEME_TAKEN.format(seed=esc(theme.seed)), [[Button(T.B_NEXT, f"s:next:{pid}:0:0")]])
        elif kind == "ta":
            await ctx.say(T.AI_IDEAS_WAIT)
            await ctx.chat.typing()
            ideas = await self.llm.topic_ideas(theme.title, topics.examples(theme.key, 6))
            if not ideas:
                await ctx.say(T.AI_UNAVAILABLE, [[Button(T.B_THEMES, f"tl:{pid}")]])
                return
            await ctx.go("step", {"pid": pid, "idx": 0, "single": False, "mode": "answer", "ai_ideas": ideas})
            listing = "\n".join(f"{i}. <b>{esc(x['title'])}</b> — {esc(x['problem'])}" for i, x in enumerate(ideas, 1))
            kb = [[Button(str(i), f"tai:{pid}:{i - 1}") for i in range(1, len(ideas) + 1)],
                  [Button(T.B_THEMES, f"tl:{pid}")]]
            await ctx.say(T.AI_IDEAS.format(ideas=listing), kb)

    # ---------- раздел «Идеи тем» ----------

    async def ideas_action(self, ctx: Ctx, kind: str, rest: str) -> None:
        if kind == "th" and rest in topics.THEMES:
            await ctx.clear()
            await ctx.reply(V.theme_card(rest))
        elif kind == "iv" and rest == "hl":
            await ctx.clear()
            await ctx.reply(V.highlights())
        elif kind == "iv" and rest == "an":
            await ctx.clear()
            await ctx.reply(V.analysis())
        else:
            await ctx.chat.alert(T.STALE)

    # ---------- проект (владелец) ----------

    async def project_action(self, ctx: Ctx, rest: str) -> None:
        action, _, pid = rest.partition(":")
        project = await self._own(ctx, pid)
        if not project:
            return
        pid = project["id"]
        done = progress(project["answers"])
        if action in {"draft", "docx", "disc", "ai", "tasks"} and done < TOTAL_STEPS:
            await ctx.chat.alert(T.STEPS_FIRST.format(done=done, total=TOTAL_STEPS))
            return

        if action == "open":
            await ctx.clear()
            await ctx.reply(V.project_card(project))
        elif action == "go":
            idx = first_unanswered(project)
            if idx is None:
                await ctx.clear()
                for reply in V.draft_replies(project, self.llm.enabled, consultant_view=ctx.is_consultant, is_owner=True):
                    await ctx.reply(reply)
            else:
                await self.ask_step(ctx, project, idx)
        elif action == "draft":
            await ctx.clear()
            for reply in V.draft_replies(project, self.llm.enabled, consultant_view=ctx.is_consultant, is_owner=True):
                await ctx.reply(reply)
        elif action == "disc":
            await ctx.clear()
            await ctx.reply(V.discuss(project, consultant_view=ctx.is_consultant))
        elif action == "crit":
            await ctx.clear()
            await ctx.reply(V.criteria_card(project))
        elif action == "nov":
            await ctx.clear()
            ans = answers_text(project["answers"])
            query = topics.project_search_query(project.get("title", ""), ans)
            await ctx.reply(V.novelty_card(topics.novelty_report(query), project_id=pid))
        elif action == "share":
            await ctx.clear()
            code = await self.store.ensure_share_code(pid)
            await ctx.reply(V.share_card(project, code))
        elif action == "reshare":
            await ctx.clear()
            code = await self.store.ensure_share_code(pid, force_new=True)
            await ctx.say(T.CODE_ROTATED)
            await ctx.reply(V.share_card(project, code))
        elif action == "steps":
            await ctx.clear()
            await ctx.reply(V.steps_list(project, consultant_view=ctx.is_consultant))
        elif action == "docx":
            await ctx.clear()
            if (project["title_page"] or {}).get("done"):
                await self.send_docx(ctx, project, consultant_view=ctx.is_consultant, is_owner=True)
            else:
                await ctx.say(T.TP_START)
                await self.tp_begin(ctx, project, then="docx")
        elif action == "tpage":
            await ctx.say(T.TP_START + "\n" + T.TP_CLEAR_HINT)
            await self.tp_begin(ctx, project, then="card", ask_title=True)
        elif action == "ai":
            await ctx.clear()
            await self.polish(ctx, project)
        elif action == "noai":
            await ctx.clear()
            await self.store.update_override(pid, ai=None)
            updated = await self.store.get_project(pid)
            if not updated:
                await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
                return
            for reply in V.draft_replies(updated, self.llm.enabled,
                                         consultant_view=ctx.is_consultant, is_owner=True):
                await ctx.reply(reply)
        elif action == "tasks":
            current = "\n".join(f"{i}. {t}" for i, t in enumerate(V.draft_for(project).tasks, 1))
            await ctx.go("tasks", {"pid": pid})
            back_btn = Button(T.B_TO_REVIEW, f"c:open:{pid}") if ctx.is_consultant else Button(T.B_TO_PROJECT, f"p:open:{pid}")
            await ctx.say(T.TASKS_ASK.format(tasks=esc(current)), [[back_btn]])
        elif action == "notasks":
            await ctx.clear()
            await self.store.update_override(pid, tasks=None)
            updated = await self.store.get_project(pid)
            if not updated:
                await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
                return
            for reply in V.draft_replies(updated, self.llm.enabled,
                                         consultant_view=ctx.is_consultant, is_owner=True):
                await ctx.reply(reply)
        elif action == "ren":
            await ctx.go("rename", {"pid": pid})
            await ctx.say(T.NEW_TITLE)
        elif action == "del":
            await ctx.clear()
            cancel_data = f"c:open:{pid}" if ctx.is_consultant else f"p:open:{pid}"
            await ctx.say(f"Удалить «{esc(V.project_title(project))}» со всеми ответами?",
                          [[Button(T.B_DELETE_OK, f"p:delok:{pid}")], [Button(T.B_CANCEL, cancel_data)]])
        elif action == "delok":
            await self.store.delete_project(pid)
            await ctx.clear()
            await ctx.reply(V.menu(f"🗑 «{esc(V.project_title(project))}» удалён.", role=ctx.role))
        else:
            await ctx.chat.alert(T.STALE)

    async def polish(self, ctx: Ctx, project: dict) -> None:
        if not self.llm.enabled:
            await ctx.say(T.NO_AI)
            return
        await ctx.say(T.POLISH_WAIT)
        await ctx.chat.typing()
        override = {k: v for k, v in (project["override"] or {}).items() if k != "ai"}
        template = compose(project["title"], project["format"], project["answers"], override)
        result = await self.llm.polish(project["title"], get_format(project["format"]).label,
                                       answers_text(project["answers"]), render_plain(template))
        if not result:
            await ctx.say(T.POLISH_FAIL)
            return
        await self.store.update_override(project["id"], ai=result)
        updated = await self.store.get_project(project["id"])
        if not updated:
            await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            return
        for reply in V.draft_replies(updated, self.llm.enabled,
                                     consultant_view=ctx.is_consultant, is_owner=True):
            await ctx.reply(reply)

    async def custom_tasks(self, ctx: Ctx, text: str) -> None:
        project = await self._own(ctx, ctx.data.get("pid"), from_text=True)
        if not project:
            return
        tasks = checks.split_tasks(text)
        if len(tasks) < 3:
            await ctx.say(T.TASKS_FEW)
            return
        await self.store.update_override(project["id"], tasks=[t.rstrip(".") + "." for t in tasks[:15]])
        await ctx.clear()
        await ctx.say(T.SAVED)
        updated = await self.store.get_project(project["id"])
        if not updated:
            await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            return
        for reply in V.draft_replies(updated, self.llm.enabled,
                                     consultant_view=ctx.is_consultant, is_owner=True):
            await ctx.reply(reply)

    async def rename(self, ctx: Ctx, text: str) -> None:
        project = await self._own(ctx, ctx.data.get("pid"), from_text=True)
        if not project:
            return
        title = " ".join(text.split()).strip("«»\"' ")
        if not 2 <= len(title) <= 100:
            await ctx.say(T.TITLE_BAD)
            return
        await self.store.rename_project(project["id"], title)
        await ctx.clear()
        if topics.mentions_tech(title):
            await ctx.say(T.TITLE_TECH)
        updated = await self.store.get_project(project["id"])
        if not updated:
            await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            return
        if ctx.is_consultant:
            await ctx.reply(V.consultant_project_card(updated, is_owner=True))
        else:
            await ctx.reply(V.project_card(updated))

    # ---------- титульный лист (в конце, всё по желанию) ----------

    _TP_ORDER = ("tp.title", "tp.authors", "tp.grade", "tp.consultant", "tp.school")

    async def tp_begin(self, ctx: Ctx, project: dict, then: str, ask_title: bool = False) -> None:
        first = "tp.title" if (ask_title or not project["title"]) else "tp.authors"
        await ctx.go(first, {"pid": project["id"], "then": then})
        await self.tp_ask(ctx)

    async def tp_ask(self, ctx: Ctx) -> None:
        question = {"tp.title": T.TP_TITLE, "tp.authors": T.TP_AUTHORS, "tp.grade": T.TP_GRADE,
                    "tp.consultant": T.TP_CONSULTANT, "tp.school": T.TP_SCHOOL}[ctx.state]
        kb = [[Button(T.B_SKIP, "sk")]]
        name = self_name(ctx.user)
        if name:
            short_name = name if len(name) <= 24 else name[:23].rstrip() + "…"
            if ctx.state == "tp.consultant" and ctx.role != "student":
                kb.insert(0, [Button(f"✅ {short_name}", "keep")])
            elif ctx.state == "tp.authors" and ctx.role == "student":
                kb.insert(0, [Button(f"✅ {short_name}", "keep")])
        await ctx.say(question, kb)

    async def tp_text(self, ctx: Ctx, text: str) -> None:
        project = await self._own(ctx, ctx.data.get("pid"), from_text=True)
        if not project:
            return
        value = " ".join(text.split())
        clear = value in {"-", "—"}
        field = ctx.state.removeprefix("tp.")
        if field == "title":
            if clear or not 2 <= len(value) <= 100:
                await ctx.say(T.TITLE_BAD, [[Button(T.B_SKIP, "sk")]])
                return
            await self.store.rename_project(project["id"], value.strip("«»\"' "))
            await self.tp_next(ctx)
            return
        if field == "authors":
            names = [] if clear else parse_names(value)
            if len(names) > MAX_TEAM:
                await ctx.say(T.TP_AUTHORS_MANY, [[Button(T.B_SKIP, "sk")]])
                return
            await self.tp_save(ctx, "authors", names or None)
            return
        limit = {"grade": 20, "consultant": 120, "school": 150}[field]
        await self.tp_save(ctx, field, None if clear else value[:limit])

    async def tp_save(self, ctx: Ctx, field: str, value) -> None:
        project = await self._own(ctx, ctx.data.get("pid"))
        if not project:
            await ctx.clear()
            return
        await self.store.update_title_page(project["id"], **{field: value})
        await self.tp_next(ctx)

    async def tp_next(self, ctx: Ctx) -> None:
        pid, then = ctx.data.get("pid"), ctx.data.get("then")
        order = self._TP_ORDER
        i = order.index(ctx.state) + 1
        if i < len(order):
            project = await self._own(ctx, pid)
            if not project:
                await ctx.clear()
                return
            await ctx.go(order[i], ctx.data)
            await self.tp_ask(ctx)
            return
        project = await self._own(ctx, pid)
        if not project:
            await ctx.clear()
            return
        await self.store.update_title_page(project["id"], done=True)
        await ctx.clear()
        updated = await self.store.get_project(project["id"])
        if not updated:
            await ctx.reply(V.menu(T.NOT_FOUND, role=ctx.role))
            return
        if then == "docx":
            await self.send_docx(ctx, updated, consultant_view=ctx.is_consultant, is_owner=True)
        elif ctx.is_consultant:
            await ctx.reply(V.consultant_project_card(updated, is_owner=True))
        else:
            await ctx.reply(V.project_card(updated))

    async def send_docx(self, ctx: Ctx, project: dict, *, consultant_view: bool = False, is_owner: bool = True) -> None:
        page = project["title_page"] or {}
        raw = project["answers"]
        data = build_docx(
            draft=V.draft_for(project),
            answers=answers_text(raw),
            sources={k: v.get("source", "") for k, v in raw.items() if isinstance(v, dict)},
            team=page.get("authors") or [],
            consultant=page.get("consultant"),
            school=page.get("school"),
            grade=page.get("grade"),
            city=self.city,
            year=date.today().year,
        )
        filename = (re.sub(r"[^\w\s-]", "", project["title"] or "Проект", flags=re.U).strip().replace(" ", "_")
                    or "Проект")[:60] + ".docx"
        await ctx.chat.send_document(Document(filename, data, T.DOCX_CAPTION))
        user = await self.store.get_user(ctx.uid)
        if is_owner and not has_contact(user) and not user.get("contact_asked"):
            await self.store.update_user(ctx.uid, contact_asked=1)
            await ctx.go("contact", {})
            await ctx.say(T.CONTACT_OFFER, [[Button(T.B_PHONE, contact=True)], [Button(T.B_NO_CONTACT, "sk")]])
        elif consultant_view:
            await ctx.reply(V.consultant_project_card(project, is_owner=is_owner))
        else:
            await ctx.reply(V.project_card(project))

    # ---------- контакт и профиль (по желанию) ----------

    async def on_contact(self, ctx: Ctx, phone: str) -> None:
        if ctx.state != "contact":
            await ctx.reply(V.menu(T.UNKNOWN_CONSULTANT if ctx.is_consultant else T.UNKNOWN, role=ctx.role))
            return
        await self.store.update_user(ctx.uid, phone=normalize_phone(phone) or phone[:20])
        await ctx.clear()
        await ctx.reply(V.menu(T.CONTACT_SAVED, role=ctx.role))

    async def contact_text(self, ctx: Ctx, text: str) -> None:
        if EMAIL.match(text):
            await self.store.update_user(ctx.uid, email=text.lower())
        elif phone := normalize_phone(text):
            await self.store.update_user(ctx.uid, phone=phone)
        else:
            await ctx.say(T.CONTACT_BAD, [[Button(T.B_NO_CONTACT, "sk")]])
            return
        await ctx.clear()
        await ctx.reply(V.menu(T.CONTACT_SAVED, role=ctx.role))

    async def profile(self, ctx: Ctx) -> None:
        user = await self.store.get_user(ctx.uid)
        text = T.PROFILE.format(
            role=esc(V.role_label(user.get("role"))),
            name=esc(user.get("name") or "—"),
            phone=esc(user.get("phone") or "—"),
            email=esc(user.get("email") or "—"),
        )
        kb = [
            [Button(T.B_NAME, "pr:name"), Button(T.B_CONTACT, "pr:contact")],
            [Button(T.B_SWITCH_ROLE, "pr:role")],
            [Button(T.B_ERASE, "pr:erase")],
        ] + V.back_to_menu()
        await ctx.say(text, kb)

    async def profile_action(self, ctx: Ctx, action: str) -> None:
        if action == "name":
            await ctx.go("profile.name")
            prompt = T.PROFILE_NAME_ASK_STUDENT if ctx.role == "student" else T.PROFILE_NAME_ASK
            await ctx.say(prompt, V.back_to_menu())
        elif action == "contact":
            await ctx.go("contact", {})
            await ctx.say(T.CONTACT_ASK, [[Button(T.B_PHONE, contact=True)], [Button(T.B_NO_CONTACT, "sk")]])
        elif action == "role":
            await ctx.clear()
            await ctx.reply(V.role_picker(T.ROLE_ASK, current_role=ctx.role))
        elif action == "erase":
            await ctx.say(T.ERASE_CONFIRM, [[Button(T.B_ERASE_OK, "pr:erase_ok")], [Button(T.B_CANCEL, "m:profile")]])
        elif action == "erase_ok":
            await self.store.erase_personal(ctx.uid)
            await ctx.clear()
            await ctx.reply(V.menu(T.ERASED, role=ctx.role))
        else:
            await ctx.chat.alert(T.STALE)

    async def profile_name(self, ctx: Ctx, text: str) -> None:
        name = " ".join(text.split())
        if not 2 <= len(name) <= 80:
            await ctx.say(T.PROFILE_NAME_BAD)
            return
        await self.store.update_user(ctx.uid, name=name)
        await ctx.clear()
        ctx.user["name"] = name
        await self.profile(ctx)

    # ---------- отзывы и статистика ----------

    async def feedback(self, ctx: Ctx, text: str) -> None:
        text = text[:3000]
        await self.store.add_feedback(ctx.uid, text)
        await ctx.clear()
        await ctx.reply(V.menu(T.FEEDBACK_THANKS, role=ctx.role))
        user = ctx.user
        who = user.get("name") or user.get("display_name") or f"{user['platform']}:{user['ext_id']}"
        contact = user.get("phone") or user.get("email") or "контакт не указан"
        note = Reply(f"💬 Отзыв ({esc(user['platform'])}) от {esc(who)}, {esc(contact)}:\n{esc(text)}")
        for platform, ext_id in self.admins:
            sender = self._senders.get(platform)
            if sender:
                try:
                    await sender(ext_id, note)
                except Exception as exc:                  # noqa: BLE001 — отзыв уже сохранён
                    log.info("не удалось отправить отзыв админу %s:%s: %s", platform, ext_id, exc)

    async def stats(self, ctx: Ctx) -> None:
        if (ctx.user["platform"], ctx.user["ext_id"]) not in self.admins:
            await ctx.say(T.STATS_DENIED)
            return
        await ctx.clear()
        st = await self.store.stats()
        lines = [f"Пользователей: {st['users']} (Telegram: {st['tg']}, MAX: {st['max']})",
                 f"Оставили контакт: {st['with_contact']}",
                 f"Проектов: {st['projects']}, пройдено до конца: {st['completed']}",
                 f"Отзывов: {st['feedback']}"]
        for fb in await self.store.feedback(5):
            who = fb.get("name") or fb.get("display_name") or "—"
            lines.append(f"• {esc(fb['created_at'][:16])} {esc(who)}: {esc(fb['text'][:200])}")
        await ctx.say("📈 <b>Тестирование</b>\n" + "\n".join(lines), V.back_to_menu())


def self_name(user: dict) -> str | None:
    return user.get("name") or None
