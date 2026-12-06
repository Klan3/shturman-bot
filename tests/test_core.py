"""Тесты ядра. Запуск: python -m tests.test_core (или pytest)."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import checks, topics                                    # noqa: E402
from core.composer import answers_text, compose, join_sentences, progress, render_html, render_plain  # noqa: E402
from core.export_docx import build_docx                             # noqa: E402
from core.formats import FORMATS, get_format, template_suggestions  # noqa: E402
from core.llm import GigaChat, LLMClient, extract_json, resolve_ca  # noqa: E402
from core.steps import STEPS, TOTAL_STEPS                           # noqa: E402
from core.storage import Storage, has_contact                       # noqa: E402

EXAMPLE = {s.key: {"text": s.example, "source": "student"} for s in STEPS}
# слова-оценки, которых не должно быть в подсказках
ABSOLUTE = re.compile(r"неправил|правильн|ошибк|ошибочн|не является|это не проблема|недопустим|запрещ|обязан", re.I)
TECH = re.compile(r"\b(python|telegram|телеграм|unity|android|ios|arduino|aiogram|java|c\+\+)\b", re.I)


# ---------- правила и формулировки ----------

def test_parse_months():
    assert checks.parse_months("3 месяца") == 3
    assert checks.parse_months("2–3 мес.") == 3
    assert checks.parse_months("полгода") == 6
    assert checks.parse_months("три месяца") == 3
    assert checks.parse_months("8 недель") == 2
    assert checks.parse_months("год") == 12
    assert checks.parse_months("скоро") is None


def test_examples_pass_own_checks():
    ctx = answers_text(EXAMPLE)
    for step in STEPS:
        if step.key != "idea":
            assert checks.leading_questions(step.key, step.example, ctx) == [], step.key


def test_rules_from_archive_cases():
    assert "неудобно людям" in checks.leading_questions("problem", "Нет удобного приложения для поиска кружков")[0]
    assert checks.leading_questions("problem", "Ученики забывают о сроках и получают двойки") == []
    assert checks.leading_questions("audience", "Все люди")
    assert checks.leading_questions("alternatives", "Аналогов нет")[0].startswith("Как люди справляются")
    assert checks.leading_questions("stack", "Python, SQLite")
    assert "152-ФЗ" in checks.leading_questions("data", "Храним ФИО и телефон учеников")[0]
    assert checks.leading_questions("result", "Готовый сайт")


def test_wording_is_soft():
    """Подсказки не оценивают ответы как «правильные/неправильные» — только вопросы."""
    samples = ["", "все", "аналогов нет", "нет сайта", "python", "фио и фото из интернета", "год", "бот",
               "Подготовка к ЕГЭ", "шифр", "распознавание лиц", "маршрут по городу"]
    texts = []
    for step in STEPS:
        texts += [step.question, step.hint, *step.subquestions]
        for sample in samples:
            texts += checks.leading_questions(step.key, sample, {"solution": "; ".join(["функция"] * 9)})
    texts += checks.review_tasks(["Изучить язык Python", "Разработка бота", "Экономия времени"])
    texts += [t.question for t in topics.THEMES.values()] + [t.tip for t in topics.THEMES.values()]
    bad = [t for t in texts if ABSOLUTE.search(t)]
    assert not bad, bad


def test_review_tasks_and_split():
    issues = " ".join(checks.review_tasks(["Изучить язык Python", "Разработка приложения", "Экономия времени"]))
    for part in ("изучение инструмента", "начать с глагола", "описывает эффект", "аналоги", "тестирование"):
        assert part in issues, part
    assert checks.split_tasks("1. анализ рынка\n2) Разработать бота;\n- Провести тесты\n•  ок\n") == [
        "Анализ рынка", "Разработать бота", "Провести тесты"]


# ---------- темы «Инженеров будущего» ----------

def test_topics_data_and_analysis():
    assert topics.total_2025() == 429 and len(topics.WORKS) > 500
    counts = dict((t.key, n) for t, n in topics.counts())
    assert counts["study"] == max(counts.values()), "учёба — самое частое направление"
    assert set(topics.frequent_keys()).isdisjoint(topics.UNCERTAIN)
    assert set(topics.rare_keys()).isdisjoint(topics.UNCERTAIN)
    assert "access" in topics.rare_keys()
    for key in topics.THEMES:
        for example in topics.examples(key, 5):
            assert not TECH.search(example), f"технология в примере темы: {example}"
            assert not re.search(r"обсцен|оружи", example, re.I)
    assert topics.similar("Чат-бот для подготовки к ОГЭ по математике").key == "study"
    assert topics.similar("Генератор надёжных паролей").key == "security"


def test_clean_title_removes_technologies():
    cases = {
        "Telegram-бот на python «Мастер графиков»": "Чат-бот «Мастер графиков»",
        "Создание чат-бота на Python для помощи в подготовке к ЕГЭ": "Создание чат-бота для помощи в подготовке к ЕГЭ",
        "Прибор для автополива растений на основе Arduino": "Прибор для автополива растений",
        "Анализ недвижимости с использованием Python: прогноз цен": "Анализ недвижимости: прогноз цен",
        "Телеграм-бот «Расписание»": "Чат-бот «Расписание»",
    }
    for raw, clean in cases.items():
        assert topics.clean_title(raw) == clean, (raw, topics.clean_title(raw))
    assert topics.mentions_tech("Бот-напоминалка на Python")
    assert not topics.mentions_tech("Бот-напоминалка о домашке")


def test_novelty_report_and_edge_cases():
    r_study = topics.novelty_report("Чат-бот для подготовки к ЕГЭ по математике", limit=5)
    assert r_study["theme"] and r_study["theme"].key == "study"
    assert r_study["density"] == "high" and r_study["count_2025"] > 50 and r_study["total_works"] == len(topics.WORKS)
    assert r_study["similar"], "должны находиться реальные похожие работы по ЕГЭ"
    for title, _, _ in r_study["similar"]:
        assert not TECH.search(title), f"технология в похожей работе: {title}"

    r_eco = topics.novelty_report("Карта раздельного сбора батареек и мусора в районе")
    assert r_eco["theme"] and r_eco["theme"].key == "social" and r_eco["density"] == "low"

    r_acc = topics.novelty_report("Помощник для незрячих со шрифтом Брайля")
    assert r_acc["theme"] and r_acc["theme"].key == "access" and r_acc["density"] == "low"

    # регрессии стеммера (ий/ый), порядка приоритетов и ложных срабатываний
    r_hw = topics.novelty_report("Чат-бот про домашние задания и дедлайны")
    assert r_hw["theme"] and r_hw["theme"].key == "study"
    assert not any("животн" in t.lower() or "любимц" in t.lower() for t, _, _ in r_hw["similar"]), r_hw["similar"]

    assert topics.novelty_report("VR-экскурсия по космосу")["theme"].key == "vr"
    r_game = topics.novelty_report("Игра про семейный бюджет и финансы")
    assert r_game["theme"].key == "games" and not any(t.lower() == "игра" for t, _, _ in r_game["similar"])

    r_health = topics.novelty_report("Приложение для отслеживания сна и осанки школьников")
    assert r_health["theme"].key == "health"
    assert any("осанк" in t.lower() for t, _, _ in r_health["similar"]), r_health["similar"]

    assert topics.novelty_report("Ослепление водителей фарами на трассе")["theme"].key != "access"
    assert topics.novelty_report("Карта доступности пандусов для колясочников")["theme"].key == "access"
    r_sched = topics.novelty_report("Разработки сайта для школьного расписания")
    assert r_sched["theme"].key == "school" and r_sched["similar"]
    assert "расписан" in r_sched["similar"][0][0].lower(), r_sched["similar"]

    assert topics.novelty_report("Бот на Python для школы")["mentions_tech"] is True

    # граничные случаи: пустая строка, только стоп-слова, невозможная тема
    for edge in ("", "   ", "бот сайт приложение", "Квантовый телепортатор для пингвинов на Марсе"):
        res = topics.novelty_report(edge)
        assert res["similar"] == [] and res["theme"] is None, edge


def test_novelty_report_quality_and_pluralization():
    """Улучшенный поиск по 603 работам: синонимы, морфология, отсечение шума и склонение."""
    r_fin = topics.novelty_report("Приложение для учёта финансов и карманных денег")
    assert r_fin["theme"] and r_fin["theme"].key == "daily" and r_fin["similar"]
    fin_titles = " ".join(t.lower() for t, _, _ in r_fin["similar"])
    assert "финанс" in fin_titles or "расход" in fin_titles
    assert "университет" not in fin_titles and "судоходн" not in fin_titles

    r_old = topics.novelty_report("Помощь пожилым с телефоном")
    assert r_old["theme"] and r_old["theme"].key == "social" and r_old["similar"]
    old_titles = " ".join(t.lower() for t, _, _ in r_old["similar"])
    assert "пожил" in old_titles or "дедушк" in old_titles
    assert "бабушкинск" not in old_titles

    r_posture = topics.novelty_report("Контроль осанки за компьютером")
    assert r_posture["theme"] and r_posture["theme"].key == "health"
    assert len(r_posture["similar"]) == 1 and "осанк" in r_posture["similar"][0][0].lower()

    r_chem = topics.novelty_report("Калькулятор по химии для уравнивания реакций")
    assert r_chem["theme"] and r_chem["theme"].key == "study"
    assert any("химическ" in t.lower() for t, _, _ in r_chem["similar"])

    r_books = topics.novelty_report("Сайт обмена книгами между учениками")
    assert r_books["theme"] and r_books["theme"].key == "media"
    book_titles = " ".join(t.lower() for t, _, _ in r_books["similar"])
    assert "книг" in book_titles or "книж" in book_titles
    assert "визитк" not in book_titles and "монет" not in book_titles

    r_mus = topics.novelty_report("Виртуальная экскурсия по школьному музею")
    assert r_mus["theme"] and r_mus["theme"].key == "media"
    mus_titles = " ".join(t.lower() for t, _, _ in r_mus["similar"])
    assert "музе" in mus_titles and "лекар" not in mus_titles and "клавиатур" not in mus_titles

    r_pdd = topics.novelty_report("Приложение для изучения ПДД")
    assert r_pdd["theme"] and r_pdd["theme"].key == "study"
    assert any("пдд" in t.lower() or "дорожн" in t.lower() for t, _, _ in r_pdd["similar"])

    r_hw = topics.novelty_report("Телеграм бот для напоминания о домашке")
    assert r_hw["theme"] and r_hw["theme"].key == "study" and r_hw["similar"]
    assert any("дневник" in t.lower() for t, _, _ in r_hw["similar"])

    r_cant = topics.novelty_report("Бот для школьной столовой чтобы заказывать еду без очереди")
    assert r_cant["theme"] and r_cant["theme"].key == "school"
    assert r_cant["similar"] == [] and len(r_cant["theme_examples"]) == 3

    # «Тренажёр слепой печати» должен находить реальную работу WORDGUARD (набор текста вслепую)
    r_type = topics.novelty_report("Тренажёр слепой печати")
    assert r_type["theme"] and r_type["theme"].key == "study"
    assert any("вслепую" in t.lower() or "wordguard" in t.lower() for t, _, _ in r_type["similar"]), r_type["similar"]

    # Стемминг -ение/-ание, границы слов (\bгиа\b), короткие термины (VR/AI/C++), омонимы и отсечение шума
    r_essay = topics.novelty_report("ОГЭ русский язык сочинение")
    assert r_essay["theme"] and r_essay["theme"].key == "study" and r_essay["similar"]
    assert "русск" in r_essay["similar"][0][0].lower() and "сочинен" in r_essay["similar"][0][0].lower()

    r_plag = topics.novelty_report("Антиплагиат для текстов")
    assert r_plag["theme"] and r_plag["theme"].key == "media"
    assert any("антиплагиат" in t.lower() for t, _, _ in r_plag["similar"])

    r_vis = topics.novelty_report("Приложение для людей с нарушением зрения")
    assert r_vis["theme"] and r_vis["theme"].key == "access" and r_vis["similar"]
    assert not any("больниц" in t.lower() or "кассир" in t.lower() for t, _, _ in r_vis["similar"]), r_vis["similar"]

    r_water = topics.novelty_report("Автополив цветов")
    assert r_water["theme"] and r_water["theme"].key == "smart" and r_water["similar"]
    assert not any("гармонии цветов" in t.lower() or "цвета и формы" in t.lower() for t, _, _ in r_water["similar"])

    r_fit = topics.novelty_report("Фитнес тренировки дома")
    assert r_fit["theme"] and r_fit["theme"].key == "health" and r_fit["similar"]
    assert not any("вычислител" in t.lower() or "умного дома" in t.lower() or "ферма дома" in t.lower()
                   for t, _, _ in r_fit["similar"]), r_fit["similar"]

    r_jobs = topics.novelty_report("Поиск работы подросткам")
    assert r_jobs["theme"] and r_jobs["theme"].key == "daily" and r_jobs["similar"]
    assert any("worksearch" in t.lower() or "поиска работы" in t.lower() for t, _, _ in r_jobs["similar"])

    r_scooter = topics.novelty_report("Самокаты нарушения ПДД")
    assert r_scooter["theme"] and r_scooter["theme"].key == "city" and r_scooter["similar"]
    assert not any("психофизиологическ" in t.lower() for t, _, _ in r_scooter["similar"])

    r_noise = topics.novelty_report("Карта шума")
    assert r_noise["similar"] and "шум" in r_noise["similar"][0][0].lower()

    r_sleep = topics.novelty_report("Сон и бессонница")
    assert r_sleep["theme"] and r_sleep["theme"].key == "health"
    assert r_sleep["similar"] and all("эмоционал" not in t.lower() for t, _, _ in r_sleep["similar"])

    r_pomo = topics.novelty_report("Помодоро таймер для учёбы")
    assert r_pomo["theme"] and r_pomo["theme"].key == "study" and r_pomo["similar"]
    assert any("концентрац" in t.lower() or "тайм-менеджмент" in t.lower() for t, _, _ in r_pomo["similar"])

    r_cpp = topics.novelty_report("Сайт для изучения программирования на C++")
    assert r_cpp["similar"] and "cpp" in r_cpp["similar"][0][0].lower()

    assert topics.novelty_report("VR")["similar"]
    assert topics.novelty_report("AI")["theme"].key == "vision" and topics.novelty_report("AI")["similar"]
    assert topics.novelty_report("Спорт")["similar"]
    assert topics.novelty_report("3D принтер")["theme"].key == "smart" and topics.novelty_report("3D принтер")["similar"]
    assert topics.novelty_report("Чат-бот для отслеживания посылок")["similar"]
    for noisy in ("Telegram bot", "Помощник для пользователя в Москве", "123456", "!!!???", "привет как дела"):
        nr = topics.novelty_report(noisy)
        assert nr["similar"] == [] and nr["theme"] is None, (noisy, nr)

    # clean_title не обрезает название после «в среде Unity»
    cleaned_unity = topics.clean_title("Разработка в среде Unity приложения для 3D-визуализации стадий химических реакций")
    assert "3D-визуализации" in cleaned_unity and "Unity" not in cleaned_unity

    # Склонение «работа» (именительный и винительный падежи)
    assert [topics.plural_works(n, "nom") for n in (1, 2, 5, 11, 21, 23, 80)] == [
        "работа", "работы", "работ", "работ", "работа", "работы", "работ"
    ]
    assert [topics.plural_works(n, "acc") for n in (1, 2, 5, 11, 21, 23)] == [
        "работу", "работы", "работ", "работ", "работу", "работы"
    ]


def test_criteria_report_and_independence():
    good = checks.criteria_report(answers_text(EXAMPLE), compose("Дедлайн", "bot", EXAMPLE).tasks)
    assert len(good) == 7 and all(c.status == "ok" for c in good), good

    empty = checks.criteria_report({})
    assert len(empty) == 7 and all(c.status == "missing" for c in empty)

    # пустой шаг «Идея» не должен давать 7/7 ok
    no_idea = {k: v for k, v in answers_text(EXAMPLE).items() if k != "idea"}
    rep_no_idea = checks.criteria_report(no_idea)
    assert rep_no_idea[0].status == "improve" and "Идея" in rep_no_idea[0].summary

    # 0 месяцев должен давать наводящий вопрос
    assert checks.leading_questions("timeline", "0 месяцев, сделаем всё быстро и аккуратно", {})
    assert not any("сформулир" in n.lower() for n in checks.review_tasks(["Изучить язык Python"]))

    weak_answers = {
        "problem": "Нет удобного приложения",
        "audience": "Все люди",
        "alternatives": "Аналогов нет",
        "solution": "Бот",
        "research": "Коротко",
        "stack": "Python",
        "data": "Храним ФИО и фото из интернета",
        "timeline": "год",
        "result": "Готовый сайт",
    }
    weak = checks.criteria_report(weak_answers)
    assert len(weak) == 7 and all(c.status == "improve" and c.question for c in weak), weak
    for item in weak + good + empty:
        for text in (item.title, item.summary, item.question):
            assert not ABSOLUTE.search(text), text

    assert checks.independence_summary({"idea": "student", "stack": "suggested"}, answers_text(EXAMPLE)) == (9, 1, 10)
    assert checks.independence_summary({}, {}) == (0, 0, 10)


# ---------- черновик ----------

def test_compose_example():
    d = compose("Дедлайн", "bot", EXAMPLE)
    assert d.goal.startswith("Разработать чат-бота «Дедлайн»")
    assert 7 <= len(d.tasks) <= 10
    assert not any(re.search(r"\b\d\.\d\b", t) for t in d.tasks), "без номеров разделов"
    assert checks.review_tasks(d.tasks) == []
    assert len(d.relevance) == 2 and d.result and d.keywords
    assert not any(TECH.search(k) for k in d.keywords), "ключевые слова без технологий"
    assert all(len(b) < 3900 for b in render_html(d))
    assert "Задачи проекта" in render_plain(d)


def test_compose_without_title_and_problem_sentence():
    raw = dict(EXAMPLE, problem={"text": "Нет удобного приложения. Ученики забывают задания и получают двойки"})
    d = compose("", "web", raw)
    assert "«" not in d.goal and d.goal.startswith("Разработать веб-сайт для решения проблемы: ученики забывают")
    assert d.relevance[0].startswith("Ученики забывают")
    assert render_html(d)[0].startswith("📄 <b>Проект без названия</b>")


def test_formats_and_partial():
    for key in FORMATS:
        assert 7 <= len(compose("П", key, EXAMPLE).tasks) <= 10, key
        assert set(template_suggestions(FORMATS[key])) <= {"research", "stack", "data", "timeline"}
    assert get_format("tgbot").key == "bot"
    partial = {"idea": EXAMPLE["idea"]}
    assert sum("не заполнен" in q for q in compose("П", "web", partial).questions) == TOTAL_STEPS - 1
    assert progress(partial) == 1


def test_override_and_join():
    raw = dict(EXAMPLE, stack={"text": STEPS[6].example, "source": "suggested"})
    d = compose("Дедлайн", "bot", raw, {"tasks": ["Изучить HTML", "Сделать сайт"]})
    assert d.tasks == ["Изучить HTML", "Сделать сайт"] and any("🤖" in n for n in d.notes)
    assert join_sentences("Ученики забывают", "и получают двойки") == "Ученики забывают. И получают двойки"


# ---------- хранилище ----------

def test_storage():
    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            s = Storage(str(Path(tmp) / "db.sqlite3"))
            await s.init()
            u = await s.ensure_user("tg", 100, "Ольга")
            same = await s.ensure_user("tg", "100", None)
            other = await s.ensure_user("max", 100, "Ольга в MAX")
            assert u["id"] == same["id"] != other["id"], "один человек в двух мессенджерах — разные записи"
            assert same["display_name"] == "Ольга" and not has_contact(u)
            await s.update_user(u["id"], email="t@school.ru", name="Ольга Николаевна")
            assert has_contact(await s.get_user(u["id"]))
            await s.set_session(u["id"], "step", {"pid": 1, "idx": 2})
            assert await s.get_session(u["id"]) == ("step", {"pid": 1, "idx": 2})
            pid = await s.create_project(u["id"], "", "bot", "idea")
            await s.update_title_page(pid, authors=["А", "Б", "В", "Г"], consultant="Иванова М. С.")
            page = (await s.get_project(pid))["title_page"]
            assert page["authors"] == ["А", "Б", "В"] and page["consultant"] == "Иванова М. С."
            await s.update_title_page(pid, consultant=None, done=True)
            assert (await s.get_project(pid))["title_page"] == {"authors": ["А", "Б", "В"], "done": True}
            await s.save_answer(pid, "idea", "текст")
            await s.update_override(pid, tasks=["a"], ai={"goal": "x"})
            await s.update_override(pid, ai=None)
            assert (await s.get_project(pid))["override"] == {"tasks": ["a"]}
            await s.add_feedback(u["id"], "Не нашла, где скачать Word")
            st = await s.stats()
            assert st == {"users": 2, "tg": 1, "max": 1, "with_contact": 1, "projects": 1, "completed": 0,
                          "feedback": 1}
            await s.erase_personal(u["id"])
            user = await s.get_user(u["id"])
            assert not (user["name"] or user["email"]) and (await s.get_project(pid))["title_page"] == {}
            await s.delete_project(pid)
            assert await s.get_project(pid) is None
            s.close()
    asyncio.run(scenario())


def test_storage_roles_sharing_notes_and_migration():
    """Роли, 6-значный код доступа, заметки консультанта и безопасная миграция старой БД."""
    import sqlite3

    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite3"
            # Имитируем старую базу без role, share_code, consultant_note и consultant_projects
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    ext_id TEXT NOT NULL,
                    display_name TEXT,
                    name TEXT,
                    phone TEXT,
                    email TEXT,
                    contact_asked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (platform, ext_id)
                );
                CREATE TABLE projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    format TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    answers TEXT NOT NULL DEFAULT '{}',
                    suggestions TEXT NOT NULL DEFAULT '{}',
                    override TEXT NOT NULL DEFAULT '{}',
                    title_page TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO users (platform, ext_id, display_name) VALUES ('tg', '10', 'Аня');
                INSERT INTO projects (owner_id, title, format, mode) VALUES (1, 'Старый проект', 'bot', 'idea');
                """
            )
            conn.commit()
            conn.close()

            s = Storage(str(db_path))
            await s.init()
            student = await s.find_user("tg", "10")
            assert student and student["role"] is None
            await s.update_user(student["id"], role="student")
            assert (await s.get_user(student["id"]))["role"] == "student"
            try:
                await s.update_user(student["id"], role="admin")
            except ValueError:
                pass
            else:
                raise AssertionError("неизвестная роль должна отклоняться")

            consultant = await s.ensure_user("tg", "20", "Консультант")
            await s.update_user(consultant["id"], role="consultant")

            code1 = await s.ensure_share_code(1)
            assert code1 and len(code1) == 6
            assert any(ch.isalpha() for ch in code1) and any(ch.isdigit() for ch in code1)
            assert await s.ensure_share_code(1) == code1
            found = await s.find_project_by_code(f"{code1[:3].lower()}-{code1[3:]}")
            assert found and found["id"] == 1 and found["title"] == "Старый проект"
            assert await s.find_project_by_code("ZZZZZZ") is None

            await s.link_consultant_project(consultant["id"], 1)
            assert await s.is_consultant_linked(consultant["id"], 1)
            own_pid = await s.create_project(consultant["id"], "Очный проект", "web", "idea")
            c_list = await s.consultant_projects(consultant["id"])
            assert [(p["id"], p["is_shared"]) for p in c_list] == [(1, True), (own_pid, False)]

            await s.update_consultant_note(1, "Уточнить аудиторию до 9 классов")
            assert (await s.get_project(1))["consultant_note"] == "Уточнить аудиторию до 9 классов"

            # Перевыпуск кода отвязывает прежний доступ консультанта
            code2 = await s.ensure_share_code(1, force_new=True)
            assert code2 and code2 != code1
            assert await s.find_project_by_code(code1) is None
            assert not await s.is_consultant_linked(consultant["id"], 1)

            await s.link_consultant_project(consultant["id"], 1)
            await s.unlink_consultant_project(consultant["id"], 1)
            assert not await s.is_consultant_linked(consultant["id"], 1)
            assert await s.get_project(1) is not None, "отвязка не удаляет проект ученика"
            s.close()

    asyncio.run(scenario())


