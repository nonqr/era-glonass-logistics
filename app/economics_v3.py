"""Экономика сети, KPI заказчика и честное сравнение стратегий (V3.0 §9).

Принципы:
  * все удельные показатели считаются на одном горизонте (месяц) в `econ_core.unit_costs`;
  * KPI берутся из плана или из оперативной симуляции; чего нет — «недоступно» (None) с причиной,
    а не ноль;
  * сравнение стратегий: одинаковые бюджет, спрос, погода, кандидаты и начальный парк;
    каждый уровень меняет механизм планирования, а не константу эффекта; нулевой и
    отрицательный эффект уровня — допустимый результат и показывается как есть.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from app import econ_core as ec
from app import flight_model as fm
from app.domain_v3 import (
    AircraftType, BudgetScenario, DemandForecast, FleetAsset, NetworkDecision,
    PortCandidate, Settlement, weibull_conditional_failure, system_failure_prob,
)
from app.network_opt import (
    PlanOptions, PlanResult, optimize_network, simple_network, healthy_existing,
    PAYLOAD_FILL, _clone,
)
from app.domain_v3 import SolverStatus

NA = None

# ---------------------------------------------------------------------------
# Реестр KPI: формула, единица, источник, горизонт
# ---------------------------------------------------------------------------

KPI_SPEC: Dict[str, Dict[str, str]] = {
    "demand_served_pct": {"title": "Удовлетворённый спрос", "unit": "%",
        "formula": "Σ Q_delivered / Σ D × 100", "source": "план (MILP) или оперативная симуляция", "horizon": "1 месяц"},
    "delivered_kg_month": {"title": "Доставленная масса", "unit": "кг/мес",
        "formula": "Σ Q_delivered по OD и категориям", "source": "план или симуляция", "horizon": "1 месяц"},
    "kg_per_flight_km": {"title": "Килограммы на километр полёта", "unit": "кг/км",
        "formula": "Q_delivered / L_total, L_total — все км полёта, включая пустые плечи",
        "source": "циклы плана или симуляции", "horizon": "1 месяц"},
    "tkm_ref_per_rub": {"title": "Полезный грузооборот на рубль", "unit": "т·км/₽",
        "formula": "W_ref / C_cash_month, W_ref = Σ (Q/1000)·d_ref", "source": "план/симуляция + econ_core", "horizon": "1 месяц"},
    "cost_per_kg_tco": {"title": "Себестоимость доставки (TCO)", "unit": "₽/кг",
        "formula": "(OPEX_мес + амортизация_мес) / Q_delivered", "source": "econ_core.unit_costs", "horizon": "1 месяц"},
    "cost_per_kg_cash": {"title": "Денежная стоимость доставки", "unit": "₽/кг",
        "formula": "(OPEX_мес + CAPEX_нов / H) / Q_delivered", "source": "econ_core.unit_costs", "horizon": "1 месяц (CAPEX равномерно на H)"},
    "cost_per_tkm_tco": {"title": "Стоимость т·км (по d_ref)", "unit": "₽/т·км",
        "formula": "(OPEX_мес + амортизация_мес) / W_ref", "source": "econ_core.unit_costs", "horizon": "1 месяц"},
    "settlements_coverage_pct": {"title": "Покрытие населённых пунктов", "unit": "%",
        "formula": "Σ z_i / |I|, z_i = 1, если пункт достижим допустимым рейсом выбранной сети",
        "source": "достижимость A[r,k,s] (flight_model)", "horizon": "сценарий погоды"},
    "population_coverage_pct": {"title": "Покрытие населения", "unit": "%",
        "formula": "Σ N_i z_i / Σ N_i (без двойного счёта)", "source": "достижимость + население", "horizon": "сценарий погоды"},
    "ontime_pct": {"title": "Своевременность доставки", "unit": "%",
        "formula": "заказы, доставленные в SLA / все заказы месяца (включая недоставленные)",
        "source": "оперативная симуляция (ops_sim)", "horizon": "1 месяц"},
    "fleet_utilization_pct": {"title": "Загрузка парка", "unit": "%",
        "formula": "Σ часов цикла / (число бортов × часы окна)", "source": "циклы плана или симуляции", "horizon": "1 месяц"},
    "energy_kwh_month": {"title": "Энергопотребление", "unit": "кВт·ч/мес",
        "formula": "Σ E_цикла из сети (с КПД зарядки)", "source": "flight_model + циклы", "horizon": "1 месяц"},
    "budget_use_pct": {"title": "Использование бюджета", "unit": "%",
        "formula": "(CAPEX_нов + OPEX_мес × H) / B_total × 100", "source": "план + бюджетный сценарий", "horizon": "H месяцев"},
    "unserved_kg_month": {"title": "Неудовлетворённый спрос", "unit": "кг/мес",
        "formula": "Σ D − Σ Q_delivered", "source": "план или симуляция", "horizon": "1 месяц"},
    "effect_vs_baseline": {"title": "Эффект относительно честной базовой стратегии", "unit": "п.п. / ₽/кг",
        "formula": "ΔQ% и Δ₽/кг при равных бюджете, спросе, погоде и кандидатах",
        "source": "сравнение стратегий", "horizon": "1 месяц"},
}


def _pct(a: float, b: float) -> Optional[float]:
    return round(a / b * 100.0, 2) if b and b > 1e-9 else None


def kpi_item(key: str, value, note: str = "") -> Dict[str, Any]:
    spec = KPI_SPEC[key]
    return {"key": key, **spec, "value": value, "available": value is not None,
            "note": note if value is None or note else ""}


def compute_kpi(decision: NetworkDecision, settlements: List[Settlement], budget: BudgetScenario,
                ops: Optional[Dict[str, Any]] = None,
                baseline: Optional[NetworkDecision] = None) -> Dict[str, Any]:
    """KPI заказчика. `ops` — агрегаты оперативной симуляции; без неё KPI своевременности недоступен."""
    d = decision.details or {}
    H = budget.horizon_months
    total = decision.demand_total_kg
    src = ops if ops else {}
    served = src.get("delivered_kg", decision.demand_satisfied_kg)
    km_total = src.get("km_total", d.get("km_total", 0.0))
    tkm_ref = src.get("tkm_ref", decision.tkm_ref)
    energy = src.get("energy_grid_kwh", d.get("energy_grid_kwh"))
    n_assets = d.get("fleet_assets_n", 0)
    hours_used = src.get("busy_hours", d.get("fleet_hours_used", 0.0))
    uc = d.get("unit_costs", {})
    if ops and "var_cost_rub" in ops:
        port_opex = d.get("port_opex_rub", 0.0)
        opex_m = port_opex + ops["var_cost_rub"] + served * ec.HANDLING_RUB_PER_KG
        uc = ec.unit_costs(capex_new_rub=decision.total_capex_rub, opex_month_rub=opex_m,
                           amortization_month_rub=d.get("amortization_month_rub", 0.0), horizon_months=H,
                           served_kg_month=served, tkm_ref_month=tkm_ref,
                           tkm_actual_month=src.get("tkm_actual", 0.0), km_total_month=km_total)
    cash_total = decision.total_capex_rub + decision.total_opex_per_month_rub * H
    items = {
        "demand_served_pct": kpi_item("demand_served_pct", _pct(served, total), "нулевой спрос"),
        "delivered_kg_month": kpi_item("delivered_kg_month", round(served, 2)),
        "kg_per_flight_km": kpi_item("kg_per_flight_km", round(served / km_total, 4) if km_total > 1e-9 else NA,
                                     "рейсов нет — километров полёта нет"),
        "tkm_ref_per_rub": kpi_item("tkm_ref_per_rub", uc.get("tkm_ref_per_rub_cash"), "нет затрат или грузооборота"),
        "cost_per_kg_tco": kpi_item("cost_per_kg_tco", uc.get("tco_per_kg"), "ничего не доставлено"),
        "cost_per_kg_cash": kpi_item("cost_per_kg_cash", uc.get("cash_per_kg"), "ничего не доставлено"),
        "cost_per_tkm_tco": kpi_item("cost_per_tkm_tco", uc.get("tco_per_tkm_ref"), "грузооборот нулевой"),
        "settlements_coverage_pct": kpi_item("settlements_coverage_pct", decision.coverage_settlements_pct if settlements else NA),
        "population_coverage_pct": kpi_item("population_coverage_pct", decision.coverage_pct if settlements else NA),
        "ontime_pct": kpi_item("ontime_pct", src.get("ontime_pct"),
                               "недоступно: нужна оперативная симуляция заказов (кнопка «Оперативный расчёт»)"),
        "fleet_utilization_pct": kpi_item("fleet_utilization_pct",
                                          _pct(hours_used, n_assets * fm.MONTH_WINDOW_HOURS) if n_assets else NA, "нет бортов"),
        "energy_kwh_month": kpi_item("energy_kwh_month", round(energy, 1) if energy is not None else NA),
        "budget_use_pct": kpi_item("budget_use_pct", _pct(cash_total, budget.total_limit_rub), "бюджет не задан"),
        "unserved_kg_month": kpi_item("unserved_kg_month", round(max(0.0, total - served), 2)),
    }
    if baseline is not None and baseline.demand_total_kg > 0:
        b_pct = baseline.demand_satisfied_kg / baseline.demand_total_kg * 100
        s_pct = (served / total * 100) if total else 0.0
        b_cost = (baseline.details or {}).get("unit_costs", {}).get("tco_per_kg")
        eff = {"delta_served_pp": round(s_pct - b_pct, 2),
               "baseline_served_pct": round(b_pct, 2), "plan_served_pct": round(s_pct, 2),
               "baseline_tco_per_kg": b_cost, "plan_tco_per_kg": uc.get("tco_per_kg"),
               "delta_tco_per_kg": (round(uc["tco_per_kg"] - b_cost, 2)
                                    if b_cost is not None and uc.get("tco_per_kg") is not None else None)}
        items["effect_vs_baseline"] = kpi_item("effect_vs_baseline", eff)
    else:
        items["effect_vs_baseline"] = kpi_item("effect_vs_baseline", NA, "базовая стратегия не рассчитана")
    return {"items": items, "horizon_months": H,
            "values": {k: v["value"] for k, v in items.items()},
            "budget": {"capex_new_rub": decision.total_capex_rub,
                       "opex_month_rub": decision.total_opex_per_month_rub, "cash_total_rub": round(cash_total, 2),
                       "limits": {"capex": budget.capex_limit_rub, "opex_month": budget.opex_limit_per_month_rub,
                                  "total": budget.total_limit_rub}},
            "unit_costs": uc,
            "source": "оперативная симуляция" if ops else "стратегический план (агрегат за месяц)"}


# ---------------------------------------------------------------------------
# Исполнение плана в реальной погоде (для планов, построенных без учёта погоды)
# ---------------------------------------------------------------------------

def realize_under_weather(res: PlanResult, real: PlanOptions, types: List[AircraftType],
                          demands: List[DemandForecast], settlements: List[Settlement],
                          ) -> PlanResult:
    """Что получится, если выполнять рейсы плана при фактической погоде.

    Для каждого звена: рейс невозможен при ветре ≥ допуска или если дальность с резервом больше
    нужной — 0; иначе нагрузка ограничивается фактическим payload, а налёт — долей допуска типа
    по ветру/порывам/видимости. Затраты на несостоявшиеся рейсы не несутся.
    """
    atype = {a.id: a for a in types}
    d = res.decision
    if not res.links or not d.details:
        return res
    factor: Dict[int, float] = {}
    for li, L in enumerate(res.links):
        a = atype[L.k]
        share = fm.flyable_share(a, real.weather, real.seed)
        m = fm.link_metrics(a, L.m.dist_km, real.weather.wind_mps, L.kind)
        if not m.feasible or share <= 0:
            factor[li] = 0.0
        else:
            factor[li] = min(1.0, m.payload_kg / max(L.m.payload_kg, 1e-9)) * share
    served = tkm = tkm_a = km_total = km_empty = energy = var_cost = flight_h = busy_h = 0.0
    served_w = 0.0
    by_cat: Dict[str, float] = {}
    by_dest: Dict[str, float] = {}
    for f in res.flows:
        k = f["kg"] * factor[f["link"]]
        served += k
        by_cat[f["category"]] = by_cat.get(f["category"], 0.0) + k
        by_dest[f["destination"]] = by_dest.get(f["destination"], 0.0) + k
        sett = {s.id: s for s in settlements}
        o, dd = sett[f["origin"]], sett[f["destination"]]
        tkm += k / 1000.0 * fm.haversine_km(o.lat, o.lng, dd.lat, dd.lng)
        tkm_a += k / 1000.0 * f["leg_km"]
    for c in res.cycles:
        pass
    # циклы масштабируются тем же коэффициентом звена
    link_of: Dict[Tuple[str, str, str, str], int] = {(L.p, L.k, L.s, L.kind): i for i, L in enumerate(res.links)}
    for c in res.cycles:
        li = link_of[(c["port"], c["type"], c["settlement"], c["kind"])]
        L = res.links[li]
        a = atype[L.k]
        n = c["cycles"] * factor[li]
        km_total += 2 * c["dist_km"] * n
        energy += c["energy_grid_kwh"] * n
        flight_h += L.m.t_flight_h * n
        busy_h += c["t_cycle_h"] * n
        var_cost += ec.cycle_var_cost(a, L.m.t_flight_h, L.m.energy_grid_kwh) * n
        # доля пустого пробега масштабируется той же долей цикла
        km_empty += c["dist_km"] * n * (1.0 - (c["backload_cycles"] / c["cycles"] if c["cycles"] else 0.0))
    port_opex = d.details.get("port_opex_rub", 0.0)
    handling = served * ec.HANDLING_RUB_PER_KG
    opex_m = port_opex + var_cost + handling
    ucost = ec.unit_costs(capex_new_rub=d.total_capex_rub, opex_month_rub=opex_m,
                          amortization_month_rub=d.details.get("amortization_month_rub", 0.0),
                          horizon_months=d.details.get("horizon_months", 12), served_kg_month=served,
                          tkm_ref_month=tkm, tkm_actual_month=tkm_a, km_total_month=km_total)
    new = d.model_copy(deep=True)
    new.demand_satisfied_kg = round(served, 2)
    new.tkm_ref = round(tkm, 4)
    new.total_opex_per_month_rub = round(opex_m, 2)
    new.kg_per_km = round(served / km_total, 4) if km_total > 1e-9 else None
    new.details.update({
        "realized_under_weather": real.weather.to_dict(),
        "by_category": {g: round(v, 2) for g, v in by_cat.items()},
        "by_destination": {k: round(v, 2) for k, v in by_dest.items()},
        "km_total": round(km_total, 1), "km_empty": round(km_empty, 1),
        "energy_grid_kwh": round(energy, 1), "flight_hours": round(flight_h, 1),
        "fleet_hours_used": round(busy_h, 1), "var_cost_rub": round(var_cost, 0),
        "unit_costs": ucost, "tkm_actual": round(tkm_a, 4), "opex_month_rub": round(opex_m, 2),
        "cash_total_rub": round(d.total_capex_rub + opex_m * d.details.get("horizon_months", 12), 2)})
    new.cost_per_kg_rub = ucost["tco_per_kg"]
    new.cost_per_tkm_rub = ucost["tco_per_tkm_ref"]
    new.explanations = list(d.explanations) + [
        f"План исполнен при фактической погоде «{real.weather.name}»: рейсы вне допуска не выполнены."]
    return PlanResult(new, res.x, res.links, res.cycles, res.flows)


# ---------------------------------------------------------------------------
# Надёжность: ожидаемые потери от отказов по Вейбуллу (используется уровнем «технический»)
# ---------------------------------------------------------------------------

WEIBULL = {"battery": (500.0, 2.5), "motor": (1200.0, 2.0), "propeller": (800.0, 1.5)}


def asset_cycle_failure_prob(asset: Dict[str, Any], t_flight_h: float) -> float:
    """Вероятность отказа за один цикл по сценарным параметрам Вейбулла (наработка борта a, Δa = налёт цикла)."""
    hours = float(asset.get("hours", 0.0))
    probs = [weibull_conditional_failure(eta, beta, hours, t_flight_h) for eta, beta in WEIBULL.values()]
    return system_failure_prob(probs)


def reliability_adjust(res: PlanResult, aware: bool, exist: List[FleetAsset]) -> Dict[str, Any]:
    """Ожидаемые потери от отказов: p_nd на цикл по наработке борта.

    Без подбора по состоянию циклы распределяются между бортами типа поровну (включая борт
    с критическим дефектом, если он есть). С подбором — сначала самые надёжные борта в пределах
    их ёмкости, борт с критическим дефектом исключён. Сценарные вероятности, не фактическая статистика.
    """
    d = res.decision
    assets = d.details.get("fleet_assets", [])
    if not assets or not res.cycles:
        return {"expected_nd_pct": 0.0, "expected_lost_kg": 0.0}
    by_group: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for a in assets:
        by_group.setdefault((a["port"], a["type"]), []).append(a)
    crit = {x.id for x in exist if x.has_critical_defect}
    lost = tot = 0.0
    for c in res.cycles:
        group = by_group.get((c["port"], c["type"]), [])
        if not group:
            continue
        tfh = c["t_cycle_h"]
        cand = [a for a in group if not (aware and a["id"] in crit)] or group
        probs = sorted((asset_cycle_failure_prob(a, tfh), a["id"]) for a in cand)
        cap_cycles = max(1.0, c["cycles"])
        if aware:
            k = max(1, min(len(probs), int(c["cycles"] / max(1.0, fm.MONTH_WINDOW_HOURS * fm.UTILIZATION_CAP / max(tfh, 1e-6)) + 0.999)))
            p = sum(q for q, _ in probs[:k]) / k
        else:
            p = sum(asset_cycle_failure_prob(a, tfh) for a in group) / len(group)
        kg = sum(f["kg"] for f in res.flows if f["link"] is not None and
                 res.links[f["link"]].p == c["port"] and res.links[f["link"]].k == c["type"]
                 and res.links[f["link"]].s == c["settlement"])
        lost += kg * p
        tot += kg
    return {"expected_nd_pct": round(lost / tot * 100, 3) if tot else 0.0, "expected_lost_kg": round(lost, 2)}


# ---------------------------------------------------------------------------
# Честная базовая стратегия и шесть уровней сравнения
# ---------------------------------------------------------------------------

def baseline_decision(settlements, demands, aircraft_types, port_candidates, existing_fleet,
                      budget: BudgetScenario, opts: Optional[PlanOptions] = None) -> PlanResult:
    """Базовая стратегия при тех же бюджете, спросе, погоде, кандидатах и парке.

    Простое размещение (порты по населению, самый дешёвый подходящий БАС), планирование
    без оптимизатора, без обратной загрузки и без учёта погоды; исполнение — в реальной погоде.
    """
    opts = opts or PlanOptions()
    naive = _clone(opts, weather_aware=False, backload=False, ridges=[])
    res = simple_network(budget, port_candidates, aircraft_types, settlements, demands, existing_fleet, naive)
    return realize_under_weather(res, opts, aircraft_types, demands, settlements)


LEVELS: List[Tuple[str, str]] = [
    ("baseline", "Простое размещение (порты по населению, дешёвый БАС), без погоды, без обратной загрузки"),
    ("placement", "+ оптимизация размещения и парка (MILP), планирование без учёта погоды"),
    ("weather", "+ погодное планирование: ветер, допуск типов по порывам и видимости, правило рельефа"),
    ("backload", "+ обратная загрузка: рейс везёт груз в обе стороны"),
    ("queue", "+ защита малых поселений и социальных грузов (нижние доли α, веса приоритета)"),
    ("technical", "+ подбор борта по техническому состоянию (Вейбулл, критический дефект)"),
]


def ablation_comparison(settlements, demands, aircraft_types, port_candidates, existing_fleet,
                        budget: BudgetScenario, opts: Optional[PlanOptions] = None,
                        queue_min_share: Optional[Dict[str, float]] = None,
                        queue_small_weight: float = 3.0) -> Dict[str, Any]:
    """Шесть уровней при равных входах. Каждый уровень — отдельный расчёт с изменённым механизмом."""
    opts = opts or PlanOptions()
    exist = healthy_existing(existing_fleet)
    types = aircraft_types
    results: List[Tuple[str, str, PlanResult, Dict[str, Any]]] = []

    base = baseline_decision(settlements, demands, types, port_candidates, existing_fleet, budget, opts)
    results.append((*LEVELS[0], base, reliability_adjust(base, False, exist)))

    # 2: размещение MILP, планирование без погоды, без обратной загрузки; исполнение — в реальной погоде
    o2 = _clone(opts, weather_aware=False, backload=False, ridges=[])
    r2 = realize_under_weather(optimize_network("abl", budget, port_candidates, types, settlements, demands,
                                                existing_fleet, o2), opts, types, demands, settlements)
    results.append((*LEVELS[1], r2, reliability_adjust(r2, False, exist)))

    o3 = _clone(opts, weather_aware=True, backload=False)
    r3 = optimize_network("abl", budget, port_candidates, types, settlements, demands, existing_fleet, o3)
    results.append((*LEVELS[2], r3, reliability_adjust(r3, False, exist)))

    o4 = _clone(opts, weather_aware=True, backload=True)
    r4 = optimize_network("abl", budget, port_candidates, types, settlements, demands, existing_fleet, o4)
    results.append((*LEVELS[3], r4, reliability_adjust(r4, False, exist)))

    ms = queue_min_share if queue_min_share is not None else {"medical": 0.25}
    o5 = _clone(opts, weather_aware=True, backload=True, small_weight=queue_small_weight, min_share=ms)
    r5 = optimize_network("abl", budget, port_candidates, types, settlements, demands, existing_fleet, o5)
    queue_note = None
    if r5.decision.solver_status == SolverStatus.INFEASIBLE:
        # V3.0 §6.3: нормы недостижимы — INFEASIBLE и отдельный диагностический план с дефицитами
        o5d = _clone(o5, min_share={})
        r5d = optimize_network("abl-diag", budget, port_candidates, types, settlements, demands, existing_fleet, o5d)
        deficits = {}
        for g, alpha in ms.items():
            tot_g = sum(f.demand_kg for f in demands if f.category == g)
            got = r5d.decision.details.get("by_category", {}).get(g, 0.0)
            deficits[g] = {"required_pct": round(alpha * 100, 1), "diagnostic_plan_pct": round(got / tot_g * 100, 1) if tot_g else None}
        queue_note = {"status": "INFEASIBLE", "message": "Заданные минимумы недостижимы при этом бюджете и физике рейсов; "
                      "показан диагностический план без минимумов, дефициты ниже — норма НЕ выполнена.", "deficits": deficits}
        r5 = r5d
        r5.decision.solver_status = SolverStatus.INFEASIBLE
        r5.decision.explanations.append(queue_note["message"])
    results.append((*LEVELS[4], r5, reliability_adjust(r5, False, exist)))
    results.append((*LEVELS[5], r5, reliability_adjust(r5, True, exist)))

    sett = {s.id: s for s in settlements}
    small_ids = {s.id for s in settlements if s.population < opts.small_pop}
    rows: List[Dict[str, Any]] = []
    prev_net = None
    for name, desc, res, rel in results:
        d = res.decision
        det = d.details or {}
        uc = det.get("unit_costs", {})
        total = d.demand_total_kg
        small_served = sum(v for k, v in det.get("by_destination", {}).items() if k in small_ids)
        small_total = sum(f.demand_kg for f in demands if f.destination_id in small_ids)
        med_total = sum(f.demand_kg for f in demands if f.category == "medical")
        med_served = det.get("by_category", {}).get("medical", 0.0)
        exp_loss = rel["expected_lost_kg"]
        rows.append({
            "level": name, "description": desc, "status": d.solver_status.value,
            "ports": len(d.selected_port_ids), "assets": sum(c for f in d.fleet_plan.values() for c in f.values()),
            "served_kg": round(d.demand_satisfied_kg, 1),
            "served_pct": round(d.demand_satisfied_kg / total * 100, 2) if total else None,
            "small_served_pct": round(small_served / small_total * 100, 2) if small_total else None,
            "medical_served_pct": round(med_served / med_total * 100, 2) if med_total else None,
            "tkm_ref": round(d.tkm_ref, 3), "km_total": det.get("km_total"),
            "empty_km_pct": round(det["km_empty"] / det["km_total"] * 100, 2) if det.get("km_total") else None,
            "capex_rub": d.total_capex_rub, "opex_month_rub": d.total_opex_per_month_rub,
            "cash_total_rub": det.get("cash_total_rub"),
            "tco_per_kg": uc.get("tco_per_kg"), "cash_per_kg": uc.get("cash_per_kg"),
            "tco_per_tkm_ref": uc.get("tco_per_tkm_ref"),
            "expected_nd_pct": rel["expected_nd_pct"], "expected_lost_kg": exp_loss,
            "expected_delivered_kg": round(d.demand_satisfied_kg - exp_loss, 1),
            "network": f"{','.join(sorted(d.selected_port_ids))}|{sorted((k, tuple(sorted(v.items()))) for k, v in d.fleet_plan.items())}",
        })
    # дельты к предыдущему уровню (взаимодействия не складываем)
    for i, r in enumerate(rows):
        r["delta_served_pp_vs_prev"] = None if i == 0 else round(r["served_pct"] - rows[i - 1]["served_pct"], 2)
        r["delta_tco_per_kg_vs_prev"] = (None if i == 0 or r["tco_per_kg"] is None or rows[i - 1]["tco_per_kg"] is None
                                         else round(r["tco_per_kg"] - rows[i - 1]["tco_per_kg"], 2))
    base_pct = rows[0]["served_pct"]
    return {
        "levels": rows, "same_inputs": True,
        "inputs": {"budget": budget.id, "weather": opts.weather.to_dict(), "demand_total_kg": round(sum(f.demand_kg for f in demands), 2),
                   "candidates": [p.id for p in port_candidates], "existing_fleet": [a.id for a in existing_fleet]},
        "baseline_served_pct": base_pct, "full_served_pct": rows[-1]["served_pct"],
        "improvement_pp": round(rows[-1]["served_pct"] - base_pct, 2) if rows[-1]["served_pct"] is not None and base_pct is not None else None,
        "notes": [
            "Все уровни считаются на одних входах: бюджет, спрос, погода, кандидаты, существующий парк.",
            "Каждый уровень выполняет отдельный расчёт с изменённым механизмом планирования; константы эффекта не используются.",
            "Проценты не складываются: показана разница с предыдущим уровнем, взаимодействия учтены в самом расчёте.",
            "Эффект может быть нулевым или отрицательным — это допустимый результат эксперимента (например, защита малых "
            "поселений снижает общий объём).",
            "p_nd — сценарная оценка по Вейбуллу на наработке бортов, не фактическая статистика.",
            "Уровень «technical» меняет только назначение бортов на рейсы (меньше ожидаемых потерь от отказов); "
            "объём доставки он не меняет — это результат расчёта, а не допущение.",
            "Уровни «баз.» и «размещение» исполняются в фактической погоде, но планировались без неё.",
        ],
        "queue_params": {"min_share": ms, "small_weight": queue_small_weight, "result": queue_note},
    }
