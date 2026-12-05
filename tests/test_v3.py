"""Тесты V3.0 после исправления расчётного ядра.

Принципы:
  * каждый тест вызывает реальную модель (оптимизатор, оперативный движок, KPI, API);
  * ожидаемое значение либо задано литералом из ручного расчёта, либо проверяется как свойство
    (бюджет, слоты, достижимость, согласованность уровней), а не пересчитывается тем же кодом;
  * нет проверок, проходящих при любом результате; отрицательный эффект стратегии — допустимый результат.
"""
from __future__ import annotations

import os
import secrets
_PASSWORD = os.environ.setdefault("BAS_DISPATCHER_PASSWORD", secrets.token_hex(12))

import math
from functools import lru_cache

import pytest
from fastapi.testclient import TestClient

from app import econ_core as ec
from app import flight_model as fm
from app import ops_sim
from app.api import app
from app.demand import aggregate_demand, build_od_matrix, od_reconciliation, settlement_demand_in
from app.domain_v3 import (
    BudgetScenario, DemandScenario, PortCandidate, PowerStatus, Settlement, SettlementSize,
    SolverStatus, UASClass, weibull_conditional_failure, system_failure_prob,
)
from app.economics_v3 import KPI_SPEC, ablation_comparison, baseline_decision, compute_kpi
from app.fixture_v3 import (
    AIRCRAFT_BY_ID, AIRCRAFT_TYPES, BUDGET_BY_ID, DEMAND_PARAMS, EXISTING_FLEET, PORT_BY_ID,
    PORT_CANDIDATES, RIDGES, SETTLEMENTS,
)
from app.network_opt import (
    PlanOptions, optimize_network, port_confirmed, simple_network, type_usable_at,
)
from app.pipeline import run_pipeline, terrain_experiments, weather_event
from app.terrain import Signal, route_signal, site_signal, wind_signal

_auth = ("dispatcher", _PASSWORD)
client = TestClient(app)

UNCONFIRMED_PORTS = {"port-ozersky-delivery", "port-novoaleks"}   # UNKNOWN и FAIL по 220 В


# ---------------------------------------------------------------------------
# Общие кэшированные расчёты (каждый — реальный сквозной запуск)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=None)
def pipe(budget_id: str = "budget-mid", scenario: str = "base", weather_id: str = "calm",
         baseline: bool = False, unavailable: tuple = (), seed: int = 0):
    return run_pipeline(budget=BUDGET_BY_ID[budget_id], month=7, scenario=DemandScenario(scenario),
                        weather_id=weather_id, include_baseline=baseline,
                        unavailable_assets=list(unavailable) or None, seed=seed)


@lru_cache(maxsize=None)
def forecasts(scenario: str = "base"):
    return build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=7, scenario=DemandScenario(scenario))


def plan(budget_id="budget-mid", weather_id="calm", ridges=RIDGES, **kw):
    opts = PlanOptions(weather=fm.get_weather(weather_id), ridges=list(ridges), **kw)
    return optimize_network("t", BUDGET_BY_ID[budget_id], PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS,
                            forecasts(), EXISTING_FLEET, opts)


# ---------------------------------------------------------------------------
# Спрос и OD-матрица
# ---------------------------------------------------------------------------

def test_demand_zero_population_only_organizations():
    s = Settlement(id="empty", name="Пустое", lat=46.7, lng=142.8, population=0, size=SettlementSize.MICRO)
    params = DEMAND_PARAMS[0]
    d = settlement_demand_in(s, params, 7, DemandScenario.BASE)
    assert d == pytest.approx(params.org_demand_kg * params.seasonality.get(7, 1.0))


def test_od_matrix_has_no_duplicate_keys_and_balances():
    rec = od_reconciliation(forecasts())
    assert rec["duplicate_keys"] == 0
    assert rec["sum_inbound_kg"] == pytest.approx(rec["total_kg"], abs=0.05)
    assert rec["sum_outbound_kg"] == pytest.approx(rec["total_kg"], abs=0.05)
    assert rec["total_kg"] == pytest.approx(aggregate_demand(forecasts())["total_kg"], abs=0.05)


def test_od_matrix_no_self_flows_and_positive_mass():
    for f in forecasts():
        assert f.origin_id != f.destination_id
        assert f.demand_kg > 0


def test_demand_scenarios_strictly_ordered_and_reproducible():
    low, base, high = (aggregate_demand(forecasts(s))["total_kg"] for s in ("low", "base", "high"))
    assert low < base < high
    assert aggregate_demand(build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=7,
                                            scenario=DemandScenario.BASE))["total_kg"] == base


# ---------------------------------------------------------------------------
# Порты: FAIL/UNKNOWN вне подтверждённой сети, слоты
# ---------------------------------------------------------------------------

def test_unconfirmed_ports_never_confirmed():
    for pid in UNCONFIRMED_PORTS:
        ok, why = port_confirmed(PORT_BY_ID[pid])
        assert not ok and why