# ---------- Word ----------

def test_export_docx():
    from docx import Document
    d = compose("Дедлайн", "bot", EXAMPLE)
    data = build_docx(draft=d, answers=answers_text(EXAMPLE), sources={"stack": "suggested"},
                      team=["Анна Смирнова", "Борис Петров"], consultant="Иванова Мария Сергеевна",
                      school="ГБОУ Школа № 1234", grade="10 «А»", year=2026)
    text = "\n".join(p.text for p in Document(BytesIO(data)).paragraphs)
    for part in ("«ДЕДЛАЙН»", "Авторы:", "ученики 10 «А» класса", "Анна Смирнова", "Консультант:",
                 "Иванова Мария Сергеевна", "ГБОУ Школа № 1234", "ВВЕДЕНИЕ", "Москва, 2026", "[вариант бота]"):
        assert part in text, part
    assert "Руководитель" not in text
    anon = "\n".join(p.text for p in Document(BytesIO(build_docx(
        draft=compose("", "bot", EXAMPLE), answers={}, sources={}, team=[]))).paragraphs)
    assert "Автор:" in anon and "____" in anon             # имена по желанию — остаются линии


def test_export_docx_gost_structure_and_sanitization():
    import zipfile
    from docx import Document
    from core.export_docx import _parse_alternatives
    d = compose("Дедлайн", "bot", EXAMPLE)
    data = build_docx(draft=d, answers=answers_text(EXAMPLE), sources={"stack": "suggested"},
                      team=["Анна Смирнова"], consultant="Иванова М. С.",
                      school="ГБОУ Школа № 1234", grade="10 «А» класс", year=2026)
    doc = Document(BytesIO(data))
    sec = doc.sections[0]
    # ГОСТ 7.32-2017: А4, левое 30 мм, правое 15 мм, верхнее/нижнее 20 мм, без номера на титульном
    assert round(sec.page_width.cm, 1) == 21.0 and round(sec.page_height.cm, 1) == 29.7
    assert round(sec.left_margin.cm, 1) == 3.0 and round(sec.right_margin.cm, 1) == 1.5
    assert round(sec.top_margin.cm, 1) == 2.0 and round(sec.bottom_margin.cm, 1) == 2.0
    assert sec.different_first_page_header_footer is True
    assert doc.styles["Normal"].font.name == "Times New Roman"
    assert doc.styles["Normal"].paragraph_format.line_spacing == 1.5

    para_texts = [p.text for p in doc.paragraphs]
    all_text = "\n".join(para_texts)
    table_text = "\n".join(cell.text for tbl in doc.tables for row in tbl.rows for cell in row.cells)
    for part in (
        "ПОЯСНИТЕЛЬНАЯ ЗАПИСКА К ПРОЕКТУ",
        "ученик(ца) 10 «А» класса",
        "СОДЕРЖАНИЕ",
        "ВВЕДЕНИЕ",
        "1 АНАЛИЗ ПРЕДМЕТНОЙ ОБЛАСТИ И АНАЛОГОВ",
        "1.1 Описание проблемы и целевой аудитории",
        "1.2 Анализ существующих решений",
        "в таблице 1",
        "1.3 Исследовательская часть",
        "2 ПРОЕКТИРОВАНИЕ И РЕАЛИЗАЦИЯ ПРОДУКТА",
        "2.1 Функциональные требования",
        "2.2 Выбор и обоснование технологий",
        "2.3 Работа с данными и безопасность",
        "2.4 План и сроки реализации",
        "в таблице 2",
        "3 ОЖИДАЕМЫЕ РЕЗУЛЬТАТЫ И ПРОВЕРКА",
        "ЗАКЛЮЧЕНИЕ",
        "СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ",
        "ПРИЛОЖЕНИЕ А",
        "ПРИЛОЖЕНИЕ Б",
        "в таблице Б.1",
        "Таблица 1 — Сравнение существующих решений",
        "Таблица 2 — План-график выполнения задач проекта",
        "Таблица Б.1 — Самопроверка проекта по критериям конференции",
    ):
        assert part in all_text, part
    assert "класс класса" not in all_text

    # «СОДЕРЖАНИЕ» не должно попадать в автооглавление (стиль Normal, не Heading 1)
    toc_p = next(p for p in doc.paragraphs if p.text == "СОДЕРЖАНИЕ")
    assert toc_p.style.name == "Normal"

    # проверка OOXML: нет theme-шрифтов Calibri на docDefaults/Normal/Heading1/2, язык ru-RU, автообновление, поле TOC и PAGE
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(BytesIO(data)) as zf:
        styles_root = ET.fromstring(zf.read("word/styles.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        dd_xml = ET.tostring(styles_root.find("w:docDefaults", ns), encoding="unicode")
        assert "majorHAnsi" not in dd_xml and "minorHAnsi" not in dd_xml and 'val="ru-RU"' in dd_xml
        for sid in ("Normal", "Heading1", "Heading2"):
            st = styles_root.find(f"w:style[@w:styleId='{sid}']", ns)
            st_xml = ET.tostring(st, encoding="unicode")
            assert "majorHAnsi" not in st_xml and "minorHAnsi" not in st_xml, sid
            assert "Times New Roman" in st_xml and 'val="ru-RU"' in st_xml, sid
        footer_xml = zf.read("word/footer1.xml").decode("utf-8")
        assert 'fldCharType="begin"' in footer_xml and 'fldCharType="separate"' in footer_xml and "PAGE" in footer_xml
        settings_xml = zf.read("word/settings.xml").decode("utf-8")
        assert "updateFields" in settings_xml
        doc_xml = zf.read("word/document.xml").decode("utf-8")
        assert 'TOC \\o "1-2"' in doc_xml
        doc_root = ET.fromstring(doc_xml)
        tbl_ws = doc_root.findall(".//w:tblPr/w:tblW", ns)
        assert len(tbl_ws) == 3
        w_type = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}type"
        w_val = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}w"
        assert all(el.attrib.get(w_type) == "dxa" and abs(int(el.attrib.get(w_val, 0)) - 9354) <= 2 for el in tbl_ws)

    # 3 таблицы по ГОСТ шириной 16,5 см (21,0 - 3,0 - 1,5)
    assert len(doc.tables) == 3
    for tbl in doc.tables:
        assert round(sum(c.width.cm for c in tbl.rows[0].cells), 1) == 16.5
    assert "Руководитель" not in (all_text + table_text)
    assert not re.search(r"[\U0001F300-\U0001FAFF]", all_text + table_text), "в документе по ГОСТ не должно быть эмодзи"

    # разбор аналогов не падает на пустых хвостах, скобках и «, но»
    parsed_alt = _parse_alternatives("Дневник — \t; Чат: \t; Блокнот (нет напоминаний); Приложение, но платное")
    assert len(parsed_alt) == 4
    assert parsed_alt[0][1] == "Уточнить ограничения"
    assert parsed_alt[2] == ["Блокнот", "Нет напоминаний", "Уточнить преимущество проекта"]
    assert parsed_alt[3] == ["Приложение", "Платное", "Уточнить преимущество проекта"]

    # грязный ввод и поля из одних эмодзи сохраняют подписи-заглушки
    dirty = build_docx(draft=compose("Проект 🚀\x00\x0b", "bot", {}), answers={"idea": "Идея\x0c 💡"},
                       sources={}, team=["🚀"], consultant="👤", school="🏫")
    dirty_doc = Document(BytesIO(dirty))
    dirty_text = "\n".join(p.text for p in dirty_doc.paragraphs)
    assert len(dirty_doc.tables) == 3 and "«ПРОЕКТ»" in dirty_text
    assert "Образовательная организация" in dirty_text and "____" in dirty_text


