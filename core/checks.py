"""Наводящие вопросы без ИИ.

Каждая проверка смотрит на ответ и, если его можно уточнить, возвращает вопрос.
Бот показывает эти вопросы только по кнопке — по желанию. Формулировки мягкие:
бот не решает, что «правильно», а подсказывает, о чём подумать.
Правила взяты из «Чек-листа по проекту» и разбора прошлых работ.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Callable

from . import topics
from .steps import STEP_BY_KEY, STEP_KEYS, TOTAL_STEPS

# ---------- вспомогательное ----------

_NUM_WORDS = {
    "один": 1, "одного": 1, "два": 2, "двух": 2, "три": 3, "трёх": 3, "трех": 3,
    "четыре": 4, "четырёх": 4, "четырех": 4, "пять": 5, "пяти": 5, "шесть": 6, "шести": 6,
    "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
}


def parse_months(text: str) -> int | None:
    """Срок в месяцах из свободного текста («3 месяца», «2–3 мес», «полгода»)."""
    t = text.lower()
    if re.search(r"пол\s*года", t):
        return 6
    m = re.search(r"(\d+)\s*(?:[-–—]\s*(\d+))?\s*(?:мес|month)", t)
    if m:
        return int(m.group(2) or m.group(1))
    m = re.search(r"\b(" + "|".join(_NUM_WORDS) + r")\s+месяц", t)
    if m:
        return _NUM_WORDS[m.group(1)]
    m = re.search(r"(\d+)\s*(?:недел|нед\b)", t)
    if m:
        return max(1, round(int(m.group(1)) / 4))
    if re.search(r"\bмесяц\b", t):
        return 1
    if re.search(r"\b(год|года|лет)\b", t):
        return 12
    if re.fullmatch(r"\s*\d{1,2}\s*", t):
        return int(t)
    return None


def count_items(text: str) -> int:
    """Грубый подсчёт пунктов перечисления (через «;», «,», переносы строк, нумерацию)."""
    parts = re.split(r"\n|;|,|•|(?:^|\s)\d+[.)]\s", text)
    return len([p for p in parts if len(p.strip(" .-–—*")) >= 3])


# ---------- правила по шагам ----------

def _idea(t: str, ctx: dict[str, str]) -> list[str]:
    theme = topics.similar(t)
    return [theme.question] if theme and theme.question else []


_ABSENCE = re.compile(
    r"\b(нет|не\s+существует|не\s+хватает|отсутству\w*|отсутстви\w*)\b[^.!?]{0,50}?"
    r"(приложени|сайт|бот|программ|игр|сервис|платформ|ресурс|web|веб)"
)
_PAIN = re.compile(
    r"(теря|трат|забыва|не\s+мо[жг]|не\s+успева|сложн|трудн|долго|дорог|неудобн|скучн|ошиб|путаю|путают|"
    r"плох|не\s+зна|не\s+понима|приходится|мешает|опасн|вред|стресс|нерв|неинтерес|устаю|устают|"
    r"нет\s+времени|не\s+найти|не\s+могут\s+найти|не\s+хватает\s+(времени|сил|денег|информаци))"
)


def _problem(t: str, ctx: dict[str, str]) -> list[str]:
    if _PAIN.search(t):
        return []
    if _ABSENCE.search(t):
        return ["Что именно сейчас неудобно людям без такого продукта? Чем это им мешает?"]
    return ["Чем эта ситуация мешает людям: что они теряют — время, деньги, оценки, нервы? Как часто это бывает?"]


_BROAD = re.compile(r"\b(все|всех|всем|любой|любые|любых|каждый|каждого|кто\s+угодно|широк\w*\s+круг)\b")
_SPECIFIC = re.compile(
    r"\d|класс|\bлет\b|возраст|\bшкол[аеуы]\b|нашей\s+школ|район|город|москв|секци|кружк|клуб|"
    r"учител|родител|педагог|тренер|пенсионер|студент|подрост"
)


def _audience(t: str, ctx: dict[str, str]) -> list[str]:
    if not _SPECIFIC.search(t) or (_BROAD.search(t) and len(t) < 60):
        return ["Можно сузить: какой возраст или класс, где эти люди, в какой момент сталкиваются с проблемой?"]
    return []


_NO_ANALOGS = re.compile(r"(аналог\w*\s+нет|нет\s+аналог|аналогов\s+не|не\s+существует|ничего\s+(такого\s+)?нет|\bникак\b)")
_DRAWBACK = re.compile(
    r"(\bне\s|\bнет\b|неудоб|сложн|долго|дорог|минус|недостат|платн|реклам|только|нельзя|устарел|"
    r"\bмало\b|неточн|теря|путан|забыва)"
)


def _alternatives(t: str, ctx: dict[str, str]) -> list[str]:
    if _NO_ANALOGS.search(t):
        return ["Как люди справляются сейчас, пусть и неудобно: другие приложения, чат, блокнот, помощь друзей?"]
    qs = []
    if count_items(t) < 2:
        qs.append("Можно добавить ещё 1–2 способа, которыми пользуются сейчас?")
    if not _DRAWBACK.search(t):
        qs.append("Чем эти способы не устраивают? Их минусы покажут, в чём ваш проект удобнее.")
    return qs


def _solution(t: str, ctx: dict[str, str]) -> list[str]:
    n = count_items(t)
    if n < 2:
        return ["Какие 3–5 конкретных действий сможет сделать пользователь? Можно через «;»."]
    if n > 8:
        return ["Функций много. Какие 3–5 самые важные для первой версии?"]
    return []


def _research(t: str, ctx: dict[str, str]) -> list[str]:
    if len(t) < 40:
        return ["Что конкретно разобрать: понятия темы, похожие решения, технологии? Что спросите у аудитории?"]
    return []


_WHY = re.compile(
    r"(потому|так\s+как|т\.\s?к\.|поскольку|чтобы|удобн|прост|знаю|знаем|умею|умеем|изучал|подход|бесплатн|"
    r"документац|популяр|быстр|надёжн|надежн|привычн|легк|лёгк|не\s+нужен|не\s+требует|много\s+(уроков|примеров)|\s[—–-]\s)"
)


def _stack(t: str, ctx: dict[str, str]) -> list[str]:
    if not _WHY.search(t):
        return ["Почему выбрали именно это? Одна фраза на технологию: проще, бесплатно, уже умеем…"]
    return []


_PERSONAL = re.compile(
    r"(фио|\bим[её]н|\bимя\b|фамили|телефон|адрес|почт|e-?mail|фото(?!шоп)|паспорт|дат\w*\s+рождени|"
    r"персональн|геолокац|местоположен|оценк\w*\s+учени|здоровь|диагноз)"
)
_PERSONAL_OK = re.compile(r"(согласи|анонимн|обезлич|не\s+собира|не\s+хран|без\s+(им[её]н|фио|персональн))")
_EXTERNAL = re.compile(
    r"(интернет|скача|из\s+сети|сайт|картинк|изображени|датасет|dataset|kaggle|википеди|парс|\bapi\b|"
    r"открыт\w*\s+данн|набор\w*\s+данн)"
)
_LICENSE = re.compile(
    r"(лиценз|открыт|свободн|cc0|cc[\s-]?by|creative\s+commons|собственн|"
    r"сам[аи]?\s+(нарису|сдела|сниму|собер|созда)|вводят\s+сами|вводит\s+пользовател)"
)


def _data(t: str, ctx: dict[str, str]) -> list[str]:
    qs = []
    if _PERSONAL.search(t) and not _PERSONAL_OK.search(t):
        qs.append("Будут данные о людях. Как получите согласие, где будете хранить и кто увидит? (152-ФЗ)")
    if _EXTERNAL.search(t) and not _LICENSE.search(t):
        qs.append("Можно ли использовать эти материалы? Стоит проверить лицензию и указать источник.")
    return qs


_MVP = re.compile(
    r"(перв\w*\s+верси|mvp|минимальн|прототип|потом|позже|перспектив|отлож|в\s+будущем|следующ\w*\s+верси)"
)
_FEATURE_LIMIT = {1: 3, 2: 4, 3: 6, 4: 7, 5: 8, 6: 10}


def _timeline(t: str, ctx: dict[str, str]) -> list[str]:
    months = parse_months(t)
    qs = []
    if months is None or months < 1:
        qs.append("Сколько месяцев на проект: 1, 3 или 6?")
    elif months > 6:
        qs.append("Что из задуманного можно успеть за 3–6 месяцев, а что сделать потом?")
    features = count_items(ctx.get("solution", ""))
    has_mvp = _MVP.search(t)
    if months and months <= 6 and features > _FEATURE_LIMIT[months] and not has_mvp:
        qs.append(f"Функций {features}, а времени {months} мес. Что войдёт в первую версию?")
    elif not has_mvp and not qs and len(t) < 40:
        qs.append("Что войдёт в первую версию, а что можно отложить?")
    return qs


def _result(t: str, ctx: dict[str, str]) -> list[str]:
    qs = []
    if not re.search(r"\d|\b(десят\w*|двадцат\w*|половин\w*|большинств\w*)\b", t):
        qs.append("Какое число покажет, что стало лучше? Например, сколько человек попробуют и что изменится.")
    if not re.search(r"(тест|опрос|пользова|испыта|провер|оцен|отзыв|апробац|попробу)", t):
        qs.append("Кто и как проверит продукт? Например, тест с одноклассниками и опрос после.")
    return qs


_RULES: dict[str, Callable[[str, dict[str, str]], list[str]]] = {
    "idea": _idea,
    "problem": _problem,
    "audience": _audience,
    "alternatives": _alternatives,
    "solution": _solution,
    "research": _research,
    "stack": _stack,
    "data": _data,
    "timeline": _timeline,
    "result": _result,
}


def leading_questions(step_key: str, text: str, ctx: dict[str, str] | None = None) -> list[str]:
    """Наводящие вопросы к ответу на шаг (не больше двух)."""
    rule = _RULES.get(step_key)
    if not rule or not text.strip():
        return []
    return rule(text.lower(), ctx or {})[:2]


def review_answers(answers: dict[str, str]) -> list[tuple[str, str]]:
    """Вопросы для обсуждения: пустые шаги и то, что ещё можно уточнить."""
    out: list[tuple[str, str]] = []
    for key in STEP_KEYS:
        if key == "idea":
            continue   # вопрос о похожих темах задаётся только в мастере
        title = STEP_BY_KEY[key].title
        text = answers.get(key, "")
        if not text.strip():
            out.append((title, "шаг пока не заполнен."))
            continue
        for q in leading_questions(key, text, answers)[:1]:
            out.append((title, q))
    return out


# ---------- список задач, написанный вручную ----------

_INFINITIVE = re.compile(r"^[а-яё-]+(ть|ти|чь)(ся|сь)?\b")
_LEARNING = re.compile(
    r"^(изучить|освоить|выучить|научиться)\s+(язык|основы|синтаксис|html|css|php|python|c#|c\+\+|java|"
    r"javascript|js\b|unity|godot|figma|программ)"
)
_EFFECT = re.compile(r"^(экономи|упрощени|облегчени|помощь|улучшени|повышени|избав|сделать\s+так)")


def review_tasks(tasks: list[str]) -> list[str]:
    """Вопросы к списку задач — по чек-листу: «Все ли задачи? Нет ли лишних? Какие забыли?»."""
    notes: list[str] = []
    if len(tasks) < 5:
        notes.append("Задач меньше пяти. Может, добавить анализ аналогов, опрос аудитории или тестирование?")
    if len(tasks) > 12:
        notes.append("Задач больше двенадцати. Может, объединить мелкие шаги?")
    for i, task in enumerate(tasks, 1):
        low = task.lower().strip(" -–—•*.")
        if _LEARNING.match(low):
            notes.append(f"Задача {i} про изучение инструмента. Её можно записать через результат: "
                         "«Выбрать и обосновать технологии…».")
        elif _EFFECT.match(low):
            notes.append(f"Задача {i} описывает эффект. Можно переформулировать как действие: «Провести…», «Сделать…».")
        elif not _INFINITIVE.match(low):
            notes.append(f"Задачу {i} можно начать с глагола: «Разработать…» вместо «Разработка…».")
    joined = " ".join(tasks).lower()
    if not re.search(r"аналог|конкурент|существующ|способ\w* решени|решают\s+сейчас|альтернатив", joined):
        notes.append("Нет задачи про то, как проблему решают сейчас (аналоги). Добавить?")
    if not re.search(r"аудитори|опрос|интервью|пользовател", joined):
        notes.append("Нет задачи про опрос аудитории. Добавить?")
    if not re.search(r"тестир|испыта|апробац|провер", joined):
        notes.append("Нет задачи про тестирование. Добавить?")
    return notes


def split_tasks(text: str) -> list[str]:
    """Задачи из сообщения: по строке на задачу, нумерация и маркеры убираются."""
    tasks = []
    for line in text.splitlines():
        line = re.sub(r"^\s*(\d+\s*[.)]|[-–—•*])\s*", "", line).strip().rstrip(";")
        if len(line) >= 5:
            tasks.append(line[0].upper() + line[1:])
    return tasks


# ---------- карта готовности по критериям «Инженеров будущего» ----------

@dataclass(frozen=True)
class CriterionCheck:
    key: str
    title: str
    status: str          # "ok" | "improve" | "missing"
    summary: str         # короткий нейтральный итог
    question: str = ""   # мягкий вопрос для усиления (если status != "ok")


def independence_summary(sources: dict[str, str] | None, answers: dict[str, str] | None = None) -> tuple[int, int, int]:
    """(своих ответов команды, взято из вариантов бота, всего шагов)."""
    src = sources or {}
    ans = answers or {}
    student = suggested = 0
    for key in STEP_KEYS:
        if answers is not None and not (ans.get(key) or "").strip():
            continue
        origin = src.get(key, "")
        if origin == "suggested":
            suggested += 1
        elif origin == "student" or (answers is not None and (ans.get(key) or "").strip()):
            student += 1
    return student, suggested, TOTAL_STEPS


def criteria_report(answers: dict[str, str], tasks: list[str] | None = None) -> list[CriterionCheck]:
    """Самопроверка проекта по 7 критериям конференции «Инженеры будущего» (без ИИ и без оценочных ярлыков)."""
    a = {k: (v or "").strip() for k, v in (answers or {}).items()}
    out: list[CriterionCheck] = []

    def single(key: str, step_key: str, title: str, ok_text: str) -> CriterionCheck:
        val = a.get(step_key, "")
        if not val:
            return CriterionCheck(key, title, "missing", "Шаг пока не заполнен.",
                                  STEP_BY_KEY[step_key].question)
        qs = leading_questions(step_key, val, a)
        if qs:
            return CriterionCheck(key, title, "improve", "Есть заготовка, стоит уточнить детали.", qs[0])
        return CriterionCheck(key, title, "ok", ok_text)

    # 1. Идея, актуальность и проблема
    idea, prob = a.get("idea", ""), a.get("problem", "")
    if not idea and not prob:
        out.append(CriterionCheck("problem", "Актуальность и проблема", "missing",
                                  "Шаги «Идея» и «Проблема» пока не заполнены.",
                                  STEP_BY_KEY["problem"].question))
    elif not prob:
        out.append(CriterionCheck("problem", "Актуальность и проблема", "improve",
                                  "Идея записана, осталось описать саму проблему.",
                                  STEP_BY_KEY["problem"].question))
    else:
        qs = leading_questions("problem", prob, a)
        if qs:
            out.append(CriterionCheck("problem", "Актуальность и проблема", "improve",
                                      "Есть заготовка, стоит уточнить детали.", qs[0]))
        elif not idea:
            out.append(CriterionCheck("problem", "Актуальность и проблема", "improve",
                                      "Проблема описана, но шаг «Идея» пока не заполнен.",
                                      STEP_BY_KEY["idea"].question))
        else:
            out.append(CriterionCheck("problem", "Актуальность и проблема", "ok",
                                      "Описаны идея проекта и что именно неудобно людям."))

    # 2. Целевая аудитория
    out.append(single("audience", "audience", "Целевая аудитория",
                      "Названа конкретная группа пользователей."))

    # 3. Новизна и сравнение аналогов
    out.append(single("novelty", "alternatives", "Аналоги и новизна",
                      "Разобраны существующие способы и их недостатки."))

    # 4. Согласованность функций, исследования и задач
    sol, res = a.get("solution", ""), a.get("research", "")
    if not sol and not res:
        out.append(CriterionCheck("goal_tasks", "Цель, функции и задачи", "missing",
                                  "Шаги «Решение» и «Что изучить» пока не заполнены.",
                                  "Опишите 3–5 главных функций и что предстоит изучить."))
    else:
        qs: list[str] = []
        if not sol:
            qs.append(STEP_BY_KEY["solution"].question)
        else:
            qs.extend(leading_questions("solution", sol, a))
        if not res:
            qs.append(STEP_BY_KEY["research"].question)
        else:
            qs.extend(leading_questions("research", res, a))
        if tasks:
            qs.extend(review_tasks(tasks)[:1])
        if qs:
            out.append(CriterionCheck("goal_tasks", "Цель, функции и задачи", "improve",
                                      "Есть план работ, можно сделать его конкретнее.", qs[0]))
        else:
            out.append(CriterionCheck("goal_tasks", "Цель, функции и задачи", "ok",
                                      "Функции продукта, исследование и задачи согласованы."))

    # 5. Обоснование технологий и работа с данными
    stack, data = a.get("stack", ""), a.get("data", "")
    if not stack and not data:
        out.append(CriterionCheck("tech_data", "Технологии и данные", "missing",
                                  "Шаги «Технологии» и «Данные» пока не заполнены.",
                                  "Укажите выбранные инструменты и откуда возьмутся данные."))
    else:
        qs = []
        if not stack:
            qs.append(STEP_BY_KEY["stack"].question)
        else:
            qs.extend(leading_questions("stack", stack, a))
        if not data:
            qs.append(STEP_BY_KEY["data"].question)
        else:
            qs.extend(leading_questions("data", data, a))
        if qs:
            out.append(CriterionCheck("tech_data", "Технологии и данные", "improve",
                                      "Инструменты или данные описаны частично.", qs[0]))
        else:
            out.append(CriterionCheck("tech_data", "Технологии и данные", "ok",
                                      "Выбор технологий обоснован, источники и защита данных учтены."))

    # 6. Реализуемость и сроки
    tl_val = a.get("timeline", "")
    tl_ok = ("Срок укладывается в 1–6 месяцев, выделена первая версия."
             if _MVP.search(tl_val.lower())
             else "Указан реалистичный срок реализации (1–6 месяцев).")
    out.append(single("feasibility", "timeline", "Реализуемость и сроки", tl_ok))

    # 7. Измеримый результат и проверка
    out.append(single("result", "result", "Результат и проверка",
                      "Указаны готовый продукт, проверка с людьми и числовой ориентир."))

    return out
