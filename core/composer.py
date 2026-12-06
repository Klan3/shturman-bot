"""Сборка черновика из ответов мастера: актуальность, цель, задачи, результат.

Работает без ИИ: ответы встраиваются в конструкции через двоеточие и
скобки, поэтому текст остаётся грамматичным при любой формулировке.
Задачи собираются из ответов команды (что изучить, какие аналоги разобрать,
кого опросить, какие функции сделать) — без номеров разделов, чтобы список
читался как понятный план. Если подключён ИИ, поверх кладётся «override».
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from . import checks
from .formats import ProductFormat, get_format
from .steps import STEP_KEYS, TOTAL_STEPS


@dataclass
class Draft:
    title: str
    format_label: str
    relevance: list[str]
    goal: str
    tasks: list[str]
    result: str
    timeline: str
    keywords: list[str]
    questions: list[str] = field(default_factory=list)   # что обсудить
    notes: list[str] = field(default_factory=list)


# ---------- работа с текстом ----------

def answers_text(raw: dict) -> dict[str, str]:
    """{key: {"text": ..., "source": ...}} → {key: text}."""
    out = {}
    for key, val in (raw or {}).items():
        text = val.get("text", "") if isinstance(val, dict) else str(val)
        if text.strip():
            out[key] = text.strip()
    return out


def _flat(text: str) -> str:
    """Список в столбик → одна строка через «;»."""
    lines = []
    for line in text.splitlines():
        line = re.sub(r"^\s*([-–—•*]|\d+[.)])\s*", "", line).strip().rstrip(" ;,")
        if line:
            lines.append(line)
    if len(lines) <= 1:
        return lines[0] if lines else ""
    return "; ".join(l.rstrip(".") for l in lines)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", _flat(text)).strip().rstrip(" .;,")


def _lc(text: str) -> str:
    """Строчная первая буква, если это не аббревиатура («ЕГЭ», «IT») и не «C++»/«C#»."""
    m = re.match(r"^(?:[0-9#*]\uFE0F?\u20E3|[^\w«\"'(])*", text)
    i = m.end() if m else 0
    if i + 1 < len(text) and text[i].isupper() and not text[i + 1].isupper() and text[i + 1] not in "+#":
        return text[:i] + text[i].lower() + text[i + 1:]
    return text


