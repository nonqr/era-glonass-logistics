"""Погодно-ландшафтное правило V1.0 (архитектура §4): совместный сигнал «поток × гребень».

Реализовано то, что описано в спецификации, и только это:
  * направление воздушного потока сравнивается с ориентацией гребня и положением участка
    относительно него (наветренный/подветренный склон);
  * результат — один из трёх сигналов: «Требуется проверка участка», «Совместный сигнал
    не выявлен», «Недостаточно данных» (например, устаревший снимок);
  * подветренность сама по себе не устанавливает турбулентность: сигнал означает «нужна
    проверка», а критерии пригодности окна подтверждает эксплуатант.

Профили гребней в стенде синтетические (как и в спецификации). Реальные данные требуют
модели рельефа и подтверждения оператором — это ограничение MVP.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import List, Optional, Tuple

CROSS_MIN_DEG = 45.0        # поток должен идти не ближе 45° к оси гребня
LEE_MIN_DEG = 45.0          # и не дальше 45° от нормали склона участка
SLOPE_BUFFER_KM = 5.0       # участок «у гребня»: не дальше 5 км от оси


class Signal(str, Enum):
    CHECK_REQUIRED = "CHECK_REQUIRED"      # «Требуется проверка участка»
    NO_SIGNAL = "NO_SIGNAL"                # «Совместный сигнал не выявлен»
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"  # «Недостаточно данных»


SIGNAL_LABEL = {
    Signal.CHECK_REQUIRED: "Требуется проверка участка",
    Signal.NO_SIGNAL: "Совместный сигнал не выявлен",
    Signal.INSUFFICIENT_DATA: "Недостаточно данных",
}


@dataclass(frozen=True)
class RidgeSegment:
    id: str
    name: str
    p1: Tuple[float, float]       # (lat, lng)
    p2: Tuple[float, float]
    source: str = "synthetic_demo"
    note: str = "Синтетический профиль для демонстрации правила; реальные данные подтверждает оператор."

    @property
    def axis_deg(self) -> float:
        """Ориентация оси гребня, 0–180° (направление север = 0)."""
        dy = (self.p2[0] - self.p1[0]) * 110.57
        dx = (self.p2[1] - self.p1[1]) * 111.32 * math.cos(math.radians((self.p1[0] + self.p2[0]) / 2))
        return math.degrees(math.atan2(dx, dy)) % 180.0


def _angle_diff(a: float, b: float) -> float:
    d = (a - b + 180.0) % 360.0 - 180.0
    return abs(d)


def wind_signal(wind_from_deg: float, ridge_axis_deg: float, slope_normal_deg: float,
                data_fresh: bool = True) -> Signal:
    """Правило участка у гребня.

    Поток идёт «в» направлении f = ветер_откуда + 180°. Сигнал, если одновременно:
    1) поток пересекает гребень (угол к оси ≥ 45°), и
    2) поток направлен на склон участка (угол к нормали склона ≤ 45°) — участок подветренный.
    """
    if not data_fresh:
        return Signal.INSUFFICIENT_DATA
    f = (wind_from_deg + 180.0) % 360.0
    cross_ok = abs(math.sin(math.radians(f - ridge_axis_deg))) >= math.sin(math.radians(CROSS_MIN_DEG)) - 1e-9
    lee_ok = _angle_diff(f, slope_normal_deg) <= LEE_MIN_DEG + 1e-9
    return Signal.CHECK_REQUIRED if (cross_ok and lee_ok) else Signal.NO_SIGNAL


def _xy(lat: float, lng: float, lat0: float) -> Tuple[float, float]:
    return lng * 111.32 * math.cos(math.radians(lat0)), lat * 110.57


def _side_normal_deg(ridge: RidgeSegment, lat: float, lng: float) -> float:
    """Азимут нормали гребня в сторону точки (на какой склон она попадает)."""
    lat0 = ridge.p1[0]
    x1, y1 = _xy(*ridge.p1, lat0)
    x2, y2 = _xy(*ridge.p2, lat0)
    px, py = _xy(lat, lng, lat0)
    ux, uy = x2 - x1, y2 - y1
    cross = ux * (py - y1) - uy * (px - x1)         # >0 — слева от направления p1→p2
    # нормаль слева: (-uy, ux)
    nx, ny = (-uy, ux) if cross >= 0 else (uy, -ux)
    return math.degrees(math.atan2(nx, ny)) % 360.0


def _dist_to_ridge_km(ridge: RidgeSegment, lat: float, lng: float) -> float:
    lat0 = ridge.p1[0]
    x1, y1 = _xy(*ridge.p1, lat0)
    x2, y2 = _xy(*ridge.p2, lat0)
    px, py = _xy(lat, lng, lat0)
    ux, uy = x2 - x1, y2 - y1
    L2 = ux * ux + uy * uy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - x1) * ux + (py - y1) * uy) / L2))
    return math.hypot(px - (x1 + t * ux), py - (y1 + t * uy))


def _segments_intersect(a: Tuple[float, float], b: Tuple[float, float],
                        c: Tuple[float, float], d: Tuple[float, float]) -> bool:
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    return o1 * o2 < 0 and o3 * o4 < 0


def site_signal(lat: float, lng: float, ridges: List[RidgeSegment], wind_from_deg: float,
                data_fresh: bool = True) -> Tuple[Signal, str]:
    """Сигнал для участка (точки) у гребня. Вне зоны влияния гребней — «не выявлен»."""
    if not data_fresh:
        return Signal.INSUFFICIENT_DATA, "снимок ветра устарел — вывод по рельефу невозможен"
    best: Tuple[Signal, str] = (Signal.NO_SIGNAL, "рядом нет гребня")
    for r in ridges:
        if _dist_to_ridge_km(r, lat, lng) > SLOPE_BUFFER_KM:
            continue
        n = _side_normal_deg(r, lat, lng)
        s = wind_signal(wind_from_deg, r.axis_deg, n, data_fresh)
        txt = (f"гребень {r.name}: ось {r.axis_deg:.0f}°, склон участка смотрит на {n:.0f}°, "
               f"ветер с {wind_from_deg:.0f}° — {SIGNAL_LABEL[s].lower()}")
        if s == Signal.CHECK_REQUIRED:
            return s, txt
        if s == Signal.INSUFFICIENT_DATA and best[0] == Signal.NO_SIGNAL:
            best = (s, txt)
        elif best[0] == Signal.NO_SIGNAL and best[1] == "рядом нет гребня":
            best = (s, txt)
    return best


def route_signal(a: Tuple[float, float], b: Tuple[float, float], ridges: List[RidgeSegment],
                 wind_from_deg: float, data_fresh: bool = True) -> Tuple[Signal, str]:
    """Сигнал для маршрута a→b: учитывает пересечение гребня и участки у его склонов."""
    result: Tuple[Signal, str] = (Signal.NO_SIGNAL, "гребни не пересекаются")
    for r in ridges:
        lat0 = r.p1[0]
        A, B = _xy(*a, lat0), _xy(*b, lat0)
        R1, R2 = _xy(*r.p1, lat0), _xy(*r.p2, lat0)
        if _segments_intersect(A, B, R1, R2):
            if not data_fresh:
                return Signal.INSUFFICIENT_DATA, f"маршрут пересекает гребень {r.name}, данные устарели"
            sa = wind_signal(wind_from_deg, r.axis_deg, _side_normal_deg(r, *a), True)
            sb = wind_signal(wind_from_deg, r.axis_deg, _side_normal_deg(r, *b), True)
            if Signal.CHECK_REQUIRED in (sa, sb):
                return (Signal.CHECK_REQUIRED,
                        f"маршрут пересекает гребень {r.name} (ось {r.axis_deg:.0f}°); "
                        f"ветер с {wind_from_deg:.0f}° идёт поперёк на подветренный склон")
            result = (Signal.NO_SIGNAL, f"маршрут пересекает гребень {r.name}, но поток вдоль оси или на наветренный склон")
    for pt in (a, b):
        s, txt = site_signal(pt[0], pt[1], ridges, wind_from_deg, data_fresh)
        if s == Signal.CHECK_REQUIRED:
            return s, txt
        if s == Signal.INSUFFICIENT_DATA:
            result = (s, txt)
    return result
