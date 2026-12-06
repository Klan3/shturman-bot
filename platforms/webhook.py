"""Мини-сервер для вебхуков Telegram и MAX на asyncio (без сторонних библиотек).

Перед ним ставится nginx с HTTPS на домене Политеха; сервер слушает локальный порт.
Маршруты: POST /tg/webhook, POST /max/webhook, GET /health.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

Handler = Callable[[dict, dict], Awaitable[bool]]      # (тело, заголовки) → принято ли
MAX_BODY = 1_000_000


class WebhookServer:
    def __init__(self, host: str = "0.0.0.0", port: int = 8080):
        self.host, self.port = host, port
        self.routes: dict[str, Handler] = {}
        self.server: asyncio.base_events.Server | None = None

    def route(self, path: str, handler: Handler) -> None:
        self.routes[path] = handler

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, self.host, self.port)
        sock = self.server.sockets[0].getsockname()
        self.port = sock[1]
        log.info("вебхуки слушают %s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, body = 400, {"ok": False}
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            length = int(headers.get("content-length") or 0)
            if length > MAX_BODY:
                raise ValueError("слишком большой запрос")
            raw = await asyncio.wait_for(reader.readexactly(length), timeout=10) if length else b""
            path = path.split("?", 1)[0]
            if method == "GET" and path.endswith("/health"):
                status, body = 200, {"ok": True}
            elif method == "POST" and path in self.routes:
                accepted = await self.routes[path](json.loads(raw.decode("utf-8") or "{}"), headers)
                status, body = (200, {"ok": True}) if accepted else (403, {"ok": False})
            else:
                status, body = 404, {"ok": False}
        except Exception as exc:                            # noqa: BLE001
            log.info("вебхук: плохой запрос: %s", exc)
        payload = json.dumps(body).encode()
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found"}[status]
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
        try:
            await writer.drain()
        finally:
            writer.close()