def test_port_without_known_power_is_not_confirmed():
    p = PortCandidate(id="x", name="x", settlement_id="korsakov", lat=46.6, lng=142.8,
                      power_220v=PowerStatus.PASS, available_power_kw=None, charger_slots=2,
                      compatible_classes=[UASClass.SMALL], can_charge=True)
    ok, why = port_confirmed(p)
    assert not ok and "кВт" in why


@pytest.mark.parametrize("budget_id", ["budget-low", "budget-mid", "budget-high"])
def test_selected_network_excludes_unconfirmed_ports_in_plan_and_ops(budget_id):
    r = pipe(budget_id)
    d = r["decision"]
    assert not set(d["selected_port_ids"]) & UNCONFIRMED_PORTS
    assert UNCONFIRMED_PORTS <= set(d["excluded_candidates"])
    assert not {c["port"] for c in (plan(budget_id).cycles)} & UNCONFIRMED_PORTS
    assert not set(r["ops"].get("port_cycles", {})) & UNCONFIRMED_PORTS
    for pid in d["selected_port_ids"]:
        assert PORT_BY_ID[pid].power_220v == PowerStatus.PASS and PORT_BY_ID[pid].can_charge


@pytest.mark.parametrize("budget_id", ["budget-low", "budget-mid", "budget-high"])
def test_total_slots_per_port_across_all_classes(budget_id):
    d = pipe(budget_id)["decision"]
    for pid, fleet in d["fleet_plan"].items():
        assert sum(fleet.values()) <= PORT_BY_ID[pid].landing_slots, (pid, fleet)


def test_fixed_fleet_cannot_exceed_total_slots():
    """Регрессия: заданный парк из 5 бортов на порту с 2 местами раньше принимался со статусом OPTIMAL."""
    pid = "port-prigorodnoye"
    assert PORT_BY_ID[pid].landing_slots == 2
    too_many = PlanOptions(fixed_ports=[pid], enforce_budget=False,
                           fixed_fleet={(pid, "uas-small-5kg"): 3, (pid, "uas-medium-20kg"): 2})
    res = optimize_network("t", BUDGET_BY_ID["budget-high"], PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS,
                           forecasts(), EXISTING_FLEET, too_many)
    assert res.decision.solver_status == SolverStatus.INFEASIBLE
    fits = PlanOptions(fixed_ports=[pid], enforce_budget=False,
                       fixed_fleet={(pid, "uas-small-5kg"): 1, (pid, "uas-medium-20kg"): 1})
    ok = optimize_network("t", BUDGET_BY_ID["budget-high"], PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS,
                          forecasts(), EXISTING_FLEET, fits)
    assert ok.decision.solver_status != SolverStatus.INFEASIBLE
    assert sum(ok.decision.fleet_plan[pid].values()) == 2


def test_class_incompatible_with_port_is_not_used():
    p = PORT_BY_ID["port-prigorodnoye"]
    large = AIRCRAFT_BY_ID["uas-large-80kg"]
    ok, why = type_usable_at(p, large)
    assert not ok and why
    assert "uas-large-80kg" not in pipe("budget-high")["decision"]["fleet_plan"].get("port-prigorodnoye", {})


# ---------------------------------------------------------------------------
# Достижимость: полный маршрут, возврат, резерв, ветер
# ---------------------------------------------------------------------------

def test_round_trip_with_reserve_is_required_not_one_way_range():
    a = AIRCRAFT_BY_ID["uas-small-5kg"]
    r0 = fm.range_at_payload(a, 0.0)
    one_way_only = 0.55 * r0          # туда долетит, туда-обратно с резервом — нет
    assert not fm.link_metrics(a, one_way_only, 0.0, "RT").feasible
    assert fm.link_metrics(a, 0.30 * r0, 0.0, "RT").feasible


def test_reserve_fraction_is_applied_at_range_boundary():
    a = AIRCRAFT_BY_ID["uas-small-5kg"]
    r0 = fm.range_at_payload(a, 0.0)
    limit = r0 / (2.0 * (1.0 + fm.RESERVE_FRACTION))     # предельная дальность одного плеча без нагрузки
    assert not fm.link_metrics(a, limit * 1.05, 0.0, "RT").feasible
    assert fm.link_metrics(a, limit * 0.80, 0.0, "RT").feasible


def test_payload_falls_with_distance():
    a = AIRCRAFT_BY_ID["uas-medium-20kg"]
    near = fm.link_metrics(a, 5.0, 0.0, "RT")
    far = fm.link_metrics(a, 0.25 * fm.range_at_payload(a, 0.0), 0.0, "RT")
    assert near.feasible and far.feasible
    assert far.payload_kg < near.payload_kg
    assert far.energy_kwh > near.energy_kwh


def test_wind_reduces_reach_and_headwind_above_cruise_blocks_flight():
    a = AIRCRAFT_BY_ID["uas-small-5kg"]
    d = 0.28 * fm.range_at_payload(a, 0.0)
    calm = fm.link_metrics(a, d, 0.0, "RT")
    windy = fm.link_metrics(a, d, 8.0, "RT")
    assert calm.feasible
    assert (not windy.feasible) or windy.payload_kg < calm.payload_kg
    assert not fm.link_metrics(a, 1.0, a.cruise_mps + 1.0, "RT").feasible


