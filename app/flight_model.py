"""Физическая модель рейса, погодные сценарии и достижимость (V3.0 §6.2, §6А).

Что моделируется (всё считается из паспорта типа БАС, а не из номинального круга):
  * круговой рейс «порт → поселение → порт» с возвратом и энергетическим резервом 20 %;
  * рейс «порт → порт» с подзарядкой на втором конце (каждое плечо отдельно);
  * ветер: дальность считается через эквивалентный путь в штиль (встречный ветер на
    одном плече, попутный на другом), порывы и видимость — через ограничения паспорта;
  * грузоподъёмность на плечо зависит от дальности (кривая «нагрузка → дальность»);
  * зарядка: время, энергия из сети с КПД, требуемая мощность зарядного места.

Допущения (явные, меняются параметрами модуля): резерв 20 %, глубина заряда 80 %,
КПД зарядки 90 %, погрузка/выгрузка 10 мин на конце, окно работы 08–18, 25 рабочих дней,
коэффициент загрузки борта 0,7. Погода — сценарий, а не прогноз: данные синтетические.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from app.domain_v3 import AircraftType

# --- Явные допущения -------------------------------------------------------
RESERVE_FRACTION = 0.20          # V2.0 §6А: энергетический резерв 20 %
HANDLING_MIN = 10.0              # погрузка/выгрузка на каждом конце цикла, мин
CHARGE_EFFICIENCY = 0.90         # КПД зарядки: из сети берётся E / 0,9
CHARGE_DOD = 0.80                # типичный заряд 20→100 %
OP_WINDOW_START_H = 8            # окно полётов
OP_WINDOW_END_H = 18
WORK_DAYS = 25
UTILIZATION_CAP = 0.70           # доля окна, пригодная для полётов (расписание, простои)
MIN_USEFUL_PAYLOAD_KG = 0.5
MONTH_WINDOW_HOURS = (OP_WINDOW_END_H - OP_WINDOW_START_H) * WORK_DAYS   # 250 ч


# ---------------------------------------------------------------------------
# Погодные сценарии
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WeatherScenario:
    id: str
    name: str
    wind_mps: float
    gust_mps: float
    wind_from_deg: float            # метеорологическое направление: откуда дует ветер
    visibility_m: float = 10_000.0
    temp_c: float = 10.0
    data_fresh: bool = True
    source: str = "scenario_assumption"

    def to_dict(self) -> Dict:
        return {"id": self.id, "name": self.name, "wind_mps": self.wind_mps,
                "gust_mps": self.gust_mps, "wind_from_deg": self.wind_from_deg,
                "visibility_m": self.visibility_m, "temp_c": self.temp_c,
                "data_fresh": self.data_fresh, "source": self.source}


WEATHER_SCENARIOS: Dict[str, WeatherScenario] = {w.id: w for w in [
    WeatherScenario("calm", "Штиль/слабый ветер (4 м/с, юг)", 4.0, 6.0, 180.0),
    WeatherScenario("wind_west", "Западный ветер 9 м/с", 9.0, 12.0, 270.0),
    WeatherScenario("wind_north", "Северный ветер 9 м/с", 9.0, 12.0, 0.0),
    WeatherScenario("wind_east", "Восточный ветер 9 м/с", 9.0, 12.0, 90.0),
    WeatherScenario("storm", "Шторм 14 м/с (порывы 20)", 14.0, 20.0, 270.0),
    WeatherScenario("fog", "Туман (видимость 400 м, ветер 3 м/с)", 3.0, 4.0, 180.0,
                    visibility_m=400.0),
]}
DEFAULT_WEATHER_ID = "calm"


def get_weather(weather_id: Optional[str]) -> WeatherScenario:
    wid = weather_id or DEFAULT_WEATHER_ID
    if wid not in WEATHER_SCENARIOS:
        raise KeyError(f"неизвестный погодный сценарий: {wid}")
    return WEATHER_SCENARIOS[wid]


def hourly_conditions(sc: WeatherScenario, hours: int, seed: int = 0) -> List[Dict[str, float]]:
    """Почасовые условия: суточный ход ветра + воспроизводимый шум (seed).

    Это синтетический ряд для сценария; он не выдаётся за прогноз реальной погоды.
    """
    rng = random.Random(seed * 7919 + 13)
    sigma = 0.25
    out: List[Dict[str, float]] = []
    ratio = (sc.gust_mps / sc.wind_mps) if sc.wind_mps > 0 else 1.0
    for h in range(hours):
        hod = h % 24
        diurnal = 1.0 + 0.35 * math.sin(2 * math.pi * (hod - 9) / 24.0)
        noise = math.exp(sigma * rng.gauss(0, 1) - sigma * sigma / 2)
        wind = sc.wind_mps * diurnal * noise
        vis = sc.visibility_m
        if sc.visibility_m < 5_000 and OP_WINDOW_START_H <= hod < OP_WINDOW_END_H:
            vis = sc.visibility_m * (1.0 + 2.5 * max(0.0, math.sin(math.pi * (hod - 8) / 10.0)))
        out.append({"wind": wind, "gust": wind * ratio, "vis": vis, "temp": sc.temp_c})
    return out


def is_flyable(atype: AircraftType, cond: Dict[str, float]) -> bool:
    lo, hi = atype.temp_range_c
    return (cond["wind"] <= atype.max_wind_mps and cond["gust"] <= atype.max_gust_mps
            and cond["vis"] >= atype.min_visibility_m and lo <= cond["temp"] <= hi)


_SHARE_CACHE: Dict[Tuple, float] = {}


def flyable_share(atype: AircraftType, sc: WeatherScenario, seed: int = 0) -> float:
    """Доля часов окна работы, в которые тип БАС допущен по паспортным пределам."""
    key = (atype.id, sc.id, sc.wind_mps, sc.gust_mps, sc.visibility_m, sc.temp_c, seed)
    if key in _SHARE_CACHE:
        return _SHARE_CACHE[key]
    conds = hourly_conditions(sc, WORK_DAYS * 24, seed)
    ok = tot = 0
    for h, c in enumerate(conds):
        if OP_WINDOW_START_H <= h % 24 < OP_WINDOW_END_H:
            tot += 1
            ok += 1 if is_flyable(atype, c) else 0
    share = ok / tot if tot else 0.0
    _SHARE_CACHE[key] = share
    return share


def monthly_aircraft_hours(atype: AircraftType, sc: WeatherScenario, seed: int = 0) -> float:
    """Плановый ресурс одного борта в месяц, ч (окно × допуск по погоде × загрузка)."""
    return MONTH_WINDOW_HOURS * flyable_share(atype, sc, seed) * UTILIZATION_CAP


# ---------------------------------------------------------------------------
# Дальность, нагрузка, энергия
# ---------------------------------------------------------------------------

def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(min(1.0, math.sqrt(a)))


def _curve(atype: AircraftType) -> List[Tuple[float, float]]:
    c = sorted(atype.range_payload_curve)
    return c if c else [(0.0, atype.max_range_m / 1000.0), (atype.max_payload_kg, atype.max_range_m / 1000.0)]


def range_at_payload(atype: AircraftType, payload_kg: float) -> float:
    """Полная дальность на заряде (км) при данной нагрузке; кусочно-линейная кривая паспорта."""
    c = _curve(atype)
    if payload_kg <= c[0][0]:
        return c[0][1]
    if payload_kg >= c[-1][0]:
        return c[-1][1]
    for (p0, r0), (p1, r1) in zip(c, c[1:]):
        if p0 <= payload_kg <= p1:
            return r0 + (payload_kg - p0) / (p1 - p0) * (r1 - r0)
    return c[-1][1]


def payload_for_range(atype: AircraftType, need_km: float) -> float:
    """Максимальная нагрузка (кг), при которой полная дальность не меньше need_km."""
    c = _curve(atype)
    if need_km > c[0][1] + 1e-9:
        return 0.0
    cap = atype.max_payload_kg
    if need_km <= c[-1][1] + 1e-9:
        return min(c[-1][0], cap)
    for (p0, r0), (p1, r1) in zip(c, c[1:]):
        if r0 >= need_km >= r1:
            if r0 == r1:
                return min(p1, cap)
            return min(p0 + (r0 - need_km) / (r0 - r1) * (p1 - p0), cap)
    return 0.0


def charger_kw(atype: AircraftType) -> float:
    """Мощность из сети, нужная зарядному месту для заряда 20→100 % за паспортное время."""
    return CHARGE_DOD * (atype.battery_wh / 1000.0) / (atype.charge_time_min / 60.0) / CHARGE_EFFICIENCY


def charge_hours(atype: AircraftType, energy_kwh: float) -> float:
    full = CHARGE_DOD * atype.battery_wh / 1000.0
    return (atype.charge_time_min / 60.0) * (energy_kwh / full) if full > 0 else 0.0


@dataclass
class LinkMetrics:
    feasible: bool
    reason: str
    kind: str                       # RT — круговой рейс; PP — порт↔порт с подзарядкой
    dist_km: float
    payload_kg: float = 0.0         # максимальная нагрузка на плечо
    equiv_km: float = 0.0           # эквивалентный путь в штиль (с учётом ветра), без резерва
    t_flight_h: float = 0.0         # полное лётное время цикла (туда и обратно)
    t_cycle_h: float = 0.0          # занятость борта: полёт + погрузка + зарядка
    energy_kwh: float = 0.0         # расход энергии аккумулятора за цикл
    energy_grid_kwh: float = 0.0    # энергия из сети с учётом КПД зарядки
    charge_h: float = 0.0           # время зарядки за цикл
    extra: Dict = field(default_factory=dict)


def link_metrics(atype: AircraftType, dist_km: float, wind_mps: float, kind: str = "RT",
                 reserve: float = RESERVE_FRACTION, payload_cap_kg: Optional[float] = None) -> LinkMetrics:
    """Достижимость и параметры цикла для дальности dist_km одного плеча.

    RT: путь туда и обратно с одной зарядки, ветер встречный в одну сторону и попутный в другую.
    PP: одно плечо между зарядными портами, берётся встречный ветер (худший случай).
    """
    v = atype.cruise_mps
    w = max(0.0, wind_mps)
    if w >= v:
        return LinkMetrics(False, f"ветер {w:.1f} м/с не меньше крейсерской скорости {v:.0f} м/с", kind, dist_km)
    if kind == "RT":
        equiv = 2.0 * dist_km * v * v / (v * v - w * w)
        t_flight = dist_km / ((v - w) * 3.6) + dist_km / ((v + w) * 3.6)
    else:
        equiv = dist_km * v / (v - w)
        t_flight = 2.0 * dist_km / ((v - w) * 3.6)       # оба плеча: худший случай
        equiv_cycle = 2.0 * equiv
    need = equiv * (1.0 + reserve)
    payload = payload_for_range(atype, need)
    if payload_cap_kg is not None:
        payload = min(payload, payload_cap_kg)
    if payload < MIN_USEFUL_PAYLOAD_KG:
        r0 = range_at_payload(atype, 0.0)
        return LinkMetrics(False,
                           f"{'круговой рейс' if kind == 'RT' else 'плечо'} {need:.1f} км с резервом "
                           f"{reserve * 100:.0f}% > дальность {r0:.0f} км без нагрузки",
                           kind, dist_km, equiv_km=equiv)
    rng = range_at_payload(atype, payload)
    batt = atype.battery_wh / 1000.0
    if kind == "RT":
        energy = batt * equiv / rng
    else:
        energy = batt * equiv_cycle / rng                  # два плеча
    grid = energy / CHARGE_EFFICIENCY
    ch = charge_hours(atype, energy)
    t_cycle = t_flight + 2 * HANDLING_MIN / 60.0 + ch
    return LinkMetrics(True, "", kind, dist_km, payload, equiv, t_flight, t_cycle, energy, grid, ch)


def cycle_energy_kwh(atype: AircraftType, equiv_total_km: float, payload_kg: float) -> float:
    """Расход аккумулятора за цикл при фактической нагрузке (эквивалентный путь за весь цикл)."""
    rng = range_at_payload(atype, payload_kg)
    return atype.battery_wh / 1000.0 * equiv_total_km / rng if rng > 0 else 0.0
