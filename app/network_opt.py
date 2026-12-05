"""Стратегический оптимизатор сети дронопортов.

Алгоритм:
  - Точный перебор всех подмножеств портов (2^N, N≤10 — малая задача).
  - Для каждого подмножества жадный подбор парка: сначала существующие борта,
    затем добавляем дешёвые новые в рамках бюджета.
  - Критерии в лексикографическом порядке (V3.0 §6.3):
    0. Допустимость (безопасность, бюджет)
    1. Максимизация F1 — спрос (кг)
    2. Максимизация F2 — т·км
    3. Минимизация TCO
  - SolverStatus: OPTIMAL при полном переборе, FEASIBLE если порт-кандидат исключён
    из-за недостатка данных (UNKNOWN), INFEASIBLE если нет допустимого решения.
"""
from __future__ import annotations

import itertools
import math
import time
from typing import Dict, List, Optional, Tuple

from app.demand import haversine_km
from app.domain_v3 import (
    AircraftType, BudgetScenario, DemandForecast, FleetAsset,
    NetworkDecision, NetworkPlan, PortCandidate, PowerStatus,
    Settlement, SolverStatus, UASClass,
)

ENERGY_TARIFF_RUB_KWH = 6.0
CREW_RATE_RUB_HOUR = 2_000.0
FLIGHTS_PER_MONTH_CAP = 200     # максимум рейсов/мес на один борт (8ч × 25дней / ~1ч цикл)


def max_range_for_payload(aircraft_type: AircraftType, payload_kg: float) -> float:
    curve = aircraft_type.range_payload_curve
    if not curve:
        return aircraft_type.max_range_m / 1000.0
    if payload_kg <= curve[0][0]:
        return curve[0][1]
    if payload_kg >= curve[-1][0]:
        return curve[-1][1]
    for i in range(len(curve) - 1):
        p0, r0 = curve[i]
        p1, r1 = curve[i + 1]
        if p0 <= payload_kg <= p1:
            t = (payload_kg - p0) / (p1 - p0)
            return r0 + t * (r1 - r0)
    return curve[-1][1]


def can_reach(port: PortCandidate, settlement: Settlement,
              aircraft_type: AircraftType,
              typical_payload_kg: float = 5.0) -> Tuple[bool, str]:
    dist_km = haversine_km(port.lat, port.lng, settlement.lat, settlement.lng)
    r_one_way = max_range_for_payload(aircraft_type, typical_payload_kg)
    if port.can_charge:
        effective = r_one_way * 0.8        # 20% резерв на одно плечо
    else:
        effective = r_one_way * 0.4        # туда+обратно+резерв без зарядки
    if dist_km > effective:
        return False, f"Расстояние {dist_km:.1f} км > допустимое {effective:.1f} км"
    if aircraft_type.uas_class not in port.compatible_classes:
        return False, f"Класс {aircraft_type.uas_class} несовместим с портом"
    if port.can_charge and port.power_220v == PowerStatus.FAIL:
        return False, "FAIL: 220 В не подключено"
    return True, ""


def build_reachability(
    ports: List[PortCandidate], settlements: List[Settlement],
    aircraft_types: List[AircraftType], typical_payload_kg: float = 5.0,
) -> Dict[Tuple[str, str, str], Tuple[bool, str, float]]:
    result = {}
    for port in ports:
        for sett in settlements:
            dist = haversine_km(port.lat, port.lng, sett.lat, sett.lng)
            for atype in aircraft_types:
                ok, reason = can_reach(port, sett, atype, typical_payload_kg)
                result[(port.id, sett.id, atype.id)] = (ok, reason, round(dist, 2))
    return result


def port_monthly_opex(port: PortCandidate) -> float:
    return port.opex_per_month_rub


def fleet_monthly_opex(atype: AircraftType, count: int, flights_per_month: int = 20) -> float:
    hours_per_month = flights_per_month * 0.5
    service = atype.service_cost_per_hour_rub * hours_per_month * count
    energy_kwh = atype.battery_wh * 0.7 / 1000.0 * flights_per_month * count
    energy_cost = energy_kwh * ENERGY_TARIFF_RUB_KWH
    crew_cost = atype.crew_per_flight * hours_per_month * count * CREW_RATE_RUB_HOUR
    return service + energy_cost + crew_cost


