"""Готовые экраны: выбор роли, меню школьника и консультанта, гид, сверка с базой 603 работ, разбор и черновик."""
from __future__ import annotations

import html

from core import checks, topics
from core.composer import answers_text, compose, progress, render_html, render_questions
from core.formats import FORMATS, get_format
from core.steps import STEPS, TOTAL_STEPS

from . import texts as T
from .ui import Button, Reply

esc = html.escape
TG_LIMIT = 3900                        # MAX — до 4000 символов, Telegram — до 4096


def _join_lines(lines: list[str], limit: int = TG_LIMIT) -> str:
    """Склеивает HTML-строки без обрыва посреди тега или HTML-сущности."""
    out: list[str] = []
    used = 0
    for line in lines:
        add = len(line) + (1 if out else 0)
        if used + add > limit:
            if not out:
                out.append(esc(line[:limit]))
            break
        out.append(line)
        used += add
    return "\n".join(out)


def chunks(blocks: list[str], limit: int = TG_LIMIT) -> list[str]:
    """Склеивает блоки текста в сообщения не длиннее лимита."""
    out, current = [], ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > limit and current:
            out.append(current)
            current = block
        else:
            current = candidate
    if current:
        if len(current) <= limit:
            out.append(current)
        else:
            out.append(_join_lines(current.splitlines(), limit))
    return out


def rows(buttons: list[Button], per_row: int = 1) -> list[list[Button]]:
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def role_label(role: str | None) -> str:
    if role == "consultant":
        return "Консультант"
    if role == "student":
        return "Школьник / команда"
    return "не выбран"


# ---------- выбор роли, меню и знакомство с ботом ----------

def role_picker(text: str, current_role: str | None = None) -> Reply:
    body = text
    if current_role in ("student", "consultant"):
        body += f"\n\n<i>Сейчас выбран режим: {esc(role_label(current_role))}.</i>"
    kb = [
        [Button(T.B_ROLE_STUDENT, "rl:student")],
        [Button(T.B_ROLE_CONSULTANT, "rl:consultant")],
    ]
    return Reply(body, kb)


def menu_buttons(role: str | None = None) -> list[list[Button]]:
    """Кнопки на всю ширину (по одной в ряду), чтобы на телефоне был виден весь текст без обрезки."""
    if role == "consultant":
        return [
            [Button(T.B_OPEN_CODE, "c:code")],
            [Button(T.B_TEAM_PROJECTS, "c:list")],
            [Button(T.B_CHECK_IDEA, "m:check")],
            [Button(T.B_CONSULT_NEW, "m:new")],
            [Button(T.B_RUBRIC, "c:rubric")],
            [Button(T.B_SWITCH_STUDENT, "rl:student")],
            [Button(T.B_PROFILE, "m:profile")],
            [Button(T.B_HELP, "m:help"), Button(T.B_FEEDBACK, "m:fb")],
        ]
    return [
        [Button(T.B_NEW, "m:new")],
        [Button(T.B_GUIDE, "m:guide")],
        [Button(T.B_CHECK_IDEA, "m:check")],
        [Button(T.B_IDEAS, "m:ideas")],
        [Button(T.B_LIST, "m:list")],
        [Button(T.B_SWITCH_CONSULTANT, "rl:consultant")],
        [Button(T.B_PROFILE, "m:profile")],
        [Button(T.B_HELP, "m:help"), Button(T.B_FEEDBACK, "m:fb")],
    ]


def menu(text: str | None = None, role: str | None = None) -> Reply:
    return Reply(text if text is not None else T.MENU, menu_buttons(role))


def back_to_menu() -> list[list[Button]]:
    return [[Button(T.B_MENU, "m:menu")]]


def skip(data: str = "sk", label: str = T.B_SKIP) -> list[list[Button]]:
    return [[Button(label, data)]]


def guide_menu() -> Reply:
    kb = [
        [Button(T.B_GUIDE_IDEA, "g:idea")],
        [Button(T.B_GUIDE_TOPIC, "g:topic")],
        [Button(T.B_CHECK_IDEA, "m:check")],
        [Button(T.B_GUIDE_SAMPLE, "g:sample")],
        [Button(T.B_MENU, "m:menu")],
    ]
    return Reply(T.GUIDE, kb)


