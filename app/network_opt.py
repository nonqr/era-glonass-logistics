"""Стратегический оптимизатор сети (V3.0 §6.2–6.3): MILP на HiGHS (scipy.optimize.milp).

Решения первой стадии: y_p ∈ {0,1} — порт, n_pk ∈ Z+ — число БАС типа k на порту p
(существующие борта входят в n_pk без повторной оплаты).
Решения второй стадии (агрегат за месяц): x — число циклов «порт → поселение → порт»,
z — перевезённые кг по OD и категориям. Циклы трёх видов: O (груз туда, пустой возврат),
R (пустой вылет, груз обратно), B (груз в обе стороны — обратная загрузка).

Ограничения: OD-спрос, нагрузка на плечо из паспорта и дальности, налёт борта (с погодой),
время и энергия зарядки порта (слоты и кВт), число аппаратов ≤ мест, класс БАС и мощность
зарядного места, три бюджета (CAPEX, OPEX/мес, итог за горизонт), минимумы по категориям.
Цели решаются лексикографически (F1 взвешенный спрос → невзвешенный → т·км → TCO → энергия).

Статус: OPTIMAL — только если каждый уровень решён HiGHS до оптимума (gap ≤ 1e-6);
FEASIBLE — достигнут лимит времени; INFEASIBLE — нет допустимого решения (даётся диагностика).
Агрегатная модель — верхняя оценка ёмкости (V3.0 §6.3): её проверяет оперативный движок.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from app import econ_core as ec
from app import flight_model as fm
from app.domain_v3 import (
    AircraftType, BudgetScenario, DemandForecast, FleetAsset, NetworkDecision,
    PortCandidate, PowerStatus, Settlement, SolverStatus,
)
from app.flight_model import WeatherScenario, haversine_km
from app.terrain import RidgeSegment, Signal, route_signal

PAYLOAD_FILL = 0.85          # реальная заполняемость нагрузки (неделимые заявки, упаковка)
SMALL_POP = 2000             # «малое поселение» — параметр, переопределяется в PlanOptions
INF = float("inf")


# ---------------------------------------------------------------------------
# Входные параметры плана
# ---------------------------------------------------------------------------

@dataclass
class PlanOptions:
    weather: WeatherScenario = field(default_factory=lambda: fm.get_weather("calm"))
    weather_aware: bool = True            # планирование с ветром, допуском типов и сигналом рельефа
    backload: bool = True                 # разрешены циклы B (груз в обе стороны)
    ridges: List[RidgeSegment] = field(default_factory=list)
    allow_conditional: bool = False       # условная оценка: допустить порты без подтверждённых 220 В
    category_weights: Dict[str, float] = field(default_factory=dict)   # w[g], по умолчанию 1
    small_weight: float = 1.0             # приоритет спроса малых поселений (w)
    small_pop: int = SMALL_POP
    min_share: Dict[str, float] = field(default_factory=dict)          # α_g: нижняя доля по категории
    port_hours_factor: Dict[str, float] = field(default_factory=dict)  # обратная связь от оперативного уровня
    fixed_ports: Optional[List[str]] = None                            # оценка заданной сети
    fixed_fleet: Optional[Dict[Tuple[str, str], int]] = None
    enforce_budget: bool = True
    time_limit_s: float = 30.0
    seed: int = 0


def port_confirmed(p: PortCandidate) -> Tuple[bool, str]:
    """Порт допускается в подтверждённую сеть только при подтверждённой зарядной инфраструктуре."""
    if p.power_220v != PowerStatus.PASS:
        return False, f"220 В: {p.power_220v.value} — не подтверждено, исключён из подтверждённой сети"
    if not p.can_charge:
        return False, "пункт без зарядки (только передача груза) — базирование БАС невозможно"
    if p.charger_slots < 1:
        return False, "нет зарядных мест"
    if not p.available_power_kw or p.available_power_kw <= 0:
        return False, "доступная мощность сети (кВт) неизвестна — критическое значение, не считается подтверждённым"
    return True, ""


def type_usable_at(p: PortCandidate, a: AircraftType) -> Tuple[bool, str]:
    if a.uas_class not in p.compatible_classes:
        return False, f"класс {a.uas_class.value} несовместим с портом"
    kw = fm.charger_kw(a)
    avail = p.available_power_kw or 0.0
    if kw > avail + 1e-9:
        return False, f"зарядное место требует {kw:.1f} кВт > доступно {avail:.1f} кВт"
    return True, ""


def healthy_existing(existing: Optional[List[FleetAsset]]) -> List[FleetAsset]:
    """Существующие борта, допущенные к работе (критический дефект и «не в строю» исключаются)."""
    return [a for a in (existing or []) if a.status == "available" and not a.has_critical_defect
            and a.capex_already_paid]


# ---------------------------------------------------------------------------
# Каталог рейсов (достижимость A[r,k,s])
# ---------------------------------------------------------------------------

@dataclass
class Link:
    p: str
    k: str
    s: str
    kind: str                 # RT | PP
    m: fm.LinkMetrics
    h_settlement: str
    partner_port: Optional[str]
    terrain: str = "NO_SIGNAL"
    terrain_text: str = ""

    @property
    def payload_eff(self) -> float:
        return self.m.payload_kg * PAYLOAD_FILL


def build_links(ports: List[PortCandidate], conf_ids: List[str], settlements: List[Settlement],
                types: List[AircraftType], opts: PlanOptions
                ) -> Tuple[List[Link], List[Dict[str, Any]]]:
    sett = {s.id: s for s in settlements}
    port_by_id = {p.id: p for p in ports}
    port_at: Dict[str, List[str]] = {}
    for pid in conf_ids:
        port_at.setdefault(port_by_id[pid].settlement_id, []).append(pid)
    wind = opts.weather.wind_mps if opts.weather_aware else 0.0
    links: List[Link] = []
    blocked: List[Dict[str, Any]] = []
    for pid in conf_ids:
        p = port_by_id[pid]
        for a in types:
            ok, why = type_usable_at(p, a)
            if not ok:
                continue
            for s in settlements:
                if s.id == p.settlement_id:
                    continue
                variants: List[Tuple[str, float, Optional[str], Tuple[float, float]]] = []
                d_rt = haversine_km(p.lat, p.lng, s.lat, s.lng)
                variants.append(("RT", d_rt, None, (s.lat, s.lng)))
                for qid in port_at.get(s.id, []):
                    q = port_by_id[qid]
                    okq, _ = type_usable_at(q, a)
                    if okq and qid != pid:
                        variants.append(("PP", haversine_km(p.lat, p.lng, q.lat, q.lng), qid, (q.lat, q.lng)))
                for kind, dist, qid, dest_xy in variants:
                    m = fm.link_metrics(a, dist, wind, kind)
                    if not m.feasible:
                        blocked.append({"port": pid, "type": a.id, "settlement": s.id, "kind": kind,
                                        "reason": m.reason, "dist_km": round(dist, 1)})
                        continue
                    sig, txt = Signal.NO_SIGNAL, ""
                    if opts.weather_aware and opts.ridges:
                        sig, txt = route_signal((p.lat, p.lng), dest_xy, opts.ridges,
                                                opts.weather.wind_from_deg, opts.weather.data_fresh)
                        if sig != Signal.NO_SIGNAL:
                            blocked.append({"port": pid, "type": a.id, "settlement": s.id, "kind": kind,
                                            "reason": f"{sig.value}: {txt}", "dist_km": round(dist, 1)})
                            continue
                    links.append(Link(pid, a.id, s.id, kind, m, p.settlement_id, qid, sig.value, txt))
    return links, blocked


# ---------------------------------------------------------------------------
# Тонкая обёртка над scipy.optimize.milp
# ---------------------------------------------------------------------------

class _Model:
    def __init__(self) -> None:
        self.lb: List[float] = []
        self.ub: List[float] = []
        self.integ: List[int] = []
        self.rows: List[Dict[int, float]] = []
        self.rlo: List[float] = []
        self.rhi: List[float] = []

    def var(self, lb: float = 0.0, ub: float = INF, integer: bool = False) -> int:
        self.lb.append(lb)
        self.ub.append(ub)
        self.integ.append(1 if integer else 0)
        return len(self.lb) - 1

    def row(self, coeffs: Dict[int, float], lo: float = -INF, hi: float = INF) -> None:
        self.rows.append({k: v for k, v in coeffs.items() if v != 0.0})
        self.rlo.append(lo)
        self.rhi.append(hi)

    def solve(self, obj: Dict[int, float], maximize: bool, time_limit: float):
        n = len(self.lb)
        c = np.zeros(n)
        for i, v in obj.items():
            c[i] = -v if maximize else v
        r, ci, vals = [], [], []
        for ri, row in enumerate(self.rows):
            for j, v in row.items():
                r.append(ri); ci.append(j); vals.append(v)
        cons = []
        if self.rows:
            A = coo_matrix((vals, (r, ci)), shape=(len(self.rows), n)).tocsr()
            cons = [LinearConstraint(A, np.array(self.rlo), np.array(self.rhi))]
        res = milp(c, constraints=cons, integrality=np.array(self.integ),
                   bounds=Bounds(np.array(self.lb), np.array(self.ub)),
                   options={"time_limit": max(1.0, time_limit), "mip_rel_gap": 1e-9, "presolve": True})
        return res


def _dot(obj: Dict[int, float], x: np.ndarray) -> float:
    return float(sum(v * x[i] for i, v in obj.items()))


# ---------------------------------------------------------------------------
# Основная постановка
# ---------------------------------------------------------------------------

@dataclass
class PlanResult:
    decision: NetworkDecision
    x: Optional[np.ndarray] = None
    links: List[Link] = field(default_factory=list)
    cycles: List[Dict[str, Any]] = field(default_factory=list)
    flows: List[Dict[str, Any]] = field(default_factory=list)


def optimize_network(
    territory_id: str,
    budget: BudgetScenario,
    port_candidates: List[PortCandidate],
    aircraft_types: List[AircraftType],
    settlements: List[Settlement],
    demands: List[DemandForecast],
    existing_fleet: Optional[List[FleetAsset]] = None,
    opts: Optional[PlanOptions] = None,
) -> PlanResult:
    t0 = time.time()
    opts = opts or PlanOptions()
    types = {a.id: a for a in aircraft_types}
    sett = {s.id: s for s in settlements}
    port_by_id = {p.id: p for p in port_candidates}
    H = budget.horizon_months

    # --- допуск портов ------------------------------------------------------
    excluded: Dict[str, str] = {}
    conf_ids: List[str] = []
    for p in port_candidates:
        ok, why = port_confirmed(p)
        if ok:
            conf_ids.append(p.id)
        else:
            excluded[p.id] = why
    if opts.fixed_ports is not None:
        conf_ids = [pid for pid in conf_ids if pid in opts.fixed_ports]

    links, blocked = build_links(port_candidates, conf_ids, settlements, aircraft_types, opts)
    total_demand = sum(f.demand_kg for f in demands)
    base_expl = [f"Подтверждённых портов: {len(conf_ids)} из {len(port_candidates)}; "
                 f"исключено: {len(excluded)}"]

    if not conf_ids:
        d = NetworkDecision(solver_status=SolverStatus.INFEASIBLE, demand_total_kg=round(total_demand, 2),
                            excluded_candidates=excluded,
                            explanations=base_expl + ["Нет ни одного подтверждённого порта."],
                            runtime_ms=int((time.time() - t0) * 1000))
        return PlanResult(d)

    # --- существующие борта --------------------------------------------------
    exist = healthy_existing(existing_fleet)
    E: Dict[Tuple[str, str], int] = {}
    for a in exist:
        if a.home_port_id in conf_ids:
            E[(a.home_port_id, a.aircraft_type_id)] = E.get((a.home_port_id, a.aircraft_type_id), 0) + 1

    m = _Model()
    # --- переменные первой стадии -------------------------------------------
    y: Dict[str, int] = {}
    n_var: Dict[Tuple[str, str], int] = {}
    for pid in conf_ids:
        p = port_by_id[pid]
        forced = 1 if (opts.fixed_ports is not None and pid in opts.fixed_ports) else 0
        y[pid] = m.var(forced, 1, True)
        tot_row: Dict[int, float] = {}
        for a in aircraft_types:
            ok, _ = type_usable_at(p, a)
            ub = p.landing_slots if ok else 0
            e = E.get((pid, a.id), 0)
            if opts.fixed_fleet is not None:
                lbv = ubv = (opts.fixed_fleet.get((pid, a.id), 0) if pid in (opts.fixed_ports or conf_ids) else 0)
            else:
                lbv, ubv = 0, max(ub, e)
            v = m.var(lbv, ubv, True)
            n_var[(pid, a.id)] = v
            m.row({v: 1.0, y[pid]: -float(ubv)}, hi=0.0)                      # n ≤ ub·y
            if e:
                m.row({v: 1.0, y[pid]: -float(e)}, lo=0.0)                     # существующие на выбранном порту
            tot_row[v] = 1.0
        tot_row[y[pid]] = -float(p.landing_slots)
        m.row(tot_row, hi=0.0)                                                 # Σ n ≤ мест·y: для всех классов сразу, в т.ч. при заданном парке

    # --- переменные второй стадии --------------------------------------------
    D: Dict[Tuple[str, str, str], float] = {}
    for f in demands:
        D[(f.origin_id, f.destination_id, f.category)] = D.get((f.origin_id, f.destination_id, f.category), 0.0) + f.demand_kg
    cats = sorted({g for (_, _, g) in D})
    cat_total = {g: sum(v for (o, d, gg), v in D.items() if gg == g) for g in cats}
    dref = {(o, d): haversine_km(sett[o].lat, sett[o].lng, sett[d].lat, sett[d].lng)
            for (o, d, _) in D if o in sett and d in sett}

    def weight(o: str, d: str, g: str) -> float:
        w = opts.category_weights.get(g, 1.0)
        dest_small = sett[d].population < opts.small_pop
        orig_small = sett[o].population < opts.small_pop
        if dest_small or orig_small:
            w *= opts.small_weight
        return w

    hours_k = {a.id: (fm.monthly_aircraft_hours(a, opts.weather, opts.seed) if opts.weather_aware
                      else fm.MONTH_WINDOW_HOURS * fm.UTILIZATION_CAP) for a in aircraft_types}
    x_vars: List[Dict[str, Any]] = []
    z_vars: List[Dict[str, Any]] = []
    od_rows: Dict[Tuple[str, str, str], Dict[int, float]] = {}
    hour_rows: Dict[Tuple[str, str], Dict[int, float]] = {}
    chg_t_rows: Dict[str, Dict[int, float]] = {pid: {} for pid in conf_ids}
    chg_e_rows: Dict[str, Dict[int, float]] = {pid: {} for pid in conf_ids}
    opex_obj: Dict[int, float] = {}
    energy_obj: Dict[int, float] = {}
    served_obj_w: Dict[int, float] = {}
    served_obj: Dict[int, float] = {}
    tkm_obj: Dict[int, float] = {}
    cat_rows: Dict[str, Dict[int, float]] = {g: {} for g in cats}

    for li, L in enumerate(links):
        a = types[L.k]
        p = port_by_id[L.p]
        derate = opts.port_hours_factor.get(L.p, 1.0)
        cap_hours = max(hours_k[L.k], 1e-9) * p.landing_slots * derate
        ub_x = cap_hours / max(L.m.t_cycle_h, 1e-6)
        ctypes = ["O", "R", "B"] if opts.backload else ["O", "R"]
        xs = {c: m.var(0.0, ub_x) for c in ctypes}
        x_vars.append({"link": li, "vars": xs})
        allx = list(xs.values())
        # налёт борта
        hr = hour_rows.setdefault((L.p, L.k), {})
        for v in allx:
            hr[v] = hr.get(v, 0.0) + L.m.t_cycle_h
        # зарядка: на порту базирования и (для PP) на партнёрском порту
        share_home = 1.0 if L.kind == "RT" else 0.5
        for v in allx:
            chg_t_rows[L.p][v] = chg_t_rows[L.p].get(v, 0.0) + L.m.charge_h * share_home
            chg_e_rows[L.p][v] = chg_e_rows[L.p].get(v, 0.0) + L.m.energy_grid_kwh * share_home
            if L.kind == "PP" and L.partner_port in chg_t_rows:
                q = L.partner_port
                chg_t_rows[q][v] = chg_t_rows[q].get(v, 0.0) + L.m.charge_h * 0.5
                chg_e_rows[q][v] = chg_e_rows[q].get(v, 0.0) + L.m.energy_grid_kwh * 0.5
        if L.kind == "PP":
            q = L.partner_port
            m.row({**{v: 1.0 for v in allx}, y[q]: -ub_x * len(allx)}, hi=0.0)
        vc = ec.cycle_var_cost(a, L.m.t_flight_h, L.m.energy_grid_kwh)
        for v in allx:
            opex_obj[v] = opex_obj.get(v, 0.0) + vc
            energy_obj[v] = energy_obj.get(v, 0.0) + L.m.energy_grid_kwh
        # потоки груза
        pay = L.payload_eff
        s = L.s
        for direction, od_o, od_d in (("out", L.h_settlement, s), ("ret", s, L.h_settlement)):
            ds = [g for g in cats if D.get((od_o, od_d, g), 0.0) > 1e-9]
            if not ds:
                continue
            cap_row: Dict[int, float] = {}
            for g in ds:
                z = m.var(0.0, D[(od_o, od_d, g)])
                z_vars.append({"link": li, "dir": direction, "g": g, "od": (od_o, od_d), "var": z})
                od_rows.setdefault((od_o, od_d, g), {})[z] = 1.0
                cap_row[z] = 1.0
                served_obj_w[z] = served_obj_w.get(z, 0.0) + weight(od_o, od_d, g)
                served_obj[z] = served_obj.get(z, 0.0) + 1.0
                tkm_obj[z] = tkm_obj.get(z, 0.0) + dref.get((od_o, od_d), 0.0) / 1000.0
                opex_obj[z] = opex_obj.get(z, 0.0) + ec.HANDLING_RUB_PER_KG
                cat_rows[g][z] = 1.0
            carriers = [xs["O"], xs["B"]] if direction == "out" and opts.backload else \
                       [xs["O"]] if direction == "out" else \
                       [xs["R"], xs["B"]] if opts.backload else [xs["R"]]
            for v in carriers:
                cap_row[v] = -pay
            m.row(cap_row, hi=0.0)

    for key, row in od_rows.items():
        m.row(row, hi=D[key])
    for (pid, kid), row in hour_rows.items():
        derate = opts.port_hours_factor.get(pid, 1.0)
        row = dict(row)
        row[n_var[(pid, kid)]] = -max(hours_k[kid], 0.0) * derate
        m.row(row, hi=0.0)
    for pid in conf_ids:
        p = port_by_id[pid]
        derate = opts.port_hours_factor.get(pid, 1.0)
        if chg_t_rows[pid]:
            m.row(chg_t_rows[pid], hi=p.charger_slots * fm.MONTH_WINDOW_HOURS * derate)
            m.row(chg_e_rows[pid], hi=float(p.available_power_kw or 0.0) * fm.MONTH_WINDOW_HOURS * derate)

    # --- бюджет ---------------------------------------------------------------
    capex_row: Dict[int, float] = {}
    amort_row: Dict[int, float] = {}
    opex_fixed_row: Dict[int, float] = {}
    for pid in conf_ids:
        p = port_by_id[pid]
        capex_row[y[pid]] = capex_row.get(y[pid], 0.0) + p.capex_rub
        opex_fixed_row[y[pid]] = p.opex_per_month_rub
        amort_row[y[pid]] = p.capex_rub / ec.PORT_LIFE_MONTHS
        for a in aircraft_types:
            v = n_var[(pid, a.id)]
            e = E.get((pid, a.id), 0)
            capex_row[v] = capex_row.get(v, 0.0) + a.unit_capex_rub
            if e:
                capex_row[y[pid]] = capex_row.get(y[pid], 0.0) - a.unit_capex_rub * e
            amort_row[v] = a.unit_capex_rub / ec.AIRCRAFT_LIFE_MONTHS
    opex_all = dict(opex_obj)
    for i, v in opex_fixed_row.items():
        opex_all[i] = opex_all.get(i, 0.0) + v
    if opts.enforce_budget:
        m.row(capex_row, hi=budget.capex_limit_rub)
        m.row(opex_all, hi=budget.opex_limit_per_month_rub)
        tot = dict(capex_row)
        for i, v in opex_all.items():
            tot[i] = tot.get(i, 0.0) + v * H
        m.row(tot, hi=budget.total_limit_rub)
    # минимумы по категориям
    for g, alpha in opts.min_share.items():
        if g in cat_rows and cat_rows[g] and alpha > 0:
            m.row(cat_rows[g], lo=alpha * cat_total[g])

    # --- лексикографические уровни ---------------------------------------------
    tco_obj = dict(opex_all)
    for i, v in amort_row.items():
        tco_obj[i] = tco_obj.get(i, 0.0) + v
    levels = [("F1 взвешенный спрос, кг", served_obj_w, True),
              ("F1' невзвешенный спрос, кг", served_obj, True),
              ("F2 полезный грузооборот, т·км", tkm_obj, True),
              ("F3 TCO за месяц, ₽", tco_obj, False),
              ("F4 энергия из сети, кВт·ч", energy_obj, False)]
    status = SolverStatus.OPTIMAL
    max_gap = 0.0
    obj_vec: List[float] = []
    last_x: Optional[np.ndarray] = None
    infeasible = False
    for name, obj, maximize in levels:
        remaining = max(2.0, opts.time_limit_s - (time.time() - t0))
        res = m.solve(obj, maximize, remaining)
        if res.status == 2 or res.x is None:
            infeasible = res.status == 2 and last_x is None
            if res.status != 2:
                status = SolverStatus.FEASIBLE
            break
        if res.status == 1:
            status = SolverStatus.FEASIBLE
        gap = float(getattr(res, "mip_gap", 0.0) or 0.0)
        max_gap = max(max_gap, gap)
        last_x = res.x
        val = _dot(obj, res.x)
        obj_vec.append(round(val, 4))
        tol = max(1e-6, 1e-7 * abs(val))
        if maximize:
            m.row(obj, lo=val - tol)
        else:
            m.row(obj, hi=val + tol)
    if max_gap > 1e-6 and status == SolverStatus.OPTIMAL:
        status = SolverStatus.FEASIBLE

    if last_x is None:
        diag = _diagnose(opts, cat_total)
        d = NetworkDecision(solver_status=SolverStatus.INFEASIBLE, demand_total_kg=round(total_demand, 2),
                            excluded_candidates=excluded,
                            explanations=base_expl + ["Нет допустимого решения в рамках бюджета и ограничений." + diag],
                            runtime_ms=int((time.time() - t0) * 1000))
        return PlanResult(d)

    x = last_x
    # --- разбор решения ---------------------------------------------------------
    sel = [pid for pid in conf_ids if x[y[pid]] > 0.5]
    fleet_plan: Dict[str, Dict[str, int]] = {}
    for (pid, kid), v in n_var.items():
        c = int(round(x[v]))
        if c > 0 and pid in sel:
            fleet_plan.setdefault(pid, {})[kid] = c
    served = 0.0
    served_w = 0.0
    tkm = 0.0
    by_cat: Dict[str, float] = {g: 0.0 for g in cats}
    by_dest: Dict[str, float] = {}
    by_od: Dict[str, float] = {}
    flows: List[Dict[str, Any]] = []
    for zv in z_vars:
        val = float(x[zv["var"]])
        if val <= 1e-6:
            continue
        o, d = zv["od"]
        served += val
        served_w += val * weight(o, d, zv["g"])
        tkm += val / 1000.0 * dref.get((o, d), 0.0)
        by_cat[zv["g"]] += val
        by_dest[d] = by_dest.get(d, 0.0) + val
        by_od[f"{o}>{d}"] = by_od.get(f"{o}>{d}", 0.0) + val
        L = links[zv["link"]]
        flows.append({"origin": o, "destination": d, "category": zv["g"], "kg": round(val, 3),
                      "port": L.p, "type": L.k, "kind": L.kind, "link": zv["link"],
                      "leg_km": round(L.m.dist_km, 3)})
    cycles: List[Dict[str, Any]] = []
    cycles_total = 0.0
    km_total = 0.0
    km_empty = 0.0
    km_loaded_cap = 0.0          # Σ payload_max × км (знаменатель коэффициента загрузки)
    tkm_loaded = 0.0             # Σ масса × км по гружёным участкам (числитель)
    flight_h = 0.0
    energy_grid = 0.0
    var_cost = 0.0
    kg_by_link: Dict[int, float] = {}
    for f in flows:
        kg_by_link[f["link"]] = kg_by_link.get(f["link"], 0.0) + f["kg"]
    port_load: Dict[str, Dict[str, float]] = {pid: {"hours": 0.0, "cycles": 0.0, "kg": 0.0} for pid in sel}
    for xv in x_vars:
        L = links[xv["link"]]
        cO = float(x[xv["vars"]["O"]]); cR = float(x[xv["vars"]["R"]]); cB = float(x[xv["vars"]["B"]]) if "B" in xv["vars"] else 0.0
        c = cO + cR + cB
        if c <= 1e-6:
            continue
        a = types[L.k]
        d = L.m.dist_km
        kg_l = kg_by_link.get(xv["link"], 0.0)
        # занятые плечи при полной загрузке (payload_eff): остальные плечи цикла — пустые
        loaded_legs = min(2.0 * c, kg_l / max(L.payload_eff, 1e-9))
        empty_legs = max(0.0, 2.0 * c - loaded_legs)
        cycles.append({"port": L.p, "type": L.k, "settlement": L.s, "kind": L.kind,
                       "cycles": round(c, 2), "backload_cycles": round(cB, 2),
                       "payload_kg": round(L.m.payload_kg, 2), "dist_km": round(d, 2),
                       "t_cycle_h": round(L.m.t_cycle_h, 3), "t_flight_h": round(L.m.t_flight_h, 3),
                       "energy_grid_kwh": round(L.m.energy_grid_kwh, 3), "kg": round(kg_l, 2),
                       "terrain": L.terrain})
        cycles_total += c
        km_total += 2 * d * c
        km_empty += d * empty_legs
        km_loaded_cap += L.m.payload_kg * d * 2 * c
        tkm_loaded += kg_l * d
        flight_h += L.m.t_flight_h * c
        energy_grid += L.m.energy_grid_kwh * c
        var_cost += ec.cycle_var_cost(a, L.m.t_flight_h, L.m.energy_grid_kwh) * c
        if L.p in port_load:
            port_load[L.p]["hours"] += L.m.t_cycle_h * c
            port_load[L.p]["cycles"] += c
    for zv in z_vars:
        L = links[zv["link"]]
        if L.p in port_load:
            port_load[L.p]["kg"] += float(x[zv["var"]])
    handling = served * ec.HANDLING_RUB_PER_KG
    capex_new = sum(port_by_id[pid].capex_rub for pid in sel)
    n_counts: Dict[str, int] = {}
    for pid, f in fleet_plan.items():
        for kid, c in f.items():
            n_counts[kid] = n_counts.get(kid, 0) + c
            capex_new += max(0, c - E.get((pid, kid), 0)) * types[kid].unit_capex_rub
    port_opex = sum(port_by_id[pid].opex_per_month_rub for pid in sel)
    opex_month = port_opex + var_cost + handling
    amort = ec.amortization_month([port_by_id[pid] for pid in sel], n_counts, types)

    # покрытие: достижимость поселения хотя бы одним доступным рейсом выбранной сети
    reach_by_sett: Dict[str, List[str]] = {}
    for L in links:
        if L.p in sel and fleet_plan.get(L.p, {}).get(L.k, 0) > 0:
            reach_by_sett.setdefault(L.s, []).append(f"{L.p}/{L.k}/{L.kind}")
    for pid in sel:
        reach_by_sett.setdefault(port_by_id[pid].settlement_id, []).append(f"{pid}/base")
    covered = sorted(reach_by_sett)
    served_set = sorted({d for d, v in by_dest.items() if v > 1e-6} | {o.split('>')[0] for o, v in by_od.items() if v > 1e-6})
    pop_total = sum(s.population for s in settlements)
    pop_cov = sum(sett[s].population for s in covered)
    unserved_reasons = _unserved_reasons(settlements, covered, excluded, blocked, sel)

    ucost = ec.unit_costs(capex_new_rub=capex_new, opex_month_rub=opex_month,
                          amortization_month_rub=amort, horizon_months=H,
                          served_kg_month=served, tkm_ref_month=tkm,
                          tkm_actual_month=sum(f["kg"] * f["leg_km"] for f in flows) / 1000.0,
                          km_total_month=km_total)
    plan_mode = "conditional" if opts.allow_conditional else "confirmed"
    expl = base_expl + [
        f"Решатель: HiGHS MILP, лексикографических уровней: {len(obj_vec)}; время {time.time() - t0:.2f} с; "
        f"gap {max_gap * 100:.4f}%",
        "Статус относится к агрегатной месячной модели (верхняя оценка ёмкости): расписание проверяет оперативный движок.",
        f"Погода: {opts.weather.name}; планирование {'с учётом' if opts.weather_aware else 'без учёта'} ветра, допуска типов и рельефа",
        f"CAPEX новый: {capex_new:,.0f} из {budget.capex_limit_rub:,.0f} ₽; "
        f"OPEX/мес: {opex_month:,.0f} из {budget.opex_limit_per_month_rub:,.0f} ₽; "
        f"итог за {H} мес: {capex_new + opex_month * H:,.0f} из {budget.total_limit_rub:,.0f} ₽",
    ]
    if served < 1e-6:
        expl.append("ВНИМАНИЕ: допустимых рейсов нет — обслуживание нулевое (сценарий погоды или бюджет не допускают полётов).")
    fleet_assets = _assign_assets(fleet_plan, E, exist, types)
    decision = NetworkDecision(
        selected_port_ids=sel, fleet_plan=fleet_plan,
        total_capex_rub=round(capex_new, 2), total_opex_per_month_rub=round(opex_month, 2),
        solver_status=status, objective_vector=obj_vec, gap_pct=round(max_gap * 100, 6),
        runtime_ms=int((time.time() - t0) * 1000),
        demand_satisfied_kg=round(served, 2), demand_total_kg=round(total_demand, 2),
        coverage_pct=round(pop_cov / pop_total * 100, 1) if pop_total else 0.0,
        coverage_settlements_pct=round(len(covered) / len(settlements) * 100, 1) if settlements else 0.0,
        uncovered_settlements=[s.id for s in settlements if s.id not in covered],
        tkm_ref=round(tkm, 4), cost_per_kg_rub=ucost["tco_per_kg"], cost_per_tkm_rub=ucost["tco_per_tkm_ref"],
        kg_per_km=round(served / km_total, 4) if km_total > 1e-9 else None,
        explanations=expl, excluded_candidates=excluded,
        details={
            "plan_mode": plan_mode, "method": "HiGHS MILP, лексикографически", "weather": opts.weather.to_dict(),
            "weather_aware": opts.weather_aware, "backload": opts.backload,
            "served_weighted": round(served_w, 2), "by_category": {g: round(v, 2) for g, v in by_cat.items()},
            "by_destination": {k: round(v, 2) for k, v in sorted(by_dest.items())},
            "by_od": {k: round(v, 2) for k, v in sorted(by_od.items())},
            "covered_settlements": covered, "served_settlements": served_set,
            "pop_total": pop_total, "pop_covered": pop_cov,
            "unserved_reasons": unserved_reasons,
            "cycles_total": round(cycles_total, 1), "km_total": round(km_total, 1),
            "km_empty": round(km_empty, 1), "flight_hours": round(flight_h, 1),
            "load_factor_pct": round(tkm_loaded / km_loaded_cap * 100, 2) if km_loaded_cap > 1e-9 else None,
            "energy_grid_kwh": round(energy_grid, 1), "var_cost_rub": round(var_cost, 0),
            "handling_rub": round(handling, 0), "port_opex_rub": round(port_opex, 0),
            "amortization_month_rub": round(amort, 0), "unit_costs": ucost,
            "port_load": {k: {kk: round(vv, 1) for kk, vv in v.items()} for k, v in port_load.items()},
            "blocked_links": blocked[:40], "blocked_links_total": len(blocked),
            "terrain_blocked": sum(1 for b in blocked if b["reason"].startswith(("CHECK_REQUIRED", "INSUFFICIENT_DATA"))),
            "fleet_assets": fleet_assets, "horizon_months": H,
            "budget": {"capex_limit": budget.capex_limit_rub, "opex_limit_month": budget.opex_limit_per_month_rub,
                       "total_limit": budget.total_limit_rub},
            "capex_new_rub": round(capex_new, 2), "opex_month_rub": round(opex_month, 2),
            "cash_total_rub": round(capex_new + opex_month * H, 2),
            "objective_names": [n for n, _, _ in levels][:len(obj_vec)],
            "tkm_actual": round(sum(f["kg"] * f["leg_km"] for f in flows) / 1000.0, 4),
            "fleet_hours_used": round(sum(v["hours"] for v in port_load.values()), 1),
            "fleet_assets_n": sum(c for f in fleet_plan.values() for c in f.values()),
        })
    return PlanResult(decision, x, links, cycles, flows)


def _unserved_reasons(settlements, covered, excluded, blocked, sel) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for s in settlements:
        if s.id in covered:
            continue
        reasons = sorted({b["reason"].split(";")[0][:90] for b in blocked if b["settlement"] == s.id})
        out[s.id] = reasons[0] if reasons else "нет допустимого рейса от выбранных портов (бюджет или нет борта нужного класса)"
    return out


def _diagnose(opts: PlanOptions, cat_total: Dict[str, float]) -> str:
    if opts.min_share:
        return " Вероятная причина: заданные минимумы по категориям (α) недостижимы вместе с бюджетом и физикой рейсов — снизьте α или увеличьте бюджет."
    return ""


def _assign_assets(fleet_plan, E, exist: List[FleetAsset], types) -> List[Dict[str, Any]]:
    """Список индивидуальных бортов сети: существующие (с паспортом) + новые (идентификаторы NEW-…)."""
    assets: List[Dict[str, Any]] = []
    pool: Dict[Tuple[str, str], List[FleetAsset]] = {}
    for a in exist:
        pool.setdefault((a.home_port_id, a.aircraft_type_id), []).append(a)
    for pid, f in sorted(fleet_plan.items()):
        for kid, cnt in sorted(f.items()):
            ex = sorted(pool.get((pid, kid), []), key=lambda a: a.id)
            for i in range(cnt):
                if i < len(ex):
                    a = ex[i]
                    assets.append({"id": a.id, "type": kid, "port": pid, "existing": True, "soh_pct": a.battery_soh_pct,
                                   "hours": a.total_hours, "status": a.status})
                else:
                    assets.append({"id": f"NEW-{pid.split('-', 1)[-1]}-{kid.split('-')[1]}-{i - len(ex) + 1}",
                                   "type": kid, "port": pid, "existing": False, "soh_pct": 100.0,
                                   "hours": 0.0, "status": "available"})
    return assets


# ---------------------------------------------------------------------------
# Простые (не оптимизированные) стратегии размещения — честные базы на том же бюджете
# ---------------------------------------------------------------------------

def simple_network(budget: BudgetScenario, port_candidates: List[PortCandidate],
                   aircraft_types: List[AircraftType], settlements: List[Settlement],
                   demands: List[DemandForecast], existing_fleet: Optional[List[FleetAsset]],
                   opts: PlanOptions) -> PlanResult:
    """Простая стратегия размещения: без поиска по сочетаниям, но в тех же бюджетах и физике.

    Правила: подтверждённые порты берутся по убыванию населения, пока сеть остаётся допустимой
    по CAPEX/OPEX/итогу; затем на порты по кругу докупается самый дешёвый подходящий БАС,
    пока бюджет это позволяет и объём обслуживания растёт. Движение грузов считается тем же
    расчётом, что и у оптимизатора, но с заданной сетью; все три бюджета проверяются.
    """
    sett = {s.id: s for s in settlements}
    conf = [p for p in port_candidates if port_confirmed(p)[0]]
    conf.sort(key=lambda p: (-sett[p.settlement_id].population, p.id))
    exist = healthy_existing(existing_fleet)
    types_sorted = sorted(aircraft_types, key=lambda a: (a.unit_capex_rub, a.id))

    def run(ids: List[str], fleet: Dict[Tuple[str, str], int]) -> PlanResult:
        return optimize_network("simple", budget, port_candidates, aircraft_types, settlements, demands,
                                existing_fleet, _clone(opts, fixed_ports=list(ids), fixed_fleet=dict(fleet),
                                                       enforce_budget=True))

    def feasible(r: PlanResult) -> bool:
        return r.decision.solver_status != SolverStatus.INFEASIBLE and r.x is not None

    ids: List[str] = []
    fleet: Dict[Tuple[str, str], int] = {}
    best: Optional[PlanResult] = None
    for p in conf:
        trial_ids = ids + [p.id]
        trial_fleet = dict(fleet)
        for a in exist:
            if a.home_port_id == p.id:
                key = (p.id, a.aircraft_type_id)
                trial_fleet[key] = trial_fleet.get(key, 0) + 1
        r = run(trial_ids, trial_fleet)
        if feasible(r):
            ids, fleet, best = trial_ids, trial_fleet, r
            break                       # простая стратегия стартует с одного самого крупного порта
    if best is None:
        d = NetworkDecision(solver_status=SolverStatus.INFEASIBLE, demand_total_kg=round(sum(f.demand_kg for f in demands), 2),
                            explanations=["Простая стратегия: ни один порт не умещается в бюджет."])
        return PlanResult(d)

    progress = True
    while progress:
        progress = False
        for pid in list(ids):
            p = next(q for q in port_candidates if q.id == pid)
            used = sum(c for (qid, _), c in fleet.items() if qid == pid)
            if used >= p.landing_slots:
                continue
            a_pick = next((a for a in types_sorted if type_usable_at(p, a)[0]), None)
            if a_pick is None:
                continue
            trial = dict(fleet)
            trial[(pid, a_pick.id)] = trial.get((pid, a_pick.id), 0) + 1
            r = run(ids, trial)
            if feasible(r) and r.decision.demand_satisfied_kg > best.decision.demand_satisfied_kg + 1e-6:
                fleet, best, progress = trial, r, True
    # дальнейшее расширение сети: следующий по населению порт, если он улучшает результат
    for p in conf:
        if p.id in ids:
            continue
        trial_ids = ids + [p.id]
        trial = dict(fleet)
        a_pick = next((a for a in types_sorted if type_usable_at(p, a)[0]), None)
        if a_pick is None:
            continue
        trial[(p.id, a_pick.id)] = 1
        r = run(trial_ids, trial)
        if feasible(r) and r.decision.demand_satisfied_kg > best.decision.demand_satisfied_kg + 1e-6:
            ids, fleet, best = trial_ids, trial, r
    best.decision.explanations.append(
        "Простая стратегия: порты по убыванию населения, самый дешёвый подходящий БАС по кругу; "
        "бюджеты CAPEX/OPEX/итог проверены тем же расчётом.")
    best.decision.details["method"] = "простое размещение (без оптимизации сочетаний)"
    best.decision.solver_status = SolverStatus.FEASIBLE
    best.decision.gap_pct = None
    return best


def _clone(opts: PlanOptions, **kw) -> PlanOptions:
    d = dict(opts.__dict__)
    d.update(kw)
    return PlanOptions(**d)


# ---------------------------------------------------------------------------
# Обратная связь оперативного уровня в стратегический (ограниченная итерация)
# ---------------------------------------------------------------------------

def refine_capacity_bounds(
    budget: BudgetScenario, port_candidates, aircraft_types, settlements, demands, existing_fleet,
    opts: PlanOptions, realized_ratio: Dict[str, float], max_iter: int = 1,
) -> PlanResult:
    """Пересчёт плана с ёмкостью, уточнённой оперативным движком (V3.0 §6.3, лимит итераций).

    realized_ratio[port] — отношение фактически использованных к плановым часам борта (0..1].
    Порты, на которых оперативный уровень не реализовал плановую ёмкость, получают коэффициент
    на налёт; затем стратегия пересчитывается. Итераций не больше max_iter; статус FEASIBLE
    (сходимость не доказана).
    """
    factors = {pid: max(0.2, min(1.0, r)) for pid, r in realized_ratio.items()}
    res = optimize_network("refined", budget, port_candidates, aircraft_types, settlements, demands,
                           existing_fleet, _clone(opts, port_hours_factor=factors))
    d = res.decision
    d.explanations.append(f"Обратная связь оперативного уровня: коэффициенты налёта {factors}; "
                          f"итерация 1/{max_iter}; сходимость не доказана.")
    if d.solver_status == SolverStatus.OPTIMAL:
        d.solver_status = SolverStatus.FEASIBLE
    return res
