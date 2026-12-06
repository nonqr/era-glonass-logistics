"""Build the same route-level weather inputs for training and scoring."""

from datetime import timedelta
import hashlib
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import requests


LOG = logging.getLogger(__name__)
MODEL = "ecmwf_ifs"
SINGLE_RUNS = "https://single-runs-api.open-meteo.com/v1/forecast"
AVAILABILITY_HOURS = 8
FORECAST_HOURS = 48
POINTS_PER_REQUEST = 30
MAX_ROUTE_KM = 1200
POINT_SPACING_KM = 40
FIELDS = ("wind_gusts_10m", "temperature_2m", "precipitation")
EXPECTED_UNITS = dict(zip(FIELDS, ("m/s", "°C", "mm"), strict=True))
THRESHOLDS = dict(zip(FIELDS, (14.0, -30.0, 2.0), strict=True))
FEATURES = [
    "gust_max_ms", "temperature_min_c", "precipitation_max_mm", "gust_mean_ms",
    "temperature_mean_c", "precipitation_mean_mm", "distance_km", "duration_h",
    "point_count", "latitude_mean", "lead_h", "season_sin", "season_cos",
]
VERSION = 1


class WeatherUnavailable(RuntimeError):
    """An upstream response or the required weather coverage is missing."""


def batches(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def utc(value) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is None:
        raise ValueError("Укажите время с часовым поясом, например 2026-09-14T18:00:00Z.")
    return timestamp.tz_convert("UTC")


def sample_route(waypoints: list) -> tuple[list[tuple[float, float]], np.ndarray]:
    """Sample shortest great-circle legs, retaining every waypoint."""
    coords = np.asarray(waypoints, dtype=float)
    if (coords.shape != (len(waypoints), 2) or not 2 <= len(waypoints) <= 12
            or not np.isfinite(coords).all() or (coords[:, 0] < 60).any()
            or (coords[:, 0] > 90).any() or (np.abs(coords[:, 1]) > 180).any()):
        raise ValueError("Укажите 2–12 точек с широтой 60–90° с. ш. и долготой от −180° до 180°.")
    latitude, longitude = np.deg2rad(coords).T
    vectors = np.column_stack((
        np.cos(latitude) * np.cos(longitude), np.cos(latitude) * np.sin(longitude), np.sin(latitude),
    ))
    legs = np.arctan2(
        np.linalg.norm(np.cross(vectors[:-1], vectors[1:]), axis=1),
        np.sum(vectors[:-1] * vectors[1:], axis=1),
    )
    distances = legs * 6371.0088
    if (distances < .001).any() or distances.sum() > MAX_ROUTE_KM:
        raise ValueError(f"Между соседними точками должен быть хотя бы 1 м. Весь маршрут — до {MAX_ROUTE_KM} км.")
    points = [tuple(np.round(coords[0], 6))]
    offsets = [0.0]
    for start, end, angle, distance in zip(vectors[:-1], vectors[1:], legs, distances, strict=True):
        sections = int(np.ceil(distance / POINT_SPACING_KM))
        total = offsets[-1]
        for step in range(1, sections + 1):
            fraction = step / sections
            position = (np.sin((1 - fraction) * angle) * start + np.sin(fraction * angle) * end) / np.sin(angle)
            lon = np.rad2deg(np.arctan2(position[1], position[0]))
            lat = np.rad2deg(np.arctan2(position[2], np.hypot(*position[:2])))
            points.append((round(float(lat), 6), round(float(lon), 6)))
            offsets.append(total + fraction * distance)
    return points, np.asarray(offsets)


def weather_times(departure: pd.Timestamp, offsets: np.ndarray, speed_kmh: float) -> pd.DatetimeIndex:
    if not 40 <= speed_kmh <= 250:
        raise ValueError("Укажите постоянную путевую скорость от 40 до 250 км/ч.")
    return pd.DatetimeIndex((departure + pd.to_timedelta(offsets / speed_kmh, unit="h")).floor("h"))


def forecast_url(points, issue) -> str:
    query = {
        "latitude": ",".join(str(point[0]) for point in points),
        "longitude": ",".join(str(point[1]) for point in points),
        "hourly": ",".join(FIELDS), "wind_speed_unit": "ms", "timezone": "GMT",
        "cell_selection": "nearest", "elevation": ",".join("nan" for _ in points), "models": MODEL,
        "run": issue.strftime("%Y-%m-%dT%H:%M"), "forecast_hours": FORECAST_HOURS,
    }
    return f"{SINGLE_RUNS}?{urlencode(query)}"


def parse_weather(content: str, points) -> dict:
    response = json.loads(content)
    locations = response if isinstance(response, list) else [response]
    if len(locations) != len(points):
        raise WeatherUnavailable("Weather service returned the wrong number of locations")
    result = {}
    for point, location in zip(points, locations, strict=True):
        if location.get("utc_offset_seconds") != 0 or any(
            location.get("hourly_units", {}).get(field) != EXPECTED_UNITS[field] for field in FIELDS
        ):
            raise WeatherUnavailable("Unexpected weather units, fields or time zone")
        hourly = location["hourly"]
        index = pd.to_datetime(hourly["time"], utc=True)
        if index.has_duplicates or not index.is_monotonic_increasing:
            raise WeatherUnavailable("Weather timestamps must be unique and ordered")
        result[point] = pd.DataFrame({name: hourly[name] for name in FIELDS}, index=index, dtype=float)
    return result


def cached_forecast(path: Path, url: str, points):
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        if entry["url"] == url and hashlib.sha256(entry["response"].encode()).hexdigest() == entry["sha256"]:
            return parse_weather(entry["response"], points)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, WeatherUnavailable):
        return None
    return None


