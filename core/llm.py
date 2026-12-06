"""ИИ-помощник на GigaChat (Сбер).

Бот работает и без ИИ — на правилах из checks.py. С GigaChat появляются:
  * идеи тем по выбранному направлению (режим «Нужна тема»);
  * варианты ответов на шаги 2–10 по теме;
  * наводящие вопросы под конкретный проект — по кнопке «🧭», только по желанию;
  * редактура итогового текста по кнопке «✨ Улучшить текст».

Настройки (переменные окружения или файл .env):
    GIGACHAT_AUTH_KEY   «Ключ авторизации» из личного кабинета developers.sber.ru
    GIGACHAT_SCOPE      GIGACHAT_API_PERS (физлица, по умолчанию) | GIGACHAT_API_B2B | GIGACHAT_API_CORP
    GIGACHAT_MODEL      GigaChat-2-Pro (по умолчанию); если модель недоступна или закончились токены,
                        бот сам переходит на GIGACHAT_FALLBACK_MODEL (GigaChat-2)
    GIGACHAT_CA_BUNDLE  корневой сертификат НУЦ Минцифры (по умолчанию Russian_Trusted_Root_CA.cer рядом
                        с run.py; скачать: https://www.gosuslugi.ru/crt) — без него не пройдёт проверка TLS
    GIGACHAT_BASE_URL   https://api.giga.chat/v1
    GIGACHAT_AUTH_URL   https://ngw.devices.sberbank.ru:9443/api/v2/oauth
    AI_PROVIDER=off     выключить ИИ, даже если ключ задан

В GigaChat уходят только название проекта и ответы по шагам — без имён, телефонов,
почты и id в мессенджере.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Mapping

from .steps import STEP_BY_KEY, STEP_KEYS

log = logging.getLogger(__name__)

DEFAULT_CA = "Russian_Trusted_Root_CA.cer"

SYSTEM = (
    "Ты помогаешь консультанту и школьникам 8–11 классов придумать и описать IT-проект: проблему, аудиторию, "
    "цель, задачи и результат. Пиши по-русски, коротко и просто, на «вы». Не выдумывай статистику, исследования "
    "и источники. Масштаб — по силам школьникам за 1–6 месяцев. Не оценивай ответы как правильные или "
    "неправильные: предлагай варианты и вопросы для обсуждения. Не называй технологии и языки программирования "
    "в названиях тем. Отвечай строго одним JSON-объектом без пояснений."
)


class LLMError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


def extract_json(text: str) -> dict | None:
    """JSON из ответа модели: убирает ```json-ограждения и текст вокруг."""
    if not text:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def ssl_context(extra_ca: str | None) -> ssl.SSLContext:
    """Системные сертификаты плюс, если задан, корневой сертификат НУЦ Минцифры."""
    ctx = ssl.create_default_context()
    if extra_ca:
        ctx.load_verify_locations(cafile=extra_ca)
    return ctx


def resolve_ca(value: str | None, base_dir: str | Path | None = None) -> str | None:
    """Путь к сертификату: как задан, относительно папки проекта или файл по умолчанию."""
    candidates = [value] if value else [DEFAULT_CA]
    for name in candidates:
        for base in (Path.cwd(), Path(base_dir) if base_dir else None):
            if base is None:
                continue
            p = Path(name) if Path(name).is_absolute() else base / name
            if p.is_file():
                return str(p)
    if value:
        raise FileNotFoundError(f"Не найден сертификат {value}")
    return None


def _post(url: str, *, headers: dict, data: bytes, timeout: float, ctx: ssl.SSLContext | None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise LLMError(exc.code, exc.read().decode("utf-8", "replace")) from exc


class GigaChat:
    """GigaChat API: OAuth-токен (живёт 30 минут, кешируется) и /chat/completions."""

    name = "GigaChat"

    def __init__(self, auth_key: str, *, scope: str = "GIGACHAT_API_PERS", model: str = "GigaChat-2-Pro",
                 fallback_model: str | None = "GigaChat-2", base_url: str = "https://api.giga.chat/v1",
                 auth_url: str = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                 ca_bundle: str | None = None, timeout: float = 60.0):
        self.auth_key = auth_key.strip().removeprefix("Basic ").strip()
        self.scope = scope
        self.model = model
        self.fallback_model = fallback_model if fallback_model != model else None
        self.base_url = base_url.rstrip("/")
        self.auth_url = auth_url
        self.timeout = timeout
        self.ctx = ssl_context(ca_bundle) if (base_url + auth_url).count("https://") else None
        self._token: str | None = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def _get_token(self, force: bool = False) -> str:
        with self._lock:
            if self._token and not force and time.time() < self._expires - 60:
                return self._token
            data = _post(self.auth_url, data=urllib.parse.urlencode({"scope": self.scope}).encode(),
                         headers={"Authorization": f"Basic {self.auth_key}", "RqUID": str(uuid.uuid4()),
                                  "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                         timeout=self.timeout, ctx=self.ctx)
            self._token = data["access_token"]
            expires = float(data.get("expires_at") or 0)
            if expires > 1e12:                       # GigaChat отдаёт миллисекунды
                expires /= 1000
            self._expires = expires or time.time() + 25 * 60
            return self._token

    def complete(self, messages: list[dict], *, temperature: float = 0.3, max_tokens: int = 1500) -> str:
        refreshed = False
        while True:
            body = json.dumps({"model": self.model, "messages": messages, "temperature": temperature,
                               "max_tokens": max_tokens}).encode()
            token = self._get_token(force=refreshed)
            try:
                data = _post(f"{self.base_url}/chat/completions", data=body, timeout=self.timeout, ctx=self.ctx,
                             headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                      "Accept": "application/json"})
                return data["choices"][0]["message"]["content"]
            except LLMError as exc:
                if exc.status == 401 and not refreshed:
                    refreshed = True                 # токен отозвали раньше срока — берём новый
                    continue
                if exc.status in (402, 404) and self.fallback_model:
                    log.warning("GigaChat: модель %s недоступна (%s), перехожу на %s",
                                self.model, exc.status, self.fallback_model)
                    self.model, self.fallback_model = self.fallback_model, None
                    continue
                raise


class LLMClient:
    """Сценарии ИИ поверх GigaChat. Любая ошибка — None, и бот продолжает без ИИ."""

    def __init__(self, backend: GigaChat | None = None, temperature: float = 0.3):
        self.backend = backend
        self.temperature = temperature

    @classmethod
    def from_env(cls, env: Mapping[str, str | None], base_dir: str | Path | None = None) -> "LLMClient":
        def get(name: str, default: str | None = None) -> str | None:
            value = env.get(name)
            return value.strip() if isinstance(value, str) and value.strip() else default

        provider = (get("AI_PROVIDER") or "gigachat").lower()
        key = get("GIGACHAT_AUTH_KEY")
        if provider in {"off", "none", "0", "no"} or not key:
            return cls(None)
        if provider != "gigachat":
            raise ValueError(f"AI_PROVIDER={provider}: поддерживается gigachat или off")
        backend = GigaChat(
            key, scope=get("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            model=get("GIGACHAT_MODEL", "GigaChat-2-Pro"),
            fallback_model=get("GIGACHAT_FALLBACK_MODEL", "GigaChat-2"),
            base_url=get("GIGACHAT_BASE_URL", "https://api.giga.chat/v1"),
            auth_url=get("GIGACHAT_AUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"),
            ca_bundle=resolve_ca(get("GIGACHAT_CA_BUNDLE"), base_dir),
        )
        return cls(backend)

    @property
    def enabled(self) -> bool:
        return self.backend is not None

    @property
    def label(self) -> str:
        return f"{self.backend.name} ({self.backend.model})" if self.backend else "выключен"

    async def ask_json(self, prompt: str, max_tokens: int = 1500) -> dict | None:
        if not self.backend:
            return None
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
        try:
            content = await asyncio.to_thread(self.backend.complete, messages, temperature=self.temperature,
                                              max_tokens=max_tokens)
        except Exception as exc:                      # сеть, TLS, лимиты — бот продолжит без ИИ
            log.warning("GigaChat недоступен: %s", exc)
            return None
        data = extract_json(content)
        if data is None:
            log.warning("GigaChat ответил не JSON: %.200s", content)
        return data

    # ---------- сценарии ----------

    async def topic_ideas(self, theme_title: str, examples: list[str], interest: str = "") -> list[dict] | None:
        """3 идеи темы в направлении: [{"title": ..., "problem": ...}]."""
        ex = "\n".join(f"- {e}" for e in examples[:6])
        prompt = (
            f"Направление: {theme_title}.\nТак называли работы прошлых лет:\n{ex}\n"
            + (f"Интересы команды: {interest}\n" if interest else "")
            + "\nПредложи 3 новые идеи школьного IT-проекта в этом направлении, не повторяя примеры. Верни JSON: "
            '{"ideas": [{"title": "название до 60 символов, без названий технологий", '
            '"problem": "какую проблему решает, одно предложение"}]}'
        )
        data = await self.ask_json(prompt, max_tokens=700)
        ideas = data.get("ideas") if data else None
        if not isinstance(ideas, list):
            return None
        out = []
        for item in ideas[:3]:
            if isinstance(item, dict) and str(item.get("title", "")).strip():
                out.append({"title": str(item["title"]).strip()[:80],
                            "problem": str(item.get("problem", "")).strip()[:250]})
        return out or None

    async def suggest_answers(self, title: str, fmt_label: str, idea: str) -> dict[str, str] | None:
        """Режим «Нужна тема»: варианты ответов на шаги 2–10."""
        keys = [k for k in STEP_KEYS if k != "idea"]
        spec = "\n".join(f'- "{k}": {STEP_BY_KEY[k].question}' for k in keys)
        prompt = (
            f"Название проекта: {title or 'пока без названия'}\nЧто получится: {fmt_label}\nТема: {idea}\n\n"
            f"Предложи варианты ответов на вопросы. Верни JSON с ключами:\n{spec}\n\n"
            "Каждый ответ — 1–2 простых предложения от лица команды («мы»). В «alternatives» называй общеизвестные "
            "способы (чат класса, бумажный блокнот), если не уверен в конкретном сервисе. В «result» добавь число, "
            "по которому можно проверить результат. В «timeline» выбери 1, 3 или 6 месяцев и скажи, что войдёт "
            "в первую версию."
        )
        data = await self.ask_json(prompt, max_tokens=2000)
        if not data:
            return None
        out = {k: str(data[k]).strip()[:600] for k in keys if isinstance(data.get(k), str) and data[k].strip()}
        return out or None

    async def leading_questions(self, step_title: str, question: str, answer: str,
                                context: dict[str, str]) -> list[str] | None:
        """2–3 наводящих вопроса под конкретный проект (по кнопке, по желанию)."""
        ctx = "\n".join(f"{STEP_BY_KEY[k].title}: {v[:300]}" for k, v in context.items() if k in STEP_BY_KEY)
        prompt = (
            f"Ответы команды по проекту:\n{ctx or '—'}\n\nТекущий шаг: {step_title}\nВопрос шага: {question}\n"
            f"Ответ на этот шаг: {answer or 'пока нет'}\n\n"
            'Задай 2–3 коротких наводящих вопроса (до 120 символов каждый), которые помогут команде самой '
            'продумать этот шаг. Не давай готовый ответ и не оценивай. Верни JSON: {"questions": ["...", "..."]}'
        )
        data = await self.ask_json(prompt, max_tokens=400)
        qs = data.get("questions") if data else None
        if not isinstance(qs, list):
            return None
        out = [str(q).strip()[:200] for q in qs if str(q).strip()][:3]
        return out or None

    async def polish(self, title: str, fmt_label: str, answers: dict[str, str], draft_text: str) -> dict | None:
        """Редактура черновика: понятный текст без новых фактов."""
        qa = "\n".join(f"{STEP_BY_KEY[k].title}: {v}" for k, v in answers.items() if k in STEP_BY_KEY)
        prompt = (
            f"Проект «{title or 'без названия'}», что получится: {fmt_label}.\n\nОтветы команды:\n{qa}\n\n"
            f"Черновик:\n{draft_text}\n\n"
            "Отредактируй черновик для раздела «Введение» школьного проекта: короткие простые предложения. Верни JSON:\n"
            '{"relevance": "2 абзаца через пустую строку", "goal": "одно предложение, начинается с глагола", '
            '"tasks": ["6–10 задач"], "result": "1–2 предложения с числом для проверки", '
            '"keywords": ["5–8 ключевых слов без названий технологий"], "remarks": ["до 3 вопросов для обсуждения"]}\n\n'
            "Задачи — шаги работы по ответам команды, каждая начинается с глагола (изучить, сравнить, провести опрос, "
            "спроектировать, разработать, протестировать). Без номеров разделов. Сохраняй смысл ответов и не "
            "добавляй фактов и чисел, которых в них нет."
        )
        data = await self.ask_json(prompt, max_tokens=2500)
        if not data:
            return None
        tasks = data.get("tasks")
        if not (isinstance(data.get("goal"), str) and isinstance(tasks, list) and 5 <= len(tasks) <= 12):
            return None

        def strings(key: str, limit: int) -> list[str]:
            value = data.get(key)
            return [str(x).strip() for x in value if str(x).strip()][:limit] if isinstance(value, list) else []

        return {
            "relevance": str(data.get("relevance", "")).strip(),
            "goal": data["goal"].strip(),
            "tasks": [re.sub(r"^\s*\d+(\.\d+)*[.)]?\s*", "", t) for t in strings("tasks", 12)],
            "result": str(data.get("result", "")).strip(),
            "keywords": strings("keywords", 8),
            "remarks": strings("remarks", 3),
        }
