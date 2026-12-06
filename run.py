"""Запуск бота «Штурман» — помощника консультанта в проектной работе. Telegram и MAX, ИИ — GigaChat.

Нужен Python 3.10+ и одна библиотека:  pip install "python-docx>=1.1"

    TELEGRAM_TOKEN=... python run.py                  # Telegram
    MAX_TOKEN=... python run.py                       # MAX
    TELEGRAM_TOKEN=... MAX_TOKEN=... python run.py    # оба сразу, общая база проектов
    + GIGACHAT_AUTH_KEY=...                            # включить GigaChat
    + WEBHOOK_BASE=https://<домен Политеха>           # вебхуки вместо long polling

Настройки можно положить в файл .env рядом с run.py — список в config.py.
Сертификат НУЦ Минцифры (Russian_Trusted_Root_CA.cer) уже лежит рядом: он нужен MAX и GigaChat.
Тесты: python -m tests.test_core, python -m tests.test_dialog, python -m tests.test_platforms.
"""
from __future__ import annotations

import asyncio
import logging

from config import BASE_DIR, Settings, load_settings
from core.llm import LLMClient, resolve_ca
from core.storage import Storage
from engine.dialog import Engine
from platforms.http import ApiError
from platforms.max import MaxBot
from platforms.telegram import TelegramBot
from platforms.webhook import WebhookServer

log = logging.getLogger("shturman")

SHORT_DESCRIPTION = "Инструмент проектной консультации: 603 работы, 7 критериев, Word по ГОСТ 7.32-2017."
DESCRIPTION = ("Совместный помощник для школьников и консультантов «Инженеров будущего». "
               "Сверка идеи по базе 603 прошлых IT-работ, 10 шагов, разбор по 7 критериям, "
               "передача проекта консультанту по коду и готовый Word по ГОСТ 7.32-2017.")


def build(settings: Settings) -> tuple[Engine, list]:
    store = Storage(settings.db_path)
    proxy_url = "http://127.0.0.1:10809 "
    try:
        llm = LLMClient.from_env(settings.ai, base_dir=BASE_DIR)
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(f"Настройки GigaChat: {exc}") from exc
    engine = Engine(store, llm, bot_name=settings.bot_name, city=settings.city, admins=settings.admins)
    bots = []
    if settings.telegram_token:
        bots.append(TelegramBot(settings.telegram_token, engine, api_base=settings.telegram_api_base, proxy=proxy_url))
    if settings.max_token:
        try:
            ca = resolve_ca(settings.max_ca_bundle, BASE_DIR)
        except FileNotFoundError as exc:
            raise SystemExit(f"Настройки MAX: {exc}. Положите Russian_Trusted_Root_CA.cer рядом с run.py.") from exc
        bots.append(MaxBot(settings.max_token, engine, api_base=settings.max_api_base, ca_bundle=ca))
    log.info("%s: %s; ИИ: %s; админы: %s", settings.bot_name, ", ".join(b.platform for b in bots), llm.label,
             sorted(settings.admins) or "—")
    return engine, bots


async def setup_bot(bot, settings: Settings) -> None:
    """Команды и описание бота. Неверный токен — понятная ошибка, сбой сети — только предупреждение."""
    try:
        if isinstance(bot, TelegramBot):
            await bot.setup(settings.bot_name, SHORT_DESCRIPTION, DESCRIPTION)
        else:
            await bot.setup()
    except ApiError as exc:
        if exc.status in (401, 403, 404):
            name = "TELEGRAM_TOKEN" if isinstance(bot, TelegramBot) else "MAX_TOKEN"
            raise SystemExit(f"{bot.platform}: токен не подошёл (HTTP {exc.status}). Проверьте {name}.") from exc
        log.warning("%s: не удалось задать команды и описание: %s", bot.platform, exc)
    except OSError as exc:
        log.warning("%s: нет связи с сервером (%s). Попробую ещё раз при получении сообщений.", bot.platform, exc)


async def main_async(settings: Settings) -> None:
    engine, bots = build(settings)
    await engine.store.init()
    for bot in bots:
        await setup_bot(bot, settings)
    try:
        if settings.webhook_base:
            server = WebhookServer(settings.web_host, settings.web_port)
            base = settings.webhook_base.rstrip("/")
            for bot in bots:
                path = f"/{bot.platform}/webhook"
                server.route(path, lambda body, headers, b=bot: b.on_webhook(body, headers, settings.webhook_secret))
                await bot.set_webhook(base + path, settings.webhook_secret)
            await server.start()
            await asyncio.Event().wait()
        else:
            await asyncio.gather(*(bot.run_polling() for bot in bots))
    finally:
        engine.store.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    try:
        asyncio.run(main_async(settings))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