def consultant_rubric() -> Reply:
    kb = [
        [Button(T.B_C_ANALYSIS, "iv:an")],
        [Button(T.B_C_HIGHLIGHTS, "iv:hl")],
        [Button(T.B_C_IDEAS, "m:ideas")],
        [Button(T.B_CHECK_IDEA, "m:check")],
        [Button(T.B_MENU, "m:menu")],
    ]
    return Reply(T.CONSULTANT_RUBRIC, kb)


def sample_preview() -> Reply:
    """Короткий пример готового черновика, чтобы новичок видел итог до старта."""
    sample_answers = {s.key: {"text": s.example, "source": "student"} for s in STEPS}
    d = compose("Дедлайн", "bot", sample_answers)
    tasks_preview = "\n".join(f"{i}. {esc(t)}" for i, t in enumerate(d.tasks[:4], 1))
    text = (
        "👀 <b>Пример итога: проект «Дедлайн»</b>\n"
        f"<i>Формат: {esc(d.format_label)}</i>\n\n"
        f"<b>Цель</b>\n{esc(d.goal)}\n\n"
        f"<b>Первые задачи из плана</b>\n{tasks_preview}\n…и ещё {max(0, len(d.tasks) - 4)} шагов до тестирования.\n\n"
        f"<b>Ожидаемый результат</b>\n{esc(d.result)}\n\n"
        "<b>Что попадёт в Word (ГОСТ 7.32-2017):</b>\n"
        "• Титульный лист, содержание и введение.\n"
        "• 3 нумерованных раздела, таблица аналогов и план-график.\n"
        "• Заключение, шаблон источников, чек-лист и карта по 7 критериям."
    )
    kb = [
        [Button(T.B_GUIDE_IDEA, "g:idea")],
        [Button(T.B_GUIDE_TOPIC, "g:topic")],
        [Button(T.B_MENU, "m:menu")],
    ]
    return Reply(_join_lines(text.splitlines()), kb)


# ---------- самостоятельность, проверка идеи по базе 603 работ и проверка по критериям ----------

def format_independence(raw_answers: dict | None, *, for_consultant: bool = False) -> str:
    """Понятная строка о самостоятельности заполнения — без загадочного «из вариантов бота: 0»."""
    raw = raw_answers or {}
    ans = answers_text(raw)
    sources = {k: v.get("source", "") for k, v in raw.items() if isinstance(v, dict)}
    student_n, suggested_n, total_n = checks.independence_summary(sources, ans)
    if student_n == 0 and suggested_n == 0:
        return f"Шаги пока не заполнены (0 из {total_n})."
    if suggested_n == 0:
        return f"✍️ Своих ответов команды: {student_n} из {total_n} — все написаны самостоятельно."
    suggested_titles = [
        s.title for s in STEPS
        if isinstance(raw.get(s.key), dict)
        and raw[s.key].get("source") == "suggested"
        and (raw[s.key].get("text") or "").strip()
    ]
    steps_hint = ", ".join(suggested_titles[:4]) + ("…" if len(suggested_titles) > 4 else "")
    if for_consultant:
        return (
            f"✍️ Своих ответов команды: {student_n} из {total_n}. "
            f"Из заготовок бота без правок: {suggested_n} ({steps_hint})."
        )
    return (
        f"✍️ Своих ответов команды: {student_n} из {total_n}. "
        f"Готовых заготовок бота: {suggested_n} ({steps_hint}) — лучше дополнить своими словами."
    )


