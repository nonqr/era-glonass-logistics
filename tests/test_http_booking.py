from fastapi.testclient import TestClient


def test_supplier_sees_confirmed_deadline_after_closure(tmp_path, monkeypatch):
    from app import booking

    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "demo.db"))
    from app import api

    monkeypatch.setattr(api, "state", api.DemoState())
    import secrets
    password = secrets.token_hex(16)
    monkeypatch.setenv("BAS_DISPATCHER_PASSWORD", password)
    client = TestClient(api.app)
    client.auth = ("dispatcher", password)
    assert client.post("/api/demo/clock/08:10").status_code == 200
    plan = client.post("/api/plan").json()["closure"]
    proposals = {p["request_id"]: p for p in plan["proposals"]}
    assert proposals["REQ-A"]["proposed_by_utc"].endswith("09:18:00Z")
    assert proposals["REQ-B"]["proposed_by_utc"].endswith("10:00:00Z")

    confirmation = client.post("/api/book/REQ-B", json={})
    assert confirmation.status_code == 200, confirmation.text
    deadline = confirmation.json()["accepted_deadline_utc"]
    assert deadline == proposals["REQ-B"]["proposed_by_utc"]
    monkeypatch.setenv("BAS_SUP2_PASSWORD", password)
    client.auth = ("SUP-2", password)
    detail = client.get("/api/requests/REQ-B", params={"supplier_id": "SUP-2"}).json()
    assert detail["request"]["requested_by_utc"].endswith("09:20:00Z")
    assert any(deadline in event["message"] for event in detail["cabinet_events"])

def test_api_permissions(tmp_path, monkeypatch):
    import secrets
    from app import booking
    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "access.db"))
    from app import api
    monkeypatch.setattr(api, "state", api.DemoState())
    client = TestClient(api.app)
    passwords = {user: secrets.token_hex(16) for user in api._ACCOUNTS}
    for user, variable in api._ACCOUNTS.items():
        monkeypatch.setenv(variable, passwords[user])
    paths = []
    for route in api.app.routes:
        if route.path.startswith("/api/"):
            path = route.path.format(branch="closure_0810", request_id="REQ-A", hhmm="08:10")
            method, = route.methods
            paths.append((method, path))
            assert client.request(method, path, json={}).status_code == 401
    client.auth = ("SUP-2", passwords["SUP-2"])
    for method, path in paths:
        if not path.startswith("/api/requests"):
            assert client.request(method, path, json={}).status_code == 403
    assert client.get("/api/requests/REQ-A").status_code == 403
    assert client.get("/api/requests?supplier_id=SUP-1").status_code == 403
    assert client.post("/api/requests", json={"supplier_id": "SUP-1"}).status_code == 403
    new = client.post("/api/requests", json={"mass_g": 100}).json()["request"]
    assert new["supplier_id"] == "SUP-2"
    assert all(r["supplier_id"] == "SUP-2" for r in client.get("/api/requests").json()["requests"])
    client.auth = ("SUP-1", passwords["SUP-1"])
    assert client.get("/api/requests/" + new["id"]).status_code == 403
    client.auth = ("dispatcher", passwords["dispatcher"])
    assert client.get("/api/requests/" + new["id"]).status_code == 200
    assert client.post("/api/requests", json={}).status_code == 403

    for method, path in [
        ("POST", "/api/demo/reset"), ("POST", "/api/demo/branch/closure_0810"),
        ("POST", "/api/demo/clock/08:10"), ("GET", "/api/demo/state"),
        ("GET", "/api/map/data"), ("GET", "/api/slots"), ("GET", "/api/requests"),
        ("POST", "/api/plan"), ("POST", "/api/plan/extra-window/08:30"),
        ("POST", "/api/reschedule/REQ-B"), ("POST", "/api/book/REQ-B"),
    ]:
        response = client.request(method, path, json={})
        assert response.status_code == 200, (path, response.text)
        if path == "/api/demo/state":
            assert response.json()["branch"] == "closure_0810"
            assert response.json()["clock"].endswith("08:10:00Z")
        else:
            assert response.json()["ok"], (path, response.text)
