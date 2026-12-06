"""Compare the two demonstration corridors for a Yakutsk pilot delivery."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

import pandas as pd

from .route_weather import FIELDS, FORECAST_HOURS

if TYPE_CHECKING:
    from .route_inference import RouteWeatherModel


PilotWeather = Literal["gusts", "snow", "forecast"]
YAKUTSK_TIME = ZoneInfo("Asia/Yakutsk")
HUB = (62.03, 129.73)
DIRECT_CROSSING = (61.997, 129.820)
BYPASS_CROSSINGS = {"north": (62.031, 129.866), "south": (61.959, 129.794)}
# Approximate positions for the pilot schematic, in the same order as the four map pins.
PICKUPS = (
    ((61.973, 129.909), "north"),
    ((61.964, 129.914), "north"),
    ((61.956, 129.916), "south"),
    ((61.948, 129.921), "south"),
)
SPEED_KMH = 60


def demo_weather(points, issue, scenario: PilotWeather):
    hours = pd.date_range(issue, periods=FORECAST_HOURS, freq="h")
    forecasts = {}
    for point in points:
        gust, temperature, precipitation = 5.0, -18.0, 0.1
        if scenario == "gusts" and point == DIRECT_CROSSING:
            gust = 22.0
        if scenario == "snow" and point in BYPASS_CROSSINGS.values():
            temperature, precipitation = -27.0, 4.0
        forecasts[point] = pd.DataFrame(
            dict(zip(FIELDS, (gust, temperature, precipitation), strict=True)), index=hours
        )
    return forecasts


def recommend_pilot_route(model: RouteWeatherModel, destination: int, scenario: PilotWeather):
    endpoint, bypass_side = PICKUPS[destination - 1]
    routes = [(HUB, crossing, endpoint) for crossing in (DIRECT_CROSSING, BYPASS_CROSSINGS[bypass_side])]
    forecast = scenario == "forecast"
    if forecast:
        decision = pd.Timestamp.now(tz="UTC")
        departure = (decision + timedelta(minutes=1)).ceil("15min")
        scores = model.score_candidates(routes, departure, SPEED_KMH, decision)
    else:
        departure = pd.Timestamp("2025-12-10 13:40", tz=YAKUTSK_TIME)
        decision = departure - timedelta(hours=1)
        scores = model.score_candidates(
            routes, departure, SPEED_KMH, decision,
            weather_source=lambda points, issue: demo_weather(points, issue, scenario),
        )
    best = min(
        range(len(scores)),
        key=lambda index: (scores[index]["probability"], scores[index]["distance_km"]),
    )
    return {
        "scenario": scenario,
        "recommended": best,
        "departure_local": departure.tz_convert(YAKUTSK_TIME).strftime("%H:%M"),
        "variants": [{
            "probability": score["probability"],
            "forecast_threshold_exceeded": score["forecast_threshold_exceeded"],
            "forecast_extremes": score["forecast_extremes"],
            "outside_training_ranges": score["outside_training_ranges"],
            "distance_km": score["distance_km"],
            "flight_minutes": round(score["distance_km"] / SPEED_KMH * 60),
        } for score in scores],
    }