def novelty_card(report: dict, project_id: int | None = None, *, consultant_view: bool = False) -> Reply:
    lines = ["🔍 <b>Сверка с базой 603 IT-работ «Инженеров будущего»</b>"]
    if project_id is not None and not report["query"]:
        lines.extend(["", T.NOVELTY_EMPTY])
        if consultant_view:
            kb = [[Button(T.B_TO_REVIEW, f"c:open:{project_id}")]]
        else:
            kb = [
                [Button(T.B_CONTINUE, f"p:go:{project_id}")],
                [Button(T.B_TO_PROJECT, f"p:open:{project_id}")],
            ]
        return Reply(_join_lines(lines), kb)
    if report["query"]:
        lines.append(f"<i>Запрос:</i> {esc(report['query'][:160])}")

    theme = report["theme"]
    if theme:
        n25 = report["count_2025"]
        older = report["count_older"]
        total_in_theme = n25 + older
        lines.append("")
        lines.append(f"<b>Направление:</b> {esc(theme.title)}")
        if report["density"] == "uncertain":
            lines.append(
                f"В архиве — {total_in_theme} {topics.plural_works(total_in_theme, 'nom')} "
                "(часть работ 2025 года могла быть в других секциях)."
            )
        else:
            lines.append(
                f"В 2025 году — {n25} {topics.plural_works(n25, 'nom')} ({report['share_2025']}% от {report['total_2025']}), "
                f"в прошлые годы — ещё {older}."
            )
            density_line = {
                "high": "🔥 Частое направление — высокая конкуренция, важно показать отличие.",
                "low": "🌱 Редкое направление — конкуренция ниже, легче выделиться.",
                "medium": "• Средняя частота направления в сборнике.",
            }.get(report["density"], "")
            if density_line:
                lines.append(density_line)

    similar = report["similar"]
    theme_examples = report.get("theme_examples") or []
    lines.append("")
    if similar:
        lines.append(f"<b>Похожие работы прошлых лет ({len(similar)}):</b>")
        for title, _, year_label in similar:
            lines.append(f"• {esc(title)} ({esc(year_label)})")
    elif theme and theme_examples:
        lines.append("<b>Прямых совпадений в базе не нашлось.</b>")
        lines.append("Для ориентира — работы в этом направлении:")
        for title in theme_examples:
            lines.append(f"• {esc(title)}")
    else:
        lines.append("<b>Похожих работ в базе не нашлось.</b>")
        lines.append("Тема выглядит нестандартно — или добавьте пару конкретных слов о задаче и аудитории.")

    if report["tip"]:
        lines.append("")
        lines.append(f"💡 {esc(report['tip'])}")
    if consultant_view and theme and theme.question:
        lines.append(f"❓ <i>Вопрос на консультацию:</i> {esc(theme.question)}")
    if report["mentions_tech"]:
        lines.append("")
        lines.append(T.TITLE_TECH)

    if project_id is not None and consultant_view:
        kb = [
            [Button(T.B_C_CRITERIA, f"c:crit:{project_id}")],
            [Button(T.B_TO_REVIEW, f"c:open:{project_id}")],
        ]
    elif project_id is not None:
        kb = [
            [Button(T.B_CRITERIA, f"p:crit:{project_id}")],
            [Button(T.B_TO_PROJECT, f"p:open:{project_id}")],
        ]
    else:
        kb = [
            [Button(T.B_START_FROM_IDEA, "ck:start")],
            [Button(T.B_CHECK_OTHER, "m:check")],
            [Button(T.B_IDEAS, "m:ideas")],
            [Button(T.B_MENU, "m:menu")],
        ]
    return Reply(_join_lines(lines), kb)


def criteria_card(project: dict, *, consultant_view: bool = False) -> Reply:
    pid = project["id"]
    raw = project["answers"] or {}
    ans = answers_text(raw)
    draft = draft_for(project)
    report = checks.criteria_report(ans, draft.tasks if is_complete(project) else None)
    ok_count = sum(1 for c in report if c.status == "ok")

    lines = [
        "📋 <b>Проверка по критериям «Инженеров будущего»</b>",
        f"<b>{esc(project_title(project))}</b> · раскрыто {ok_count} из {len(report)}",
        f"<i>{esc(format_independence(raw, for_consultant=consultant_view))}</i>",
        "",
    ]
    icon = {"ok": "🟢", "improve": "🟡", "missing": "⚪"}
    for item in report:
        detail = item.question if item.question else item.summary
        lines.append(f"{icon.get(item.status, '•')} <b>{esc(item.title)}</b> — {esc(detail)}")

    query = topics.project_search_query(project.get("title", ""), ans)
    if query:
        nov = topics.novelty_report(query, limit=2)
        if nov["similar"]:
            lines.append("")
            lines.append("<b>Похожие прошлые работы:</b>")
            for title, _, yr in nov["similar"]:
                lines.append(f"• {esc(title)} ({esc(yr)})")

    if project.get("consultant_note"):
        lines.append("")
        lines.append(f"💬 <b>Заметка консультанта:</b> {esc(project['consultant_note'])}")

    lines.append("")
    lines.append("<i>Эта карта также входит в Приложение Б при скачивании Word по ГОСТу.</i>")

    if consultant_view:
        kb: list[list[Button]] = [
            [Button(T.B_C_ANSWERS, f"c:ans:{pid}")],
            [Button(T.B_SIMILAR, f"c:nov:{pid}")],
            [Button(T.B_C_NOTE, f"c:note:{pid}")],
        ]
        if is_complete(project):
            kb.append([Button(T.B_WORD, f"c:docx:{pid}")])
        kb.append([Button(T.B_TO_REVIEW, f"c:open:{pid}")])
    else:
        kb = [
            [Button(T.B_ANSWERS, f"p:steps:{pid}")],
            [Button(T.B_SIMILAR, f"p:nov:{pid}")],
            [Button(T.B_SHARE, f"p:share:{pid}")],
        ]
        if is_complete(project):
            kb.append([Button(T.B_WORD, f"p:docx:{pid}")])
        kb.append([Button(T.B_TO_PROJECT, f"p:open:{pid}")])
    return Reply(_join_lines(lines), kb)


