"""Браузерный тест RF-карты: страница, слои METAR/погода, названия городов (кириллица), оценка точки, маршрут.
Запуск: python tests/browser_rfmap.py (нужен Edge и websockets).
Требует доступ к api.open-meteo.com (реальные данные) и tile.openstreetmap.org (подложка).
Авторизация подставляется только в запросы к своему серверу; любая ошибка JS-консоли
(в том числе CORS по тайлам и отсутствие glyphs) валит тест."""
import asyncio
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import websockets

import cdp_support as cs

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


async def run_rfmap_scenario(target, url, password):
    async with websockets.connect(target, max_size=2**24) as channel:
        cdp = await cs.Cdp(channel, url).start()
        js, until = cdp.js, cdp.until
        cdp.login("dispatcher", password)

        # 1. Открываем RF-карту
        await cdp.open("/rfmap", "document.readyState === 'complete' && !!document.getElementById('rfmap')")

        # 2. Ждём загрузки карты и данных
        await until("typeof S !== 'undefined' && S.map !== null && S.map.loaded?.() === true", 100)
        await until("typeof S !== 'undefined' && S.uas && S.uas.length >= 1", 400)
        print("UAS profiles loaded:", await js("S.uas.length"))

        # 3. Ждём METAR-слой
        await until("typeof S !== 'undefined' && S.metar !== null", 150)   # METAR: до 30 c
        metar_count = await js("(S.map.getSource('metar-src')?._data?.features || []).length")
        print("METAR features on map:", metar_count)
        assert await js("S.map.getSource('metar-src')._data.features.every(f => S.map.getMaxBounds().contains(f.geometry.coordinates))")

        # 4. Ждём погодную сетку с оценками
        await until("typeof S !== 'undefined' && S.weatherGrid && S.weatherGrid.length === 2", 300)  # до 60 c
        await until("typeof S !== 'undefined' && S.weatherGrid && S.weatherGrid.some(g => g.assess !== null)", 300)
        grid = await js("S.weatherGrid.map(g => ({id: g.id, level: g.assess ? g.assess.level : 'null'}))")
        print("Weather grid:", grid[:5], "...")
        levels = [g["level"] for g in grid if g["level"] != "null"]
        assert len(levels) == 2, f"оценено точек: {len(levels)}"

        # 5. Проверяем, что на карте есть данные о зонах
        grid_features = await js(
            "(S.map.getSource('grid-src')?._data?.features || []).length")
        print("Grid features on map:", grid_features)
        assert grid_features == 2

        # 5a. Подложка OSM, глифы и русские названия: слои созданы, подписи реально отрисованы
        layers = await js("S.map.getStyle().layers.map(l => l.id)")
        for layer in ("weather-field", "grid-circles", "grid-labels", "grid-names", "metar-circles", "metar-labels",
                      "point-markers", "point-labels", "route-line"):
            assert layer in layers, f"нет слоя {layer}: {layers}"
        assert await js("S.map.getStyle().glyphs.startsWith(location.origin + '/static/fonts/')")
        await until("S.map.areTilesLoaded() && S.map.isStyleLoaded()", 150)
        await until("S.map.queryRenderedFeatures({layers: ['grid-names']}).length >= 2", 150)
        names = await js("S.map.queryRenderedFeatures({layers: ['grid-names']}).map(f => f.properties.label)")
        print("Rendered city labels:", names)
        assert all(re.search("[А-Яа-яЁё]", n) for n in names), names
        assert "Якутск" in names and "Нижний Бестях" in names, names
        assert await js("S.map.queryRenderedFeatures({layers: ['grid-labels']}).length >= 2")

        # 5b. Переключатели слоёв действительно управляют слоями
        await js("(() => { const c = document.getElementById('lyrCities'); c.checked = false; c.dispatchEvent(new Event('change')); })()")
        assert await js("S.map.getLayoutProperty('grid-names', 'visibility')") == "none"
        await js("(() => { const c = document.getElementById('lyrCities'); c.checked = true; c.dispatchEvent(new Event('change')); })()")
        assert await js("S.map.getLayoutProperty('grid-names', 'visibility')") == "visible"

        await until("S.map.getStyle().sources['weather-field-src'].url?.startsWith('data:image/png') && S.map.isSourceLoaded('weather-field-src')")
        assert await js("el('weatherCoverage').textContent.includes('между узлами')")
        await js("el('lyrWeather').click()")
        assert await js("S.map.getLayoutProperty('weather-field', 'visibility')") == "none"
        await js("el('lyrWeather').click()")
        assert await js("S.map.getLayoutProperty('weather-field', 'visibility')") == "visible"

        assert await js("el('weatherMetric').value === 'temperature' && el('weatherLegend').textContent.includes('°C')")
        assert await js("el('uasSelect').value === 'demo-cargo-15kg' && el('uasSelect').options.length === 2")
        await js("el('weatherMetric').value = 'wind'; el('weatherMetric').dispatchEvent(new Event('change'))")
        assert await js("el('weatherLegend').textContent.includes('м/с')")
        await until("S.map.isSourceLoaded('weather-field-src')")

        # Узкий зимний диапазон различим, одинаковые значения дают один оттенок.
        assert await js("""(async () => {
          const previous = S.weatherNodes;
          el('weatherMetric').value = 'temperature';
          try {
            const pixelsDiffer = async (first, second) => {
              S.weatherNodes = [
                {lng:129.55, lat:62.12, current:{temperature_2m:first}},
                {lng:130.08, lat:61.86, current:{temperature_2m:second}}
              ];
              const idle = new Promise(resolve => S.map.once('idle', resolve));
              renderWeatherField();
              await idle;
              const img = new Image();
              img.src = S.map.getStyle().sources['weather-field-src'].url;
              await img.decode();
              const ctx = document.createElement('canvas').getContext('2d');
              ctx.drawImage(img, 0, 0);
              return ctx.getImageData(0,0,1,1).data.toString() !==
                ctx.getImageData(img.width-1,img.height-1,1,1).data.toString();
            };
            return await pixelsDiffer(-30,-29) && !(await pixelsDiffer(-30,-30));
          } finally {
            S.weatherNodes = previous;
            renderWeatherField();
          }
        })()""")

        # 6. Проверяем попап: отправляем событие клика на точку сетки (Москва)
        popup = await js("""(async () => {
          const f = S.map.getSource('grid-src')._data.features.find(x => x.properties.id === 'yakutsk');
          if (!f) return 'no-yakutsk';
          S.map.fire('click', {lngLat: {lng: f.geometry.coordinates[0], lat: f.geometry.coordinates[1]}, point: {x: 100, y: 100}, features: [f]});
          await new Promise(r => setTimeout(r, 200));
          return document.querySelector('.maplibregl-popup') ? 'popup-shown' : 'no-popup';
        })()""")
        print("Popup on grid click:", popup)

        # 7. Оценка точки А — напрямую через assessPoint (имитация клика)
        assess_result = await js("""(async () => {
          S.ptA = [129.73, 62.03]; S.ptB = null; S.clickPhase = 1;
          document.getElementById('ptA').textContent = '62.030, 129.730';
          await assessPoint(62.03, 129.73, 'A');
          for (let i = 0; i < 5; i++) {
            const el = document.getElementById('pointResult');
            const t = el.textContent; const h = el.innerHTML;
            if (h.includes('card-result') && h.includes('level-')) return 'A-assessed: ' + t.slice(0, 120);
            await new Promise(r => setTimeout(r, 500));
          }
          return 'no-assess: ' + document.getElementById('pointResult').textContent.slice(0, 200);
        })()""")
        print("Point A assessment:", assess_result)
        assert "A-assessed" in str(assess_result), assess_result

        # 8. Точка Б + расчёт маршрута
        route_result = await js("""(async () => {
          S.ptB = [129.91, 61.96]; S.clickPhase = 0;
          document.getElementById('ptB').textContent = '61.960, 129.910';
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
        print("Route calculation:", route_result)
        assert "route-computed" in str(route_result), route_result

        # 9. Маркеры точек и линия маршрута попали в источники карты
        assert await js("S.map.getSource('point-src')._data.features.length") == 2
        assert await js("S.map.getSource('route-src')._data.features.length") == 1

        # Смена профиля пересчитывает уже выбранную точку и готовый маршрут.
        await js("el('payloadKg').value = '20'; el('payloadKg').dispatchEvent(new Event('change'))")
        await until("el('pointResult').textContent.includes('превышает предел 15 кг')")
        await until("el('routeResult').textContent.includes('превышает предел 15 кг')")
        expected_errors = cdp.take_problems()
        assert all("422" in problem and "/api/rf/route-energy" in problem for problem in expected_errors), expected_errors
        await js("el('uasSelect').value = 'demo-cargo-40kg'; el('uasSelect').dispatchEvent(new Event('change'))")
        assert await js("el('uasTemperature').textContent.includes('−45')")
        await until("el('pointResult').textContent.includes('до 40 кг')")
        await until("el('routeResult').textContent.includes('до 40 кг')")
        await until("S.weatherGrid.every(node => !node.assess.hard_blocks.some(reason => reason.includes('предел 15 кг')))")
        await until("S.map.isSourceLoaded('weather-field-src')")

        # 10. За весь сценарий в консоли нет ошибок (CORS, glyphs, исключения, неудачные загрузки)
        cdp.assert_clean("rfmap")
        print("RF-MAP: page, METAR, weather grid, zones, Russian labels, point assess, route energy, clean console — VERIFIED")


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        db = str(Path(directory) / "demo.db")
        password = secrets.token_hex(12)
        http_port, debug = cs.free_port(), cs.free_port()
        url = f"http://127.0.0.1:{http_port}"
        env = dict(os.environ, BAS_DB=db, BAS_DISPATCHER_PASSWORD=password,
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(http_port)],
            env=env, cwd=cs.ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            cs.wait_for_server(url + "/")
            browser = subprocess.Popen(
                [str(cs.EDGE), "--headless", "--no-first-run", "--no-proxy-server", "--window-size=1500,950",
                 f"--user-data-dir={directory}/profile",
                 f"--remote-debugging-port={debug}", "about:blank"],
                stderr=subprocess.DEVNULL)
            try:
                ws = cs.page_websocket(debug)
                asyncio.run(asyncio.wait_for(run_rfmap_scenario(ws, url, password), timeout=240))
            finally:
                browser.terminate(); browser.wait(timeout=10)
        finally:
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__":
    main()