def fetch_weather(points, issue, cache: Path, archive: Path):
    url = forecast_url(points, issue)
    path = cache / f"{hashlib.sha256(url.encode()).hexdigest()}.json"
    if weather := cached_forecast(archive, url, points) or cached_forecast(path, url, points):
        return weather
    try:
        response = requests.get(url, timeout=(4, 12))
        response.raise_for_status()
        content = response.content.decode("utf-8")
        weather = parse_weather(content, points)
    except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError, WeatherUnavailable) as error:
        raise WeatherUnavailable("Прогноз IFS для этого маршрута временно недоступен.") from error
    staged_path = None
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache, delete=False) as staged:
            staged_path = Path(staged.name)
            json.dump({"url": url, "sha256": hashlib.sha256(content.encode()).hexdigest(), "response": content}, staged)
        staged_path.replace(path)
    except OSError:
        LOG.warning("Could not cache IFS forecast %s", path.name, exc_info=True)
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)
    return weather


def route_values(weather: dict, points: list, times: pd.DatetimeIndex) -> np.ndarray:
    values = np.full((len(points), len(FIELDS)), np.nan)
    for index, (point, timestamp) in enumerate(zip(points, times, strict=True)):
        if point in weather and timestamp in weather[point].index:
            values[index] = weather[point].loc[timestamp, list(FIELDS)].to_numpy()
    return values


def event(values: np.ndarray) -> bool:
    gust, temperature, precipitation = values.T
    return bool((gust >= THRESHOLDS[FIELDS[0]]).any()
                or (temperature <= THRESHOLDS[FIELDS[1]]).any()
                or (precipitation >= THRESHOLDS[FIELDS[2]]).any())


def route_features(values, points, offsets, departure, issue, speed):
    if not np.isfinite(values).all():
        raise WeatherUnavailable("В прогоне IFS не хватает данных для одной или нескольких точек маршрута.")
    gust, temperature, precipitation = values.T
    season = 2 * np.pi * (departure.dayofyear - 1) / 365.25
    return dict(zip(FEATURES, (
        float(gust.max()), float(temperature.min()), float(precipitation.max()),
        float(gust.mean()), float(temperature.mean()), float(precipitation.mean()),
        float(offsets[-1]), float(offsets[-1] / speed), len(points),
        float(np.mean([p[0] for p in points])), (departure - issue).total_seconds() / 3600,
        float(np.sin(season)), float(np.cos(season)),
    ), strict=True))


def available_issue(decision: pd.Timestamp) -> pd.Timestamp:
    return (decision - timedelta(hours=AVAILABILITY_HOURS)).floor("6h")