# ---------- проекты школьника и передача консультанту ----------

def project_title(project: dict) -> str:
    return project["title"] or "Проект без названия"


def _idea_preview(ans: dict[str, str], limit: int = 160) -> str:
    raw = " ".join((ans.get("idea") or "").split())
    if not raw:
        return ""
    return raw if len(raw) <= limit else raw[:limit - 1].rstrip(" ,.;:-") + "…"


def _list_label(project: dict) -> str:
    """Подпись проекта на кнопке: название или короткий фрагмент идеи, если названия ещё нет."""
    if project.get("title"):
        return project["title"]
    idea = _idea_preview(answers_text(project.get("answers") or {}), limit=40)
    return idea or "Проект без названия"


def is_complete(project: dict) -> bool:
    return progress(project["answers"]) == TOTAL_STEPS


def formats_kb() -> list[list[Button]]:
    return rows([Button(f.label, f"nf:{f.key}") for f in FORMATS.values()], per_row=1)


def projects_list(projects: list[dict]) -> Reply:
    if not projects:
        return Reply("Проектов пока нет. Нажмите «🆕 Новый проект» или «🤝 Давай помогу начать».", menu_buttons("student"))
    buttons = []
    for p in projects[:28]:
        done = progress(p["answers"])
        mark = "✅" if done == TOTAL_STEPS else "✏️"
        raw_title = _list_label(p)
        short_title = raw_title if len(raw_title) <= 19 else raw_title[:18].rstrip() + "…"
        buttons.append([Button(f"{mark} {short_title} · {done}/{TOTAL_STEPS}", f"p:open:{p['id']}")])
    buttons += back_to_menu()
    return Reply("📂 <b>Мои проекты</b>", buttons)


def project_card(project: dict) -> Reply:
    pid = project["id"]
    raw = project["answers"] or {}
    ans = answers_text(raw)
    done = progress(raw)
    draft = draft_for(project)
    crit = checks.criteria_report(ans, draft.tasks if done == TOTAL_STEPS else None)
    ok_count = sum(1 for c in crit if c.status == "ok")
    lines = [
        f"<b>{esc(project_title(project))}</b> · {esc(get_format(project['format']).label)}",
        f"Готово шагов: {done} из {TOTAL_STEPS} · критериев раскрыто: {ok_count} из {len(crit)}",
    ]
    if not project.get("title"):
        idea_line = _idea_preview(ans, limit=140)
        if idea_line:
            lines.append(f"💡 <i>Идея:</i> {esc(idea_line)}")
        lines.append("<i>Рабочее название можно задать кнопкой «🏷 Название».</i>")
    if project.get("consultant_note"):
        lines.extend(["", f"💬 <b>Заметка консультанта:</b>\n{esc(project['consultant_note'])}"])

    kb: list[list[Button]] = []
    if done == TOTAL_STEPS:
        kb.append([Button(T.B_DRAFT, f"p:draft:{pid}")])
        kb.append([Button(T.B_WORD, f"p:docx:{pid}")])
    else:
        kb.append([Button(T.B_CONTINUE, f"p:go:{pid}")])
    kb.append([Button(T.B_CRITERIA, f"p:crit:{pid}")])
    kb.append([Button(T.B_SIMILAR, f"p:nov:{pid}")])
    kb.append([Button(T.B_SHARE, f"p:share:{pid}")])
    kb.append([Button(T.B_ANSWERS, f"p:steps:{pid}")])
    kb.append([Button(T.B_TITLE_PAGE, f"p:tpage:{pid}")])
    kb.append([Button(T.B_RENAME, f"p:ren:{pid}"), Button(T.B_DELETE, f"p:del:{pid}")])
    kb += back_to_menu()
    return Reply(_join_lines(lines), kb)


