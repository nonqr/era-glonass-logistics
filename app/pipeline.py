"""Сквозной конвейер V3.0:

Территория → прогноз спроса → OD-матрица → бюджет → выбор портов → распределение парка
→ погодные и ландшафтные ограничения → оперативное планирование (очередь, обратная загрузка,
зарядка) → выполнение заказов → экономика → KPI заказчика → эффект против честной базы.

Каждый шаг берёт результат предыдущего: оперативный движок получает от стратегического плана
список бортов (с паспортами и наработкой), допустимые рейсы и зарядные ресурсы портов; всё,
чего нет в плане, оператору недоступно. Изменение бюджета, спроса, погоды или доступности
борта проходит через все шаги без ручных констант.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from app import econ_core as ec
from app import flight_model as fm
from app import ops_sim
from app.demand import aggregate_demand, build_od_matrix, od_reconciliation
from app.domain_v3 import BudgetScenario, DemandScenario, NetworkDecision, SolverStatus
from app.economics_v3 import (
    KPI_SPEC, ablation_comparison, baseline_decision, compute_kpi,
)
from app.fixture_v3 import (
    AIRCRAFT_TYPES, DEMAND_PARAMS, EXISTING_FLEET, PORT_CANDIDATES, RIDGES, SETTLEMENTS,
)
from app.network_opt import (
    PlanOptions, PlanResult, optimize_network, refine_capacity_bounds, _clone,
)
from app.terrain import Signal, SIGNAL_LABEL, site_signal, route_signal

TYPES = {a.id: a for a in AIRCRAFT_TYPES}
PORTS = {p.id: p for p in PORT_CANDIDATES}
EFFICIENCY_FLOOR = 0.6     # оперативный план не берёт рейсы с отдачей ниже 60% плановой, кроме срочных
CATEGORIES = ["medical", "cargo", "postal"]


def make_budget(base: Optional[BudgetScenario], override: Optional[Dict[str, float]],
                scenario: DemandScenario) -> BudgetScenario:
    if override:
        return BudgetScenario(
            id="custom", name="Пользовательский бюджет",
            capex_limit_rub=float(override["capex_limit_rub"]),
            opex_limit_per_month_rub=float(override["opex_limit_per_month_rub"]),
            total_limit_rub=float(override["total_limit_rub"]),
            horizon_months=int(override.get("horizon_months", 12)), demand_scenario=scenario)
    assert base is not None
    return base.model_copy(update={"demand_scenario": scenario})


def _assets_of(res: PlanResult) -> List[Dict[str, Any]]:
    return list(res.decision.details.get("fleet_assets", []))


def run_ops(res: PlanResult, fc, weather: fm.WeatherScenario, cfg: ops_sim.OpsConfig,
            budget: Optional[BudgetScenario] = None) -> Dict[str, Any]:
    if budget is not None and res.decision.details:
        # бюджет — жёсткое ограничение исполнения: OPEX месяца не выше лимита и не выше остатка итогового лимита
        cap = min(budget.opex_limit_per_month_rub,
                  (budget.total_limit_rub - res.decision.total_capex_rub) / max(1, budget.horizon_months))
        det = res.decision.details
        plan_var = det.get("var_cost_rub", 0.0) + det.get("handling_rub", 0.0)
        eff = (res.decision.demand_satisfied_kg / plan_var) if plan_var > 1e-6 else None
        cfg = ops_sim.OpsConfig(**{**cfg.__dict__, "opex_cap_month": max(0.0, cap),
                                   "fixed_opex_month": det.get("port_opex_rub", 0.0),
                                   "plan_quota": ({(c["port"], c["type"], c["settlement"], c["kind"]): c["cycles"]
                                                   for c in res.cycles} if cfg.policy != "fifo" else None),
                                   "min_kg_per_rub": (EFFICIENCY_FLOOR * eff) if (eff and cfg.policy != "fifo") else None})
    orders = ops_sim.generate_orders(fc, SETTLEMENTS, cfg.seed, cfg.days, cfg.small_pop)
    ports = {pid: PORTS[pid] for pid in res.decision.selected_port_ids}
    if not res.links or not ports:
        return {"orders_total": len(orders), "orders_delivered": 0, "delivered_kg": 0.0,
                "demand_kg": round(sum(o.mass_kg for o in orders), 2), "demand_served_pct": 0.0,
                "note": "нет сети: оперативный контур не запущен"}
    return ops_sim.simulate(_assets_of(res), res.links, TYPES, ports, SETTLEMENTS, orders, weather, cfg)


def _summary(res: PlanResult, ops: Dict[str, Any], budget: BudgetScenario) -> Dict[str, Any]:
    d = res.decision
    det = d.details or {}
    uc = ec.unit_costs(
        capex_new_rub=d.total_capex_rub,
        opex_month_rub=det.get("port_opex_rub", 0.0) + ops.get("var_cost_rub", 0.0)
        + ops.get("delivered_kg", 0.0) * ec.HANDLING_RUB_PER_KG,
        amortization_month_rub=det.get("amortization_month_rub", 0.0), horizon_months=budget.horizon_months,
        served_kg_month=ops.get("delivered_kg", 0.0), tkm_ref_month=ops.get("tkm_ref", 0.0),
        tkm_actual_month=ops.get("tkm_actual", 0.0), km_total_month=ops.get("km_total", 0.0))
    return {"ports": len(d.selected_port_ids), "assets": det.get("fleet_assets_n", 0),
            "plan_served_kg": d.demand_satisfied_kg, "plan_served_pct":
            round(d.demand_satisfied_kg / d.demand_total_kg * 100, 2) if d.demand_total_kg else None,
            "ops_served_kg": ops.get("delivered_kg"), "ops_served_pct": ops.get("demand_served_pct"),
            "ontime_pct": ops.get("ontime_pct"), "small_delivered_pct": (ops.get("small_settlements") or {}).get("delivered_pct"),
            "emergency_delivered_pct": ((ops.get("by_class") or {}).get("EMERGENCY") or {}).get("delivered_pct"),
            "empty_km_pct": ops.get("empty_km_pct"), "tco_per_kg": uc["tco_per_kg"], "cash_per_kg": uc["cash_per_kg"],
            "tco_per_tkm_ref": uc["tco_per_tkm_ref"], "capex_rub": d.total_capex_rub,
            "cash_total_rub": round(d.total_capex_rub + (det.get("port_opex_rub", 0.0) + ops.get("var_cost_rub", 0.0)
                                    + ops.get("delivered_kg", 0.0) * ec.HANDLING_RUB_PER_KG) * budget.horizon_months, 0),
            "unit_costs": uc}


def run_pipeline(*, budget: BudgetScenario, month: int, scenario: DemandScenario, weather_id: str,
                 small_weight: float = 1.0, min_share: Optional[Dict[str, float]] = None,
                 unavailable_assets: Optional[List[str]] = None, weather_change: Optional[Dict[str, Any]] = None,
                 refine: bool = False, seed: int = 0, include_baseline: bool = True,
                 time_limit_s: float = 30.0) -> Dict[str, Any]:
    t0 = time.time()
    weather = fm.get_weather(weather_id)
    fc = build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=month, scenario=scenario)
    recon = od_reconciliation(fc)
    agg = aggregate_demand(fc)
    opts = PlanOptions(weather=weather, ridges=RIDGES, small_weight=small_weight,
                       min_share=min_share or {}, seed=seed, time_limit_s=time_limit_s)
    res = optimize_network("sakhalin-south", budget, PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS, fc,
                           EXISTING_FLEET, opts)
    cfg = ops_sim.OpsConfig(policy="priority_aging", backload=True, seed=seed,
                            unavailable_assets=list(unavailable_assets or []), weather_change=weather_change)
    ops = run_ops(res, fc, weather, cfg, budget)

    # --- обратная связь оперативного уровня в стратегический (один шаг) ---------
    refined: Optional[Dict[str, Any]] = None
    final_res, final_ops = res, ops
    if refine and res.decision.solver_status != SolverStatus.INFEASIBLE and res.decision.details:
        plan_kg = {pid: v["kg"] for pid, v in res.decision.details.get("port_load", {}).items()}
        ratio = {pid: min(1.0, ops.get("by_port_kg", {}).get(pid, 0.0) / kg) if kg > 1e-6 else 1.0
                 for pid, kg in plan_kg.items()}
        r2 = refine_capacity_bounds(budget, PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS, fc, EXISTING_FLEET,
                                    opts, ratio, max_iter=1)
        o2 = run_ops(r2, fc, weather, cfg, budget)
        refined = {"realized_kg_ratio": {k: round(v, 3) for k, v in ratio.items()},
                   "plan_served_kg_before": res.decision.demand_satisfied_kg,
                   "plan_served_kg_after": r2.decision.demand_satisfied_kg,
                   "ops_served_kg_before": ops.get("delivered_kg"), "ops_served_kg_after": o2.get("delivered_kg"),
                   "status": r2.decision.solver_status.value, "iteration": "1/1 (сходимость не доказана)"}
        if (o2.get("delivered_kg") or 0) >= (ops.get("delivered_kg") or 0):
            final_res, final_ops = r2, o2
            refined["adopted"] = True
        else:
            refined["adopted"] = False

    # --- честная базовая стратегия: те же бюджет, спрос, погода, кандидаты, борта ----
    base_res = base_ops = base_sum = None
    if include_baseline:
        base_res = baseline_decision(SETTLEMENTS, fc, AIRCRAFT_TYPES, PORT_CANDIDATES, EXISTING_FLEET, budget, opts)
        cfg_b = ops_sim.OpsConfig(policy="fifo", backload=False, technical_selection=False, seed=seed,
                                  unavailable_assets=list(unavailable_assets or []), weather_change=weather_change)
        base_ops = run_ops(base_res, fc, weather, cfg_b, budget)
        base_sum = _summary(base_res, base_ops, budget)

    plan_sum = _summary(final_res, final_ops, budget)
    kpi = compute_kpi(final_res.decision, SETTLEMENTS, budget, ops=final_ops)
    if base_sum:
        eff = {"delta_served_pp": round((plan_sum["ops_served_pct"] or 0) - (base_sum["ops_served_pct"] or 0), 2),
               "baseline_served_pct": base_sum["ops_served_pct"], "plan_served_pct": plan_sum["ops_served_pct"],
               "delta_ontime_pp": (round(plan_sum["ontime_pct"] - base_sum["ontime_pct"], 2)
                                   if plan_sum["ontime_pct"] is not None and base_sum["ontime_pct"] is not None else None),
               "baseline_tco_per_kg": base_sum["tco_per_kg"], "plan_tco_per_kg": plan_sum["tco_per_kg"],
               "delta_tco_per_kg": (round(plan_sum["tco_per_kg"] - base_sum["tco_per_kg"], 2)
                                    if plan_sum["tco_per_kg"] is not None and base_sum["tco_per_kg"] is not None else None),
               "baseline_cash_total_rub": base_sum["cash_total_rub"], "plan_cash_total_rub": plan_sum["cash_total_rub"],
               "note": "Сравнение при равных бюджете, спросе, погоде, кандидатах и начальном парке; "
                       "обе стратегии прошли один и тот же оперативный движок."}
        kpi["items"]["effect_vs_baseline"]["value"] = eff
        kpi["items"]["effect_vs_baseline"]["available"] = True
        kpi["values"]["effect_vs_baseline"] = eff
    return {
        "inputs": {"budget": budget.model_dump(), "month": month, "scenario": scenario.value, "weather": weather.to_dict(),
                   "small_weight": small_weight, "min_share": min_share or {}, "seed": seed,
                   "unavailable_assets": list(unavailable_assets or []), "weather_change": weather_change},
        "demand": {"total_kg": agg["total_kg"], "by_destination": {k: round(v, 2) for k, v in agg["by_destination"].items()},
                   "by_category": {k: round(v, 2) for k, v in agg["by_category"].items()},
                   "reconciliation": recon},
        "decision": final_res.decision.model_dump(),
        "plan_initial": res.decision.model_dump() if final_res is not res else None,
        "ops": final_ops, "refine": refined,
        "kpi": kpi,
        "baseline": {"decision": base_res.decision.model_dump() if base_res else None, "ops": base_ops, "summary": base_sum},
        "plan_summary": plan_sum,
        "ports_detail": [{"id": pid, "name": PORTS[pid].name, "settlement_id": PORTS[pid].settlement_id,
                          "lat": PORTS[pid].lat, "lng": PORTS[pid].lng, "power": PORTS[pid].power_220v.value,
                          "can_charge": PORTS[pid].can_charge, "fleet": final_res.decision.fleet_plan.get(pid, {})}
                         for pid in final_res.decision.selected_port_ids],
        "settlements": [s.model_dump() for s in SETTLEMENTS],
        "elapsed_s": round(time.time() - t0, 2),
        "note": "preview — не создаёт брони, не утверждает закупки.",
    }


# ---------------------------------------------------------------------------
# Изменение погоды: обнаружение проблемы, пересчёт, допустимая альтернатива
# ---------------------------------------------------------------------------

def weather_event(*, budget: BudgetScenario, month: int, scenario: DemandScenario, from_weather_id: str,
                  to_weather_id: str, seed: int = 0, small_weight: float = 1.0,
                  min_share: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """Что меняется для действующего плана при новой погоде.

    1) берём план, построенный под from_weather;
    2) проверяем каждый его рейс при to_weather (ветер, допуск типа, рельеф) — «обнаружение проблемы»;
    3) пересчитываем сеть и поток под to_weather — «перерасчёт»;
    4) сравниваем: что потеряно, что можно выполнить — «допустимая альтернатива».
    """
    w0, w1 = fm.get_weather(from_weather_id), fm.get_weather(to_weather_id)
    fc = build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=month, scenario=scenario)
    o0 = PlanOptions(weather=w0, ridges=RIDGES, small_weight=small_weight, min_share=min_share or {}, seed=seed)
    cur = optimize_network("evt", budget, PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS, fc, EXISTING_FLEET, o0)
    problems: List[Dict[str, Any]] = []
    sett = {s.id: s for s in SETTLEMENTS}
    for c in cur.cycles:
        a = TYPES[c["type"]]
        port = PORTS[c["port"]]
        reasons = []
        m = fm.link_metrics(a, c["dist_km"], w1.wind_mps, c["kind"])
        if not m.feasible:
            reasons.append(f"рейс недостижим при ветре {w1.wind_mps:.0f} м/с: {m.reason}")
        elif m.payload_kg < c["payload_kg"] - 1e-6:
            reasons.append(f"нагрузка снижается с {c['payload_kg']:.1f} до {m.payload_kg:.1f} кг")
        share = fm.flyable_share(a, w1, seed)
        if share < 0.999:
            reasons.append(f"тип {a.id} допущен по погоде {share * 100:.0f}% рабочих часов "
                           f"(ветер {a.max_wind_mps:.0f} / порывы {a.max_gust_mps:.0f} м/с, видимость ≥ {a.min_visibility_m:.0f} м)")
        s_obj = sett[c["settlement"]]
        sig, txt = route_signal((port.lat, port.lng), (s_obj.lat, s_obj.lng), RIDGES, w1.wind_from_deg, w1.data_fresh)
        if sig != Signal.NO_SIGNAL:
            reasons.append(f"{SIGNAL_LABEL[sig]}: {txt}")
        if reasons:
            problems.append({"port": c["port"], "type": c["type"], "settlement": c["settlement"], "kind": c["kind"],
                             "cycles": c["cycles"], "kg": c["kg"], "reasons": reasons})
    o1 = _clone(o0, weather=w1)
    alt = optimize_network("evt", budget, PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS, fc, EXISTING_FLEET, o1)
    cur_real = _realize(cur, o1, fc)
    return {
        "from_weather": w0.to_dict(), "to_weather": w1.to_dict(),
        "problem_detected": bool(problems), "affected_flows": problems,
        "affected_kg": round(sum(p["kg"] for p in problems), 2),
        "current_plan": {"planned_kg": cur.decision.demand_satisfied_kg,
                         "realizable_under_new_weather_kg": cur_real.decision.demand_satisfied_kg},
        "alternative_plan": {"status": alt.decision.solver_status.value, "served_kg": alt.decision.demand_satisfied_kg,
                             "ports": alt.decision.selected_port_ids, "fleet": alt.decision.fleet_plan,
                             "tco_per_kg": (alt.decision.details or {}).get("unit_costs", {}).get("tco_per_kg"),
                             "blocked_links": (alt.decision.details or {}).get("blocked_links_total")},
        "delta_vs_current_kg": round(alt.decision.demand_satisfied_kg - cur_real.decision.demand_satisfied_kg, 2),
        "note": "Альтернатива — пересчёт сети под новую погоду; бронь и закупки не меняются без решения оператора.",
    }


def _realize(res: PlanResult, opts: PlanOptions, fc) -> PlanResult:
    from app.economics_v3 import realize_under_weather
    return realize_under_weather(res, opts, AIRCRAFT_TYPES, fc, SETTLEMENTS)


# ---------------------------------------------------------------------------
# Четыре контрольных опыта правила «поток × гребень» (V1.0 §4)
# ---------------------------------------------------------------------------

SITE_A = {"id": "A", "name": "Участок A — открытая местность", "lat": 46.70, "lng": 142.55}
SITE_B = {"id": "B", "name": "Участок B — восточный склон у гребня", "lat": 46.70, "lng": 142.96}


def terrain_experiments() -> Dict[str, Any]:
    exps = [
        ("Западный ветер на A и B", 270.0, True, "Рельеф при одинаковом ветре"),
        ("Северный ветер на B", 0.0, True, "Только направление; сила и порыв прежние"),
        ("Восточный ветер на B", 90.0, True, "Направление в обратную сторону"),
        ("Западный ветер, снимок устарел", 270.0, False, "Качество данных при том же профиле"),
    ]
    out = []
    for name, wdir, fresh, what in exps:
        row = {"experiment": name, "changes": what, "wind_from_deg": wdir, "data_fresh": fresh, "sites": {}}
        for s in (SITE_A, SITE_B):
            sig, txt = site_signal(s["lat"], s["lng"], RIDGES, wdir, fresh)
            row["sites"][s["id"]] = {"signal": sig.value, "label": SIGNAL_LABEL[sig], "reason": txt}
        out.append(row)
    return {"ridge": {"id": RIDGES[0].id, "name": RIDGES[0].name, "axis_deg": round(RIDGES[0].axis_deg, 1),
                      "p1": RIDGES[0].p1, "p2": RIDGES[0].p2, "note": RIDGES[0].note},
            "sites": [SITE_A, SITE_B], "experiments": out,
            "note": "Профили, площадка и ветровые варианты синтетические (как в спецификации); "
                    "проверяется геометрическая логика и качество входов, не прогноз фактической турбулентности."}