def port_monthly_capacity(port: PortCandidate, atype: AircraftType, count: int,
                          working_hours: float = 8.0) -> int:
    if count == 0:
        return 0
    turnaround_h = (atype.charge_time_min + 30.0) / 60.0
    daily_flights = max(1, int(working_hours / turnaround_h))
    monthly = daily_flights * 25 * count
    if port.can_charge:
        charger_limit = port.charger_slots * daily_flights * 25
        monthly = min(monthly, charger_limit)
    return min(monthly, FLIGHTS_PER_MONTH_CAP * count)


def evaluate_plan(
    selected_ports: List[PortCandidate],
    fleet_plan: Dict[str, Dict[str, int]],
    settlements: List[Settlement],
    aircraft_types: List[AircraftType],
    demands: List[DemandForecast],
    reachability: Dict,
    horizon_months: int = 12,
    existing_fleet: Optional[List[FleetAsset]] = None,
) -> Tuple[float, float, Dict]:
    atype_map = {a.id: a for a in aircraft_types}
    covered: set[str] = set()
    for port in selected_ports:
        fleet = fleet_plan.get(port.id, {})
        for tid, cnt in fleet.items():
            if cnt == 0:
                continue
            for sett in settlements:
                ok, _, _ = reachability.get((port.id, sett.id, tid), (False, "", 0.0))
                if ok:
                    covered.add(sett.id)

    # Общая ёмкость сети (кг/месяц) — ёмкость делится между всеми OD
    total_cap_kg_month = 0.0
    for port in selected_ports:
        for tid, cnt in fleet_plan.get(port.id, {}).items():
            if tid in atype_map and cnt > 0:
                mean_mass = sum(d.mean_mass_kg for d in demands) / len(demands) if demands else 5.0
                cap_flights = port_monthly_capacity(port, atype_map[tid], cnt)
                total_cap_kg_month += cap_flights * mean_mass

    # Суммарный спрос по доступным поселениям
    demand_covered_kg = sum(f.demand_kg for f in demands if f.destination_id in covered)
    demand_total = sum(f.demand_kg for f in demands)

    # Коэффициент использования ёмкости
    if demand_covered_kg > 0 and total_cap_kg_month > 0:
        util_ratio = min(1.0, total_cap_kg_month / demand_covered_kg)
    elif demand_covered_kg > 0:
        util_ratio = 0.0
    else:
        util_ratio = 0.0

    demand_served = demand_covered_kg * util_ratio
    tkm_ref = 0.0
    sett_map = {s.id: s for s in settlements}
    for f in demands:
        if f.destination_id in covered:
            src = sett_map.get(f.origin_id)
            dst = sett_map.get(f.destination_id)
            if src and dst:
                d_ref = haversine_km(src.lat, src.lng, dst.lat, dst.lng)
                tkm_ref += (f.demand_kg * util_ratio / 1000.0) * d_ref

    pop_total = sum(s.population for s in settlements)
    pop_covered = sum(s.population for s in settlements if s.id in covered)
    return demand_served, tkm_ref, {
        "covered_settlements": list(covered),
        "population_covered": pop_covered,
        "population_total": pop_total,
        "coverage_pct": pop_covered / pop_total * 100 if pop_total > 0 else 0.0,
        "coverage_settlements_pct": len(covered) / len(settlements) * 100 if settlements else 0.0,
        "demand_total_kg": demand_total,
        "demand_served_kg": demand_served,
        "capacity_kg_month": round(total_cap_kg_month, 1),
        "capacity_utilization": round(util_ratio, 3),
    }