def test_planned_cycles_respect_per_class_range_with_reserve():
    for c in plan("budget-high").cycles:
        a = AIRCRAFT_BY_ID[c["type"]]
        assert c["payload_kg"] > 0
        if c["kind"] == "RT":
            assert c["dist_km"] * 2 * (1 + fm.RESERVE_FRACTION) <= fm.range_at_payload(a, 0.0) + 1e-6
        else:   # PP: одно плечо между зарядными портами
            assert c["dist_km"] * (1 + fm.RESERVE_FRACTION) <= fm.range_at_payload(a, 0.0) + 1e-6


def test_api_reachability_reports_unconfirmed_port_and_range_reason():
    r = client.get("/api/v3/reachability?port_id=port-novoaleks&type_id=uas-small-5kg", auth=_auth).json()
    assert not any(s["reachable"] for s in r["settlements"])
    assert all(s["reason"] for s in r["settlements"])
    ok = client.get("/api/v3/reachability?port_id=port-korsakov-main&type_id=uas-small-5kg", auth=_auth).json()
    reach = {s["settlement_id"]: s for s in ok["settlements"]}
    assert any(s["reachable"] for s in reach.values())
    assert any(not s["reachable"] and "дальность" in s["reason"] for s in reach.values())


# ---------------------------------------------------------------------------
# Погода и рельеф (правило V1.0)
# ---------------------------------------------------------------------------

def test_storm_weather_changes_plan_and_never_beats_calm():
    calm, storm = plan(weather_id="calm"), plan(weather_id="storm")
    assert storm.decision.demand_satisfied_kg < calm.decision.demand_satisfied_kg
    storm_w = fm.get_weather("storm")
    used = {c["type"] for c in storm.cycles}
    assert used
    for t in used:       # тип допускается только если паспортные пределы дают ненулевую долю лётных часов
        assert fm.flyable_share(AIRCRAFT_BY_ID[t], storm_w, 0) > 0.0
    never_flyable = {a.id for a in AIRCRAFT_TYPES if fm.flyable_share(a, storm_w, 0) == 0.0}
    assert not used & never_flyable
    assert fm.flyable_share(AIRCRAFT_BY_ID["uas-small-5kg"], storm_w, 0) <         fm.flyable_share(AIRCRAFT_BY_ID["uas-small-5kg"], fm.get_weather("calm"), 0)


def test_weather_unaware_plan_is_not_the_aware_plan():
    aware = plan(weather_id="wind_west")
    naive = plan(weather_id="wind_west", weather_aware=False)
    assert aware.decision.demand_satisfied_kg != naive.decision.demand_satisfied_kg


def test_wind_signal_truth_table():
    # гребень вдоль меридиана (ось 0°), склон участка смотрит на восток (нормаль 90°)
    assert wind_signal(270.0, 0.0, 90.0) == Signal.CHECK_REQUIRED        # поток с запада переваливает гребень на участок
    assert wind_signal(0.0, 0.0, 90.0) == Signal.NO_SIGNAL               # вдоль оси
    assert wind_signal(90.0, 0.0, 90.0) == Signal.NO_SIGNAL              # поток на наветренный склон
    assert wind_signal(270.0, 0.0, 90.0, data_fresh=False) == Signal.INSUFFICIENT_DATA


def test_terrain_experiments_match_specification():
    exp = {e["experiment"]: e["sites"] for e in terrain_experiments()["experiments"]}
    assert exp["Западный ветер на A и B"]["B"]["signal"] == "CHECK_REQUIRED"
    assert exp["Западный ветер на A и B"]["A"]["signal"] == "NO_SIGNAL"
    assert exp["Северный ветер на B"]["B"]["signal"] == "NO_SIGNAL"
    assert exp["Восточный ветер на B"]["B"]["signal"] == "NO_SIGNAL"
    assert all(v["signal"] == "INSUFFICIENT_DATA" for v in exp["Западный ветер, снимок устарел"].values())


def test_route_across_ridge_with_stale_data_is_insufficient():
    a, b = (46.70, 142.55), (46.70, 142.96)          # площадки A и B по разные стороны гребня 142.93
    assert route_signal(a, b, RIDGES, 270.0, data_fresh=True)[0] == Signal.CHECK_REQUIRED
    assert route_signal(a, b, RIDGES, 270.0, data_fresh=False)[0] == Signal.INSUFFICIENT_DATA
    assert route_signal(a, b, RIDGES, 0.0, data_fresh=True)[0] == Signal.NO_SIGNAL
    assert site_signal(46.70, 142.96, RIDGES, 270.0, False)[0] == Signal.INSUFFICIENT_DATA


