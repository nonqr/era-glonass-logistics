"""Тесты новых модулей RF-карты: energy, assessment, weather (кеш), API."""
from __future__ import annotations
import os, tempfile, json, math, pytest
from pathlib import Path


# ---------------------------------------------------------------------------
# energy.py
# ---------------------------------------------------------------------------
from app.energy import (
    UASProfile, DEMO_UAS, leg_energy, route_energy,
    wind_components, _battery_efficiency, _air_density,
)


def test_wind_components_headwind():
    head, cross = wind_components(90, 270, 10)   # летим восток, ветер с запада — попутный
    assert head < 0 and cross < 1


def test_wind_components_crosswind():
    head, cross = wind_components(0, 90, 10)     # летим север, ветер с востока — боковой
    assert abs(cross - 10) < 0.5


def test_battery_efficiency_warm():
    assert _battery_efficiency(20) == 1.0
    assert _battery_efficiency(25) == 1.0


def test_battery_efficiency_cold():
    eff = _battery_efficiency(-10)
    assert 0.6 <= eff < 1.0


def test_air_density_standard():
    rho = _air_density(15, 1013.25)
    assert abs(rho - 1.225) < 0.02


def test_leg_energy_basic():
    uas = DEMO_UAS["demo-cargo-15kg"]
    leg = leg_energy(uas, 1.0, 5000, 0, 0, 0, 0, 15)
    assert leg.energy_wh > 0
    assert leg.distance_m == 5000
    assert leg.flight_time_sec > 0


def test_leg_energy_headwind_slower():
    uas = DEMO_UAS["demo-cargo-15kg"]
    calm = leg_energy(uas, 0, 5000, 0, 0, 0, 0, 15)
    wind = leg_energy(uas, 0, 5000, 0, 8, 0, 0, 15)   # встречный
    assert wind.energy_wh > calm.energy_wh


def test_route_energy_short_ok():
    uas = DEMO_UAS["demo-cargo-15kg"]
    re = route_energy(uas, 1.0, [{"dist_m": 3000, "elev_gain_m": 0, "wind_mps": 2, "wind_dir": 0, "bearing": 0, "temp_c": 15}])
    assert re.can_complete
    assert re.battery_at_arrival_pct > 20


def test_route_energy_too_long():
    uas = DEMO_UAS["demo-cargo-15kg"]
    re = route_energy(uas, 0, [{"dist_m": 100_000, "wind_mps": 0, "wind_dir": 0, "bearing": 0, "temp_c": 15}])
    assert not re.can_complete
    assert re.warnings


# ---------------------------------------------------------------------------
# assessment.py
# ---------------------------------------------------------------------------
from app.assessment import assess_zone


def test_assess_no_data():
    uas = DEMO_UAS["demo-cargo-15kg"]
    za = assess_zone(uas, 0)
    assert za.level == "gray"


def test_assess_good_conditions():
    uas = DEMO_UAS["demo-cargo-15kg"]
    # airspace={} — данные о ВП есть, ограничений нет → green
    za = assess_zone(uas, 0, airspace={}, temp_c=15, wind_mps=3, gust_mps=5, visibility_m=10000, weather_code=0)
    assert za.level == "green"


def test_assess_good_conditions_no_airspace_data():
    """Без данных о ВП даже хорошая погода даёт yellow (требуется проверка)."""
    uas = DEMO_UAS["demo-cargo-15kg"]
    za = assess_zone(uas, 0, airspace=None, temp_c=15, wind_mps=3, gust_mps=5, visibility_m=10000, weather_code=0)
    assert za.level == "yellow"
    assert any("воздушного пространства" in w for w in za.warnings)


def test_assess_too_windy_hard_block():
    uas = DEMO_UAS["demo-cargo-15kg"]  # max_wind=10
    za = assess_zone(uas, 0, temp_c=15, wind_mps=15, gust_mps=20, visibility_m=5000, weather_code=0)
    assert za.level == "red"
    assert any("ветр" in b.lower() or "скорост" in b.lower() for b in za.hard_blocks)


def test_assess_fog_hard_block():
    uas = DEMO_UAS["demo-cargo-15kg"]  # min_visibility=800
    za = assess_zone(uas, 0, temp_c=5, wind_mps=2, gust_mps=4, visibility_m=200, weather_code=45)
    assert za.level == "red"
    assert any("видимост" in b.lower() for b in za.hard_blocks)


def test_assess_thunderstorm_hard_block():
    uas = DEMO_UAS["demo-cargo-15kg"]
    za = assess_zone(uas, 0, temp_c=20, wind_mps=5, gust_mps=8, visibility_m=8000, weather_code=95)
    assert za.level == "red"
    assert any("гроз" in b.lower() for b in za.hard_blocks)


def test_assess_cold_hard_block():
    uas = DEMO_UAS["demo-cargo-15kg"]
    za = assess_zone(uas, 0, temp_c=-41, wind_mps=3, gust_mps=5, visibility_m=10000, weather_code=71)
    assert za.level == "red"
    assert any("температур" in b.lower() for b in za.hard_blocks)