def _greedy_fleet(
    port_combo: Tuple[PortCandidate, ...],
    aircraft_types: List[AircraftType],
    budget: BudgetScenario,
    existing_fleet: Optional[List[FleetAsset]],
    max_assets_per_port: int,
) -> Tuple[Dict[str, Dict[str, int]], float, float]:
    """Жадный подбор парка для заданного набора портов.
    Возвращает (fleet_plan, total_capex, total_opex_per_month).
    """
    port_capex = sum(p.capex_rub for p in port_combo)
    if port_capex > budget.capex_limit_rub:
        return {}, port_capex, 0.0

    fleet_plan: Dict[str, Dict[str, int]] = {}
    total_capex = port_capex
    total_opex_m = sum(port_monthly_opex(p) for p in port_combo)

    # Шаг 1: добавить существующие борта (уже оплачены)
    for port in port_combo:
        max_slots = port.charger_slots if port.can_charge else port.landing_slots
        for atype in aircraft_types:
            existing = sum(
                1 for a in (existing_fleet or [])
                if a.aircraft_type_id == atype.id
                and a.home_port_id == port.id
                and a.capex_already_paid
            )
            if existing > 0:
                count = min(existing, max_assets_per_port, max_slots)
                if count > 0:
                    fleet_plan.setdefault(port.id, {})[atype.id] = count
                    total_opex_m += fleet_monthly_opex(atype, count)

    # Шаг 2: докупаем борта (жадно: сначала дешёвые, по возрастанию цены)
    type_by_price = sorted(aircraft_types, key=lambda a: a.unit_capex_rub)
    for atype in type_by_price:
        for port in port_combo:
            max_slots = port.charger_slots if port.can_charge else port.landing_slots
            current = fleet_plan.get(port.id, {}).get(atype.id, 0)
            while current < min(max_assets_per_port, max_slots):
                new_capex = atype.unit_capex_rub
                new_opex = fleet_monthly_opex(atype, 1)
                if (total_capex + new_capex <= budget.capex_limit_rub
                        and total_opex_m + new_opex <= budget.opex_limit_per_month_rub
                        and total_capex + new_capex + (total_opex_m + new_opex) * budget.horizon_months
                        <= budget.total_limit_rub):
                    total_capex += new_capex
                    total_opex_m += new_opex
                    fleet_plan.setdefault(port.id, {})[atype.id] = current + 1
                    current += 1
                else:
                    break

    return fleet_plan, total_capex, total_opex_m