def _sentence(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?…" else text + "."


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s+", text.strip(), maxsplit=1)[0]


def _problem_sentence(text: str) -> str:
    """Предложение, где описано, что мешает людям; если такого нет — первое."""
    sentences = [x for x in re.split(r"(?<=[.!?])\s+", text.strip()) if x.strip()]
    for sentence in sentences:
        if checks._PAIN.search(sentence.lower()):
            return sentence
    return sentences[0] if sentences else ""


def _short(text: str, limit: int) -> str | None:
    text = _clean(text)
    return text if text and len(text) <= limit else None


def _items(text: str) -> list[str]:
    return [p.strip(" .") for p in re.split(r";|\n", text) if p.strip(" .")]


def join_sentences(current: str, extra: str) -> str:
    """Дописать уточнение к ответу отдельным предложением."""
    current, extra = current.rstrip(), extra.strip()
    if not current:
        return extra
    if not extra:
        return current
    if current[-1] not in ".!?…":
        current += "."
    return f"{current} {extra[0].upper()}{extra[1:]}"


# ---------- части черновика ----------

def _relevance(title: str, fmt: ProductFormat, a: dict[str, str]) -> list[str]:
    """Коротко, два абзаца: полные ответы остаются в чек-листе."""
    first = []
    if a.get("problem"):
        first.append(_sentence(_problem_sentence(_clean(a["problem"]))))
    audience = _audience_head(a)
    if audience:
        first.append(f"С этой проблемой сталкиваются {_lc(audience)}.")
    second = []
    names = _alt_names(a.get("alternatives", ""))
    if names:
        second.append(f"Сейчас для этого используют: {names} — у каждого способа есть недостатки.")
    second.append(f"Поэтому предлагается разработать {fmt.acc}{_named(title)}.")
    functions = _items(_clean(a.get("solution", "")))
    if functions:
        second.append(f"Основные возможности: {_lc('; '.join(functions[:4]))}.")
    return [" ".join(p) for p in (first, second) if p]


def _audience_head(a: dict[str, str]) -> str | None:
    """«Ученики 8–11 классов, у которых много предметов» → «Ученики 8–11 классов»."""
    full = _clean(a.get("audience", ""))
    head = re.split(r",\s+(?:у\s+которых|которые|которых|которым|кто|где|чтобы)\s", full)[0]
    if len(head) < 12:
        head = full
    return head if head and len(head) <= 120 else None


def _core_problem(text: str) -> str:
    """Ядро проблемы для цели: первое предложение до пояснения после «:», «;» или тире."""
    first = _problem_sentence(_clean(text)).rstrip(".!?")
    return re.split(r"\s*[:;]\s*|\s+[—–]\s+|,\s+(?:из-за|поэтому|потому|так как|и поэтому)\s+", first)[0].strip()


def _named(title: str) -> str:
    """« «Дедлайн»» — или пусто, если название ещё не придумано."""
    return f" «{title}»" if title else ""


def _goal(title: str, fmt: ProductFormat, a: dict[str, str]) -> str:
    problem = _core_problem(a.get("problem", ""))
    if problem and len(problem) <= 150:
        return f"Разработать {fmt.acc}{_named(title)} для решения проблемы: {_lc(problem.rstrip('.'))}."
    return f"Разработать {fmt.acc}{_named(title)}, {fmt.which} решает проблему целевой аудитории."


def _alt_names(text: str) -> str | None:
    """«Дневник — не заполняют; чат — теряется» → «дневник, чат»."""
    names = []
    for item in _items(text):
        name = re.split(r"\s+[—–-]\s+|:|\(|,\s+(?:но|однако|а)\s+", item)[0].strip(" .")
        if 2 <= len(name) <= 40:
            names.append(_lc(name))
    return ", ".join(names[:4]) if names else None


def _tech_names(text: str) -> str | None:
    found = []
    for token in re.findall(r"[A-Za-z][A-Za-z0-9+#.\-]{1,24}", text):
        token = token.rstrip(".-")
        if token.lower() not in {"api", "ide", "ui", "ux", "id"} and token not in found:
            found.append(token)
    return ", ".join(found[:5]) if found else None


def _tasks(title: str, fmt: ProductFormat, a: dict[str, str]) -> list[str]:
    tasks = []
    # опрос и аналоги — отдельные задачи ниже, из «что изучить» берём остальное
    parts = [t for t in _items(_clean(a.get("research", "")))
             if not re.search(r"опрос|анкет|интервью|аналог|конкурент", t.lower())][:3]
    research = "; ".join(parts)
    tasks.append(f"Изучить тему проекта: {_lc(research)}." if parts and len(research) <= 170
                 else "Изучить тему и основные понятия проекта.")

    names = _alt_names(a.get("alternatives", ""))
    tasks.append(f"Сравнить, как проблему решают сейчас ({names}), и выявить недостатки этих способов."
                 if names else "Сравнить, как проблему решают сейчас, и выявить недостатки этих способов.")

    audience = _audience_head(a)
    if audience and (len(audience) < 12 or len(audience) > 90):
        audience = None   # «все» в скобках смотрится странно, длинное — перегружает задачу
    tasks.append(f"Провести опрос целевой аудитории ({_lc(audience)}), чтобы уточнить её потребности."
                 if audience else "Провести опрос целевой аудитории, чтобы уточнить её потребности.")

    functions = _items(_clean(a.get("solution", "")))
    if 1 <= len(functions) and len(", ".join(functions[:4])) <= 170:
        tasks.append(f"Определить функции первой версии: {_lc('; '.join(functions[:4]))}.")
    else:
        tasks.append("Определить функции первой версии и что можно сделать позже.")

    tech = _tech_names(a.get("stack", ""))
    tasks.append(f"Выбрать и обосновать технологии ({tech})." if tech else "Выбрать и обосновать технологии.")

    data = a.get("data", "").lower()
    if checks._PERSONAL.search(data) and not re.search(r"только\s+(telegram\s+id|номер\w*\s+чата|id)|не\s+собира|без\s+(им[её]н|фио)", data):
        tasks.append("Продумать, как получить согласие на обработку личных данных и как их защитить.")
    elif checks._EXTERNAL.search(data):
        tasks.append("Подобрать источники данных и проверить, можно ли их использовать.")

    tasks.append(fmt.design)
    tasks.append(fmt.build.format(acc=fmt.acc, title=title))
    tasks.append(f"Протестировать {fmt.acc} с представителями аудитории и сравнить результат с ожидаемым.")
    return tasks


def _keywords(fmt: ProductFormat, a: dict[str, str]) -> list[str]:
    """Ключевые слова для поиска литературы — по теме и формату, без названий технологий."""
    words = list(fmt.keywords)
    seen, out = set(), []
    for w in words:
        if w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out[:8]


# ---------- сборка ----------

def compose(title: str, fmt_key: str, answers_raw: dict, override: dict | None = None) -> Draft:
    fmt = get_format(fmt_key)
    a = answers_text(answers_raw)
    draft = Draft(
        title=title,
        format_label=fmt.label,
        relevance=_relevance(title, fmt, a),
        goal=_goal(title, fmt, a),
        tasks=_tasks(title, fmt, a),
        result=_sentence(_clean(a.get("result", ""))),
        timeline=_sentence(_clean(a.get("timeline", ""))),
        keywords=_keywords(fmt, a),
    )

    override = override or {}
    ai = override.get("ai") or {}
    if ai:
        if ai.get("relevance"):
            draft.relevance = [p.strip() for p in re.split(r"\n\s*\n", ai["relevance"]) if p.strip()]
        draft.goal = ai.get("goal") or draft.goal
        draft.tasks = list(ai.get("tasks") or draft.tasks)
        draft.result = ai.get("result") or draft.result
        draft.keywords = list(ai.get("keywords") or draft.keywords)
        draft.notes.append("✨ Текст поправил GigaChat — проверьте, что смысл не изменился.")
        draft.questions.extend(ai.get("remarks") or [])
    if override.get("tasks"):
        draft.tasks = list(override["tasks"])
        draft.notes.append("✏️ Задачи написаны вручную.")
        draft.questions.extend(checks.review_tasks(override["tasks"]))

    for step_title, question in checks.review_answers(a):
        draft.questions.append(f"{step_title}: {question}")

    suggested = [k for k, v in (answers_raw or {}).items()
                 if isinstance(v, dict) and v.get("source") == "suggested" and v.get("text")]
    if suggested:
        draft.notes.append(f"🤖 Ответов взято из вариантов бота: {len(suggested)} из {TOTAL_STEPS}.")
    return draft


def progress(answers_raw: dict) -> int:
    a = answers_text(answers_raw)
    return sum(1 for k in STEP_KEYS if a.get(k))


# ---------- вывод ----------

def render_html(d: Draft) -> list[str]:
    """Черновик в HTML (Telegram и MAX) блоками — для отправки частями.

    Вопросы «что уточнить» сюда не входят: бот показывает их по кнопке, по желанию.
    """
    e = html.escape
    head = f"«{e(d.title)}»" if d.title else "Проект без названия"
    blocks = [f"📄 <b>{head}</b> · {e(d.format_label)}"]
    if d.notes:
        blocks.append("\n".join(f"<i>{e(n)}</i>" for n in d.notes))
    blocks.append("<b>Актуальность</b>\n" + "\n\n".join(e(p) for p in d.relevance))
    blocks.append(f"<b>Цель</b>\n{e(d.goal)}")
    blocks.append("<b>Задачи</b>\n" + "\n".join(f"{i}. {e(t)}" for i, t in enumerate(d.tasks, 1)))
    res = e(d.result) if d.result else "—"
    if d.timeline:
        res += f"\n<i>Срок:</i> {e(d.timeline)}"
    blocks.append(f"<b>Результат</b>\n{res}")
    if d.keywords:
        blocks.append("<b>Ключевые слова</b>\n" + e(", ".join(d.keywords)))
    return blocks


def render_questions(d: Draft, limit: int = 8) -> str:
    e = html.escape
    return "🧭 <b>Что можно уточнить</b>\n" + "\n".join(f"• {e(q)}" for q in d.questions[:limit])


def render_plain(d: Draft) -> str:
    goal = _lc(d.goal)
    parts = [f"«{d.title}»" if d.title else "Проект", "", "Актуальность", *d.relevance, "", f"Цель проекта: {goal}", "", "Задачи проекта:"]
    parts += [f"{i}. {t}" for i, t in enumerate(d.tasks, 1)]
    parts += ["", f"Ожидаемый результат: {d.result}"]
    if d.timeline:
        parts.append(f"Срок: {d.timeline}")
    if d.keywords:
        parts += ["", "Ключевые слова: " + ", ".join(d.keywords)]
    return "\n".join(parts)