def test_assess_yellow_on_warnings():
    uas = DEMO_UAS["demo-cargo-15kg"]
    za = assess_zone(uas, 0, temp_c=15, wind_mps=8, gust_mps=12, visibility_m=1500, weather_code=63)
    assert za.level in ("yellow", "orange", "red")


def test_assess_critical_not_compensated():
    """Критическое нарушение (гроза) не компенсируется хорошим ветром."""
    uas = DEMO_UAS["demo-cargo-15kg"]
    za = assess_zone(uas, 0, temp_c=22, wind_mps=1, gust_mps=2, visibility_m=20000, weather_code=99)
    assert za.level == "red"


# ---------------------------------------------------------------------------
# weather.py — только кеш (без сети)
# ---------------------------------------------------------------------------
from app.weather import _save_cache, _load_cache, _cache_path, CACHE_TTL_SEC


def test_cache_roundtrip(tmp_path, monkeypatch):
    from app import weather as wmod
    monkeypatch.setattr(wmod, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(wmod, "_cache_path", lambda n: tmp_path / n)
    _save_cache.__module__   # ensure loaded
    # save
    from app.weather import _save_cache as sc, _load_cache as lc, _cache_path as cp
    monkeypatch.setattr("app.weather.CACHE_DIR", tmp_path)
    p = tmp_path / "test.json"
    import app.weather as wm
    wm.CACHE_DIR = tmp_path
    # direct test
    blob = {"key": "value", "list": [1, 2, 3]}
    wm._save_cache("test.json", blob)
    result, age = wm._load_cache("test.json", 999999)
    assert result["key"] == "value"
    assert result["list"] == [1, 2, 3]
    assert age < 2  # секунд


def test_cache_stale_fallback(tmp_path, monkeypatch):
    import app.weather as wm
    wm.CACHE_DIR = tmp_path
    blob = {"answer": 42}
    wm._save_cache("old.json", blob)
    # Имитируем устаревший кеш: меняем _cached_at в прошлое
    p = tmp_path / "old.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["_cached_at"] = 1  # давно
    p.write_text(json.dumps(d), encoding="utf-8")

    def failing_fetch():
        raise ConnectionError("no network")

    result, status = wm._cached("old.json", 300, failing_fetch)
    assert status == "stale"
    assert result["answer"] == 42


# ---------------------------------------------------------------------------
# API RF-эндпоинты
# ---------------------------------------------------------------------------
from fastapi.testclient import TestClient


@pytest.fixture()
def rf_client(tmp_path, monkeypatch):
    from app import booking, weather as wmod
    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "test.db"))
    wmod.CACHE_DIR = tmp_path
    from app import api
    monkeypatch.setattr(api, "state", api.DemoState())
    import secrets
    pw = secrets.token_hex(8)
    monkeypatch.setenv("BAS_DISPATCHER_PASSWORD", pw)
    client = TestClient(api.app)
    client.auth = ("dispatcher", pw)
    return client


def test_rf_uas_profiles(rf_client):
    r = rf_client.get("/api/rf/uas-profiles").json()
    assert r["ok"]
    assert [(p["id"], p["max_payload_kg"]) for p in r["profiles"]] == [
        ("demo-cargo-15kg", 15), ("demo-cargo-40kg", 40),
    ]
    p = r["profiles"][0]
    assert "battery_wh" in p and "max_wind_mps" in p


def test_rf_assess_good_weather(rf_client, monkeypatch):
    # Без данных о ВП ожидаем yellow (нет информации = требуется проверка)
    import app.api as api_mod
    monkeypatch.setattr(api_mod, "open_meteo_points", lambda pts: {
        "points": {0: {"current": {"temperature_2m": 15, "wind_speed_10m": 3,
                                    "wind_gusts_10m": 5, "visibility": 10000,
                                    "weather_code": 0, "pressure_msl": 1013,
                                    "relative_humidity_2m": 60, "wind_direction_10m": 180},
                        "hourly": {}}},
        "source": "mock", "cache": "fresh",
    })
    r = rf_client.post("/api/rf/assess", json={"lat":55.75,"lng":37.62,
                                                "uas_id":"demo-cargo-15kg","payload_kg":0.5}).json()
    assert r["ok"]
    assert r["level"] in ("green", "yellow")   # yellow из-за отсутствия данных ВП
    assert r["hard_blocks"] == []


def test_rf_assess_bad_wind(rf_client, monkeypatch):
    import app.api as api_mod
    monkeypatch.setattr(api_mod, "open_meteo_points", lambda pts: {
        "points": {0: {"current": {"temperature_2m": 15, "wind_speed_10m": 18,
                                    "wind_gusts_10m": 25, "visibility": 5000,
                                    "weather_code": 0, "pressure_msl": 1013,
                                    "relative_humidity_2m": 60, "wind_direction_10m": 180},
                        "hourly": {}}},
        "source": "mock", "cache": "fresh",
    })
    r = rf_client.post("/api/rf/assess", json={"lat":55.75,"lng":37.62,
                                                "uas_id":"demo-cargo-15kg","payload_kg":0}).json()
    assert r["ok"]
    assert r["level"] == "red"
    assert r["hard_blocks"]


