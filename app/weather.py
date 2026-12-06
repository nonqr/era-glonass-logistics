"""Pогодные адаптеры: Open-Meteo (текущее + почасовой прогноз) и METAR.

Реальные открытые источники, кеширование на диск, устойчивая работа офлайн:
при недоступности сети используются последние зафиксированные снимки
с явной маркировкой устаревания. Никакие значения не выдумываются.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

CACHE_DIR = Path("data/open_data/cache")
CACHE_TTL_SEC = 900            # 15 минут для текущей погоды
FORECAST_TTL_SEC = 3600        # 1 час для прогноза
SOURCE_OPEN_METEO = "Open-Meteo (открытые данные, без ключа, api.open-meteo.com)"
SOURCE_METAR = "aviationweather.gov METAR (открытые данные)"

USER_AGENT = "bas-aerologistics-hackathon/1.0 (prototype)"

# WMO weather interpretation codes -> человекочитаемое описание и класс опасности
WMO_CODES = {
    0: ("ясно", 0), 1: ("преимущественно ясно", 0), 2: ("переменная облачность", 0),
    3: ("облачность", 0), 45: ("туман", 2), 48: ("изморозь/туман с отложением", 3),
    51: ("слабая морось", 1), 53: ("морось", 1), 55: ("сильная морось", 2),
    56: ("ледяная морось", 3), 57: ("сильная ледяная морось", 3),
    61: ("слабый дождь", 1), 63: ("дождь", 2), 65: ("сильный дождь", 3),
    66: ("ледяной дождь", 3), 67: ("сильный ледяной дождь", 3),
    71: ("слабый снег", 1), 73: ("снег", 2), 75: ("сильный снег", 3),
    77: ("снежные зёрна", 1), 80: ("слабый ливень", 1), 81: ("ливень", 2),
    82: ("сильный ливень", 3), 85: ("снежный ливень", 2), 86: ("сильный снежный ливень", 3),
    95: ("гроза", 3), 96: ("гроза с слабым градом", 3), 99: ("гроза с сильным градом", 3),
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _cache_path(name: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / name


def _load_cache(name: str, ttl: float) -> Optional[Tuple[dict, float]]:
    p = _cache_path(name)
    if not p.exists():
        return None
    try:
        blob = json.loads(p.read_text(encoding="utf-8"))
        age = time.time() - blob["_cached_at"]
        return blob, age
    except (json.JSONDecodeError, KeyError):
        return None


def _save_cache(name: str, payload: dict) -> None:
    payload = dict(payload)
    payload["_cached_at"] = time.time()
    _cache_path(name).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _cached(name: str, ttl: float, fetch) -> Tuple[dict, str]:
    """Кеш с честной маркировкой: fresh | stale (устаревший, сеть недоступна)."""
    hit = _load_cache(name, ttl)
    if hit and hit[1] < ttl:
        hit[0]["_cache_status"] = "fresh"
        return hit[0], "fresh"
    try:
        raw = fetch()
        wrapped = raw if isinstance(raw, dict) else {"_data": raw}
        _save_cache(name, wrapped)
        wrapped["_cache_status"] = "fresh"
        return wrapped, "fresh"
    except Exception:
        if hit:
            hit[0]["_cache_status"] = "stale"
            hit[0]["_cached_age_sec"] = int(hit[1])
            return hit[0], "stale"
        raise


# --- Open-Meteo ---------------------------------------------------------------

CURRENT_VARS = ("temperature_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m,"
               "relative_humidity_2m,pressure_msl,precipitation,weather_code,"
               "visibility,cloud_cover")
HOURLY_VARS = ("wind_speed_10m,wind_direction_10m,temperature_2m,precipitation,"
               "weather_code,wind_gusts_10m,visibility,cloud_cover,"
               "freezing_level_height")


def _metric_wind(data: dict, units: dict) -> dict:
    """Данные старого кэша Open-Meteo содержат ветер в км/ч."""
    converted = dict(data)
    for key in ("wind_speed_10m", "wind_gusts_10m"):
        if units.get(key) != "km/h" or data.get(key) is None:
            continue
        values = data[key]
        if isinstance(values, list):
            converted[key] = [None if v is None else v / 3.6 for v in values]
        else:
            converted[key] = values / 3.6
    return converted


def open_meteo_points(points: List[Tuple[float, float]]) -> dict:
    """Текущая погода и почасовой прогноз для набора точек (один запрос).

    points: [(lat, lng), ...] до ~100 точек.
    Возвращает {index: {current: {...}, hourly: {...}}}, плюс метаданные источника.
    """
    lats = ",".join(f"{p[0]:.4f}" for p in points)
    lngs = ",".join(f"{p[1]:.4f}" for p in points)

    def fetch():
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": lats, "longitude": lngs, "timezone": "UTC",
                    "forecast_days": 2, "wind_speed_unit": "ms", "current": CURRENT_VARS, "hourly": HOURLY_VARS},
            timeout=20, headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
        return r.json()

    # Ключ кеша включает координаты, чтобы разные точки не затирали друг друга
    coord_key = "_".join(f"{p[0]:.2f}x{p[1]:.2f}" for p in points[:5])
    cache_name = f"openmeteo_{len(points)}pts_{coord_key}.json"
    data, status = _cached(cache_name, FORECAST_TTL_SEC, fetch)
    out = {"source": SOURCE_OPEN_METEO, "cache": status, "points": {}}
    raw = data.get("_data", data) if isinstance(data, dict) else data
    items = raw if isinstance(raw, list) else [raw]
    for i, item in enumerate(items):
        cur = _metric_wind(item.get("current", {}), item.get("current_units", {}))
        out["points"][i] = {
            "lat": points[i][0], "lng": points[i][1],
            "current": cur,
            "hourly": _metric_wind(item.get("hourly", {}), item.get("hourly_units", {})),
            "elevation_m": item.get("elevation"),
        }
    out["fetched_at_utc"] = items[0].get("current", {}).get("time", "")
    return out


# --- METAR --------------------------------------------------------------------

# Опорная сеть аэродромов, покрывающая Европейскую часть и Сибирь
METAR_NETWORK = [
    "UUEE", "UUDD", "UUWW", "UUOO", "UUBW",              # Москва и центр
    "ULLI", "ULWW",                                      # Северо-Запад
    "URRR", "URWW", "URMT", "URKK",                      # Юг
    "UWGG", "UWOR", "UWOO",                              # Волга
    "USPP", "USCM", "USHH",                              # Урал
    "UNNT", "UNNN", "UNOO", "UNBB", "UNII",              # Сибирь (Запад/Восток)
    "UHMM", "UHWW", "UHHH",                              # Дальний Восток
]


def metar_network() -> dict:
    """METAR-наблюдения опорной сети. Реальные данные, реальная география/время."""

    def fetch():
        r = requests.get(
            "https://aviationweather.gov/api/data/metar",
            params={"ids": ",".join(METAR_NETWORK), "format": "json", "hours": 3},
            timeout=15, headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
        return r.json()

    data, status = _cached("metar_network.json", CACHE_TTL_SEC, fetch)
    # кеш может хранить данные как {"_data": [...]} или список напрямую
    raw_list = data.get("_data", data) if isinstance(data, dict) else data
    obs = []
    for m in (raw_list if isinstance(raw_list, list) else []):
        if not isinstance(m, dict):
            continue
        obs.append({
            "station": m.get("icaoId"),
            "name": m.get("name", ""),
            "lat": m.get("lat"), "lng": m.get("lon"),
            "obs_time_utc": (datetime.fromtimestamp(m.get("obsTime", 0), timezone.utc)
                             .isoformat().replace("+00:00", "Z") if m.get("obsTime") else None),
            "temp_c": m.get("temp"), "dewpoint_c": m.get("dewp"),
            "wind_dir_deg": m.get("wdir") if m.get("wdir") != "VRB" else None,
            "wind_kt": m.get("wspd"),
            "gust_kt": m.get("wdir") and m.get("wspd") and m.get("gust"),
            "visibility": m.get("visib"),
            "wx": m.get("wxString", ""), "raw": m.get("rawOb", ""),
        })
    return {"source": SOURCE_METAR, "cache": status,
            "observations": [o for o in obs if o.get("lat")]}


def describe_weather(code: int) -> Tuple[str, int]:
    """WMO-код -> (описание, класс опасности 0..3)."""
    return WMO_CODES.get(code, ("неизвестный код", 0))