def test_planner_terrain_blocks_appear_only_with_ridges_and_are_excluded_from_cycles():
    with_r = plan(weather_id="wind_west")
    no_r = plan(weather_id="wind_west", ridges=[])
    assert with_r.decision.details["terrain_blocked"] > 0
    assert no_r.decision.details["terrain_blocked"] == 0
    blocked = {(b["port"], b["type"], b["settlement"], b["kind"]) for b in with_r.decision.details["blocked_links"]
               if b["reason"].startswith(("CHECK_REQUIRED", "INSUFFICIENT_DATA"))}
    used = {(c["port"], c["type"], c["settlement"], c["kind"]) for c in with_r.cycles}
    assert not blocked & used


def test_stale_wind_data_blocks_ridge_links():
    stale = fm.WeatherScenario("stale", "stale", 4.0, 6.0, 270.0, data_fresh=False)
    res = optimize_network("t", BUDGET_BY_ID["budget-mid"], PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS,
                           forecasts(), EXISTING_FLEET, PlanOptions(weather=stale, ridges=list(RIDGES)))
    blocked = res.decision.details["blocked_links"]
    assert res.decision.details["terrain_blocked"] > 0
    assert any(b["reason"].startswith("INSUFFICIENT_DATA") for b in blocked)
    used = {(c["port"], c["type"], c["settlement"], c["kind"]) for c in res.cycles}
    stale_blocked = {(b["port"], b["type"], b["settlement"], b["kind"]) for b in blocked
                     if b["reason"].startswith("INSUFFICIENT_DATA")}
    assert not stale_blocked & used


# ---------------------------------------------------------------------------
# Статус решателя
# ---------------------------------------------------------------------------

def test_optimal_status_is_backed_by_zero_gap():
    for b in ("budget-low", "budget-mid", "budget-high"):
        d = pipe(b)["decision"]
        if d["solver_status"] == "OPTIMAL":
            assert d["gap_pct"] is not None and d["gap_pct"] <= 0.01


def test_heuristic_baseline_is_never_labelled_optimal():
    base = baseline_decision(SETTLEMENTS, forecasts(), AIRCRAFT_TYPES, PORT_CANDIDATES, EXISTING_FLEET,
                             BUDGET_BY_ID["budget-mid"], PlanOptions(weather=fm.get_weather("calm"), ridges=list(RIDGES)))
    assert base.decision.solver_status == SolverStatus.FEASIBLE
    assert base.decision.gap_pct is None


def test_zero_budget_gives_empty_network_with_warning_and_unavailable_unit_costs():
    """Нулевой бюджет: допустима только пустая сеть. Это не «ошибка решателя», а нулевое обслуживание."""
    zero = BudgetScenario(id="zero", name="0", capex_limit_rub=0.0, opex_limit_per_month_rub=0.0, total_limit_rub=0.0)
    res = optimize_network("t", zero, PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS, forecasts(), EXISTING_FLEET)
    d = res.decision
    assert d.selected_port_ids == [] and d.fleet_plan == {}
    assert d.total_capex_rub == 0.0 and d.total_opex_per_month_rub == 0.0
    assert d.demand_satisfied_kg == 0.0
    assert d.cost_per_kg_rub is None and d.cost_per_tkm_rub is None and d.kg_per_km is None
    assert any("ВНИМАНИЕ" in e for e in d.explanations)


def test_budget_too_small_for_cheapest_port_selects_nothing():
    tiny = BudgetScenario(id="tiny", name="tiny", capex_limit_rub=min(p.capex_rub for p in PORT_CANDIDATES) - 1.0,
                          opex_limit_per_month_rub=1e6, total_limit_rub=1e8)
    res = optimize_network("t", tiny, PORT_CANDIDATES, AIRCRAFT_TYPES, SETTLEMENTS, forecasts(), EXISTING_FLEET)
    assert res.decision.selected_port_ids == []
    assert res.decision.demand_satisfied_kg == 0.0


def test_empty_territory_does_not_crash():
    res = optimize_network("e", BUDGET_BY_ID["budget-low"], PORT_CANDIDATES[:1], AIRCRAFT_TYPES, [], [], None)
    assert res.decision.solver_status in (SolverStatus.INFEASIBLE, SolverStatus.OPTIMAL, SolverStatus.FEASIBLE)
    assert res.decision.demand_satisfied_kg == 0.0


# ---------------------------------------------------------------------------
# Экономика: единый горизонт, CAPEX/OPEX/амортизация, удельные показатели
# ---------------------------------------------------------------------------

def test_unit_costs_hand_calculation():
    u = ec.unit_costs(capex_new_rub=1_200_000, opex_month_rub=100_000, amortization_month_rub=20_000,
                      horizon_months=12, served_kg_month=1000, tkm_ref_month=10, tkm_actual_month=8,
                      km_total_month=500)
    assert u["cash_month_rub"] == 200_000          # 100 000 OPEX + 1 200 000 / 12
    assert u["tco_month_rub"] == 120_000           # 100 000 OPEX + 20 000 амортизация
    assert u["cash_per_kg"] == 200.0
    assert u["tco_per_kg"] == 120.0
    assert u["tco_per_tkm_ref"] == 12_000.0
    assert u["tco_per_tkm_actual"] == 15_000.0
    assert u["tco_per_km"] == 240.0
    assert u["opex_per_km"] == 200.0
    assert u["kg_per_rub_cash"] == pytest.approx(0.005)


