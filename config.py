"""Настройки из переменных окружения или файла .env рядом с run.py.

Мессенджеры (нужен хотя бы один токен):
    TELEGRAM_TOKEN   токен от @BotFather (старое имя BOT_TOKEN тоже работает)
    MAX_TOKEN        токен бота MAX (выдаёт MasterBot в MAX, нужен статус партнёра платформы)
Общее:
    BOT_NAME         название бота (Штурман)
    ADMIN_IDS        кому приходят отзывы и кому доступна /stats: tg:123456,max:987654
    DB_PATH          база SQLite (data/shturman.sqlite3)
    CITY             город на титульном листе (Москва)
GigaChat — см. core/llm.py (GIGACHAT_AUTH_KEY, GIGACHAT_SCOPE, GIGACHAT_MODEL, GIGACHAT_CA_BUNDLE…).
Сертификат НУЦ Минцифры (нужен MAX и GigaChat): файл Russian_Trusted_Root_CA.cer рядом с run.py
    или путь в CA_BUNDLE (MAX_CA_BUNDLE / GIGACHAT_CA_BUNDLE — для каждого отдельно).
Вебхуки (если WEBHOOK_BASE пуст — long polling):
    WEBHOOK_BASE     https://<домен Политеха>; бот примет POST /tg/webhook и /max/webhook
    WEBHOOK_SECRET   секрет для проверки, что запрос пришёл от мессенджера
    WEB_HOST, WEB_PORT  где слушать (0.0.0.0:8080), снаружи — nginx с HTTPS
API (для тестов и прокси): TELEGRAM_API_BASE, MAX_API_BASE.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

AI_KEYS = ("AI_PROVIDER", "GIGACHAT_AUTH_KEY", "GIGACHAT_SCOPE", "GIGACHAT_MODEL", "GIGACHAT_FALLBACK_MODEL",
           "GIGACHAT_BASE_URL", "GIGACHAT_AUTH_URL", "GIGACHAT_CA_BUNDLE")


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def parse_admins(text: str | None) -> frozenset[tuple[str, str]]:
    """«tg:123,max:456,789» → {("tg","123"), ("max","456"), ("tg","789")}; без префикса — Telegram."""
    out = set()
    for item in (text or "").replace(" ", "").split(","):
        if not item:
            continue
        platform, _, ext_id = item.rpartition(":")
        out.add((platform or "tg", ext_id))
    return frozenset(out)


@dataclass(frozen=True)
class Settings:
    telegram_token: str | None = None
    max_token: str | None = None
    bot_name: str = "Штурман"
    admins: frozenset[tuple[str, str]] = frozenset()
    db_path: str = str(BASE_DIR / "data" / "shturman.sqlite3")
    city: str = "Москва"
    ai: dict = field(default_factory=dict)
    ca_bundle: str | None = None
    max_ca_bundle: str | None = None
    telegram_api_base: str = "https://api.telegram.org"
    max_api_base: str = "https://platform-api2.max.ru"
    webhook_base: str | None = None
    webhook_secret: str | None = None
    web_host: str = "0.0.0.0"
    web_port: int = 8080


def load_settings() -> Settings:
    load_dotenv(BASE_DIR / ".env")
    load_dotenv(Path.cwd() / ".env")
    tg = env("TELEGRAM_TOKEN") or env("BOT_TOKEN")
    mx = env("MAX_TOKEN")
    if not tg and not mx:
        raise SystemExit("Нужен хотя бы один токен: TELEGRAM_TOKEN (@BotFather) или MAX_TOKEN (MasterBot в MAX).")
    ca = env("CA_BUNDLE")
    return Settings(
        telegram_token=tg,
        max_token=mx,
        bot_name=env("BOT_NAME", "Штурман")[:64],
        admins=parse_admins(env("ADMIN_IDS")),
        db_path=env("DB_PATH", str(BASE_DIR / "data" / "shturman.sqlite3")),
        city=env("CITY", "Москва"),
        ai={k: env(k) for k in AI_KEYS if env(k)} | ({"GIGACHAT_CA_BUNDLE": ca} if ca and not env("GIGACHAT_CA_BUNDLE") else {}),
        ca_bundle=ca,
        max_ca_bundle=env("MAX_CA_BUNDLE", ca),
        telegram_api_base=env("TELEGRAM_API_BASE", "https://api.telegram.org"),
        max_api_base=env("MAX_API_BASE", "https://platform-api2.max.ru"),
        webhook_base=env("WEBHOOK_BASE"),
        webhook_secret=env("WEBHOOK_SECRET"),
        web_host=env("WEB_HOST", "0.0.0.0"),
        web_port=int(env("WEB_PORT", "8080")),
    )