def test_export_docx_regressions():
    from docx import Document
    from core.composer import Draft
    from core.export_docx import _clean_doc_text, _lower_first, _plural_works_acc, _split_list_items

    # 1. Согласованность всех пунктов СОДЕРЖАНИЯ с заголовками документа и столбца 3 в Таблице 2
    d = compose("Дедлайн", "bot", EXAMPLE)
    doc = Document(BytesIO(build_docx(draft=d, answers=answers_text(EXAMPLE), sources={}, team=["Анна Смирнова"])))
    para_texts = [p.text for p in doc.paragraphs]
    all_text = "\n".join(para_texts)
    app_a_title = "Чек-лист по проекту"
    app_b_title = "Карта готовности по критериям «Инженеров будущего»"
    assert f"ПРИЛОЖЕНИЕ А. {app_a_title}" in para_texts
    assert f"ПРИЛОЖЕНИЕ Б. {app_b_title}" in para_texts
    assert "Карта готовности по критериям защиты" not in all_text
    assert "подготовлены командой самостоятельно" in all_text
    assert "вариантов бота — 0" not in all_text
    idx_a = para_texts.index("ПРИЛОЖЕНИЕ А")
    idx_b = para_texts.index("ПРИЛОЖЕНИЕ Б")
    assert para_texts[idx_a + 2] == app_a_title
    assert para_texts[idx_b + 2] == app_b_title
    # Сверяем каждое оглавление (до Примечания) с реальными Heading 1 / Heading 2 в теле
    idx_toc = para_texts.index("СОДЕРЖАНИЕ")
    idx_note = next(i for i, t in enumerate(para_texts) if t.startswith("Примечание:"))
    toc_lines = para_texts[idx_toc + 1:idx_note]
    body_headings = [p.text for p in doc.paragraphs if p.style.name in ("Heading 1", "Heading 2")]
    assert len(toc_lines) == len(body_headings) == 15
    for toc_line, heading in zip(toc_lines, body_headings):
        assert toc_line == heading or toc_line.startswith(heading + ". "), (toc_line, heading)

    tbl2 = doc.tables[1]
    assert [c.text for c in tbl2.rows[0].cells] == ["№", "Этап / задача проекта", "Планируемый срок", "Статус"]
    for row in tbl2.rows[1:]:
        assert row.cells[2].text == "Указать срок", row.cells[2].text
    assert "Указать этап" not in "\n".join(c.text for row in tbl2.rows for c in row.cells)

    # 2. Эмодзи, keycap-цифры, смешанные маркеры, NBSP/ZWSP/CRLF, запятые и сохранение кода/чисел
    assert _split_list_items(
        "🚀 Добавить задание; ✅; 1. 🔥 Получить напоминание; - 🎯 API-выгрузка; ⭐ Показать отчёт"
    ) == ["Добавить задание", "Получить напоминание", "API-выгрузка", "Показать отчёт"]
    assert _split_list_items(
        "1️⃣ Добавить задание; 2️⃣ Получить напоминание; #️⃣ Тег; *️⃣ Пункт"
    ) == ["Добавить задание", "Получить напоминание", "Тег", "Пункт"]
    assert _split_list_items(
        "• — 🚀 Задача 1; 1. - 🔥 Задача 2; ▶️ Запустить тест; ↩️ Вернуть назад; ℹ️ Справка; ⌚ Таймер"
    ) == ["Задача 1", "Задача 2", "Запустить тест", "Вернуть назад", "Справка", "Таймер"]
    assert _split_list_items("▪ Пункт 1,\n● Пункт 2,\n○ Пункт 3?; 3.5 ГГц; -5 градусов") == [
        "Пункт 1", "Пункт 2", "Пункт 3", "3.5 ГГц", "-5 градусов"
    ]
    assert _clean_doc_text("Привет 🚀\u00a0мир") == "Привет мир"
    assert _clean_doc_text("Строка 1 \r\n Строка 2") == "Строка 1\nСтрока 2"
    assert _lower_first(_clean_doc_text("\u200bРазработать бота")) == "разработать бота"
    assert _lower_first(_clean_doc_text("\ufeffC++ анализатор")) == "C++ анализатор"
    assert _lower_first(_clean_doc_text("🔥 C#-модуль")) == "C#-модуль"
    assert _clean_doc_text("Вызов main() и кнопка → © 2026 и ©️ 2026") == "Вызов main() и кнопка → © 2026 и 2026"

    emoji_draft = Draft(
        title="🚀 Дедлайн",
        format_label="🤖 Чат-бот",
        relevance=["🔥 Ученики забывают задания."],
        goal="🚀 Разработать чат-бота для школы",
        tasks=["🎯 Собрать требования.", "🔥 Разработать прототип."],
        result="🎯 Работающий бот для 15 учеников",
        timeline="⏱ 3 месяца",
        keywords=["🤖 чат-бот", "🚀"],
    )
    emoji_answers = {
        "idea": "💡 Умный бот-напоминалка",
        "solution": "1️⃣ Добавить задание; ✅; • — 🔥 Получить напоминание; - 🎯 API-выгрузка",
    }
    edoc = Document(BytesIO(build_docx(draft=emoji_draft, answers=emoji_answers, sources={}, team=[])))
    eparas = [p.text for p in edoc.paragraphs]
    assert "Цель проекта: разработать чат-бота для школы." in eparas
    assert "В рамках проекта поставлена цель: разработать чат-бота для школы." in eparas
    assert "— добавить задание;" in eparas
    assert "— получить напоминание;" in eparas
    assert "— API-выгрузка." in eparas
    assert "Идея проекта: Умный бот-напоминалка" in eparas
    assert "Ожидаемый результат: Работающий бот для 15 учеников." in eparas
    assert "1. Собрать требования." in eparas
    assert "Ключевые слова: чат-бот." in eparas
    for text in eparas:
        cleaned = text.replace("  [вариант бота]", "")
        assert "  " not in cleaned, f"двойной пробел в абзаце: {text!r}"
        assert text not in ("— ;", "— ."), text

    # Сквозная связка compose() -> build_docx() с эмодзи в ответах и названии
    raw_emoji = {
        "idea": {"text": "💡 Бот-напоминалка", "source": "student"},
        "problem": {"text": "🔥 Ученики забывают о домашке", "source": "student"},
        "audience": {"text": "👨‍🎓 Ученики 8–11 классов нашей школы", "source": "student"},
        "alternatives": {"text": "📓 Дневник — неудобно; 💬 Чат — теряется", "source": "student"},
        "solution": {"text": "1️⃣ Добавить задание; ✅; • — 🚀 Показать отчёт", "source": "student"},
        "research": {"text": "📚 Как устроены боты", "source": "student"},
        "stack": {"text": "🐍 Python — простой", "source": "suggested"},
        "data": {"text": "🔒 Только номер чата", "source": "student"},
        "timeline": {"text": "⏱ 3 месяца", "source": "student"},
        "result": {"text": "🎯 Бот для 15 учеников", "source": "student"},
    }
    e2doc = Document(BytesIO(build_docx(
        draft=compose("🚀 Дедлайн", "bot", raw_emoji),
        answers=answers_text(raw_emoji),
        sources={k: v["source"] for k, v in raw_emoji.items()},
        team=["🚀 Анна"],
    )))
    e2paras = [p.text for p in e2doc.paragraphs]
    assert "Цель проекта: разработать чат-бота «Дедлайн» для решения проблемы: ученики забывают о домашке." in e2paras
    assert "1. Изучить тему проекта: как устроены боты." in e2paras
    assert "2. Сравнить, как проблему решают сейчас (дневник, чат), и выявить недостатки этих способов." in e2paras
    assert "— добавить задание;" in e2paras and "— показать отчёт." in e2paras
    assert not any("« " in t or "( " in t or "; ;" in t for t in e2paras), e2paras

    # Аббревиатура после эмодзи сохраняет заглавные; пустые/эмодзи-ответы не получают [вариант бота] даже в Приложении А
    acr_draft = Draft(title="П", format_label="Сайт", relevance=[], goal="🔥 API-сервис для школы",
                      tasks=[], result="", timeline="", keywords=[])
    acr_paras = [p.text for p in Document(BytesIO(build_docx(draft=acr_draft, answers={}, sources={}, team=[]))).paragraphs]
    assert "Цель проекта: API-сервис для школы." in acr_paras

    only_emoji_draft = Draft(title="🚀", format_label="🤖", relevance=[], goal="🚀.", tasks=["🔥."],
                             result="🎯", timeline="⏱", keywords=["⭐", ";"])
    oe_doc = Document(BytesIO(build_docx(
        draft=only_emoji_draft,
        answers={"solution": "🚀; ✅", "stack": "🐍 — ", "idea": "💡."},
        sources={"solution": "suggested", "stack": "suggested", "idea": "suggested"},
        team=[],
    )))
    oe_paras = [p.text for p in oe_doc.paragraphs]
    assert "Цель проекта: —" in oe_paras
    assert not any("[вариант бота]" in t for t in oe_paras), [t for t in oe_paras if "[вариант бота]" in t]
    idx_21 = next(i for i, p in enumerate(oe_doc.paragraphs)
                  if p.style.name == "Heading 2" and p.text == "2.1 Функциональные требования")
    assert oe_paras[idx_21 + 1] == "—"

    # Склонение «работа» и честная оговорка для UNCERTAIN-направлений (VR/игры/умный дом) в разделе 1.2
    assert (_plural_works_acc(1), _plural_works_acc(21), _plural_works_acc(23), _plural_works_acc(42),
            _plural_works_acc(11), _plural_works_acc(80)) == ("работу", "работу", "работы", "работы", "работ", "работ")
    vr_doc = Document(BytesIO(build_docx(
        draft=compose("VR-экскурсия по космосу", "other", {}),
        answers={"idea": "VR-экскурсия по космосу"}, sources={}, team=[],
    )))
    assert any("в других секциях сборника" in p.text and "VR и AR" in p.text for p in vr_doc.paragraphs)
    assert not any("включало 1 работу в 2025 году" in p.text for p in vr_doc.paragraphs)
    study_doc = Document(BytesIO(build_docx(
        draft=compose("ЕГЭ по физике", "bot", {}),
        answers={"idea": "Подготовка к ЕГЭ по физике"}, sources={}, team=[],
    )))
    assert any("в 2025 году" in p.text and "Учёба и экзамены" in p.text for p in study_doc.paragraphs)

    # 3. Приложение А: компактный интервал чек-листа на пустом проекте во всех 7 форматах
    for fmt_key in FORMATS:
        empty_doc = Document(BytesIO(build_docx(draft=compose("", fmt_key, {}), answers={}, sources={}, team=[])))
        in_app_a = False
        checked_n = 0
        for p in empty_doc.paragraphs:
            if p.text == "ПРИЛОЖЕНИЕ А":
                in_app_a = True
                continue
            if p.text == "ПРИЛОЖЕНИЕ Б":
                break
            if in_app_a and p.text not in ("(справочное)", "Чек-лист по проекту"):
                assert p.paragraph_format.line_spacing == 1.15, (fmt_key, p.text, p.paragraph_format.line_spacing)
                assert not p.paragraph_format.space_after or p.paragraph_format.space_after.pt == 0
                checked_n += 1
        assert checked_n == 23, checked_n  # Команда + Название + 10*(вопрос + ответ) + Ключевые слова


