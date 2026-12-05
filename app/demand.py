"""Прогноз среднемесячного спроса по OD-парам (D[i,j,g,m,s]).

Модель: D_in[i,g,m,s] = N_i * q[g,m,s] * k_season + D_org
Раздельно: входящий и исходящий спрос.
Результат — матрица грузопотоков + агрегаты.

Данные СИНТЕТИЧЕСКИЕ. При наличии реального журнала заявок q и коэффициенты
пересчитываются по фактическим данным. Нет утечки будущих данных.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from app.domain_v3 import (
    DemandForecast, DemandParameters, DemandScenario, Settlement,
)


def _scenario_factor(params: DemandParameters, scenario: DemandScenario) -> float:
    return {
        DemandScenario.LOW: params.low_factor,
        DemandScenario.BASE: 1.0,
        DemandScenario.HIGH: params.high_factor,
    }[scenario]


def settlement_demand_in(
    settlement: Settlement,
    params: DemandParameters,
    month: int,
    scenario: DemandScenario,
) -> float:
    """D_in[i,g,m,s] кг/месяц для одного поселения."""
    q = params.q_base_kg_per_person
    if settlement.medical_facility:
        q += params.q_medical_boost
    if settlement.remote:
        q += params.q_remote_boost
    k_season = params.seasonality.get(month, 1.0)
    k_scen = _scenario_factor(params, scenario)
    d = settlement.population * q * k_season * k_scen + params.org_demand_kg * k_season * k_scen
    return max(0.0, round(d, 2))


def build_od_matrix(
    settlements: List[Settlement],
    params_list: List[DemandParameters],
    month: int = 7,
    scenario: DemandScenario = DemandScenario.BASE,
    *,
    split_to_origins: Optional[List[str]] = None,  # ID поселений-отправителей
) -> List[DemandForecast]:
    """Строит OD-матрицу для всех пар i→j, категорий g и сценария s.

    split_to_origins: если задано, распределяем входящий спрос поселения i
    только из указанных источников j (например, только из Корсакова). По умолчанию
    равномерно по всем поселениям, имеющим исходящий спрос.
    """
    forecasts: List[DemandForecast] = []

    # Строим словарь входящего спроса
    sett_map = {s.id: s for s in settlements}
    for dest in settlements:
        for params in params_list:
            d_in = settlement_demand_in(dest, params, month, scenario)
            if d_in <= 0:
                continue
            # Определяем источники (OD: j → dest)
            sources = [s for s in settlements if s.id != dest.id]
            if split_to_origins:
                sources = [s for s in sources if s.id in split_to_origins]
            if not sources:
                continue
            # Доли пропорционально населению источников
            total_pop = sum(s.population for s in sources)
            if total_pop == 0:
                continue
            mean_mass = _mean_mass(params.category)
            for src in sources:
                share = src.population / total_pop
                d_od = round(d_in * share, 2)
                orders = round(d_od / mean_mass, 1) if mean_mass > 0 else 0.0
                forecasts.append(DemandForecast(
                    origin_id=src.id,
                    destination_id=dest.id,
                    category=params.category,
                    scenario=scenario,
                    month=month,
                    demand_kg=d_od,
                    demand_orders=orders,
                    mean_mass_kg=mean_mass,
                    source="parametric_model",
                    notes="Синтетика. q = предположение; реальные данные требуют журнала.",
                ))

    # Добавляем исходящий спрос от малых/удалённых поселений → Корсаков (обратная загрузка)
    main_hubs = ["korsakov"]
    for src in settlements:
        if src.id in main_hubs:
            continue
        for params in params_list:
            d_out = settlement_demand_in(src, params, month, scenario) * 0.4  # ~40% от входящего
            if d_out <= 0:
                continue
            mean_mass = _mean_mass(params.category)
            for hub_id in main_hubs:
                orders = round(d_out / mean_mass, 1) if mean_mass > 0 else 0.0
                forecasts.append(DemandForecast(
                    origin_id=src.id,
                    destination_id=hub_id,
                    category=params.category,
                    scenario=scenario,
                    month=month,
                    demand_kg=round(d_out, 2),
                    demand_orders=orders,
                    mean_mass_kg=mean_mass,
                    source="parametric_model",
                    notes="Исходящий спрос (обратная загрузка). Оценка 40% от входящего.",
                ))

    return forecasts


def _mean_mass(category: str) -> float:
    """Средняя масса заявки по категории, кг."""
    return {"medical": 2.5, "cargo": 8.0, "postal": 1.5}.get(category, 5.0)


def aggregate_demand(forecasts: List[DemandForecast]) -> Dict[str, float]:
    """Суммарный спрос по поселениям и категориям."""
    by_dest: Dict[str, float] = {}
    by_cat: Dict[str, float] = {}
    total = 0.0
    for f in forecasts:
        by_dest[f.destination_id] = by_dest.get(f.destination_id, 0.0) + f.demand_kg
        by_cat[f.category] = by_cat.get(f.category, 0.0) + f.demand_kg
        total += f.demand_kg
    return {"by_destination": by_dest, "by_category": by_cat, "total_kg": round(total, 1)}


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Расстояние по дуге большого круга, км."""
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(min(1.0, math.sqrt(a)))
