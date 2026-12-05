"""Прогноз среднемесячного спроса по OD-парам (D[i,j,g,m,s]).

Модель: D_in[i,g,m,s] = N_i * q[g,m,s] * k_season + D_org
Исходящий спрос — маргинал той же OD-матрицы (не отдельный поток): без дублирования.
Результат — матрица грузопотоков + агрегаты.

Данные СИНТЕТИЧЕСКИЕ. При наличии реального журнала заявок q и коэффициенты
пересчитываются по фактическим данным. Нет утечки будущих данных.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from app.flight_model import haversine_km  # noqa: F401  (реэкспорт)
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
    independent_outgoing: Optional[Dict[Tuple[str, str], float]] = None,  # {(поселение, категория): кг/мес}
    outgoing_hub_id: str = "korsakov",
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

    # Исходящий спрос НЕ добавляется отдельным потоком: в OD он уже содержится как
    # строки «источник → получатель» (см. V3.0 §6.1: не дублировать одну заявку в двух
    # матрицах). Независимо заданный исходящий спрос учитывается только в части, которая
    # превышает уже вошедшую в OD.
    if independent_outgoing:
        implied: Dict[Tuple[str, str], float] = {}
        for f in forecasts:
            implied[(f.origin_id, f.category)] = implied.get((f.origin_id, f.category), 0.0) + f.demand_kg
        for (src_id, category), target_kg in sorted(independent_outgoing.items()):
            extra = target_kg - implied.get((src_id, category), 0.0)
            if extra <= 1e-9 or src_id == outgoing_hub_id:
                continue
            mean_mass = _mean_mass(category)
            forecasts.append(DemandForecast(
                origin_id=src_id, destination_id=outgoing_hub_id, category=category,
                scenario=scenario, month=month, demand_kg=round(extra, 2),
                demand_orders=round(extra / mean_mass, 1) if mean_mass > 0 else 0.0,
                mean_mass_kg=mean_mass, source="independent_outgoing",
                notes="Независимый исходящий спрос сверх уже вошедшего в OD."))
    return _merge_duplicate_keys(forecasts)


def _merge_duplicate_keys(forecasts: List[DemandForecast]) -> List[DemandForecast]:
    """Один ключ (origin, destination, category) — одна строка: дубли суммируются, не множатся."""
    merged: Dict[Tuple[str, str, str], DemandForecast] = {}
    for f in forecasts:
        key = (f.origin_id, f.destination_id, f.category)
        if key not in merged:
            merged[key] = f
        else:
            m = merged[key]
            m.demand_kg = round(m.demand_kg + f.demand_kg, 2)
            m.demand_orders = round(m.demand_orders + f.demand_orders, 1)
    return list(merged.values())


def od_reconciliation(forecasts: List[DemandForecast]) -> Dict:
    """Сверка OD: суммы входящего и исходящего совпадают, дублей ключей нет."""
    keys = [(f.origin_id, f.destination_id, f.category) for f in forecasts]
    inbound: Dict[str, float] = {}
    outbound: Dict[str, float] = {}
    for f in forecasts:
        inbound[f.destination_id] = inbound.get(f.destination_id, 0.0) + f.demand_kg
        outbound[f.origin_id] = outbound.get(f.origin_id, 0.0) + f.demand_kg
    tot = sum(f.demand_kg for f in forecasts)
    return {"total_kg": round(tot, 2), "od_rows": len(forecasts),
            "duplicate_keys": len(keys) - len(set(keys)),
            "sum_inbound_kg": round(sum(inbound.values()), 2),
            "sum_outbound_kg": round(sum(outbound.values()), 2),
            "outbound_by_origin": {k: round(v, 2) for k, v in sorted(outbound.items())},
            "inbound_by_destination": {k: round(v, 2) for k, v in sorted(inbound.items())}}


def _mean_mass(category: str) -> float:
    """Средняя масса заявки по категории, кг."""
    return {"medical": 2.5, "cargo": 8.0, "postal": 1.5}.get(category, 5.0)


def aggregate_demand(forecasts: List[DemandForecast]) -> Dict[str, float]:
    """Суммарный спрос по поселениям и категориям."""
    by_dest: Dict[str, float] = {}
    by_cat: Dict[str, float] = {}
    by_orig: Dict[str, float] = {}
    total = 0.0
    for f in forecasts:
        by_orig[f.origin_id] = by_orig.get(f.origin_id, 0.0) + f.demand_kg
        by_dest[f.destination_id] = by_dest.get(f.destination_id, 0.0) + f.demand_kg
        by_cat[f.category] = by_cat.get(f.category, 0.0) + f.demand_kg
        total += f.demand_kg
    return {"by_destination": by_dest, "by_origin": by_orig, "by_category": by_cat, "total_kg": round(total, 1)}
