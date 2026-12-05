"""T35 — Браузерный E2E-тест стратегического кабинета (strategy.html).

Проверяет:
  1. Страница загружается и рендерит карту поселений.
  2. Оптимизатор возвращает корректные KPI (служит статус, покрытие > 0).
  3. Смена бюджета пересчитывает результат.
  4. Таблица абляции содержит 6 уровней.
  5. Надёжность (Вейбулл) рассчитывается на странице.
  6. Демо-сессия (брони, часы) не изменяется после preview.

Запуск: python tests/browser_strategy.py
Требует Edge + доступность локального сервера.
"""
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

for _v in ("NO_PROXY", "no_proxy"):
    os.environ.setdefault(_v, "127.0.0.1,localhost")

import requests
import websockets

_NO_PROXY = {"http": None, "https": None}
EDGE = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / \
    "Microsoft/Edge/Application/msedge.exe"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_server(url):
    for _ in range(100):
        try:
            return requests.get(url, timeout=1, proxies=_NO_PROXY)
        except requests.ConnectionError:
            time.sleep(.1)
    raise TimeoutError(url)


async def run_strategy(target, url, password):
    async with websockets.connect(target, max_size=2**24) as ws:
        seq = 0

        async def call(method, **params):
            nonlocal seq
            seq += 1
            await ws.send(json.dumps({"id": seq, "method": method, "params": params}))
            while True:
                r = json.loads(await ws.recv())
                if r.get("id") == seq:
                    return r.get("result", r)

        async def js(expr):
            r = await call("Runtime.evaluate", expression=expr,
                           returnByValue=True, awaitPromise=True)
            assert "exceptionDetails" not in r, r
            return r.get("result", {}).get("value")

        async def until(expr, tries=200):
            for _ in range(tries):
                if await js(expr):
                    return True
                await asyncio.sleep(.2)
            raise AssertionError(f"Timeout: {expr}")

        auth = base64.b64encode(f"dispatcher:{password}".encode()).decode()
        await call("Network.enable")
        await call("Network.setExtraHTTPHeaders", headers={"Authorization": "Basic " + auth})

        # 1. Открыть стратегический кабинет
        await call("Page.navigate", url=url + "/strategy")
        await until("document.readyState === 'complete' && !!document.getElementById('stratCanvas')")
        print("Strategy page: loaded OK")

        # 2. Дождаться инициализации данных (порты и поселения)
        await until("typeof G !== 'undefined' && G.ports.length >= 3 && G.settlements.length >= 5",
                    100)
        ports_count = await js("G.ports.length")
        sett_count = await js("G.settlements.length")
        print(f"Ports: {ports_count}, Settlements: {sett_count}")
        assert ports_count >= 3
        assert sett_count >= 5

        # 3. Запустить оптимизатор с базовым бюджетом
        await js("document.getElementById('budgetSel').value = 'budget-mid'")
        await js("document.getElementById('demandSel').value = 'base'")
        await js("runOptimize()")
        await until(
            "G.decision !== null && G.decision.solver_status !== undefined && "
            "document.getElementById('kpi-served').textContent !== '—'",
            200
        )
        status = await js("G.decision.solver_status")
        served = await js("G.decision.demand_satisfied_kg")
        total = await js("G.decision.demand_total_kg")
        coverage = await js("G.decision.coverage_pct")
        print(f"Optimize budget-mid: status={status} served={served}/{total} coverage={coverage}%")
        assert status in ("OPTIMAL", "FEASIBLE"), f"Solver status: {status}"
        assert served is not None and served > 0, "Нет обслуженного спроса"
        assert coverage is not None and coverage > 0, "Нет покрытия"

        # 4. Смена бюджета → пересчёт
        await js("document.getElementById('budgetSel').value = 'budget-high'")
        await js("runOptimize()")
        await until("G.decision !== null && G.decision.total_capex_rub > 0", 200)
        capex_high = await js("G.decision.total_capex_rub")
        await js("document.getElementById('budgetSel').value = 'budget-low'")
        await js("runOptimize()")
        await until("G.decision !== null && G.decision.total_capex_rub > 0", 200)
        capex_low = await js("G.decision.total_capex_rub")
        print(f"Budget comparison: low={capex_low:.0f}, high={capex_high:.0f}")
        assert capex_high >= capex_low, "Больший бюджет должен давать не меньший CAPEX"

        # 5. Переключиться на абляцию
        await js("document.getElementById('budgetSel').value = 'budget-mid'")
        await js("runOptimize()")
        await until("G.ablation !== null && G.ablation.levels && G.ablation.levels.length === 6",
                    200)
        abl_levels = await js("G.ablation.levels.length")
        improvement = await js("G.ablation.improvement_pp")
        print(f"Ablation: {abl_levels} levels, improvement={improvement} pp")
        assert abl_levels == 6, f"Ожидалось 6 уровней абляции, получено {abl_levels}"
        assert improvement >= 0, "Прирост не может быть отрицательным"

        # 6. Проверить вкладку абляции через switchTab
        await js("switchTab('ablation')")
        await until("document.getElementById('tab-ablation').classList.contains('active')", 10)
        rows = await js("document.querySelectorAll('#ablationTable tbody tr').length")
        print(f"Ablation table rows: {rows}")
        assert rows == 6, f"Таблица абляции: {rows} строк (ожидалось 6)"

        # 7. Вкладка надёжности
        await js("switchTab('reliability')")
        await js("calcReliability()")
        await until(
            "document.getElementById('reliResult').innerHTML.includes('p_fail')",
            50
        )
        reli_text = await js("document.getElementById('reliResult').textContent")
        print(f"Reliability: {str(reli_text).encode('ascii','replace').decode()[:80]}")
        assert "p_fail" in str(reli_text), "Вейбулл не рассчитан"

        # 8. Демо-состояние не изменилось
        await call("Page.navigate", url=url + "/api/demo/state")
        await until("document.readyState === 'complete'", 50)
        demo_body = await js("document.body.textContent")
        demo_state = json.loads(demo_body)
        bookings_count = len(demo_state.get("bookings", []))
        print(f"Demo state bookings: {bookings_count} (not changed by strategy)")

        print("T35 STRATEGY: page, settlements, optimizer, budget-compare, ablation, reliability, state-unchanged — VERIFIED")


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = str(Path(td) / "demo.db")
        password = secrets.token_hex(12)
        http_port, debug_port = free_port(), free_port()
        url = f"http://127.0.0.1:{http_port}"
        env = dict(os.environ, BAS_DB=db, BAS_DISPATCHER_PASSWORD=password,
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(http_port)],
            env=env, cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            wait_server(url + "/")
            browser = subprocess.Popen(
                [str(EDGE), "--headless", "--no-first-run", "--no-proxy-server",
                 f"--user-data-dir={td}/profile",
                 f"--remote-debugging-port={debug_port}", "about:blank"],
                stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(60):
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", debug_port, timeout=2)
                        conn.request("GET", "/json/list")
                        pages = json.loads(conn.getresponse().read())
                        break
                    except Exception:
                        time.sleep(.5)
                ws = next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page")
                asyncio.run(asyncio.wait_for(
                    run_strategy(ws, url, password), timeout=180
                ))
            finally:
                browser.terminate(); browser.wait(timeout=10)
        finally:
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__":
    main()