def share_card(project: dict, code: str) -> Reply:
    """Карточка передачи проекта консультанту с 6-значным кодом доступа."""
    pid = project["id"]
    raw = project["answers"] or {}
    ans = answers_text(raw)
    done = progress(raw)
    draft = draft_for(project)
    crit = checks.criteria_report(ans, draft.tasks if done == TOTAL_STEPS else None)
    ok_count = sum(1 for c in crit if c.status == "ok")
    page = project.get("title_page") or {}
    authors = ", ".join(page.get("authors") or [])

    lines = [
        "📤 <b>Передача проекта на консультацию</b>",
        "",
        f"<b>Код проекта:</b> <code>{esc(code)}</code>",
        "Назовите этот код консультанту на встрече или перешлите ему это сообщение.",
        "Консультант введёт код в режиме «🧑‍🏫 Консультант» и сразу увидит разбор.",
        "",
        "<b>Сводка проекта:</b>",
        f"• {esc(project_title(project))} ({esc(get_format(project['format']).label)})",
        f"• Шагов заполнено: {done} из {TOTAL_STEPS} · критериев раскрыто: {ok_count} из {len(crit)}",
        f"• {esc(format_independence(raw))}",
    ]
    idea_line = _idea_preview(ans, limit=140)
    if not project.get("title") and idea_line:
        lines.append(f"• Идея: {esc(idea_line)}")
    if authors:
        lines.append(f"• Авторы: {esc(authors)}")

    kb = [
        [Button(T.B_CRITERIA, f"p:crit:{pid}")],
        [Button(T.B_RESHARE, f"p:reshare:{pid}")],
        [Button(T.B_TO_PROJECT, f"p:open:{pid}")],
    ]
    return Reply(_join_lines(lines), kb)


# ---------- экраны консультанта ----------

def consultant_projects_list(projects: list[dict]) -> Reply:
    if not projects:
        text = (
            "📋 <b>Проекты команд</b>\n\n"
            "Здесь пока пусто.\n"
            "Нажмите «📥 Открыть проект по коду», чтобы разобрать проект команды, "
            "или «🆕 Проект на консультации», чтобы начать вместе на встрече."
        )
        kb = [
            [Button(T.B_OPEN_CODE, "c:code")],
            [Button(T.B_CONSULT_NEW, "m:new")],
            [Button(T.B_MENU, "m:menu")],
        ]
        return Reply(text, kb)
    shared_n = sum(1 for p in projects if p.get("is_shared"))
    own_n = len(projects) - shared_n
    buttons: list[list[Button]] = [[Button(T.B_OPEN_CODE, "c:code")]]
    for p in projects[:26]:
        done = progress(p["answers"])
        if p.get("is_shared"):
            mark = "👥"
        else:
            mark = "✅" if done == TOTAL_STEPS else "✏️"
        raw_title = _list_label(p)
        short_title = raw_title if len(raw_title) <= 19 else raw_title[:18].rstrip() + "…"
        buttons.append([Button(f"{mark} {short_title} · {done}/{TOTAL_STEPS}", f"c:open:{p['id']}")])
    buttons += back_to_menu()
    head = (
        f"📋 <b>Проекты команд</b> (по коду: {shared_n} · на встрече: {own_n})\n"
        "<i>👥 — передано командой по коду, ✅/✏️ — начато на встрече.</i>"
    )
    return Reply(head, buttons)