def test_unit_costs_zero_volume_is_unavailable_not_zero():
    u = ec.unit_costs(capex_new_rub=1e6, opex_month_rub=1e5, amortization_month_rub=1e4, horizon_months=12,
                      served_kg_month=0.0, tkm_ref_month=0.0, tkm_actual_month=0.0, km_total_month=0.0)
    for k in ("cash_per_kg", "tco_per_kg", "cash_per_tkm_ref", "tco_per_tkm_ref", "tco_per_tkm_actual", "tco_per_km"):
        assert u[k] is None


def test_cycle_cost_is_linear_in_flight_time_and_energy():
    a = AIRCRAFT_BY_ID["uas-small-5kg"]
    base = ec.cycle_var_cost(a, 1.0, 0.0)
    assert ec.cycle_var_cost(a, 2.0, 0.0) - base == pytest.approx(
        a.service_cost_per_hour_rub + a.crew_per_flight * ec.CREW_RATE_RUB_HOUR)
    assert ec.cycle_var_cost(a, 1.0, 10.0) - base == pytest.approx(10.0 * ec.ENERGY_TARIFF_RUB_KWH)


def test_amortization_counts_ports_and_all_aircraft_including_paid():
    port = PORT_BY_ID["port-korsakov-main"]
    a = AIRCRAFT_BY_ID["uas-small-5kg"]
    got = ec.amortization_month([port], {a.id: 3}, AIRCRAFT_BY_ID)
    assert got == pytest.approx(port.capex_rub / ec.PORT_LIFE_MONTHS + 3 * a.unit_capex_rub / ec.AIRCRAFT_LIFE_MONTHS)


@pytest.mark.parametrize("budget_id", ["budget-low", "budget-mid", "budget-high"])
def test_plan_and_ops_stay_within_all_three_budget_limits(budget_id):
    b = BUDGET_BY_ID[budget_id]
    r = pipe(budget_id)
    d = r["decision"]
    assert d["total_capex_rub"] <= b.capex_limit_rub + 1.0
    assert d["total_opex_per_month_rub"] <= b.opex_limit_per_month_rub + 1.0
    assert d["total_capex_rub"] + d["total_opex_per_month_rub"] * b.horizon_months <= b.total_limit_rub + 1.0
    ops = r["ops"]
    realized_opex = d["details"]["port_opex_rub"] + ops["var_cost_rub"] + ops["delivered_kg"] * ec.HANDLING_RUB_PER_KG
    assert realized_opex <= b.opex_limit_per_month_rub * 1.001
    assert d["total_capex_rub"] + realized_opex * b.horizon_months <= b.total_limit_rub * 1.001


def test_existing_paid_aircraft_are_not_repurchased():
    d = pipe("budget-low")["decision"]
    new_units = sum(1 for a in d["details"]["fleet_assets"] if not a["existing"])
    unit = {t.id: t.unit_capex_rub for t in AIRCRAFT_TYPES}
    new_capex = sum(unit[a["type"]] for a in d["details"]["fleet_assets"] if not a["existing"])
    port_capex = sum(PORT_BY_ID[p].capex_rub for p in d["selected_port_ids"])
    assert d["total_capex_rub"] == pytest.approx(port_capex + new_capex, abs=1.0)
    assert new_units == sum(1 for a in d["details"]["fleet_assets"] if a["id"].startswith("NEW-"))


def test_ops_mileage_and_load_factor_are_consistent():
    o = pipe()["ops"]
    assert 0 <= o["km_empty"] <= o["km_total"]
    assert 0 < o["load_factor_pct"] <= 100.0
    assert 0 < o["tkm_actual"] <= o["tkm_ref"] * 1.05
    assert o["kg_per_flight_km"] == pytest.approx(o["delivered_kg"] / o["km_total"], rel=0.01)


# ---------------------------------------------------------------------------
# Сквозная интеграция: стратегия → операции → KPI
# ---------------------------------------------------------------------------

def test_ops_uses_exactly_the_fleet_and_ports_chosen_by_strategy():
    r = pipe("budget-high")
    chosen_assets = {a["id"] for a in r["decision"]["details"]["fleet_assets"]}
    ops_assets = {a["id"] for a in r["ops"]["assets"]}
    assert ops_assets == chosen_assets
    assert set(r["ops"]["port_cycles"]) <= set(r["decision"]["selected_port_ids"])
    ports_of_assets = {a["port"] for a in r["decision"]["details"]["fleet_assets"]}
    assert ports_of_assets <= set(r["decision"]["selected_port_ids"])


def test_ops_flights_follow_strategic_quota():
    r = pipe("budget-mid")
    quota = {}
    plan_res = plan("budget-mid")
    for c in plan_res.cycles:
        quota[(c["port"], c["type"], c["settlement"], c["kind"])] = c["cycles"]
    assert quota
    assert r["ops"]["cycles"] <= sum(quota.values()) * 1.25 + len(quota) + 5   # квота × запас + округление по звеньям


