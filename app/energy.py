"""Энергетическая модель: расчёт потребления, дальности, резерва для конкретного БАС.

Модель упрощённая (кубическая аппроксимация мощности, линейный набор высоты),
но честная: все допущения явны, параметры передаются извне, результаты помечены
как «расчётная оценка».
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class UASProfile:
    """Технические характеристики конкретного БАС."""
    model: str
    mtom_kg: float              # максимальная взлётная масса, кг
    max_payload_kg: float       # максимальная масса груза, кг
    battery_wh: float           # ёмкость АКБ, Вт·ч
    cruise_mps: float           # крейсерская скорость, м/с
    max_wind_mps: float         # максимально допустимый ветер, м/с
    max_gust_mps: float         # максимально допустимый порыв, м/с
    temp_range_c: Tuple[float, float]  # рабочий диапазон температур
    hover_watts: float          # мощность в зависании, Вт
    cruise_watts: float         # мощность в горизонтальном полёте, Вт
    climb_wmps: float           # дополнительная мощность на подъём: Вт/(м/с)
    ip_rating: Optional[str] = None   # степень защиты от осадков
    min_visibility_m: float = 500     # минимальная видимость для полёта, м
    max_range_m: float = 20000        # максимальная дальность на одном заряде, м
    reserve_pct: float = 20.0         # обязательный остаток энергии в конце, %


# Синтетические параметры для сравнения двух классов на карте погоды.
DEFAULT_DEMO_UAS = "demo-cargo-15kg"
DEMO_UAS: dict[str, UASProfile] = {
    DEFAULT_DEMO_UAS: UASProfile(
        model="Зимний дрон до 15 кг",
        mtom_kg=40, max_payload_kg=15, battery_wh=2500, cruise_mps=13,
        max_wind_mps=10, max_gust_mps=14, temp_range_c=(-40, 45),
        hover_watts=3500, cruise_watts=2400, climb_wmps=750,
        ip_rating="IP43", min_visibility_m=800, max_range_m=18000, reserve_pct=20,
    ),
    "demo-cargo-40kg": UASProfile(
        model="Зимний дрон до 40 кг",
        mtom_kg=92, max_payload_kg=40, battery_wh=6200, cruise_mps=16,
        max_wind_mps=14, max_gust_mps=18, temp_range_c=(-45, 45),
        hover_watts=8000, cruise_watts=5400, climb_wmps=1650,
        ip_rating="IP44", min_visibility_m=700, max_range_m=28000, reserve_pct=20,
    ),
}


def payload_block(profile: UASProfile, payload_kg: float) -> str | None:
    if payload_kg > profile.max_payload_kg:
        return f"Груз {payload_kg:g} кг превышает предел {profile.max_payload_kg:g} кг для выбранного дрона."
    return None


def _air_density(temp_c: float, pressure_hpa: float, humidity_pct: float = 60) -> float:
    """Плотность воздуха, кг/м³."""
    T = temp_c + 273.15
    p = pressure_hpa * 100
    # давление насыщенного пара
    pv = humidity_pct / 100 * 6.1078e2 * math.exp(17.27 * temp_c / (temp_c + 237.3))
    Rd, Rv = 287.05, 461.5
    return (p - pv) / (Rd * T) + pv / (Rv * T)


def _battery_efficiency(temp_c: float) -> float:
    """Коэф. ёмкости АКБ при температуре (1.0 = номинал). Линейная аппроксимация."""
    if temp_c >= 20:
        return 1.0
    if temp_c >= 0:
        return 1.0 - (20 - temp_c) * 0.005   # -0.5% на каждый градус ниже +20
    return max(0.6, 1.0 - 0.10 - abs(temp_c) * 0.01)  # ниже 0: резкое падение


def wind_components(craft_bearing_deg: float, wind_dir_from_deg: float,
                    wind_mps: float) -> Tuple[float, float]:
    """Встречный и боковой ветер (м/с).
    Положительный headwind — против движения (замедляет).
    Отрицательный headwind — попутный (ускоряет).
    wind_dir_from_deg: откуда дует ветер (стандартное метеорологическое соглашение).
    """
    delta = math.radians(craft_bearing_deg - wind_dir_from_deg)
    headwind = wind_mps * math.cos(delta)
    crosswind = abs(wind_mps * math.sin(delta))
    return headwind, crosswind


@dataclass
class LegEnergy:
    """Энергобаланс одного участка маршрута."""
    distance_m: float
    elevation_gain_m: float
    flight_time_sec: float
    energy_wh: float
    effective_speed_mps: float
    wind_headwind_mps: float
    wind_crosswind_mps: float


def leg_energy(profile: UASProfile, payload_kg: float,
               distance_m: float, elevation_gain_m: float,
               wind_mps: float, wind_dir_deg: float,
               bearing_deg: float, temp_c: float,
               pressure_hpa: float = 1013.25) -> LegEnergy:
    """Энергопотребление одного участка маршрута.

    Все расчёты — оценочные; результат помечается как «расчётная оценка».
    """
    headwind, crosswind = wind_components(bearing_deg, wind_dir_deg, wind_mps)
    rho = _air_density(temp_c, pressure_hpa)
    rho_ratio = rho / 1.225  # к стандартной атмосфере

    # Эффективная скорость над землёй с учётом встречного ветра
    effective_spd = max(profile.cruise_mps - headwind, 1.5)

    # Корректировка мощности на плотность воздуха и нагрузку
    load_ratio = (profile.mtom_kg + payload_kg) / profile.mtom_kg
    # мощность ≈ P ∝ 1/sqrt(rho) при постоянной подъёмной силе
    power_factor = load_ratio * (1 / math.sqrt(max(rho_ratio, 0.5)))
    cruise_w = profile.cruise_watts * power_factor

    flight_time_sec = distance_m / effective_spd
    energy_cruise_wh = cruise_w * flight_time_sec / 3600

    # Набор высоты
    if elevation_gain_m > 0:
        climb_rate_mps = profile.climb_wmps / max(profile.climb_wmps, 1) * 2.0
        climb_time_sec = elevation_gain_m / max(climb_rate_mps, 0.5)
        energy_climb_wh = (profile.cruise_watts + profile.climb_wmps * climb_rate_mps) * climb_time_sec / 3600
    else:
        energy_climb_wh = 0

    total_wh = energy_cruise_wh + energy_climb_wh
    # АКБ-поправка
    batt_eff = _battery_efficiency(temp_c)
    total_wh_actual = total_wh / max(batt_eff, 0.5)

    return LegEnergy(
        distance_m=distance_m, elevation_gain_m=elevation_gain_m,
        flight_time_sec=flight_time_sec, energy_wh=total_wh_actual,
        effective_speed_mps=effective_spd,
        wind_headwind_mps=headwind, wind_crosswind_mps=crosswind,
    )


@dataclass
class RouteEnergy:
    """Итоговый энергобаланс маршрута."""
    total_distance_m: float
    total_time_sec: float
    total_energy_wh: float
    reserve_wh: float
    usable_wh: float
    can_complete: bool
    battery_at_arrival_pct: float
    legs: List[LegEnergy]
    warnings: List[str] = field(default_factory=list)
    uncertainty_note: str = "расчётная оценка, ±15–30% в зависимости от реальных условий"


def route_energy(profile: UASProfile, payload_kg: float,
                 legs_params: List[dict],     # [{dist_m, elev_gain_m, wind_mps, wind_dir, bearing, temp_c, pressure_hpa?}]
                 ) -> RouteEnergy:
    """Расчёт полного маршрута по участкам."""
    warnings = []
    reserve_wh = profile.battery_wh * profile.reserve_pct / 100
    usable_wh = profile.battery_wh - reserve_wh
    total_wh = 0.0
    total_dist = 0.0
    total_time = 0.0
    computed_legs = []

    for lp in legs_params:
        leg = leg_energy(
            profile=profile, payload_kg=payload_kg,
            distance_m=lp["dist_m"], elevation_gain_m=lp.get("elev_gain_m", 0),
            wind_mps=lp.get("wind_mps", 0), wind_dir_deg=lp.get("wind_dir", 0),
            bearing_deg=lp.get("bearing", 0), temp_c=lp.get("temp_c", 15),
            pressure_hpa=lp.get("pressure_hpa", 1013.25),
        )
        computed_legs.append(leg)
        total_wh += leg.energy_wh
        total_dist += leg.distance_m
        total_time += leg.flight_time_sec

    batt_remaining_pct = max(0, (profile.battery_wh - total_wh) / profile.battery_wh * 100)
    can_complete = total_wh <= usable_wh

    if not can_complete:
        warnings.append(f"Недостаточно заряда: требуется {total_wh:.0f} Вт·ч, "
                        f"доступно {usable_wh:.0f} Вт·ч (резерв {reserve_wh:.0f} Вт·ч).")
    if batt_remaining_pct < profile.reserve_pct + 5:
        warnings.append(f"Запас заряда мал: ожидается {batt_remaining_pct:.0f}% по прибытии.")

    return RouteEnergy(
        total_distance_m=total_dist, total_time_sec=total_time,
        total_energy_wh=total_wh, reserve_wh=reserve_wh, usable_wh=usable_wh,
        can_complete=can_complete, battery_at_arrival_pct=batt_remaining_pct,
        legs=computed_legs, warnings=warnings,
    )