def consultant_project_card(project: dict, *, is_owner: bool = False) -> Reply:
    """Компактная карта разбора проекта для консультанта: идея, критерии, самостоятельность, архив 603, план вопросов."""
    pid = project["id"]
    raw = project["answers"] or {}
    ans = answers_text(raw)
    done = progress(raw)
    draft = draft_for(project)
    crit = checks.criteria_report(ans, draft.tasks if done == TOTAL_STEPS else None)
    ok_count = sum(1 for c in crit if c.status == "ok")
    page = project.get("title_page") or {}
    authors = ", ".join(page.get("authors") or [])
    grade = page.get("grade") or ""

    lines = [
        "🧑‍🏫 <b>Разбор к консультации</b>",
        f"<b>{esc(project_title(project))}</b> · {esc(get_format(project['format']).label)}",
    ]
    meta_parts = []
    if authors:
        meta_parts.append(f"Авторы: {esc(authors)}" + (f" ({esc(grade)})" if grade else ""))
    if project.get("share_code"):
        meta_parts.append(f"Код: <code>{esc(project['share_code'])}</code>")
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    idea_line = _idea_preview(ans, limit=160)
    if idea_line:
        lines.append(f"💡 <b>Идея:</b> {esc(idea_line)}")

    lines.append("")
    lines.append(f"<b>Готовность:</b> шагов {done} из {TOTAL_STEPS} · критериев раскрыто {ok_count} из {len(crit)}")
    lines.append(f"<b>Самостоятельность:</b> {esc(format_independence(raw, for_consultant=True))}")

    query = topics.project_search_query(project.get("title", ""), ans)
    theme_question = ""
    if query:
        nov = topics.novelty_report(query, limit=2)
        theme = nov["theme"]
        if theme:
            if nov["density"] == "uncertain":
                total_th = nov["count_2025"] + nov["count_older"]
                arch_line = f"{esc(theme.title)} — {total_th} {topics.plural_works(total_th, 'nom')} в архиве"
            else:
                tag = {"high": "🔥 высокая конкуренция", "low": "🌱 редкое направление"}.get(nov["density"], "")
                arch_line = (
                    f"{esc(theme.title)} — {nov['count_2025']} {topics.plural_works(nov['count_2025'], 'nom')} в 2025"
                    + (f" ({tag})" if tag else "")
                )
            lines.append(f"<b>Архив 603 работ:</b> {arch_line}")
            if nov["density"] == "high" and theme.question:
                theme_question = theme.question
        if nov["similar"]:
            sim_title, _, sim_yr = nov["similar"][0]
            lines.append(f"<i>Ближайшая работа:</i> {esc(sim_title)} ({esc(sim_yr)})")

    # План вопросов на консультацию (топ-4 конкретных пункта)
    agenda: list[str] = []
    for item in crit:
        if item.status != "ok" and item.question:
            agenda.append(f"{item.title}: {item.question}")
    if theme_question and len(agenda) < 4:
        agenda.append(f"Новизна: {theme_question}")
    lines.append("")
    if agenda:
        lines.append("<b>Что обсудить на встрече:</b>")
        for q in agenda[:4]:
            lines.append(f"• {esc(q)}")
    else:
        lines.append("🟢 <b>Все 7 критериев раскрыты.</b> Можно сверять черновик и оформлять Word.")

    if project.get("consultant_note"):
        lines.append("")
        lines.append(f"💬 <b>Ваша заметка команде:</b>\n{esc(project['consultant_note'])}")

    kb: list[list[Button]] = [
        [Button(T.B_C_CRITERIA, f"c:crit:{pid}")],
        [Button(T.B_C_ANSWERS, f"c:ans:{pid}")],
        [Button(T.B_SIMILAR, f"c:nov:{pid}")],
        [Button(T.B_C_NOTE, f"c:note:{pid}")],
    ]
    if done == TOTAL_STEPS:
        kb.append([Button(T.B_DRAFT, f"c:draft:{pid}")])
        kb.append([Button(T.B_WORD, f"c:docx:{pid}")])
    if is_owner:
        if done < TOTAL_STEPS:
            kb.append([Button(T.B_C_CONTINUE, f"p:go:{pid}")])
        kb.append([Button(T.B_C_EDIT_ANSWERS, f"p:steps:{pid}")])
        kb.append([Button(T.B_TITLE_PAGE, f"p:tpage:{pid}")])
        kb.append([Button(T.B_RENAME, f"p:ren:{pid}"), Button(T.B_DELETE, f"p:del:{pid}")])
    else:
        kb.append([Button(T.B_C_UNLINK, f"c:unlink:{pid}")])
    kb.append([Button(T.B_TEAM_PROJECTS, "c:list")])
    kb += back_to_menu()
    return Reply(_join_lines(lines), kb)


def consultant_answers_replies(project: dict) -> list[Reply]:
    """Полные ответы команды для консультанта с пометкой заготовок бота."""
    pid = project["id"]
    raw = project["answers"] or {}
    blocks = [f"📖 <b>Ответы команды: {esc(project_title(project))}</b>"]
    for i, step in enumerate(STEPS, 1):
        entry = raw.get(step.key)
        text = entry.get("text", "").strip() if isinstance(entry, dict) else str(entry or "").strip()
        is_sugg = isinstance(entry, dict) and entry.get("source") == "suggested" and bool(text)
        tag = " <i>[заготовка бота]</i>" if is_sugg else ""
        if text:
            shown = text if len(text) <= 1200 else text[:1199].rstrip() + "…"
            val = esc(shown)
            if len(val) > 3500:
                val = esc(text[:650].rstrip() + "…")
        else:
            val = "<i>не заполнено</i>"
        blocks.append(f"<b>{i}. {esc(step.title)}</b>{tag}\n{val}")
    kb = [
        [Button(T.B_C_NOTE, f"c:note:{pid}")],
        [Button(T.B_C_CRITERIA, f"c:crit:{pid}")],
        [Button(T.B_TO_REVIEW, f"c:open:{pid}")],
    ]
    parts = chunks(blocks)
    return [Reply(part, kb if i == len(parts) - 1 else []) for i, part in enumerate(parts)]


