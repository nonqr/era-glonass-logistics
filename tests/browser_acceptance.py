"""Run from project root with python tests/browser_acceptance.py (Edge and websockets)."""
import asyncio
import base64
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import requests
import websockets


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_server(url):
    for _ in range(100):
        try:
            return requests.get(url, timeout=1)
        except requests.ConnectionError:
            time.sleep(.1)
    raise TimeoutError(url)


async def scenario(target, url, users, db, missing):
    async with websockets.connect(target, max_size=2**24) as channel:
        sequence = 0

        async def call(method, **params):
            nonlocal sequence
            sequence += 1
            await channel.send(json.dumps(dict(id=sequence, method=method, params=params)))
            while True:
                reply = json.loads(await channel.recv())
                if reply.get("id") == sequence:
                    return reply["result"]

        async def js(expression):
            result = await call("Runtime.evaluate", expression=expression, returnByValue=True,
                                awaitPromise=True)
            assert "exceptionDetails" not in result, result
            return result["result"].get("value")

        async def until(expression):
            for _ in range(100):
                if await js(expression):
                    return
                await asyncio.sleep(.1)
            raise AssertionError(expression)

        async def visit(user, path):
            value = base64.b64encode(f"{user}:{users[user]}".encode()).decode()
            await call("Network.setExtraHTTPHeaders", headers={"Authorization": "Basic " + value})
            await call("Page.navigate", url=url + path)
            await until("location.pathname === " + json.dumps(path) + " && document.readyState==='complete'")

        await call("Network.enable")
        await visit("dispatcher", "/dispatcher")
        await js("document.querySelector('a[href=\"/arcticrisk/routes\"]').click()")
        await until("location.pathname === '/arcticrisk/routes' && document.readyState === 'complete'")
        await js("document.querySelector('#archive-options summary').click(); document.querySelector('#example').click()")
        await js("document.querySelector('#calculate').click()")
        await until("document.querySelector('#status').textContent === 'Расчёт готов.'")
        assert await js("document.querySelector('#probability').textContent.includes('0,16')")
        assert await js("document.querySelector('#gust').textContent === '4,5 м/с'")
        await visit("SUP-2", "/supplier")
        await until("!!document.querySelector('#order:not([hidden])') && S.clock.length>5")
        await js("""const f=document.querySelector('#order'); f.elements.label.value='Browser cargo';
                 f.elements.mass_g.value=200; f.elements.pickup_site_id.value='UNKNOWN'; f.requestSubmit()""")
        await until("document.querySelector('#feedback').textContent.includes('Неизвестная площадка')")
        assert await js("!f.querySelector('button').disabled")
        loading = await js("""f.elements.mass_g.value=100; f.elements.pickup_site_id.value='P1';
                           f.elements.due.value='09:10'; f.requestSubmit();
                           f.querySelector('button').disabled && document.querySelector('#feedback').textContent==='Сохранение…'""")
        assert loading
        await until("document.querySelector('#supplier').textContent.includes('Browser cargo')")
        own = requests.get(url + "/api/requests", auth=("SUP-2", users["SUP-2"]), timeout=5).json()
        req = next(r for r in own["requests"] if r["label"] == "Browser cargo")
        assert req["mass_g"] == 100 and req["requested_by_utc"].endswith("09:10:00Z")
        rid = json.dumps(req["id"])
        await js(f"document.querySelector('[data-edit=' + CSS.escape({rid}) + ']').click()")
        await until(f"document.querySelector('#order').dataset.edit === {rid}")
        await js("f.elements.mass_g.value=200; f.requestSubmit()")
        await until("document.querySelector('#feedback').textContent.includes('10:00 UTC')")
        revised = requests.get(url + "/api/requests/" + req["id"], auth=("SUP-2", users["SUP-2"]), timeout=5).json()
        assert revised["request"]["mass_g"] == 200
        assert revised["request"]["history"][-1]["previous"]["mass_g"] == 100

        await visit("dispatcher", "/dispatcher")
        await until("!!S.plan && !!S.mapData")
        assert await js(f"S.plan.baseline.proposals.find(p=>p.request_id==={rid}).proposed_by_utc.endsWith('09:19:00Z')")
        await js("document.querySelector('#clock').value='08:10';document.querySelector('#setClock').click()")
        await until("S.plan.evaluated_at_utc.endsWith('08:10:00Z')")
        assert await js("S.mapData.features.some(f=>f.properties.confirmed_closure)")
        await js("document.querySelector('#extraRun').click()")
        await until("document.querySelector('#extraResult').textContent.includes('Принятых сроков сохранено')")
        assert await js(f"document.querySelector('#extraResult').textContent.includes({rid})")
        statuses = await js("S.state.bookings.map(b=>b.id)")
        await until("document.querySelector('#extraResult').textContent.includes('Пробный расчёт не изменяет')")
        assert statuses == await js("S.state.bookings.map(b=>b.id)")
        assert await js("document.querySelector('#queue').textContent.includes('Ближайший дедлайн → ранний рейс')")
        if missing:
            await js("document.querySelector('[data-tab=layers]').click()")
            await until("document.querySelector('#layers').innerText.includes('Нет данных: Kp, METAR, профиль рельефа')")
            await js("document.querySelector('[data-tab=queue]').click()")
        else:
            assert await js("Object.keys(S.mapData.elevation_profiles.profiles).length>0")
        await js(f"Array.from(document.querySelectorAll('#queue .card')).find(e=>e.querySelector('h3')?.textContent.includes({rid})).querySelector('button').click()")
        await until(f"S.state.bookings.some(b=>b.request_id==={rid})")
        with sqlite3.connect(db) as conn:
            deadline, mass = conn.execute("SELECT accepted_deadline_utc,mass_g FROM bookings WHERE request_id=?",
                                          (req["id"],)).fetchone()
        assert mass == 200 and deadline.endswith("10:00:00Z")
        await visit("SUP-2", "/supplier")
        await until("Array.from(document.querySelectorAll('#supplier .card')).some(e=>e.textContent.includes('Browser cargo') && e.textContent.includes('10:00Z') && e.textContent.includes('09:10Z'))")
        print("Edge: CatBoost route score, supplier form, plan, closure, terrain, confirmation and SQLite verified")


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        db = str(Path(directory) / "demo.db")
        users = {u: secrets.token_hex(16) for u in ("dispatcher", "SUP-2")}
        http, debug = free_port(), free_port()
        url = f"http://127.0.0.1:{http}"
        env = dict(os.environ, BAS_DB=db, BAS_SUP2_PASSWORD=users["SUP-2"],
                   BAS_DISPATCHER_PASSWORD=users["dispatcher"])
        missing = "--missing-data" in sys.argv
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(http)], env=env,
                                  cwd=directory if missing else None, stdout=subprocess.DEVNULL)
        try:
            wait_for_server(url)
            edge = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
            browser = subprocess.Popen([str(edge), "--headless", "--no-first-run",
                                        f"--user-data-dir={directory}/profile", f"--remote-debugging-port={debug}",
                                        "about:blank"], stderr=subprocess.DEVNULL)
            try:
                targets = wait_for_server(f"http://127.0.0.1:{debug}/json/list").json()
                ws = next(p["webSocketDebuggerUrl"] for p in targets if p["type"] == "page")
                asyncio.run(asyncio.wait_for(scenario(ws, url, users, db, missing), timeout=60))
            finally:
                browser.terminate()
                browser.wait(timeout=10)
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    main()