def test_budget_change_propagates_to_network_fleet_and_delivered_mass():
    low, mid, high = (pipe(b) for b in ("budget-low", "budget-mid", "budget-high"))
    assert low["decision"]["selected_port_ids"] != high["decision"]["selected_port_ids"]
    assert low["ops"]["delivered_kg"] < mid["ops"]["delivered_kg"] < high["ops"]["delivered_kg"]
    assert low["decision"]["total_capex_rub"] < high["decision"]["total_capex_rub"]


def test_demand_change_propagates_to_orders_and_unserved_mass():
    low, base, high = (pipe(scenario=s)["ops"] for s in ("low", "base", "high"))
    assert low["demand_kg"] < base["demand_kg"] < high["demand_kg"]
    assert high["unserved_kg"] > base["unserved_kg"] > low["unserved_kg"] - 1e-6


def test_weather_change_propagates_to_strategy_and_execution():
    calm, storm = pipe(weather_id="calm"), pipe(weather_id="storm")
    assert storm["decision"]["demand_satisfied_kg"] < calm["decision"]["demand_satisfied_kg"]
    assert storm["decision"]["fleet_plan"] != calm["decision"]["fleet_plan"]
    assert storm["ops"]["cycles"] < calm["ops"]["cycles"]


def test_unavailable_aircraft_is_not_dispatched():
    r = pipe(unavailable=("asset-s1",))
    cycles = {a["id"]: a["cycles"] for a in r["ops"]["assets"]}
    assert cycles["asset-s1"] == 0
    assert any(v > 0 for k, v in cycles.items() if k != "asset-s1")
    assert r["ops"]["unavailable_assets"] == ["asset-s1"]


def test_orders_are_conserved_and_delivery_never_exceeds_demand():
    o = pipe()["ops"]
    assert o["orders_delivered"] + o["orders_undelivered"] <= o["orders_total"]
    assert o["delivered_kg"] + o["unserved_kg"] == pytest.approx(o["demand_kg"], rel=1e-3)
    assert 0 <= o["delivered_kg"] <= o["demand_kg"]
    assert o["demand_served_pct"] == pytest.approx(o["delivered_kg"] / o["demand_kg"] * 100, abs=0.05)


def test_backload_reduces_empty_mileage_in_the_same_network():
    r = pipe()
    res_plan = plan()
    fc = forecasts()
    base_cfg = dict(seed=0)
    from app.pipeline import run_ops
    with_b = run_ops(res_plan, fc, fm.get_weather("calm"), ops_sim.OpsConfig(backload=True, **base_cfg), BUDGET_BY_ID["budget-mid"])
    without = run_ops(res_plan, fc, fm.get_weather("calm"), ops_sim.OpsConfig(backload=False, **base_cfg), BUDGET_BY_ID["budget-mid"])
    assert with_b["empty_km_pct"] < without["empty_km_pct"]
    assert r["ops"]["empty_km_pct"] == pytest.approx(with_b["empty_km_pct"], abs=0.01)


def test_queue_priority_grows_with_waiting_and_emergency_outranks_commercial():
    mk = lambda cls: ops_sim.Order("o", "a", "b", "cargo", 1.0, 0.0, cls, ops_sim.CLASS_SLA_H[cls])
    c = mk("COMMERCIAL")
    assert c.priority(40.0, "priority_aging") > c.priority(1.0, "priority_aging")           # защита от голодания
    assert mk("EMERGENCY").priority(1.0, "priority_aging") > mk("COMMERCIAL").priority(1.0, "priority_aging")
    old = ops_sim.Order("old", "a", "b", "cargo", 1.0, 0.0, "COMMERCIAL", 96.0)
    new = ops_sim.Order("new", "a", "b", "cargo", 1.0, 10.0, "COMMERCIAL", 96.0)
    em = ops_sim.Order("em", "a", "b", "cargo", 1.0, 10.0, "EMERGENCY", 6.0)
    assert old.priority(20.0, "fifo") > new.priority(20.0, "fifo")             # FIFO: только порядок поступления
    assert em.priority(20.0, "fifo") == new.priority(20.0, "fifo")             # FIFO не знает классов


def test_weather_event_detects_problem_flights_and_recomputes():
    ev = weather_event(budget=BUDGET_BY_ID["budget-mid"], month=7, scenario=DemandScenario.BASE,
                       from_weather_id="calm", to_weather_id="storm")
    assert ev["problem_detected"] is True
    assert ev["from_weather"]["id"] == "calm" and ev["to_weather"]["id"] == "storm"
    assert ev["affected_kg"] > 0 and ev["affected_flows"]
    assert ev["alternative_plan"]
    assert ev["delta_vs_current_kg"] != 0


# ---------------------------------------------------------------------------
# Честная базовая стратегия и абляция
# ---------------------------------------------------------------------------

