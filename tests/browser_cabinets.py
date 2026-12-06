"""Три кабинета и авторизация: диспетчер (/dispatcher, /rfmap), поставщик (/supplier), стратегический (/strategy).

HTTP-матрица: для каждой роли (аноним, неверный пароль, SUP-1, SUP-2, диспетчер) проверяются коды
401/403/200 страниц и API и изоляция заявок поставщиков. Браузер: страницы кабинетов открываются
без ошибок JS; регрессия «Cannot read properties of undefined (reading 'slice')» на главной
странице при отказе в доступе.
Запуск: python tests/browser_cabinets.py (нужен Edge и websockets). Внешняя сеть не требуется."""
import asyncio
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import requests
import websockets

import cdp_support as cs

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DISPATCHER_ONLY = [
    ("GET", "/dispatcher"), ("GET", "/rfmap"), ("GET", "/strategy"),
    ("GET", "/api/demo/state"), ("GET", "/api/map/data"), ("GET", "/api/slots"),
    ("POST", "/api/plan"), ("GET", "/api/events/weather"),
    ("GET", "/api/rf/uas-profiles"), ("GET", "/api/v3/ports"), ("GET", "/api/v3/territory"),
]
ANY_ROLE = [("GET", "/supplier"), ("GET", "/api/requests")]


def http_matrix(url, users):
    def ask(method, path, user=None, password=None):
        auth = (user, password) if user else None
        return requests.request(method, url + path, auth=auth, proxies=cs.NO_PROXY, timeout=15)

    # Главная — публичная оболочка: без входа отдаётся HTML (данные подгружаются уже с авторизацией)
    root = ask("GET", "/")
    assert root.status_code == 200 and "text/html" in root.headers["content-type"]

    anonymous = [("аноним", None, None), ("неверный пароль", "dispatcher", "wrong"),
                 ("чужой пароль", "SUP-1", users["dispatcher"]), ("неизвестный логин", "nobody", "x")]
    for label, user, password in anonymous:
        for method, path in DISPATCHER_ONLY + ANY_ROLE:
            r = ask(method, path, user, password)
            assert r.status_code == 401 and r.headers.get("WWW-Authenticate", "").startswith("Basic"), \
                (label, method, path, r.status_code)

    for supplier in ("SUP-1", "SUP-2"):
        for method, path in DISPATCHER_ONLY:
            r = ask(method, path, supplier, users[supplier])
            assert r.status_code == 403, (supplier, method, path, r.status_code)
        for method, path in ANY_ROLE:
            r = ask(method, path, supplier, users[supplier])
            assert r.status_code == 200, (supplier, method, path, r.status_code)

    for method, path in DISPATCHER_ONLY + ANY_ROLE:
        if method == "GET" or path == "/api/plan":
            r = ask(method, path, "dispatcher", users["dispatcher"])
            assert r.status_code == 200, ("dispatcher", method, path, r.status_code)

    # Изоляция поставщиков: каждый видит только свои заявки и не может читать чужие
    own = {s: ask("GET", "/api/requests", s, users[s]).json()["requests"] for s in ("SUP-1", "SUP-2")}
    everything = ask("GET", "/api/requests", "dispatcher", users["dispatcher"]).json()["requests"]
    for supplier, other in (("SUP-1", "SUP-2"), ("SUP-2", "SUP-1")):
        assert own[supplier] and all(r["supplier_id"] == supplier for r in own[supplier]), own[supplier]
        assert ask("GET", f"/api/requests/{own[other][0]['id']}", supplier, users[supplier]).status_code == 403
        assert ask("GET", f"/api/requests/{own[supplier][0]['id']}", supplier, users[supplier]).status_code == 200
        assert ask("GET", f"/api/requests?supplier_id={other}", supplier, users[supplier]).status_code == 403
    assert {r["id"] for r in everything} >= {r["id"] for s in own.values() for r in s}
    print("HTTP matrix: 401 аноним/неверный пароль, 403 поставщики на диспетчерских маршрутах, изоляция заявок — OK")
    return own