# ---------- GigaChat (имитация сервера) ----------

class GigaMock(BaseHTTPRequestHandler):
    log: list[dict] = []
    replies: list[str] = []
    fail: list[int] = []                 # коды ошибок для ближайших запросов к /chat/completions
    token_n = 0

    def _send(self, code: int, payload: dict):
        out = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        GigaMock.log.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if self.path == "/oauth":
            assert self.headers["Authorization"] == "Basic " + base64.b64encode(b"id:secret").decode()
            assert re.fullmatch(r"[0-9a-f-]{36}", self.headers["RqUID"])
            assert parse_qs(body)["scope"] == ["GIGACHAT_API_PERS"]
            GigaMock.token_n += 1
            return self._send(200, {"access_token": f"tok{GigaMock.token_n}",
                                    "expires_at": int((time.time() + 1800) * 1000)})
        if GigaMock.fail:
            return self._send(GigaMock.fail.pop(0), {"message": "error"})
        content = GigaMock.replies.pop(0) if GigaMock.replies else "{}"
        self._send(200, {"choices": [{"message": {"role": "assistant", "content": content}}]})

    def log_message(self, *a):
        pass


def giga_server():
    server = HTTPServer(("127.0.0.1", 0), GigaMock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    GigaMock.log, GigaMock.replies, GigaMock.fail, GigaMock.token_n = [], [], [], 0
    return server, f"http://127.0.0.1:{server.server_port}"


def giga_env(url: str) -> dict:
    return {"GIGACHAT_AUTH_KEY": base64.b64encode(b"id:secret").decode(), "GIGACHAT_BASE_URL": url,
            "GIGACHAT_AUTH_URL": f"{url}/oauth"}


def test_llm_from_env_and_cert():
    assert not LLMClient.from_env({}).enabled
    assert not LLMClient.from_env({"AI_PROVIDER": "off", "GIGACHAT_AUTH_KEY": "x"}).enabled
    llm = LLMClient.from_env({"GIGACHAT_AUTH_KEY": "x"}, base_dir=ROOT)
    assert llm.enabled and llm.backend.model == "GigaChat-2-Pro" and llm.backend.scope == "GIGACHAT_API_PERS"
    assert resolve_ca(None, ROOT).endswith("Russian_Trusted_Root_CA.cer"), "сертификат Минцифры лежит в проекте"
    try:
        LLMClient.from_env({"AI_PROVIDER": "yandex", "GIGACHAT_AUTH_KEY": "x"})
    except ValueError:
        pass
    else:
        raise AssertionError("поддерживается только GigaChat")


def test_gigachat_token_cache_refresh_and_fallback():
    server, url = giga_server()
    try:
        llm = LLMClient.from_env(giga_env(url))
        GigaMock.replies = ['{"questions": ["Сколько учеников с этим сталкиваются?", "Как часто?"]}',
                            '{"questions": ["Кто первым попробует?"]}', '{"questions": ["Ещё вопрос?"]}']
        qs = asyncio.run(llm.leading_questions("Проблема", "?", "ответ", {"idea": "бот"}))
        assert qs == ["Сколько учеников с этим сталкиваются?", "Как часто?"]
        chat = [e for e in GigaMock.log if e["path"] == "/chat/completions"][0]
        assert chat["headers"]["Authorization"] == "Bearer tok1"
        assert json.loads(chat["body"])["model"] == "GigaChat-2-Pro"
        GigaMock.fail = [401]                              # токен отозвали — берём новый
        assert asyncio.run(llm.leading_questions("Проблема", "?", "", {})) == ["Кто первым попробует?"]
        assert GigaMock.log[-1]["headers"]["Authorization"] == "Bearer tok2"
        assert sum(e["path"] == "/oauth" for e in GigaMock.log) == 2
        GigaMock.fail = [402]                              # закончились токены Pro — переходим на GigaChat-2
        assert asyncio.run(llm.leading_questions("Проблема", "?", "", {})) == ["Ещё вопрос?"]
        assert json.loads(GigaMock.log[-1]["body"])["model"] == "GigaChat-2" and llm.label.endswith("(GigaChat-2)")
    finally:
        server.shutdown()


def test_gigachat_scenarios_and_privacy():
    server, url = giga_server()
    try:
        llm = LLMClient.from_env(giga_env(url))
        GigaMock.replies = [
            '```json\n{"ideas": [{"title": "Карта шума района", "problem": "Жители не знают, где тихо"}]}\n```',
            json.dumps({"problem": "Ученики забывают о сроках", "audience": "8–11 классы"}, ensure_ascii=False),
            json.dumps({"relevance": "Абзац 1.\n\nАбзац 2.", "goal": "Разработать бота", "result": "Итог",
                        "tasks": [f"1.{i} Выполнить этап {i}" for i in range(8)], "keywords": ["боты"],
                        "remarks": ["Уточнить аудиторию"]}, ensure_ascii=False),
            '{"goal": "x", "tasks": ["один"]}',
        ]
        ideas = asyncio.run(llm.topic_ideas("🏙 Город", ["Маршруты по Москве"]))
        assert ideas == [{"title": "Карта шума района", "problem": "Жители не знают, где тихо"}]
        s = asyncio.run(llm.suggest_answers("", "🤖 Чат-бот", "напоминания о домашке"))
        assert s == {"problem": "Ученики забывают о сроках", "audience": "8–11 классы"}
        p = asyncio.run(llm.polish("Дедлайн", "Чат-бот", {"idea": "x"}, "черновик"))
        assert p["tasks"][0] == "Выполнить этап 0", "номера вида 1.1 убираются"
        d = compose("Дедлайн", "bot", EXAMPLE, {"ai": p})
        assert d.relevance == ["Абзац 1.", "Абзац 2."] and "Уточнить аудиторию" in d.questions
        assert asyncio.run(llm.polish("Дедлайн", "Чат-бот", {}, "")) is None      # мало задач — отклонено
        system = json.loads(GigaMock.log[-1]["body"])["messages"][0]["content"]
        assert "правильные" in system and "технологии" in system
    finally:
        server.shutdown()
    assert extract_json("мусор") is None
    unreachable = LLMClient(GigaChat("x", base_url="http://127.0.0.1:9", auth_url="http://127.0.0.1:9/o", timeout=2))
    assert asyncio.run(unreachable.ask_json("x")) is None, "без сети бот продолжает без ИИ"


def run_all(module_globals: dict) -> int:
    tests = [(n, f) for n, f in module_globals.items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ok   {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"  FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if run_all(globals()) else 0)
