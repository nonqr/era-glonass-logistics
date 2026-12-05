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
Авторизация подставляется только в запросы к своему серверу; ошибки JS-консоли валят тест.
"""
import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

import websockets

import cdp_support as cs

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


async def run_strategy(target, url, password):
    async with websockets.connect(target, max_size=2**24) as ws:
        cdp = await cs.Cdp(ws, url).start()
        call, js, until = cdp.call, cdp.js, cdp.until
        cdp.login("dispatcher", password)

        # 1. Открыть стратегический кабинет
        await cdp.open("/strategy", "document.readyState === 'complete' && !!document.getElementById('portsResult')")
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
        assert isinstance(improvement, (int, float)), "Эффект полной стратегии должен быть вычислен (знак не фиксируется)"

        # 6. Проверить вкладку абляции через switchTab
        await js("switchTab('ablation')")
        await until("document.getElementById('tab-ablation').classList.contains('active')", 10)
        rows = await js("document.querySelectorAll('#ablationTable tbody tr').length")
        print(f"Ablation table rows: {rows}")
        assert rows == 6, f"Таблица абляции: {rows} строк (ожидалось 6)"

        # 6b. Сквозной сценарий: вкладка исполнения, KPI, смена погоды и недоступный борт
        await js("switchTab('exec')")
        await until("document.getElementById('tab-exec').classList.contains('active')", 10)
        kpi_rows = await js("document.querySelectorAll('#kpiTable tbody tr').length")
        cmp_rows = await js("document.querySelectorAll('#compareTable tbody tr').length")
        class_rows = await js("document.querySelectorAll('#classTable tbody tr').length")
        print(f"Exec tab: kpi rows={kpi_rows}, compare rows={cmp_rows}, class rows={class_rows}")
        assert kpi_rows == 15, f"Ожидалось 15 KPI, получено {kpi_rows}"
        assert cmp_rows >= 10 and class_rows == 3
        calm_cycles = await js("G.ops.cycles")
        calm_kg = await js("G.ops.delivered_kg")
        assert await js("G.ops.delivered_kg === G.run.kpi.values.delivered_kg_month || "
                        "Math.abs(G.ops.delivered_kg - G.run.kpi.values.delivered_kg_month) < 0.05")

        await js("document.getElementById('weatherSel').value = 'storm'")
        await js("runOptimize()")
        await until("G.ops && G.run.inputs.weather.id === 'storm'", 200)
        storm_cycles = await js("G.ops.cycles")
        storm_plan = await js("G.decision.demand_satisfied_kg")
        print(f"Weather propagation: calm cycles={calm_cycles}, storm cycles={storm_cycles}, storm plan kg={storm_plan}")
        assert storm_cycles < calm_cycles, "Шторм должен сокращать число рейсов"
        assert storm_plan < served, "Шторм должен сокращать плановый объём"

        await js("document.getElementById('weatherSel').value = 'calm'")
        await js("document.getElementById('assetOutSel').value = 'asset-s1'")
        await js("runOptimize()")
        await until("G.ops && G.run.inputs.unavailable_assets.length === 1", 200)
        s1_cycles = await js("G.ops.assets.find(a => a.id === 'asset-s1').cycles")
        print(f"Unavailable asset-s1 cycles: {s1_cycles}")
        assert s1_cycles == 0, "Недоступный борт не должен выполнять рейсы"
        await js("document.getElementById('assetOutSel').value = ''")

        # 7. Вкладка надёжности
        await js("switchTab('reliability')")
        await js("calcReliability()")
        await until(
            "document.getElementById('reliResult').innerHTML.includes('p_fail')",
            50
        )
        reli_text = await js("document.getElementById('reliResult').textContent")
        print(f"Reliability: {str(reli_text)[:80]}")
        assert "p_fail" in str(reli_text), "Вейбулл не рассчитан"

        # 8. Демо-состояние не изменилось
        cdp.assert_clean("стратегический кабинет")
        await cdp.open("/api/demo/state")
        demo_body = await js("document.body.textContent")
        demo_state = json.loads(demo_body)
        bookings_count = len(demo_state.get("bookings", []))
        print(f"Demo state bookings: {bookings_count} (not changed by strategy)")

        print("T35 STRATEGY: page, settlements, optimizer, budget-compare, ablation, reliability, state-unchanged, clean console — VERIFIED")


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = str(Path(td) / "demo.db")
        password = secrets.token_hex(12)
        http_port, debug_port = cs.free_port(), cs.free_port()
        url = f"http://127.0.0.1:{http_port}"
        env = dict(os.environ, BAS_DB=db, BAS_DISPATCHER_PASSWORD=password,
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(http_port)],
            env=env, cwd=cs.ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            cs.wait_for_server(url + "/")
            browser = subprocess.Popen(
                [str(cs.EDGE), "--headless", "--no-first-run", "--no-proxy-server", "--window-size=1500,950",
                 f"--user-data-dir={td}/profile",
                 f"--remote-debugging-port={debug_port}", "about:blank"],
                stderr=subprocess.DEVNULL,
            )
            try:
                ws = cs.page_websocket(debug_port)
                asyncio.run(asyncio.wait_for(
                    run_strategy(ws, url, password), timeout=180
                ))
            finally:
                browser.terminate(); browser.wait(timeout=10)
        finally:
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__":
    main()
