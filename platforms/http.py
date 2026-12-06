"""Маленький HTTP-клиент на стандартной библиотеке: JSON и multipart.

Запросы идут в отдельном потоке (asyncio.to_thread), чтобы не блокировать бота.
Сертификат НУЦ Минцифры (нужен для MAX и GigaChat) добавляется к системным.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid


class _Socks5HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, proxy_host: str, proxy_port: int, **kwargs):
        super().__init__(host, **kwargs)
        self._proxy_host = proxy_host
        self._proxy_port = proxy_port

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise OSError("SOCKS5: соединение закрыто прокси")
            buf.extend(chunk)
        return bytes(buf)

    def connect(self) -> None:
        sock = socket.create_connection((self._proxy_host, self._proxy_port), timeout=self.timeout)
        try:
            sock.sendall(b"\x05\x01\x00")
            if self._recv_exact(sock, 2) != b"\x05\x00":
                raise OSError("SOCKS5: прокси отклонил подключение без авторизации")
            host_b = self.host.encode("idna")
            port = self.port or 443
            sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + port.to_bytes(2, "big"))
            head = self._recv_exact(sock, 4)
            if head[1] != 0:
                raise OSError(f"SOCKS5: ошибка подключения через прокси (код {head[1]})")
            atyp = head[3]
            if atyp == 1:
                self._recv_exact(sock, 6)
            elif atyp == 3:
                ln = self._recv_exact(sock, 1)[0]
                self._recv_exact(sock, ln + 2)
            elif atyp == 4:
                self._recv_exact(sock, 18)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


class _Socks5HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy_host: str, proxy_port: int, context: ssl.SSLContext | None = None):
        super().__init__(context=context)
        self._proxy_host = proxy_host
        self._proxy_port = proxy_port

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _Socks5HTTPSConnection(host, self._proxy_host, self._proxy_port, **kw),
            req,
            context=self._context,
        )


class ApiError(Exception):
    def __init__(self, status: int, payload):
        super().__init__(f"HTTP {status}: {str(payload)[:300]}")
        self.status = status
        self.payload = payload


def multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """Тело multipart/form-data. files: {поле: (имя файла, байты, mime)}."""
    boundary = uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode()
    for name, (filename, data, mime) in files.items():
        quoted = urllib.parse.quote(filename)
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{quoted}\"; "
                f"filename*=UTF-8''{quoted}\r\nContent-Type: {mime}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


class Http:
    def __init__(self, base_url: str, headers: dict | None = None, ca_bundle: str | None = None,
                 timeout: float = 40.0, proxy: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.headers = headers or {}
        self.timeout = timeout
        self.ctx = None
        if self.base_url.startswith("https"):
            self.ctx = ssl.create_default_context()
            if ca_bundle:
                self.ctx.load_verify_locations(cafile=ca_bundle)
        self._opener = None
        if proxy:
            parsed = urllib.parse.urlparse(proxy)
            if parsed.scheme.startswith("socks"):
                self._opener = urllib.request.build_opener(
                    _Socks5HTTPSHandler(parsed.hostname or "127.0.0.1", parsed.port or 1080, context=self.ctx)
                )
            else:
                handlers: list[urllib.request.BaseHandler] = [
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                ]
                if self.ctx:
                    handlers.append(urllib.request.HTTPSHandler(context=self.ctx))
                self._opener = urllib.request.build_opener(*handlers)

    def _url(self, path: str, params: dict | None) -> str:
        url = path if path.startswith("http") else f"{self.base_url}/{path.lstrip('/')}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean)
        return url

    def _request(self, method: str, path: str, params: dict | None, body: bytes | None, ctype: str | None,
                 timeout: float | None, headers: dict | None):
        hdrs = {**self.headers, **(headers or {})}
        if ctype:
            hdrs["Content-Type"] = ctype
        req = urllib.request.Request(self._url(path, params), data=body, headers=hdrs, method=method)
        try:
            if self._opener is not None:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    raw = resp.read()
            else:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout, context=self.ctx) as resp:
                    raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                payload = raw.decode("utf-8", "replace")
            raise ApiError(exc.code, payload) from exc
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return {"raw": raw.decode("utf-8", "replace")}

    async def call(self, method: str, path: str, *, params: dict | None = None, json_body=None,
                   fields: dict | None = None, files: dict | None = None, timeout: float | None = None,
                   headers: dict | None = None):
        body = ctype = None
        if files is not None:
            body, ctype = multipart({k: str(v) for k, v in (fields or {}).items()}, files)
        elif json_body is not None:
            body, ctype = json.dumps(json_body, ensure_ascii=False).encode("utf-8"), "application/json"
        return await asyncio.to_thread(self._request, method, path, params, body, ctype, timeout, headers)
