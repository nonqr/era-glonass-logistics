"""Load the CatBoost bundle and score an arbitrary route against an IFS run."""

from datetime import timedelta
import hashlib
import json
from pathlib import Path

from catboost import CatBoostClassifier
import numpy as np
import pandas as pd

from .route_weather import (
    AVAILABILITY_HOURS, FEATURES, FORECAST_HOURS, MODEL, POINTS_PER_REQUEST, THRESHOLDS,
    VERSION, available_issue, batches, event, fetch_weather, route_features,
    route_values, sample_route, utc, weather_times,
)


TARGET = "era5_threshold_exceeded"


class RouteWeatherModel:
    def __init__(self, bundle: Path, cache: Path):
        model_path = bundle / "model.cbm"
        metadata = json.loads((bundle / "model.json").read_text(encoding="utf-8"))
        expected = {
            "schema_version": VERSION, "forecast_model": MODEL, "thresholds": THRESHOLDS,
            "target": TARGET, "features": FEATURES, "availability_lag_h": AVAILABILITY_HOURS,
            "model_sha256": hashlib.sha256(model_path.read_bytes()).hexdigest(),
        }
        if any(metadata.get(key) != value for key, value in expected.items()):
            raise ValueError("Route weather model metadata does not match the scoring schema or model")
        self.classifier = CatBoostClassifier().load_model(str(model_path))
        if self.classifier.feature_names_ != FEATURES:
            raise ValueError("Route weather model features do not match the scoring schema")
        self.metadata = metadata
        self.cache = cache
        self.archive = bundle / "archive_example.json"

    def score(self, waypoints, departure_utc, speed_kmh, decision_utc=None):
        return self.score_candidates([waypoints], departure_utc, speed_kmh, decision_utc)[0]

    def score_candidates(self, routes, departure_utc, speed_kmh, decision_utc=None, *, weather_source=None):
        now = pd.Timestamp.now(tz="UTC")
        decision = now if decision_utc is None else utc(decision_utc)
        departure = utc(departure_utc)
        if decision > now or departure < decision:
            raise ValueError("Момент решения должен быть в прошлом или настоящем и предшествовать вылету.")
        issue = available_issue(decision)
        sampled = [sample_route(route) for route in routes]
        times = [weather_times(departure, offsets, speed_kmh) for _, offsets in sampled]
        arrivals = [departure + timedelta(hours=offsets[-1] / speed_kmh) for _, offsets in sampled]
        if max(arrivals) >= issue + timedelta(hours=FORECAST_HOURS):
            raise ValueError("Маршрут выходит за 48-часовой горизонт прогона IFS.")

        locations = sorted({point for points, _ in sampled for point in points})
        if weather_source is not None:
            forecasts = weather_source(locations, issue)
        else:
            forecasts = self._forecasts(locations, issue)
        return [
            self._score_sample(points, offsets, route_times, forecasts, speed_kmh, departure, issue, arrival)
            for (points, offsets), route_times, arrival in zip(sampled, times, arrivals, strict=True)
        ]

    def _forecasts(self, locations, issue):
        forecasts = {}
        for batch in batches(locations, POINTS_PER_REQUEST):
            forecasts.update(fetch_weather(batch, issue, self.cache, self.archive))
        return forecasts

    def _score_sample(self, points, offsets, times, forecasts, speed_kmh, departure, issue, arrival):
        values = route_values(forecasts, points, times)
        features = route_features(values, points, offsets, departure, issue, speed_kmh)
        inputs = pd.DataFrame([features], columns=FEATURES)
        raw = float(np.clip(self.classifier.predict_proba(inputs, thread_count=2)[0, 1], 1e-6, 1 - 1e-6))
        calibration = self.metadata["calibration"]
        logit = calibration["slope"] * np.log(raw / (1 - raw)) + calibration["intercept"]
        outside = [
            name for name, (low, high) in self.metadata["feature_ranges"].items()
            if not low - 1e-6 <= features[name] <= high + 1e-6
        ]
        return {
            "target": TARGET,
            "probability": float(1 / (1 + np.exp(-np.clip(logit, -700, 700)))),
            "forecast_threshold_exceeded": event(values),
            "forecast_model": MODEL,
            "forecast_issue_utc": issue.isoformat(),
            "assumed_availability_lag_h": AVAILABILITY_HOURS,
            "departure_utc": departure.isoformat(),
            "arrival_utc": arrival.isoformat(),
            "distance_km": features["distance_km"],
            "sampled_points": len(points),
            "outside_training_ranges": outside,
            "thresholds": THRESHOLDS,
            "forecast_extremes": {name: features[name] for name in FEATURES[:3]},
        }
