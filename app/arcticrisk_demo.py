"""Read-only replay of held-out ArcticRisk cases with live CatBoost inference."""

import json
from pathlib import Path

import pandas as pd
from catboost import CatBoostClassifier, CatBoostRegressor

from arcticrisk.ml import FEATURES, pool


CASES = {
    "calm": ("representative-20260823T03", "Спокойная погода"),
    "wind": ("representative-20260716T08", "Порывистый ветер"),
    "cold": ("representative-20260109T13", "Сильный мороз"),
}
ACTIONS = ("as_scheduled", "delay", "reserve")
METADATA = [
    "delivery_id", "weather_data_origin", "planned_departure_time", "forecast_issue_time",
    "forecast_model", "simulator_version",
]


class ArcticRiskDemo:
    def __init__(self, data_root: Path):
        processed = data_root / "processed"
        route = json.loads((processed / "route.json").read_text(encoding="utf-8"))
        self.route = {
            key: route[key]
            for key in (
                "route_distance_km", "geodesic_distance_km", "reserve_road_distance_km",
                "reserve_nominal_driving_time_min", "terrain_elevation_range_m", "time_zone",
            )
        }
        rows = pd.read_parquet(data_root / "splits/test.parquet", columns=[*FEATURES, *METADATA])
        rows = rows.loc[rows.weather_data_origin.eq("archived_forecast")].set_index("delivery_id")
        self.cases = {}
        for key, (delivery_id, label) in CASES.items():
            case = rows.loc[[delivery_id]].set_index("action", drop=False)
            if not case.index.is_unique or set(case.index) != set(ACTIONS):
                raise ValueError(f"ArcticRisk case {delivery_id} must contain the three planned actions")
            self.cases[key] = (label, case.loc[list(ACTIONS)])
        self.late = CatBoostClassifier()
        self.duration = CatBoostRegressor()
        self.energy = CatBoostRegressor()
        for name, model in (("late", self.late), ("duration", self.duration), ("energy", self.energy)):
            model.load_model(str(processed / f"catboost_{name}.cbm"))
            if model.feature_names_ != FEATURES:
                raise ValueError(f"The {name} model does not match the ArcticRisk feature list")

    def info(self) -> dict:
        return {
            "route": self.route,
            "cases": [{"id": case_id, "label": label} for case_id, (label, _) in self.cases.items()],
        }

    def score(self, case_id: str, deadline_min: float | None = None) -> dict:
        label, original = self.cases[case_id]
        frame = original.copy()
        if deadline_min is not None:
            frame["time_to_deadline_min"] = deadline_min
        inputs = pool(frame)
        probabilities = self.late.predict_proba(inputs, thread_count=2)[:, 1]
        durations = self.duration.predict(inputs, thread_count=2)
        flight_actions = ["as_scheduled", "delay"]
        energies = dict(zip(flight_actions, self.energy.predict(pool(frame.loc[flight_actions]), thread_count=2), strict=True))
        options = [
            {
                "action": action,
                "late_probability": float(probability),
                "duration_min_if_completed": float(duration),
                "energy_wh_if_flown": float(energies[action]) if action in energies else None,
            }
            for action, probability, duration in zip(ACTIONS, probabilities, durations, strict=True)
        ]
        row = frame.iloc[0]
        return {
            "case_id": case_id,
            "label": label,
            "aircraft_id": row.aircraft_id,
            "weather_origin": row.weather_data_origin,
            "weather_model": row.forecast_model,
            "forecast_issue_utc": row.forecast_issue_time.isoformat(),
            "planned_departure_utc": row.planned_departure_time.isoformat(),
            "simulator_version": row.simulator_version,
            "time_to_deadline_min": float(row.time_to_deadline_min),
            "original_deadline_min": float(original.iloc[0].time_to_deadline_min),
            "temperature_c": float(row.temperature_mean_c),
            "gust_ms": float(row.wind_gust_max_ms),
            "headwind_ms": float(row.headwind_mean_ms),
            "payload_kg": float(row.payload_kg),
            "reserve_available": bool(row.reserve_available),
            "options": options,
        }