def steps_list(project: dict, *, consultant_view: bool = False) -> Reply:
    answers = answers_text(project["answers"])
    buttons = []
    for i, step in enumerate(STEPS):
        mark = "✅" if answers.get(step.key) else "⬜"
        buttons.append(Button(f"{mark} {i + 1}. {step.title}", f"s:edit:{project['id']}:{i}:1"))
    back_btn = Button(T.B_TO_REVIEW, f"c:open:{project['id']}") if consultant_view else Button(T.B_TO_PROJECT, f"p:open:{project['id']}")
    kb = rows(buttons, per_row=1) + [[back_btn]]
    return Reply("Какой ответ изменить?", kb)


def draft_for(project: dict):
    return compose(project["title"], project["format"], project["answers"], project["override"])


def draft_replies(project: dict, ai_enabled: bool, *, consultant_view: bool = False, is_owner: bool = True) -> list[Reply]:
    pid = project["id"]
    override = project["override"] or {}
    if consultant_view:
        kb: list[list[Button]] = [
            [Button(T.B_WORD, f"c:docx:{pid}")],
            [Button(T.B_C_CRITERIA, f"c:crit:{pid}")],
            [Button(T.B_SIMILAR, f"c:nov:{pid}")],
            [Button(T.B_C_NOTE, f"c:note:{pid}")],
        ]
        if is_owner:
            kb.append([Button(T.B_DISCUSS, f"p:disc:{pid}")])
            if ai_enabled:
                kb.append([Button(T.B_POLISH, f"p:ai:{pid}")])
            if override.get("ai"):
                kb.append([Button(T.B_NO_AI, f"p:noai:{pid}")])
            kb.append([Button(T.B_OWN_TASKS, f"p:tasks:{pid}")])
            if override.get("tasks"):
                kb.append([Button(T.B_BOT_TASKS, f"p:notasks:{pid}")])
        kb.append([Button(T.B_TO_REVIEW, f"c:open:{pid}")])
    else:
        kb = [
            [Button(T.B_WORD, f"p:docx:{pid}")],
            [Button(T.B_CRITERIA, f"p:crit:{pid}")],
            [Button(T.B_DISCUSS, f"p:disc:{pid}")],
            [Button(T.B_SIMILAR, f"p:nov:{pid}")],
            [Button(T.B_SHARE, f"p:share:{pid}")],
        ]
        if ai_enabled:
            kb.append([Button(T.B_POLISH, f"p:ai:{pid}")])
        if override.get("ai"):
            kb.append([Button(T.B_NO_AI, f"p:noai:{pid}")])
        kb.append([Button(T.B_OWN_TASKS, f"p:tasks:{pid}")])
        if override.get("tasks"):
            kb.append([Button(T.B_BOT_TASKS, f"p:notasks:{pid}")])
        kb.append([Button(T.B_TO_PROJECT, f"p:open:{pid}")])
    parts = chunks(render_html(draft_for(project)))
    return [Reply(text, kb if i == len(parts) - 1 else []) for i, text in enumerate(parts)]


def discuss(project: dict, *, consultant_view: bool = False) -> Reply:
    draft = draft_for(project)
    text = render_questions(draft) if draft.questions else T.DRAFT_DISCUSS_EMPTY
    if consultant_view:
        return Reply(text, [[Button(T.B_C_CRITERIA, f"c:crit:{project['id']}")],
                            [Button(T.B_TO_REVIEW, f"c:open:{project['id']}")]])
    return Reply(text, [[Button(T.B_CRITERIA, f"p:crit:{project['id']}")],
                        [Button(T.B_TO_PROJECT, f"p:open:{project['id']}")]])


# ---------- идеи тем ----------

def _theme_badge(theme_key: str) -> str:
    if theme_key in topics.frequent_keys():
        return "🔥"
    if theme_key in topics.rare_keys():
        return "🌱"
    return "•"


