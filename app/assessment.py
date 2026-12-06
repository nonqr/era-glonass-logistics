"""Оценка эксплуатационной пригодности территории для конкретного БАС.

Уровни: green | yellow | orange | red | gray
Критические нарушения не компенсируются хорошими значениями других параметров.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.energy import UASProfile, wind_components, _air_density, payload_block
from app.weather import describe_weather
import math


@dataclass
class ZoneAssessment:
    level: str                     # green | yellow | orange | red | gray
    score: float                   # 0..1, только для информации (не для компенсации)
    hard_blocks: List[str]         # критические нарушения
    warnings: List[str]            # существенные ограничения
    factors: List[dict]            # [{name, value, impact, source}]
    data_quality: str              # good | degraded | stale | missing
    data_gaps: List[str]           # чего не хватает


def assess_zone(uas: UASProfile, payload_kg: float,
                weather: Optional[dict] = None,
                elevation_m: float = 0,
                airspace: Optional[dict] = None,
                temp_c: Optional[float] = None,
                wind_mps: Optional[float] = None,
                gust_mps: Optional[float] = None,
                visibility_m: Optional[float] = None,
                weather_code: Optional[int] = None,
                pressure_hpa: Optional[float] = None,
                humidity_pct: Optional[float] = None,
                bearing_deg: float = 0,
                wind_dir_deg: float = 0,
                ) -> ZoneAssessment:
    """Оценить одну точку/зону для конкретного БАС в текущих условиях."""
    overload = payload_block(uas, payload_kg)
    hard_blocks = [overload] if overload else []
    warnings = []
    factors = [{"name": "Масса груза", "value": f"{payload_kg:g} из {uas.max_payload_kg:g} кг",
                "impact": "hard_block" if overload else "ok"}]
    gaps = []

    if weather is None and temp_c is None:
        return ZoneAssessment(
            level="red" if overload else "gray", score=0.0 if overload else 0.5, hard_blocks=hard_blocks,
            warnings=["Нет погодных данных для этой точки"],
            factors=factors, data_quality="missing",
            data_gaps=["температура", "ветер", "видимость"],
        )

    # --- получаем значения из weather-dict или явных параметров ---
    if weather:
        cur = weather.get("current", weather)
        temp_c = temp_c if temp_c is not None else cur.get("temperature_2m")
        wind_mps = wind_mps if wind_mps is not None else cur.get("wind_speed_10m")
        gust_mps = gust_mps if gust_mps is not None else cur.get("wind_gusts_10m")
        visibility_m = visibility_m if visibility_m is not None else cur.get("visibility")
        weather_code = weather_code if weather_code is not None else cur.get("weather_code")
        pressure_hpa = pressure_hpa if pressure_hpa is not None else cur.get("pressure_msl")
        humidity_pct = humidity_pct if humidity_pct is not None else cur.get("relative_humidity_2m")

    data_quality = "good"
    if weather and weather.get("_cache_status") == "stale":
        data_quality = "stale"
        warnings.append("Погодные данные устаревшие (кеш). Требуется проверка.")

    if temp_c is None:
        gaps.append("температура")
        data_quality = "degraded"
    if wind_mps is None:
        gaps.append("ветер")
        data_quality = "missing" if data_quality != "missing" else "missing"

    # --- ограничения воздушного пространства ---
    if airspace is not None:
        if airspace.get("prohibited"):
            hard_blocks.append("Зона запрещена для полётов")
        if airspace.get("restricted"):
            warnings.append("Ограниченная зона — требуется разрешение")
        if airspace.get("requires_verification"):
            warnings.append("Данные по зоне воздушного пространства отсутствуют — статус «Требуется проверка»")
    else:
        gaps.append("ограничения ВП")
        warnings.append("Информация об ограничениях воздушного пространства отсутствует — требуется проверка")

    # --- температура ---
    if temp_c is not None:
        tmin, tmax = uas.temp_range_c
        if temp_c < tmin:
            hard_blocks.append(f"Температура {temp_c:.1f}°C ниже допустимого минимума {tmin}°C")
        elif temp_c > tmax:
            hard_blocks.append(f"Температура {temp_c:.1f}°C выше допустимого максимума {tmax}°C")
        elif temp_c < tmin + 5:
            warnings.append(f"Температура {temp_c:.1f}°C близка к минимуму {tmin}°C")
        factors.append({"name": "Температура", "value": f"{temp_c:.1f}°C",
                        "impact": "hard_block" if temp_c < tmin or temp_c > tmax else "ok"})

    # --- ветер ---
    if wind_mps is not None:
        headwind, crosswind = wind_components(bearing_deg, wind_dir_deg, wind_mps)
        if wind_mps > uas.max_wind_mps:
            hard_blocks.append(f"Скорость ветра {wind_mps:.1f} м/с превышает допустимую {uas.max_wind_mps} м/с")
        elif wind_mps > uas.max_wind_mps * 0.75:
            warnings.append(f"Ветер {wind_mps:.1f} м/с — близко к предельному ({uas.max_wind_mps} м/с)")
        factors.append({"name": "Ветер", "value": f"{wind_mps:.1f} м/с (встречн. {headwind:.1f})",
                        "impact": "hard_block" if wind_mps > uas.max_wind_mps else
                                  "warning" if wind_mps > uas.max_wind_mps * 0.75 else "ok"})

    if gust_mps is not None:
        if gust_mps > uas.max_gust_mps:
            hard_blocks.append(f"Порывы {gust_mps:.1f} м/с превышают допустимые {uas.max_gust_mps} м/с")
        elif gust_mps > uas.max_gust_mps * 0.8:
            warnings.append(f"Порывы {gust_mps:.1f} м/с близки к предельным ({uas.max_gust_mps} м/с)")
        factors.append({"name": "Порывы", "value": f"{gust_mps:.1f} м/с",
                        "impact": "hard_block" if gust_mps > uas.max_gust_mps else
                                  "warning" if gust_mps > uas.max_gust_mps * 0.8 else "ok"})

    # --- видимость ---
    if visibility_m is not None:
        if visibility_m < uas.min_visibility_m:
            hard_blocks.append(f"Видимость {visibility_m:.0f} м ниже минимума {uas.min_visibility_m:.0f} м")
        elif visibility_m < uas.min_visibility_m * 1.5:
            warnings.append(f"Видимость {visibility_m:.0f} м ограничена")
        factors.append({"name": "Видимость", "value": f"{visibility_m:.0f} м",
                        "impact": "hard_block" if visibility_m < uas.min_visibility_m else "ok"})

    # --- осадки / метеоявления ---
    if weather_code is not None:
        desc, danger = describe_weather(weather_code)
        if danger >= 3:
            hard_blocks.append(f"Опасные метеоусловия: {desc} (код {weather_code})")
        elif danger == 2:
            warnings.append(f"Существенные ограничения: {desc}")
        # Обледенение: ледяной дождь или temp < 0 при осадках
        if weather_code in (56, 57, 66, 67):
            hard_blocks.append("Вероятность обледенения (ледяной дождь/морось)")
        elif weather_code in (61, 63, 65, 71, 73, 75) and temp_c is not None and temp_c < 2:
            warnings.append("Риск обледенения при осадках и низкой температуре")
        # Гроза — абсолютный запрет
        if weather_code in (95, 96, 99):
            hard_blocks.append("Грозовая активность — полёт запрещён")
        factors.append({"name": "Метеоявление", "value": f"{desc}",
                        "impact": "hard_block" if danger >= 3 else "warning" if danger >= 2 else "ok"})

    # --- плотность воздуха ---
    if temp_c is not None and pressure_hpa is not None:
        rho = _air_density(temp_c, pressure_hpa, humidity_pct or 60)
        load_m = (uas.mtom_kg + payload_kg) / uas.mtom_kg
        rho_factor = load_m / math.sqrt(max(rho / 1.225, 0.5))
        if rho_factor > 1.4:
            warnings.append(f"Высокая нагрузка на мощность: коэф. {rho_factor:.2f} "
                             "(разрежённый воздух или большая нагрузка)")
        factors.append({"name": "Плотность воздуха", "value": f"{rho:.4f} кг/м³",
                        "impact": "warning" if rho_factor > 1.4 else "ok"})

    # --- итог ---
    if hard_blocks:
        level = "red"
        score = 0.0
    elif len(warnings) >= 3:
        level = "orange"
        score = 0.4
    elif warnings:
        level = "yellow"
        score = 0.65
    elif gaps:
        level = "gray"
        score = 0.5
    else:
        level = "green"
        score = 0.9

    return ZoneAssessment(
        level=level, score=score,
        hard_blocks=hard_blocks, warnings=warnings, factors=factors,
        data_quality=data_quality, data_gaps=gaps,
    )
