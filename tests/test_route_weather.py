import pytest
import requests
from fastapi.testclient import TestClient

from app import booking, route_weather


ARCHIVE = {
    "waypoints": [[69.683296, 18.918900], [69.055801, 18.540400]],
    "decision_utc": "2026-09-14T14:00:00Z",
    "departure_utc": "2026-09-14T18:00:00Z",
    "speed_kmh": 100,
}
URL = "/arcticrisk/routes/score"


@pytest.fixture
def dispatch_client(monkeypatch, tmp_path):
    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "demo.db"))
    from app.api import DEMO_PASSWORDS, app

    monkeypatch.delenv("BAS_ROUTE_WEATHER_MODEL", raising=False)
    monkeypatch.delenv("BAS_ARCTICRISK_DATA", raising=False)
    for variable in ("BAS_DISPATCHER_PASSWORD", "BAS_SUP1_PASSWORD"):
        monkeypatch.delenv(variable, raising=False)
    with TestClient(app) as client:
        yield client, DEMO_PASSWORDS


def test_dispatcher_can_score_packaged_archive_without_network(dispatch_client, monkeypatch):
    client, passwords = dispatch_client
    auth = ("dispatcher", passwords["dispatcher"])

    def unexpected_request(*_args, **_kwargs):
        pytest.fail("The packaged archive should be sufficient to score this request")

    monkeypatch.setattr(route_weather.requests, "get", unexpected_request)
    assert 'href="/arcticrisk/routes"' in client.get("/dispatcher", auth=auth).text
    assert 'id="route-form"' in client.get("/arcticrisk/routes", auth=auth).text
    response = client.post(URL, json=ARCHIVE, auth=auth)
    assert response.status_code == 200, response.text
    score = response.json()
    assert score["probability"] == pytest.approx(0.0016211016)
    assert score["forecast_issue_utc"] == "2026-09-14T06:00:00+00:00"
    assert score["forecast_extremes"]["gust_max_ms"] == 4.5
    assert score["outside_training_ranges"] == []


def test_dispatcher_permissions_and_weather_failure(dispatch_client, monkeypatch, tmp_path):
    client, passwords = dispatch_client
    auth = ("dispatcher", passwords["dispatcher"])
    assert client.get("/arcticrisk/routes").status_code == 401
    assert client.post(URL, json=ARCHIVE, auth=("SUP-1", passwords["SUP-1"])).status_code == 403
    invalid = {**ARCHIVE, "departure_utc": "2026-09-14T18:00:00"}
    assert client.post(URL, json=invalid, auth=auth).status_code == 422

    def unavailable(*_args, **_kwargs):
        raise requests.ConnectionError("Test IFS service unavailable")

    monkeypatch.setattr(client.app.state.route_weather, "cache", tmp_path)
    monkeypatch.setattr(route_weather.requests, "get", unavailable)
    missing = {**ARCHIVE, "waypoints": [[70, 35], [70.5, 35]]}
    assert client.post(URL, json=missing, auth=auth).status_code == 503


def test_pilot_recommends_a_different_corridor_when_demo_weather_changes(dispatch_client, monkeypatch):
    client, passwords = dispatch_client
    auth = ("dispatcher", passwords["dispatcher"])
    url = "/api/pilot/route"

    def unexpected_request(*_args, **_kwargs):
        pytest.fail("Pilot scenarios must work offline")

    monkeypatch.setattr(route_weather.requests, "get", unexpected_request)
    assert client.get(url, params={"destination": 1}).status_code == 401
    assert client.get(url, params={"destination": 1}, auth=("SUP-1", passwords["SUP-1"])).status_code == 403
    assert client.get(url, params={"destination": 5}, auth=auth).status_code == 422
    for destination in range(1, 5):
        for scenario, expected in (("gusts", 1), ("snow", 0)):
            response = client.get(url, params={"destination": destination, "weather": scenario}, auth=auth)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["recommended"] == expected
            preferred, alternative = result["variants"][expected], result["variants"][1 - expected]
            assert preferred["probability"] < alternative["probability"]
            assert preferred["outside_training_ranges"]
            assert alternative["forecast_threshold_exceeded"]


def test_pilot_fetches_one_forecast_for_both_corridors(dispatch_client, monkeypatch):
    from app import pilot_routes, route_inference

    client, passwords = dispatch_client
    calls = []

    def forecast(points, issue, _cache, _archive):
        calls.append(points)
        return pilot_routes.demo_weather(points, issue, "gusts")

    monkeypatch.setattr(route_inference, "fetch_weather", forecast)
    query = {"destination": 1, "weather": "forecast"}
    auth = ("dispatcher", passwords["dispatcher"])
    response = client.get("/api/pilot/route", params=query, auth=auth)
    assert response.status_code == 200, response.text
    assert response.json()["scenario"] == "forecast"
    assert len(calls) == 1
    assert len(calls[0]) == 4  # hub and destination are shared

    def unavailable(*_args):
        raise route_weather.WeatherUnavailable("Прогноз недоступен")

    monkeypatch.setattr(route_inference, "fetch_weather", unavailable)
    response = client.get("/api/pilot/route", params=query, auth=auth)
    assert response.status_code == 503, response.text
