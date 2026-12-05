"""Браузерный тест RF-карты: страница, слои METAR/погода, оценка точки, маршрут.
Запуск: python tests/browser_rfmap.py (нужен Edge и websockets).
Требует доступ к api.open-meteo.com (реальные данные)."""
import asyncio
import base64
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

# Байпас системного прокси для локальных соединений (Edge debug, uvicorn)
import os as _os
for _v in ("NO_PROXY", "no_proxy"):
    _os.environ.setdefault(_v, "127.0.0.1,localhost")

import requests
import websockets

_NO_PROXY = {"http": None, "https": None}
EDGE = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / \
    "Microsoft/Edge/Application/msedge.exe"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_server(url):
    for _ in range(100):
        try:
            return requests.get(url, timeout=1, proxies=_NO_PROXY)
        except requests.ConnectionError:
            time.sleep(.1)
    raise TimeoutError(url)


async def run_rfmap_scenario(target, url, password):
    async with websockets.connect(target, max_size=2**24) as channel:
        sequence = 0

        async def call(method, **params):
            nonlocal sequence
            sequence += 1
            await channel.send(json.dumps(dict(id=sequence, method=method, params=params)))
            while True:
                reply = json.loads(await channel.recv())
                if reply.get("id") == sequence:
                    return reply.get("result", reply)

        async def js(expression):
            result = await call("Runtime.evaluate", expression=expression,
                                returnByValue=True, awaitPromise=True)
            assert "exceptionDetails" not in result, result
            return result.get("result", {}).get("value")

        async def until(expression, attempts=200):
            for _ in range(attempts):
                if await js(expression):
                    return True
                await asyncio.sleep(.2)
            raise AssertionError(expression)

        # Авторизация
        auth = base64.b64encode(f"dispatcher:{password}".encode()).decode()
        await call("Network.enable")
        await call("Network.setExtraHTTPHeaders", headers={"Authorization": "Basic " + auth})

        # 1. Открываем RF-карту
        await call("Page.navigate", url=url + "/rfmap")
        await until("document.readyState === 'complete' && !!document.getElementById('rfmap')")

        # 2. Ждём загрузки карты и данных
        await until("typeof S !== 'undefined' && S.map !== null && S.map.loaded?.() === true", 100)
        await until("typeof S !== 'undefined' && S.uas && S.uas.length >= 1", 400)
        print("UAS profiles loaded:", await js("S.uas.length"))

        # 3. Ждём METAR-слой
        await until("typeof S !== 'undefined' && S.metar !== null", 150)   # METAR: до 30 c
        metar_count = await js("(S.map.getSource('metar-src')?._data?.features || []).length")
        print("METAR features on map:", str(metar_count).encode("ascii","replace").decode())
        assert metar_count >= 5, f"METAR features: {metar_count}"

        # 4. Ждём погодную сетку с оценками
        await until("typeof S !== 'undefined' && S.weatherGrid && S.weatherGrid.length >= 10", 300)  # до 60 c
        await until("typeof S !== 'undefined' && S.weatherGrid && S.weatherGrid.some(g => g.assess !== null)", 300)
        grid = await js("S.weatherGrid.map(g => ({id: g.id, level: g.assess ? g.assess.level : 'null'}))")
        print("Weather grid:", grid[:5], "...")
        levels = [g["level"] for g in grid if g["level"] != "null"]
        assert len(levels) >= 8, f"оценено точек: {len(levels)}"

        # 5. Проверяем, что на карте есть данные о зонах
        grid_features = await js(
            "(S.map.getSource('grid-src')?._data?.features || []).length")
        print("Grid features on map:", str(grid_features).encode("ascii","replace").decode())
        assert grid_features >= 10

        # 6. Проверяем попап: отправляем событие клика на точку сетки (Москва)
        popup = await js("""(async () => {
          const f = S.map.getSource('grid-src')._data.features.find(x => x.properties.id === 'moscow');
          if (!f) return 'no-moscow';
          S.map.fire('click', {lngLat: {lng: f.geometry.coordinates[0], lat: f.geometry.coordinates[1]}, point: {x: 100, y: 100}, features: [f]});
          await new Promise(r => setTimeout(r, 200));
          return document.querySelector('.maplibregl-popup') ? 'popup-shown' : 'no-popup';
        })()""")
        print("Popup on grid click:", str(popup).encode("ascii","replace").decode())

        # 7. Оценка точки А — напрямую через assessPoint (имитация клика)
        assess_result = await js("""(async () => {
          S.ptA = [44.0, 56.3]; S.ptB = null; S.clickPhase = 1;
          document.getElementById('ptA').textContent = '56.300, 44.000';
          await assessPoint(56.3, 44.0, 'A');
          for (let i = 0; i < 5; i++) {
            const el = document.getElementById('pointResult');
            const t = el.textContent; const h = el.innerHTML;
            if (h.includes('card-result') && h.includes('level-')) return 'A-assessed: ' + t.slice(0, 120);
            await new Promise(r => setTimeout(r, 500));
          }
          return 'no-assess: ' + document.getElementById('pointResult').textContent.slice(0, 200);
        })()""")
        print("Point A assessment:", str(assess_result).encode("ascii","replace").decode())
        assert "A-assessed" in str(assess_result), assess_result

        # 8. Точка Б + расчёт маршрута
        route_result = await js("""(async () => {
          S.ptB = [44.1, 56.4]; S.clickPhase = 0;
          document.getElementById('ptB').textContent = '56.400, 44.100';
          updateRouteMarkers();
          document.getElementById('calcRoute').click();
          for (let i = 0; i < 60; i++) {
            const el = document.getElementById('routeResult');
            const h = el.innerHTML; const t = el.textContent;
            if (h.includes('card-result') && t.length > 50) return 'route-computed: ' + t.slice(0, 150);
            await new Promise(r => setTimeout(r, 500));
          }
          return 'no-route: ' + document.getElementById('routeResult').textContent.slice(0, 250);
        })()""")
        print("Route calculation:", str(route_result).encode("ascii","replace").decode())
        assert "route-computed" in str(route_result), route_result

        print("RF-MAP: page, METAR, weather grid, zones, point assess, route energy — VERIFIED")


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        db = str(Path(directory) / "demo.db")
        password = secrets.token_hex(12)
        http_port, debug = free_port(), free_port()
        url = f"http://127.0.0.1:{http_port}"
        env = dict(os.environ, BAS_DB=db, BAS_DISPATCHER_PASSWORD=password,
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(http_port)],
            env=env, cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait_for_server(url + "/")
            browser = subprocess.Popen(
                [str(EDGE), "--headless", "--no-first-run",
                 "--no-proxy-server",
                 f"--user-data-dir={directory}/profile",
                 f"--remote-debugging-port={debug}", "about:blank"],
                stderr=subprocess.DEVNULL)
            try:
                # ждём отладочный порт (без requests — обход прокси)
                for _ in range(60):
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", debug, timeout=2)
                        conn.request("GET", "/json/list")
                        pages = json.loads(conn.getresponse().read())
                        break
                    except Exception:
                        time.sleep(.5)
                ws = next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page")
                asyncio.run(asyncio.wait_for(run_rfmap_scenario(ws, url, password), timeout=240))
            finally:
                browser.terminate(); browser.wait(timeout=10)
        finally:
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__":
    main()