def _plain_theme_title(title: str) -> str:
    """Убирает ведущий эмодзи из названия направления, чтобы на кнопке не было двух иконок подряд."""
    _, _, rest = title.partition(" ")
    return rest if rest else title


def theme_buttons(prefix: str) -> list[list[Button]]:
    """Направления от частых к редким (по одному в ряду, чтобы длинные названия не обрезались)."""
    return rows([Button(f"{_theme_badge(t.key)} {_plain_theme_title(t.title)}", f"{prefix}{t.key}")
                 for t, _ in topics.counts()], per_row=1)


def ideas_menu() -> Reply:
    text = (f"💡 <b>Идеи тем</b>\n"
            f"По {topics.sources_line()}.\n\n"
            "🔥 — частые направления, 🌱 — редкие. Выберите направление, чтобы увидеть примеры.")
    kb = (theme_buttons("th:")
          + [[Button(T.B_CHECK_IDEA, "m:check")],
             [Button(T.B_HIGHLIGHTS, "iv:hl"), Button(T.B_ANALYSIS, "iv:an")]]
          + back_to_menu())
    return Reply(text, kb)


def theme_card(theme_key: str) -> Reply:
    theme = topics.THEMES[theme_key]
    n25 = topics.count_2025()[theme_key]
    older = topics.count_older()[theme_key]
    share = round(100 * n25 / topics.total_2025())
    badge = {"🔥": "Частое направление", "🌱": "Редкое направление"}.get(_theme_badge(theme_key), "Встречается")
    if theme_key in topics.UNCERTAIN:
        stats_line = (
            f"В архиве — {n25 + older} {topics.plural_works(n25 + older, 'nom')} "
            "(часть работ 2025 года могла не попасть в выборку)."
        )
    else:
        stats_line = (
            f"{badge}: в 2025 году — {n25} {topics.plural_works(n25, 'nom')} ({share}%), "
            f"в прошлые годы — ещё {older}."
        )
    examples = "\n".join(f"• {esc(e)}" for e in topics.examples(theme_key, 5))
    text = (f"<b>{esc(theme.title)}</b>\n"
            f"{stats_line}\n\n"
            f"<b>Примеры:</b>\n{examples}\n\n💡 {esc(theme.tip)}")
    return Reply(text, [[Button(T.B_NEW, "m:new")], [Button(T.B_ALL_THEMES, "m:ideas")], [Button(T.B_MENU, "m:menu")]])


def highlights() -> Reply:
    items = "\n".join(f"• {esc(topics.clean_title(h))}" for h in topics.HIGHLIGHTS)
    text = ("⭐ <b>Находки</b> — работы с понятной пользой: реальные данные, конкретные люди, "
            f"измеримый результат.\n\n{items}")
    return Reply(text, [[Button(T.B_ALL_THEMES, "m:ideas")], [Button(T.B_MENU, "m:menu")]])


def analysis() -> Reply:
    counted = topics.counts()
    total = topics.total_2025()
    by_key = {t.key: (t, n) for t, n in counted}
    top = "\n".join(f"• {esc(by_key[k][0].title)} — {by_key[k][1]} ({round(100 * by_key[k][1] / total)}%)"
                    for k in topics.frequent_keys())
    rare = "\n".join(f"• {esc(by_key[k][0].title)} — {by_key[k][1]}" for k in topics.rare_keys())
    repeats = "\n".join(f"• {esc(r)}" for r in topics.REPEATS)
    generic = "\n".join(f"• {esc(t)} — {esc(why)}" for t, why in topics.GENERIC)
    text = (f"📊 <b>Анализ IT-тем</b>\nПо сборнику «Инженеров будущего» 2025 года: {total} IT-работ.\n\n"
            f"<b>Чаще всего</b>\n{top}\n\n<b>Реже всего</b>\n{rare}\n\n"
            f"<b>Что повторяется</b>\n{repeats}\n\n"
            f"<b>Где труднее показать новизну</b>\n{generic}\n\n"
            f"<i>{esc(topics.CAVEAT)}</i>\n\n"
            "Интересные темы — в «⭐ Находках».")
    return Reply(_join_lines(text.splitlines()),
                 [[Button(T.B_HIGHLIGHTS, "iv:hl")], [Button(T.B_ALL_THEMES, "m:ideas")], [Button(T.B_MENU, "m:menu")]])