def test_rf_route_energy_short(rf_client, monkeypatch):
    import app.api as api_mod
    monkeypatch.setattr(api_mod, "open_meteo_points", lambda pts: {
        "points": {0: {"current": {"temperature_2m": 15, "wind_speed_10m": 2,
                                    "wind_gusts_10m": 4, "visibility": 10000,
                                    "weather_code": 0, "pressure_msl": 1013,
                                    "relative_humidity_2m": 60, "wind_direction_10m": 0},
                        "hourly": {}}},
        "source": "mock", "cache": "fresh",
    })
    r = rf_client.post("/api/rf/route-energy", json={
        "from_lat": 55.75, "from_lng": 37.62,
        "to_lat": 55.80, "to_lng": 37.68,  # ~8 км
        "uas_id": "demo-cargo-15kg", "payload_kg": 1.0,
    }).json()
    assert r["ok"]
    assert r["can_complete"]
    assert r["distance_m"] < 15_000
    assert r["battery_at_arrival_pct"] > 50


def test_rf_route_energy_too_long(rf_client, monkeypatch):
    import app.api as api_mod
    monkeypatch.setattr(api_mod, "open_meteo_points", lambda pts: {
        "points": {0: {"current": {"temperature_2m": 15, "wind_speed_10m": 0,
                                    "wind_gusts_10m": 0, "visibility": 10000,
                                    "weather_code": 0, "pressure_msl": 1013,
                                    "relative_humidity_2m": 60, "wind_direction_10m": 0},
                        "hourly": {}}},
        "source": "mock", "cache": "fresh",
    })
    r = rf_client.post("/api/rf/route-energy", json={
        "from_lat": 55.75, "from_lng": 37.62,
        "to_lat": 59.93, "to_lng": 30.31,   # Москва → СПб, 630 км
        "uas_id": "demo-cargo-15kg", "payload_kg": 0,
    }).json()
    assert r["ok"]
    assert not r["can_complete"]
    assert r["warnings"]


def test_rf_assess_unknown_uas(rf_client):
    r = rf_client.post("/api/rf/assess", json={"lat":55.75,"lng":37.62,
                                                "uas_id":"nonexistent","payload_kg":0})
    assert r.status_code == 422


def test_rf_page_accessible(rf_client):
    r = rf_client.get("/rfmap")
    assert r.status_code == 200
    assert "rfmap.js" in r.text


def test_winter_profile_limit_and_legacy_wind_units():
    from app.weather import _metric_wind

    winter = DEMO_UAS["demo-cargo-15kg"]
    def level(temp):
        return assess_zone(winter, 0, airspace={}, temp_c=temp, wind_mps=2,
                           gust_mps=3, visibility_m=10000, weather_code=0).level
    assert level(-36) == "yellow"
    assert level(-40) != "red"
    assert level(-41) == "red"
    old = {"wind_speed_10m": 3.6, "wind_gusts_10m": [7.2, None]}
    units = dict.fromkeys(old, "km/h")
    assert _metric_wind(old, units) == {"wind_speed_10m": 1.0, "wind_gusts_10m": [2.0, None]}
    assert _metric_wind(old, dict.fromkeys(old, "m/s")) == old


def test_rf_profile_changes_temperature_and_payload_limits(rf_client, monkeypatch):
    from app import api

    weather = {"temperature_2m": -42, "wind_speed_10m": 2, "wind_gusts_10m": 3,
               "visibility": 10000, "weather_code": 0}
    monkeypatch.setattr(api, "open_meteo_points", lambda points: {
        "points": {i: {"current": weather} for i in range(len(points))},
        "cache": "fresh", "source": "test",
    })
    point = {"lat": 62.03, "lng": 129.73, "payload_kg": 20}
    light = rf_client.post("/api/rf/assess", json=point).json()
    heavy = rf_client.post("/api/rf/assess", json={**point, "uas_id": "demo-cargo-40kg"}).json()
    assert light["level"] == "red"
    assert any("ниже допустимого минимума -40" in reason for reason in light["hard_blocks"])
    assert any("превышает предел 15 кг" in reason for reason in light["hard_blocks"])
    assert heavy["hard_blocks"] == []

    grid = rf_client.post("/api/rf/weather-grid", json={"payload_kg": 20}).json()
    assert all(node["level"] == "red" for node in grid["nodes"])

    route = {"from_lat": 62.03, "from_lng": 129.73, "to_lat": 61.96, "to_lng": 129.91, "payload_kg": 20}
    response = rf_client.post("/api/rf/route-energy", json=route)
    assert response.status_code == 422
    assert "превышает предел 15 кг" in response.json()["detail"]
    heavy_route = rf_client.post("/api/rf/route-energy", json={**route, "uas_id": "demo-cargo-40kg"}).json()
    assert heavy_route["ok"]
    assert heavy_route["battery_wh"] > 2500
