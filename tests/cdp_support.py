"""Общая обвязка браузерных тестов: Edge headless + Chrome DevTools Protocol.

Что делает сверх «голого» CDP:
- Авторизация HTTP Basic подставляется ТОЛЬКО в запросы к origin приложения (как в настоящем
  браузере, который не шлёт Authorization на чужие домены). Раньше заголовок добавлялся ко всем
  запросам, включая tile.openstreetmap.org, и preflight CORS отклонял тайлы.
- Собираются ошибки консоли, исключения страницы и неуспешные загрузки ресурсов;
  assert_clean() падает, если они есть. Никаких списков «разрешённого шума».
"""
import asyncio
import base64
import http.client
import json
import os
import socket
import time
from pathlib import Path

for _v in ("NO_PROXY", "no_proxy"):  # локальные соединения идут мимо системного прокси
    os.environ.setdefault(_v, "127.0.0.1,localhost")

import requests
import websockets

NO_PROXY = {"http": None, "https": None}
ROOT = Path(__file__).resolve().parents[1]
EDGE = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / \
    "Microsoft/Edge/Application/msedge.exe"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_server(url):
    for _ in range(100):
        try:
            return requests.get(url, timeout=1, proxies=NO_PROXY)
        except requests.ConnectionError:
            time.sleep(.1)
    raise TimeoutError(url)


def page_websocket(debug_port):
    """WebSocket первой страницы Edge (ждём, пока отладочный порт откроется)."""
    for _ in range(60):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", debug_port, timeout=2)
            conn.request("GET", "/json/list")
            pages = json.loads(conn.getresponse().read())
            return next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page")
        except Exception:
            time.sleep(.5)
    raise TimeoutError("Edge debug port")


class Cdp:
    """Сессия CDP с фоновым чтением событий. Использовать внутри `async with websockets.connect(...)`."""

    def __init__(self, channel, origin):
        self.channel = channel
        self.origin = origin.rstrip("/")
        self.credentials = None
        self.problems = []
        self._sequence = 0
        self._pending = {}
        self._reader = None

    async def start(self):
        self._reader = asyncio.create_task(self._read())
        for domain in ("Network", "Runtime", "Log", "Page"):
            await self.call(domain + ".enable")
        # Перехватываем только запросы к собственному origin — чтобы добавить Authorization.
        # Диалог входа в headless не показывается: вызов «Отмена» эмулируем сами (см. _on_event).
        await self.call("Fetch.enable", handleAuthRequests=True,
                        patterns=[{"urlPattern": self.origin + "/*"}])
        return self

    async def close(self):
        self._reader.cancel()

    # --- авторизация -------------------------------------------------------------------
    def login(self, user, password):
        value = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.credentials = "Basic " + value

    async def login_as(self, user, password):
        """Смена пользователя. Сначала уходим со страницы: её незавершённые запросы
        не должны уйти уже под чужим логином (в реальном браузере это невозможно)."""
        await self.call("Page.navigate", url="about:blank")
        await self.until("location.href === 'about:blank'")
        self.login(user, password)

    def logout(self):
        self.credentials = None

    # --- транспорт ---------------------------------------------------------------------
    async def _read(self):
        async for raw in self.channel:
            message = json.loads(raw)
            if "id" in message:
                future = self._pending.pop(message["id"], None)
                if future and not future.done():
                    future.set_result(message)
            else:
                self._on_event(message)

    def _on_event(self, message):
        method, params = message.get("method"), message.get("params", {})
        if method == "Fetch.requestPaused":
            asyncio.create_task(self._forward(params))
        elif method == "Fetch.authRequired":  # пользователь нажал «Отмена» в окне входа
            asyncio.create_task(self.call("Fetch.continueWithAuth", requestId=params["requestId"],
                                          authChallengeResponse={"response": "CancelAuth"}))
        elif method == "Runtime.exceptionThrown":
            detail = params["exceptionDetails"]
            text = detail.get("exception", {}).get("description") or detail.get("text", "")
            self.problems.append("exception: " + text.splitlines()[0][:300])
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = [str(a.get("value", a.get("description", ""))) for a in params.get("args", [])]
            self.problems.append("console.error: " + " ".join(parts)[:300])
        elif method == "Log.entryAdded" and params["entry"].get("level") == "error":
            entry = params["entry"]
            self.problems.append(f"log: {entry.get('text', '')[:240]} {entry.get('url', '')}".strip())

    async def _forward(self, params):
        headers = dict(params["request"].get("headers", {}))
        if self.credentials:
            headers["Authorization"] = self.credentials
        try:
            await self.call("Fetch.continueRequest", requestId=params["requestId"],
                            headers=[{"name": k, "value": v} for k, v in headers.items()])
        except Exception:  # страница уже ушла дальше — запрос не нужен
            pass

    async def call(self, method, **params):
        self._sequence += 1
        identifier = self._sequence
        future = asyncio.get_running_loop().create_future()
        self._pending[identifier] = future
        await self.channel.send(json.dumps(dict(id=identifier, method=method, params=params)))
        message = await asyncio.wait_for(future, 90)
        return message.get("result", message)

    # --- удобные обёртки ---------------------------------------------------------------
    async def js(self, expression):
        result = await self.call("Runtime.evaluate", expression=expression,
                                 returnByValue=True, awaitPromise=True)
        assert "exceptionDetails" not in result, result
        return result.get("result", {}).get("value")

    async def until(self, expression, attempts=200, delay=.2):
        for _ in range(attempts):
            if await self.js(expression):
                return True
            await asyncio.sleep(delay)
        raise AssertionError(expression)

    async def open(self, path, ready="document.readyState === 'complete'"):
        await self.call("Page.navigate", url=self.origin + path)
        await self.until(f"location.pathname === {json.dumps(path.split('?')[0])} && {ready}")

    async def screenshot(self, path):
        shot = await self.call("Page.captureScreenshot", format="png")
        Path(path).write_bytes(base64.b64decode(shot["data"]))

    # --- ошибки консоли ----------------------------------------------------------------
    def take_problems(self):
        problems, self.problems = self.problems, []
        return problems

    def assert_clean(self, where=""):
        problems = self.take_problems()
        assert not problems, f"Ошибки JS-консоли{' (' + where + ')' if where else ''}:\n  " + "\n  ".join(problems)