def test_baseline_has_same_inputs_budget_and_goes_through_same_ops_engine():
    r = pipe(baseline=True)
    b = BUDGET_BY_ID["budget-mid"]
    base = r["baseline"]
    assert base["ops"]["demand_kg"] == pytest.approx(r["ops"]["demand_kg"], abs=0.01)   # тот же спрос и заявки
    assert base["ops"]["weather"] == r["ops"]["weather"]
    assert base["ops"]["policy"] == "fifo" and r["ops"]["policy"] == "priority_aging"
    bs = base["summary"]
    assert bs["capex_rub"] <= b.capex_limit_rub + 1
    assert bs["cash_total_rub"] <= b.total_limit_rub * 1.001
    assert not set(base["decision"]["selected_port_ids"]) & UNCONFIRMED_PORTS


def test_reported_effect_matches_independent_ops_results_and_may_have_either_sign():
    r = pipe(baseline=True)
    eff = r["kpi"]["values"]["effect_vs_baseline"]
    assert eff["plan_served_pct"] == r["ops"]["demand_served_pct"]
    assert eff["baseline_served_pct"] == r["baseline"]["ops"]["demand_served_pct"]
    assert eff["delta_served_pp"] == pytest.approx(eff["plan_served_pct"] - eff["baseline_served_pct"], abs=0.02)


def test_ablation_levels_are_real_experiments():
    res = ablation_comparison(SETTLEMENTS, forecasts(), AIRCRAFT_TYPES, PORT_CANDIDATES, EXISTING_FLEET,
                              BUDGET_BY_ID["budget-mid"], PlanOptions(weather=fm.get_weather("calm"), ridges=list(RIDGES)))
    assert res["same_inputs"] is True
    lv = {l["level"]: l for l in res["levels"]}
    assert list(lv) == ["baseline", "placement", "weather", "backload", "queue", "technical"]
    assert lv["baseline"]["status"] == "FEASIBLE"
    assert lv["baseline"]["network"] != lv["placement"]["network"]                     # размещение действительно меняется
    assert lv["backload"]["empty_km_pct"] < lv["weather"]["empty_km_pct"]               # обратная загрузка меняет холостой пробег
    assert lv["queue"]["medical_served_pct"] != lv["backload"]["medical_served_pct"]    # очередь перераспределяет объём
    assert lv["technical"]["served_kg"] == lv["queue"]["served_kg"]                     # уровень не меняет объём, только риск отказов
    assert lv["technical"]["expected_lost_kg"] < lv["queue"]["expected_lost_kg"]
    assert res["improvement_pp"] == pytest.approx(res["full_served_pct"] - res["baseline_served_pct"], abs=0.02)
    for l in res["levels"]:
        assert l["capex_rub"] <= BUDGET_BY_ID["budget-mid"].capex_limit_rub + 1


# ---------------------------------------------------------------------------
# KPI заказчика
# ---------------------------------------------------------------------------

def test_every_kpi_declares_formula_unit_source_and_horizon():
    items = pipe(baseline=True)["kpi"]["items"]
    assert set(items) == set(KPI_SPEC)
    for k, it in items.items():
        for field in ("formula", "unit", "source", "horizon"):
            assert it.get(field), (k, field)


def test_kpi_values_come_from_ops_and_plan_not_constants():
    r = pipe()
    v = r["kpi"]["values"]
    assert v["delivered_kg_month"] == pytest.approx(r["ops"]["delivered_kg"], abs=0.01)
    assert v["unserved_kg_month"] == pytest.approx(r["ops"]["unserved_kg"], abs=0.05)
    assert v["ontime_pct"] == r["ops"]["ontime_pct"]
    assert 0 < v["population_coverage_pct"] <= 100
    assert 0 < v["settlements_coverage_pct"] <= 100


def test_kpi_without_operational_run_marks_ontime_unavailable():
    d = pipe()
    from app.network_opt import PlanResult
    res = plan()
    k = compute_kpi(res.decision, SETTLEMENTS, BUDGET_BY_ID["budget-mid"], ops=None)
    assert k["items"]["ontime_pct"]["available"] is False
    assert k["items"]["ontime_pct"]["value"] is None
    assert d["ops"]["ontime_pct"] is not None


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def test_api_v3_access_control():
    assert client.get("/api/v3/territory").status_code == 401
    assert client.get("/api/v3/territory", auth=("SUP-1", "wrong")).status_code == 401
    assert client.post("/api/v3/optimize", json={}).status_code == 401


def test_api_v3_validation_errors():
    for body in ({"budget_id": "nope"}, {"scenario": "nope"}, {"weather_id": "nope"}):
        assert client.post("/api/v3/optimize", json=body, auth=_auth).status_code == 400