async def browser_part(target, url, users, own):
    async with websockets.connect(target, max_size=2**24) as channel:
        cdp = await cs.Cdp(channel, url).start()
        js, until = cdp.js, cdp.until

        def no_script_errors(where):
            problems = cdp.take_problems()
            assert not [p for p in problems if p.startswith(("exception", "console.error"))], (where, problems)
            return problems

        # 1. Главная без входа (пользователь нажал «Отмена»): понятное сообщение, а не TypeError
        await cdp.open("/")
        await until("document.getElementById('feedback').textContent !== ''", 100, .1)
        text = await js("document.getElementById('feedback').textContent")
        assert "Требуется вход" in text and "Cannot read" not in text, text
        problems = no_script_errors("анонимная главная")
        assert problems and all("401" in p for p in problems), problems   # только отказ сервера, без JS-ошибок
        print("Главная без входа:", text[:60], "…")

        # 2. Главная под поставщиком (403): то же, без TypeError
        await cdp.login_as("SUP-1", users["SUP-1"])
        await cdp.open("/")
        await until("document.getElementById('feedback').textContent !== ''", 100, .1)
        text = await js("document.getElementById('feedback').textContent")
        assert "HTTP 403" in text and "Cannot read" not in text, text
        problems = no_script_errors("главная под поставщиком")
        assert problems and all("403" in p for p in problems), problems
        print("Главная под поставщиком:", text[:60], "…")

        # 3. Кабинет поставщика: каждый видит только свои заявки
        for supplier, other in (("SUP-1", "SUP-2"), ("SUP-2", "SUP-1")):
            await cdp.login_as(supplier, users[supplier])
            await cdp.open("/supplier")
            mine = own[supplier][0]
            alien = own[other][0]
            await until(f"document.querySelector('#supplier').textContent.includes({mine['label'] or mine['id']!r})", 100, .1)
            page = await js("document.querySelector('#supplier').textContent")
            assert (alien["label"] or alien["id"]) not in page, (supplier, page[:300])
            assert await js("getComputedStyle(document.querySelector('#order')).display !== 'none'")  # форма заявки видна
            # диспетчерские элементы реально скрыты (а не только имеют атрибут hidden)
            for selector in ("nav", ".controls", "#pilot"):
                assert await js(f"getComputedStyle(document.querySelector('{selector}')).display === 'none'"), selector
            cdp.assert_clean(f"кабинет поставщика {supplier}")
        print("Кабинет поставщика SUP-1/SUP-2: только свои заявки, форма доступна, без вкладок диспетчера — OK")

        await cdp.login_as("dispatcher", users["dispatcher"])
        await cdp.open("/supplier")
        await until("document.body.classList.contains('supplier-readonly')")
        assert await js("document.querySelector('#order').hidden && !document.querySelector('[data-edit]')")
        assert await js("document.querySelector('#supplier').textContent.includes('Вы вошли как диспетчер')")

        # 4. Кабинет диспетчера: очередь, план, слои и подписи карты (глифы)
        await cdp.login_as("dispatcher", users["dispatcher"])
        await cdp.open("/dispatcher")
        await until("!!S.plan && !!S.mapData && document.querySelectorAll('.pvz-pin').length === 4")
        await until("document.querySelector('[data-route=\"1\"]').getAttribute('aria-pressed') === 'true'")
        assert await js("document.querySelector('#pilot-choice').textContent === 'Выбор ArcticRisk'")
        bypass = await js("document.querySelector('.flight-trace').getAttribute('d')")
        await js("document.querySelector('#pilot-weather').value = 'snow'; "
                 "document.querySelector('#pilot-weather').dispatchEvent(new Event('change'))")
        await until("document.querySelector('[data-route=\"0\"]').getAttribute('aria-pressed') === 'true'")
        assert await js("document.querySelector('#pilot-choice').textContent === 'Выбор ArcticRisk'")
        assert await js("document.querySelector('.flight-trace').getAttribute('d')") != bypass
        await js("document.querySelectorAll('[data-point]')[3].click()")
        assert await js("document.querySelector('#point-address').textContent.includes('Магистральный')")
        await until("!document.querySelector('[data-route=\"1\"]').disabled")
        await js("document.querySelectorAll('[data-route]')[1].click()")
        assert await js("document.querySelector('#pilot-choice').textContent === 'Альтернативный маршрут'")
        await until("document.querySelector('#elapsed').value > 0.02")
        await js("document.querySelectorAll('[data-point]')[0].click()")
        await until("document.querySelector('[data-route=\"0\"]').getAttribute('aria-pressed') === 'true'")
        await until("document.querySelector('#phase').textContent === 'Груз передан'")
        assert await js("document.querySelector('#elapsed').value === 1")
        assert await js("!document.querySelector('#operations').open")
        await js("document.querySelector('#operations > summary').click()")
        assert await js("getComputedStyle(document.querySelector('#order')).display === 'none'")   # формы поставщика у диспетчера нет
        assert await js("['nav', '.controls', '#pilot'].every(s => getComputedStyle(document.querySelector(s)).display !== 'none')")
        assert await js("document.querySelectorAll('#queue .card').length >= 3")
        for tab in ("supplier", "layers", "queue"):
            await js(f"document.querySelector('[data-tab={tab}]').click()")
            await until(f"document.getElementById('{tab}').classList.contains('active')", 20, .1)
            assert await js(f"document.getElementById('{tab}').scrollHeight <= document.getElementById('{tab}').clientHeight + 1")
        assert await js("Math.abs(document.querySelector('#panel').getBoundingClientRect().bottom - "
                        "document.querySelector('#analytics').getBoundingClientRect().bottom) < 2")
        # диспетчер видит заявки обоих поставщиков
        for supplier in ("SUP-1", "SUP-2"):
            request = own[supplier][0]
            await until(f"document.querySelector('#supplier').textContent.includes({request['label'] or request['id']!r})")
        cdp.assert_clean("кабинет диспетчера")
        print("Кабинет диспетчера: очередь, план, вкладки, слои карты и подписи ветра (кириллица) — OK")

        # 5. Стратегический кабинет открывается под диспетчером
        await cdp.open("/strategy", "!!document.getElementById('portsResult')")
        await until("typeof G !== 'undefined' && G.ports.length >= 3 && G.settlements.length >= 5", 100, .2)
        cdp.assert_clean("стратегический кабинет")
        print("Стратегический кабинет: порты и поселения загружены — OK")

        # 6. Карта РФ открывается под диспетчером (без внешних данных — только оболочка и профили БАС)
        await cdp.open("/rfmap", "!!document.getElementById('rfmap')")
        await until("typeof S !== 'undefined' && S.uas.length >= 1 && S.map.loaded()", 150, .2)
        print("Карта РФ: страница и профили БАС — OK")

        print("CABINETS: 3 кабинета, авторизация, изоляция поставщиков, регрессия 'slice' — VERIFIED")


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        users = {u: secrets.token_hex(12) for u in ("dispatcher", "SUP-1", "SUP-2")}
        http_port, debug = cs.free_port(), cs.free_port()
        url = f"http://127.0.0.1:{http_port}"
        env = dict(os.environ, BAS_DB=str(Path(directory) / "demo.db"), BAS_DISPATCHER_PASSWORD=users["dispatcher"],
                   BAS_SUP1_PASSWORD=users["SUP-1"], BAS_SUP2_PASSWORD=users["SUP-2"],
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(http_port)],
                                  env=env, cwd=cs.ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            cs.wait_for_server(url + "/")
            own = http_matrix(url, users)
            browser = subprocess.Popen(
                [str(cs.EDGE), "--headless", "--no-first-run", "--no-proxy-server", "--window-size=1500,950",
                 f"--user-data-dir={directory}/profile", f"--remote-debugging-port={debug}", "about:blank"],
                stderr=subprocess.DEVNULL)
            try:
                asyncio.run(asyncio.wait_for(browser_part(cs.page_websocket(debug), url, users, own), timeout=240))
            finally:
                browser.terminate(); browser.wait(timeout=10)
        finally:
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__":
    main()