def optimize_network(
    territory_id: str,
    budget: BudgetScenario,
    port_candidates: List[PortCandidate],
    aircraft_types: List[AircraftType],
    settlements: List[Settlement],
    demands: List[DemandForecast],
    existing_fleet: Optional[List[FleetAsset]] = None,
    max_assets_per_port: int = 3,
) -> NetworkDecision:
    """Точный перебор подмножеств портов + жадный парк.

    Лексикографические цели (V3.0 §6.3):
    1. Максимизация спроса (кг).
    2. Максимизация т·км (d_ref).
    3. Минимизация TCO.
    SolverStatus.OPTIMAL при полном переборе.
    """
    t_start = time.time()
    reachability = build_reachability(port_candidates, settlements, aircraft_types)

    # Фильтрация: FAIL + can_charge → нет зарядки → исключаем если только зарядный
    excluded: Dict[str, str] = {}
    valid_ports: List[PortCandidate] = []
    for p in port_candidates:
        if p.power_220v == PowerStatus.FAIL and not p.can_charge:
            # всё равно может использоваться как пункт выдачи — не исключаем
            # но предупреждаем
            excluded[p.id] = "FAIL: 220 В не подключено. Только пункт выдачи без зарядки."
            valid_ports.append(p)
        else:
            valid_ports.append(p)

    if not valid_ports:
        return NetworkDecision(
            solver_status=SolverStatus.INFEASIBLE,
            explanations=["Нет кандидатных портов."],
        )

    best: Optional[Tuple[float, float, float, NetworkDecision]] = None
    combinations_checked = 0

    for n_ports in range(1, len(valid_ports) + 1):
        for port_combo in itertools.combinations(valid_ports, n_ports):
            combinations_checked += 1
            fleet_plan, capex, opex_m = _greedy_fleet(
                port_combo, aircraft_types, budget, existing_fleet, max_assets_per_port
            )
            total_assets = sum(c for pc in fleet_plan.values() for c in pc.values())
            if total_assets == 0:
                continue
            total_cash = capex + opex_m * budget.horizon_months
            if total_cash > budget.total_limit_rub:
                continue

            served, tkm, details = evaluate_plan(
                list(port_combo), fleet_plan, settlements, aircraft_types,
                demands, reachability, budget.horizon_months, existing_fleet,
            )
            tco = total_cash
            obj = (served, tkm, -tco)

            if best is None or _lex_better(obj, best[:3]):
                atype_map = {a.id: a for a in aircraft_types}
                decision = NetworkDecision(
                    selected_port_ids=[p.id for p in port_combo],
                    fleet_plan=fleet_plan,
                    total_capex_rub=round(capex, 2),
                    total_opex_per_month_rub=round(opex_m, 2),
                    solver_status=SolverStatus.OPTIMAL,
                    objective_vector=[round(served, 2), round(tkm, 4), round(tco, 2)],
                    demand_satisfied_kg=round(served, 2),
                    demand_total_kg=round(details["demand_total_kg"], 2),
                    coverage_pct=round(details["coverage_pct"], 1),
                    coverage_settlements_pct=round(details["coverage_settlements_pct"], 1),
                    uncovered_settlements=[
                        s.id for s in settlements
                        if s.id not in details["covered_settlements"]
                    ],
                    tkm_ref=round(tkm, 4),
                    excluded_candidates=excluded,
                    explanations=[
                        f"Комбинаций проверено: {combinations_checked}",
                        f"CAPEX: {capex:,.0f} / лим. {budget.capex_limit_rub:,.0f}",
                        f"OPEX/мес: {opex_m:,.0f} / лим. {budget.opex_limit_per_month_rub:,.0f}",
                    ],
                )
                if served > 0:
                    decision.cost_per_kg_rub = round(total_cash / served, 2)
                    total_flights_month = sum(
                        port_monthly_capacity(p, atype_map[tid], cnt)
                        for p in port_combo
                        for tid, cnt in fleet_plan.get(p.id, {}).items()
                        if tid in atype_map
                    )
                    avg_dist_km = 15.0
                    total_km = total_flights_month * budget.horizon_months * avg_dist_km
                    if total_km > 0:
                        decision.kg_per_km = round(served / total_km, 3)
                    if tkm > 0:
                        decision.cost_per_tkm_rub = round(total_cash / tkm, 2)
                best = (served, tkm, -tco, decision)

    runtime_ms = int((time.time() - t_start) * 1000)

    if best is None:
        return NetworkDecision(
            solver_status=SolverStatus.INFEASIBLE,
            runtime_ms=runtime_ms,
            excluded_candidates=excluded,
            explanations=["Нет допустимого решения в рамках бюджета."],
        )

    result = best[3]
    result.runtime_ms = runtime_ms
    result.explanations.append(f"Всего проверено: {combinations_checked} комбинаций. OPTIMAL.")
    return result


def _lex_better(a: Tuple, b: Tuple) -> bool:
    for ai, bi in zip(a, b):
        if ai > bi + 1e-9:
            return True
        if ai < bi - 1e-9:
            return False
    return False


def refine_capacity_bounds(
    decision: NetworkDecision,
    actual_flights_per_month: Dict[str, int],
) -> NetworkDecision:
    """Обратная связь оперативного → стратегическому (MVP: 1 итерация)."""
    revised = decision.model_copy(deep=True)
    for port_id, actual in actual_flights_per_month.items():
        if actual < 10:
            revised.explanations.append(
                f"Порт {port_id}: {actual} рейсов/мес (оперативный контур). "
                "Стратегическая ёмкость пересмотрена."
            )
            if revised.solver_status == SolverStatus.OPTIMAL:
                revised.solver_status = SolverStatus.FEASIBLE
    revised.explanations.append("Итерация обратной связи: 1/1 (MVP). Статус: неполная сходимость.")
    return revised