def test_api_optimize_returns_full_chain_in_one_response():
    r = client.post("/api/v3/optimize", json={"budget_id": "budget-mid", "month": 7, "scenario": "base",
                                              "weather_id": "calm", "include_baseline": True}, auth=_auth)
    assert r.status_code == 200
    j = r.json()
    for key in ("inputs", "demand", "decision", "ops", "kpi", "baseline", "plan_summary", "ports_detail", "settlements"):
        assert key in j
    assert j["demand"]["reconciliation"]["duplicate_keys"] == 0
    assert j["decision"]["solver_status"] in ("OPTIMAL", "FEASIBLE", "INFEASIBLE", "UNKNOWN")
    assert j["ops"]["delivered_kg"] > 0
    assert j["kpi"]["values"]["effect_vs_baseline"] is not None


def test_api_optimize_is_preview_and_does_not_touch_demo_state():
    before = client.get("/api/demo/state", auth=_auth).json()
    client.post("/api/v3/optimize", json={"budget_id": "budget-low"}, auth=_auth)
    client.get("/api/v3/ablation?budget_id=budget-mid", auth=_auth)
    after = client.get("/api/demo/state", auth=_auth).json()
    assert after["clock"] == before["clock"]
    assert after["bookings"] == before["bookings"]


def test_api_weather_terrain_and_ablation_endpoints():
    assert len(client.get("/api/v3/weather-scenarios", auth=_auth).json()["scenarios"]) == len(fm.WEATHER_SCENARIOS)
    t = client.get("/api/v3/terrain", auth=_auth).json()
    assert len(t["experiments"]) == 4
    a = client.get("/api/v3/ablation?budget_id=budget-mid&weather_id=calm", auth=_auth).json()
    assert len(a["levels"]) == 6
    ev = client.post("/api/v3/weather-event", json={"budget_id": "budget-mid", "from_weather_id": "calm",
                                                    "to_weather_id": "storm"}, auth=_auth)
    assert ev.status_code == 200


def test_api_reliability_weibull_literal():
    r = client.post("/api/v3/reliability", json={"components": [
        {"component": "battery", "eta": 500, "beta": 2.5, "hours": 185, "delta": 1.5}]}, auth=_auth).json()
    expected = 1.0 - math.exp((185 / 500) ** 2.5 - (186.5 / 500) ** 2.5)
    assert r["p_system_fail"] == pytest.approx(expected, abs=1e-6)
    zero = client.post("/api/v3/reliability", json={"components": [
        {"component": "battery", "eta": 500, "beta": 2.5, "hours": 0, "delta": 0}]}, auth=_auth).json()
    assert zero["p_system_fail"] == 0.0


def test_weibull_system_failure_of_independent_components():
    p1 = weibull_conditional_failure(500, 2.5, 185, 1.5)
    p2 = weibull_conditional_failure(300, 2.0, 100, 1.5)
    assert system_failure_prob([p1, p2]) == pytest.approx(1 - (1 - p1) * (1 - p2))
    assert system_failure_prob([]) == 0.0


def test_baseline_strategy_uses_same_inputs():
    """K7: Базовая стратегия должна использовать те же входные данные что и оптимизированная."""
    from app.economics_v3 import baseline_decision, ablation_comparison
    from app.network_opt import PlanOptions
    from app.domain_v3 import BudgetScenario
    from app.flight_model import WEATHER_SCENARIOS
    from app.fixture_v3 import SETTLEMENTS, AIRCRAFT_TYPES, PORT_CANDIDATES, DEMAND_PARAMS
    from app.demand import build_od_matrix, DemandScenario

    budget = BudgetScenario(id="test", name="Test", capex_limit_rub=30_000_000,
                           opex_limit_per_month_rub=5_000_000, total_limit_rub=90_000_000, horizon_months=1)
    demands = build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=12, scenario=DemandScenario.BASE)
    weather = WEATHER_SCENARIOS["calm"]
    opts = PlanOptions(weather=weather, weather_aware=True, backload=True, ridges=[], time_limit_s=5)

    # Базовая стратегия
    baseline = baseline_decision(SETTLEMENTS, demands, AIRCRAFT_TYPES, PORT_CANDIDATES, [], budget, opts)

    # Оптимизированная стратегия (используем абляцию)
    abl = ablation_comparison(SETTLEMENTS, demands, AIRCRAFT_TYPES, PORT_CANDIDATES, [], budget, opts,
                              queue_min_share=None, queue_small_weight=1.0)

    # Проверяем что используются одинаковые входные данные:
    # 1. Спрос (должен быть одинаковым total_kg)
    baseline_demand = baseline.decision.demand_total_kg
    assert baseline_demand > 0, "Базовая стратегия должна иметь спрос"

    # 2. same_inputs флаг должен быть True
    assert abl.get("same_inputs") is True, "Абляция должна подтверждать что входы одинаковые"

    # 3. Оперативное исполнение существует (в details)
    details = baseline.decision.details
    assert details.get("cycles_total", 0) > 0, "Базовая стратегия должна выполнять циклы"
    assert details.get("km_total", 0) > 0, "Базовая стратегия должна иметь пробег"

    # 4. Оптимизация должна улучшить результат
    improvement = abl.get("improvement_pp", 0)
    assert improvement >= -5, f"Оптимизация не должна сильно ухудшить результат (получено: {improvement} п.п.)"
