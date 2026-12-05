"""Оперативный контур (V2.0/V3.0 §6.4): цифровая очередь, обратная загрузка, зарядка, погода.

Вход — результат стратегического оптимизатора: какие порты выбраны, какие борта (с паспортами и
наработкой) на них базируются и какие рейсы допустимы (достижимость A[r,k,s]). Оперативный
движок ничего не знает о ресурсах, которых нет в плане: он обязан укладываться в выбранную сеть.

Модель месяца: 25 рабочих суток подряд, полёты только в окне 08–18 ч, шаг решений 0,5 ч.
Заказы формируются из OD-прогноза (каждая строка OD×категория → целое число неделимых заявок,
сумма масс = прогнозный спрос). Классы: EMERGENCY (срок 6 ч), SOCIAL (48 ч), COMMERCIAL (96 ч).
Приоритет P = w_класса · (1 + ожидание / срок), а после нарушения срока ×2: возрастная защита
считается от исходного времени готовности и не сбрасывается (V3.0 §6.4).

Что реально происходит в каждой точке принятия решения:
  * борт должен быть свободен, исправен, заряжен (зарядка занимает зарядное место порта и мощность);
  * погода в этот час должна допускать тип БАС (ветер, порывы, видимость, температура);
  * дальность и нагрузка пересчитываются по фактическому ветру часа (ветер усилился — нагрузка меньше);
  * в рейс берутся заявки по убыванию приоритета до предела нагрузки; в обратный путь —
    заявки из пункта назначения, готовые к моменту прибытия (обратная загрузка);
  * борт с малой загрузкой ждёт, если у заявок есть запас по сроку (экономия километров).
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app import econ_core as ec
from app import flight_model as fm
from app.domain_v3 import AircraftType, DemandForecast, Settlement
from app.flight_model import WeatherScenario, haversine_km
from app.network_opt import Link, PAYLOAD_FILL

STEP_H = 0.5
CLASS_W = {"EMERGENCY": 10.0, "SOCIAL": 3.0, "COMMERCIAL": 1.0}
CLASS_SLA_H = {"EMERGENCY": 6.0, "SOCIAL": 48.0, "COMMERCIAL": 96.0}
EMERGENCY_SHARE_MEDICAL = 0.08
HOLD_FILL = 0.40            # ниже этой загрузки борт ждёт, если срок позволяет
HOLD_FILL_BUDGET = 0.60     # при жёстком бюджете консолидация жёстче: рубль тратится на полный рейс
MAX_HOLD_H = 6.0
REPAIR_H = 24.0
DAILY_DUTY_H = (fm.OP_WINDOW_END_H - fm.OP_WINDOW_START_H) * fm.UTILIZATION_CAP   # предел занятости борта в сутки (ТО, предполётная подготовка, простои)


@dataclass
class Order:
    id: str
    origin: str
    dest: str
    category: str
    mass_kg: float
    ready_t: float
    cls: str
    sla_h: float
    status: str = "waiting"            # waiting | delivered | lost
    delivered_t: Optional[float] = None
    asset: Optional[str] = None
    port: Optional[str] = None
    backload: bool = False
    leg_km: float = 0.0

    def priority(self, t: float, policy: str) -> float:
        wait = max(0.0, t - self.ready_t)
        if policy == "fifo":
            return -self.ready_t
        p = CLASS_W[self.cls] * (1.0 + wait / self.sla_h)
        return p * (2.0 if wait > self.sla_h else 1.0)


def generate_orders(forecasts: List[DemandForecast], settlements: List[Settlement],
                    seed: int = 0, days: int = fm.WORK_DAYS, small_pop: int = 2000) -> List[Order]:
    """Неделимые заявки из OD-прогноза: сумма масс строки равна прогнозному спросу."""
    sett = {s.id: s for s in settlements}
    orders: List[Order] = []
    for f in sorted(forecasts, key=lambda f: (f.origin_id, f.destination_id, f.category)):
        if f.demand_kg <= 1e-9:
            continue
        rng = random.Random(f"{seed}|{f.origin_id}|{f.destination_id}|{f.category}")
        n = max(1, int(round(f.demand_kg / max(f.mean_mass_kg, 0.1))))
        w = [math.exp(0.4 * rng.gauss(0, 1)) for _ in range(n)]
        sw = sum(w)
        for i in range(n):
            mass = f.demand_kg * w[i] / sw
            day = rng.randrange(days)
            hod = fm.OP_WINDOW_START_H + rng.random() * (fm.OP_WINDOW_END_H - fm.OP_WINDOW_START_H)
            ready = day * 24 + hod
            if f.category == "medical":
                cls = "EMERGENCY" if rng.random() < EMERGENCY_SHARE_MEDICAL else "SOCIAL"
            elif f.category == "postal":
                small = sett[f.destination_id].population < small_pop or sett[f.origin_id].population < small_pop
                cls = "SOCIAL" if small else "COMMERCIAL"
            else:
                cls = "COMMERCIAL"
            orders.append(Order(f"ORD-{len(orders) + 1:05d}", f.origin_id, f.destination_id, f.category,
                                round(mass, 3), round(ready, 3), cls, CLASS_SLA_H[cls]))
    return orders


@dataclass
class Asset:
    id: str
    type_id: str
    port: str
    free_at: float = 0.0
    hours: float = 0.0
    status: str = "available"
    repaired_at: float = 0.0
    busy_h: float = 0.0
    cycles: int = 0
    failures: int = 0
    prebooked: List[Tuple[float, float]] = field(default_factory=list)   # (start, end) подтверждённые брони
    day_busy: Dict[int, float] = field(default_factory=dict)             # сутки -> занятые часы


class _Chargers:
    """Зарядные места порта: число слотов и предел мощности сети (V3.0 §6.3)."""

    def __init__(self, slots: int, power_kw: float):
        self.slots = max(0, slots)
        self.power = power_kw
        self.busy: List[Tuple[float, float, float]] = []      # (start, end, kw)
        self.wait_h = 0.0
        self.charge_h = 0.0

    def reserve(self, earliest: float, dur: float, kw: float) -> float:
        cands = sorted({earliest} | {e for (_, e, _) in self.busy if e > earliest})
        for ts in cands:
            te = ts + dur
            points = [ts] + [s for (s, _, _) in self.busy if ts < s < te]
            ok = True
            for pt in points:
                act = [(s, e, k) for (s, e, k) in self.busy if s <= pt < e]
                if len(act) + 1 > self.slots or sum(k for _, _, k in act) + kw > self.power + 1e-9:
                    ok = False
                    break
            if ok:
                self.busy.append((ts, te, kw))
                self.wait_h += ts - earliest
                self.charge_h += dur
                return ts
        raise RuntimeError("зарядное место не найдено")


@dataclass
class OpsConfig:
    policy: str = "priority_aging"     # priority_aging | fifo
    backload: bool = True
    weather_aware: bool = True         # диспетчеризация по фактической погоде часа
    technical_selection: bool = True   # выбор борта с наименьшей вероятностью отказа
    seed: int = 0
    days: int = fm.WORK_DAYS
    small_pop: int = 2000
    weather_change: Optional[Dict[str, Any]] = None     # {"weather_id": "storm", "from_day": 10}
    unavailable_assets: List[str] = field(default_factory=list)
    prebooked: Dict[str, List[Tuple[float, float]]] = field(default_factory=dict)
    opex_cap_month: Optional[float] = None      # денежный предел OPEX месяца (бюджет — жёсткое ограничение исполнения)
    fixed_opex_month: float = 0.0               # постоянная часть OPEX (обслуживание портов)
    plan_quota: Optional[Dict[Tuple[str, str, str, str], float]] = None   # плановые циклы по звеньям из стратегии
    quota_slack: float = 1.25
    min_kg_per_rub: Optional[float] = None      # целевая отдача рейса (кг/₽) из стратегического плана; срочные заявки её обходят


def _hour_conditions(sc: WeatherScenario, cfg: OpsConfig) -> List[Dict[str, float]]:
    hours = cfg.days * 24
    base = fm.hourly_conditions(sc, hours, cfg.seed)
    if cfg.weather_change:
        sc2 = fm.get_weather(cfg.weather_change["weather_id"])
        h0 = int(cfg.weather_change.get("from_day", 0)) * 24
        alt = fm.hourly_conditions(sc2, hours, cfg.seed + 1)
        base = base[:h0] + alt[h0:]
    return base


def simulate(assets_in: List[Dict[str, Any]], links: List[Link], types: Dict[str, AircraftType],
             ports: Dict[str, Any], settlements: List[Settlement], orders: List[Order],
             weather: WeatherScenario, cfg: Optional[OpsConfig] = None) -> Dict[str, Any]:
    cfg = cfg or OpsConfig()
    sett = {s.id: s for s in settlements}
    cond = _hour_conditions(weather, cfg)
    n_hours = len(cond)
    horizon = float(n_hours)

    assets: List[Asset] = []
    for a in assets_in:
        st = "grounded" if a["id"] in cfg.unavailable_assets else a.get("status", "available")
        assets.append(Asset(a["id"], a["type"], a["port"], hours=float(a.get("hours", 0.0)), status=st,
                            prebooked=list(cfg.prebooked.get(a["id"], []))))
    assets.sort(key=lambda a: a.id)
    chargers = {pid: _Chargers(int(p.charger_slots), float(p.available_power_kw or 0.0)) for pid, p in ports.items()}
    links_by = defaultdict(list)
    for L in links:
        links_by[(L.p, L.k)].append(L)

    # пулы ожидающих заявок: (origin, dest) -> список; поступают по ready_t
    arrivals = sorted(orders, key=lambda o: o.ready_t)
    pools: Dict[Tuple[str, str], List[Order]] = defaultdict(list)
    ai = 0
    rng = random.Random(f"fail|{cfg.seed}")
    events: List[Dict[str, Any]] = []
    cycles_log: List[Dict[str, Any]] = []
    holds = {"weather": 0, "no_charger": 0, "low_load": 0, "budget": 0, "efficiency": 0}
    weather_hold_hours: List[float] = []
    km_total = km_empty = 0.0
    energy = var_cost = flight_h = 0.0
    loaded_km_kg = 0.0
    cap_km_kg = 0.0
    port_cycles: Dict[str, float] = defaultdict(float)
    port_hours: Dict[str, float] = defaultdict(float)
    metrics_cache: Dict[Tuple, fm.LinkMetrics] = {}
    spent = 0.0                         # переменные расходы месяца: рейсы + обработка груза
    quota_used: Dict[Tuple[str, str, str, str], float] = defaultdict(float)

    def lm(atype: AircraftType, dist: float, wind: float, kind: str) -> fm.LinkMetrics:
        key = (atype.id, round(dist, 2), round(wind, 1), kind)
        if key not in metrics_cache:
            metrics_cache[key] = fm.link_metrics(atype, dist, wind, kind)
        return metrics_cache[key]

    def asset_p_fail(a: Asset, tfh: float) -> float:
        from app.economics_v3 import asset_cycle_failure_prob
        return asset_cycle_failure_prob({"hours": a.hours}, tfh)

    t = 0.0
    last_wait_log = -1
    while t < horizon:
        hod = t % 24.0
        if not (fm.OP_WINDOW_START_H <= hod < fm.OP_WINDOW_END_H):
            t += STEP_H
            continue
        while ai < len(arrivals) and arrivals[ai].ready_t <= t + 1e-9:
            o = arrivals[ai]
            pools[(o.origin, o.dest)].append(o)
            ai += 1
        hour_idx = min(n_hours - 1, int(t))
        c = cond[hour_idx]
        wind_now = c["wind"] if cfg.weather_aware else weather.wind_mps
        day_end = (int(t // 24)) * 24 + fm.OP_WINDOW_END_H

        idle = [a for a in assets if a.status == "available" and a.free_at <= t + 1e-9 and a.repaired_at <= t
                and not any(s <= t < e for (s, e) in a.prebooked)]
        if cfg.technical_selection:
            idle.sort(key=lambda a: (asset_p_fail(a, 1.0), a.id))
        else:
            idle.sort(key=lambda a: a.id)
        for a in idle:
            atype = types[a.type_id]
            if cfg.weather_aware and not fm.is_flyable(atype, c):
                holds["weather"] += 1
                weather_hold_hours.append(t)
                continue
            best: Optional[Tuple[float, Link, List[Order], List[Order], fm.LinkMetrics]] = None
            for L in links_by.get((a.port, a.type_id), []):
                m = lm(atype, L.m.dist_km, wind_now, L.kind)
                if not m.feasible:
                    continue
                out_h = L.m.dist_km / ((atype.cruise_mps - wind_now) * 3.6)
                back_h = L.m.dist_km / ((atype.cruise_mps + wind_now) * 3.6)
                cyc_end = t + out_h + back_h + 2 * fm.HANDLING_MIN / 60.0
                if cyc_end > day_end + 1e-9:
                    continue                                   # рейс должен закончиться в окне
                if any(t < s < cyc_end for (s, _) in a.prebooked):
                    continue
                if a.day_busy.get(int(t // 24), 0.0) + m.t_cycle_h > DAILY_DUTY_H + 1e-9:
                    continue                                   # суточный предел занятости борта
                home = ports[a.port].settlement_id
                cap = m.payload_kg * PAYLOAD_FILL
                out_pool = [o for o in pools.get((home, L.s), []) if o.ready_t <= t + 1e-9]
                arrive = t + out_h + fm.HANDLING_MIN / 60.0
                ret_pool = ([o for o in pools.get((L.s, home), []) if o.ready_t <= arrive + 1e-9]
                            if cfg.backload else [])

                def take(pool: List[Order]) -> List[Order]:
                    chosen, rem = [], cap
                    for o in sorted(pool, key=lambda o: -o.priority(t, cfg.policy)):
                        if o.mass_kg <= rem + 1e-9:
                            chosen.append(o)
                            rem -= o.mass_kg
                    return chosen
                co, cr = take(out_pool), take(ret_pool)
                if not co and not cr:
                    continue
                if cfg.plan_quota is not None:
                    qkey = (L.p, L.k, L.s, L.kind)
                    planned = cfg.plan_quota.get(qkey, 0.0)
                    pace = planned * cfg.quota_slack * (int(t // 24) + 1) / cfg.days + (1.0 if planned > 0 else 0.0)
                    has_emergency = any(o.cls == "EMERGENCY" for o in co + cr)
                    if quota_used[qkey] >= pace and not has_emergency:
                        continue                               # стратегия не выделила этому звену больше циклов
                score = sum(o.priority(t, cfg.policy) * o.mass_kg for o in co + cr)
                if cfg.policy == "fifo":
                    score = -min(o.ready_t for o in co + cr)
                elif cfg.opex_cap_month is not None:
                    # при жёстком бюджете выбираем рейс с наибольшей приоритетной отдачей на рубль
                    cost = (ec.cycle_var_cost(atype, m.t_flight_h, m.energy_grid_kwh)
                            + sum(o.mass_kg for o in co + cr) * ec.HANDLING_RUB_PER_KG)
                    score = score / max(cost, 1.0)
                if best is None or score > best[0] + 1e-12:
                    best = (score, L, co, cr, m)
            if best is None:
                continue
            _, L, co, cr, m = best
            load = sum(o.mass_kg for o in co) + sum(o.mass_kg for o in cr)
            cap = m.payload_kg * PAYLOAD_FILL
            denom = cap * (2 if cfg.backload else 1)
            fill = load / denom if denom > 0 else 0.0
            hold_fill = HOLD_FILL_BUDGET if cfg.opex_cap_month is not None else HOLD_FILL
            if cfg.policy != "fifo" and fill < hold_fill:
                # консолидация внутри срока: борт ждёт, пока заявки не выработали половину SLA или срок не поджимает
                urgent = any((o.sla_h - max(0.0, t - o.ready_t)) <= 3.0 * m.t_cycle_h
                             or (t - o.ready_t) >= 0.5 * o.sla_h for o in co + cr)
                if not urgent:
                    holds["low_load"] += 1
                    continue
            # бюджет OPEX: расход распределяется по суткам, неиспользованное переносится вперёд
            if cfg.opex_cap_month is not None:
                cost_now = (ec.cycle_var_cost(atype, m.t_flight_h, m.energy_grid_kwh) + load * ec.HANDLING_RUB_PER_KG)
                allowed = max(0.0, cfg.opex_cap_month - cfg.fixed_opex_month) * (int(t // 24) + 1) / cfg.days
                if spent + cost_now > allowed + 1e-6:
                    holds["budget"] += 1
                    continue
                if cfg.min_kg_per_rub and load / max(cost_now, 1.0) < cfg.min_kg_per_rub:
                    must_fly = any(o.cls == "EMERGENCY" or (o.sla_h - max(0.0, t - o.ready_t)) <= 3.0 * m.t_cycle_h
                                   or (t - o.ready_t) >= 0.75 * o.sla_h for o in co + cr)
                    if not must_fly:
                        holds["efficiency"] += 1
                        continue
            # зарядка после рейса: нужно свободное зарядное место, иначе борт ждёт на земле
            out_h = L.m.dist_km / ((atype.cruise_mps - wind_now) * 3.6)
            back_h = L.m.dist_km / ((atype.cruise_mps + wind_now) * 3.6)
            t_land = t + out_h + back_h + 2 * fm.HANDLING_MIN / 60.0
            kw = fm.charger_kw(atype)
            ch_dur = m.charge_h
            ch = chargers[a.port]
            try:
                start_ch = ch.reserve(t_land, ch_dur, kw)
            except RuntimeError:
                holds["no_charger"] += 1
                continue
            a.free_at = start_ch + ch_dur
            a.day_busy[int(t // 24)] = a.day_busy.get(int(t // 24), 0.0) + (start_ch + ch_dur) - t
            a.busy_h += (start_ch + ch_dur) - t
            a.cycles += 1
            quota_used[(L.p, L.k, L.s, L.kind)] += 1
            a.hours += out_h + back_h
            port_cycles[a.port] += 1
            port_hours[a.port] += (t_land - t) + ch_dur
            arrive = t + out_h + fm.HANDLING_MIN / 60.0
            for o in co:
                pools[(o.origin, o.dest)].remove(o)
                o.status, o.delivered_t, o.asset, o.port = "delivered", arrive, a.id, a.port
                o.leg_km = L.m.dist_km
            for o in cr:
                pools[(o.origin, o.dest)].remove(o)
                o.status, o.delivered_t, o.asset, o.port = "delivered", t_land - fm.HANDLING_MIN / 60.0, a.id, a.port
                o.backload = bool(co)
                o.leg_km = L.m.dist_km
            p_fail = asset_p_fail(a, out_h + back_h)
            if rng.random() < p_fail:
                a.failures += 1
                a.repaired_at = t_land + REPAIR_H
                for o in co + cr:
                    if rng.random() < 0.5:        # недоставка на отказавшем рейсе (сценарно)
                        o.status, o.delivered_t = "lost", None
                events.append({"t": round(t, 2), "kind": "asset_failure", "asset": a.id,
                               "message": f"борт {a.id} отказал после рейса, ремонт {REPAIR_H:.0f} ч"})
            legs = 2.0
            loaded = (1 if co else 0) + (1 if cr else 0)
            km_total += legs * L.m.dist_km
            km_empty += (legs - loaded) * L.m.dist_km
            loaded_km_kg += (sum(o.mass_kg for o in co) + sum(o.mass_kg for o in cr)) * L.m.dist_km
            cap_km_kg += m.payload_kg * legs * L.m.dist_km
            energy += m.energy_grid_kwh
            flight_h += out_h + back_h
            var_cost += ec.cycle_var_cost(atype, out_h + back_h, m.energy_grid_kwh)
            spent += ec.cycle_var_cost(atype, out_h + back_h, m.energy_grid_kwh) + load * ec.HANDLING_RUB_PER_KG
            cycles_log.append({"t": round(t, 2), "asset": a.id, "port": a.port, "to": L.s, "orders_out": len(co),
                               "orders_back": len(cr), "kg": round(load, 2), "fill": round(fill, 2)})
        t += STEP_H

    # итоги
    delivered = [o for o in orders if o.status == "delivered"]
    total_kg = sum(o.mass_kg for o in orders)
    delivered_kg = sum(o.mass_kg for o in delivered)
    ontime = [o for o in delivered if (o.delivered_t - o.ready_t) <= o.sla_h + 1e-9]
    waits = sorted((o.delivered_t - o.ready_t) for o in delivered)

    def pct(arr, q):
        return round(arr[min(len(arr) - 1, int(q * len(arr)))], 2) if arr else None

    by_cls: Dict[str, Dict[str, Any]] = {}
    for cls in CLASS_W:
        os_ = [o for o in orders if o.cls == cls]
        ds = [o for o in os_ if o.status == "delivered"]
        on = [o for o in ds if (o.delivered_t - o.ready_t) <= o.sla_h + 1e-9]
        by_cls[cls] = {"orders": len(os_), "delivered": len(ds), "ontime": len(on),
                       "delivered_pct": round(len(ds) / len(os_) * 100, 2) if os_ else None,
                       "ontime_pct": round(len(on) / len(os_) * 100, 2) if os_ else None,
                       "p95_wait_h": pct(sorted(o.delivered_t - o.ready_t for o in ds), 0.95),
                       "max_wait_undelivered_h": round(max((horizon - o.ready_t for o in os_ if o.status != "delivered"), default=0.0), 1)}
    small_ids = {s.id for s in settlements if s.population < cfg.small_pop}
    small = [o for o in orders if o.dest in small_ids or o.origin in small_ids]
    small_del = [o for o in small if o.status == "delivered"]
    by_cat: Dict[str, float] = defaultdict(float)
    by_dest: Dict[str, float] = defaultdict(float)
    by_port: Dict[str, float] = defaultdict(float)
    for o in delivered:
        by_port[o.port] += o.mass_kg
    tkm_ref = tkm_actual = 0.0
    for o in delivered:
        by_cat[o.category] += o.mass_kg
        by_dest[o.dest] += o.mass_kg
        tkm_ref += o.mass_kg / 1000.0 * haversine_km(sett[o.origin].lat, sett[o.origin].lng, sett[o.dest].lat, sett[o.dest].lng)
        tkm_actual += o.mass_kg / 1000.0 * o.leg_km
    busy = sum(a.busy_h for a in assets if a.status == "available")
    avail_assets = [a for a in assets if a.status == "available"]
    served_pop_ids = {o.dest for o in delivered} | {o.origin for o in delivered}
    for L in links:      # порт-базы: база обслуживается по определению
        pass
    return {
        "orders_total": len(orders), "orders_delivered": len(delivered), "orders_ontime": len(ontime),
        "orders_undelivered": len(orders) - len(delivered),
        "demand_kg": round(total_kg, 2), "delivered_kg": round(delivered_kg, 2),
        "unserved_kg": round(total_kg - delivered_kg, 2),
        "demand_served_pct": round(delivered_kg / total_kg * 100, 2) if total_kg else None,
        "ontime_pct": round(len(ontime) / len(orders) * 100, 2) if orders else None,
        "p50_wait_h": pct(waits, 0.5), "p95_wait_h": pct(waits, 0.95),
        "by_class": by_cls,
        "small_settlements": {"orders": len(small), "delivered": len(small_del),
                              "delivered_pct": round(len(small_del) / len(small) * 100, 2) if small else None},
        "by_category_kg": {k: round(v, 2) for k, v in sorted(by_cat.items())},
        "by_destination_kg": {k: round(v, 2) for k, v in sorted(by_dest.items())},
        "by_port_kg": {k: round(v, 2) for k, v in sorted(by_port.items())},
        "opex_spent_var_rub": round(spent, 0), "opex_cap_month": cfg.opex_cap_month,
        "km_total": round(km_total, 1), "km_empty": round(km_empty, 1),
        "empty_km_pct": round(km_empty / km_total * 100, 2) if km_total > 1e-9 else None,
        "load_factor_pct": round(loaded_km_kg / cap_km_kg * 100, 2) if cap_km_kg > 1e-9 else None,
        "energy_grid_kwh": round(energy, 1), "flight_hours": round(flight_h, 1),
        "var_cost_rub": round(var_cost, 0), "tkm_ref": round(tkm_ref, 4), "tkm_actual": round(tkm_actual, 4),
        "kg_per_flight_km": round(delivered_kg / km_total, 4) if km_total > 1e-9 else None,
        "busy_hours": round(busy, 1),
        "fleet_utilization_pct": round(busy / (len(avail_assets) * fm.MONTH_WINDOW_HOURS) * 100, 2) if avail_assets else None,
        "cycles": sum(a.cycles for a in assets), "failures": sum(a.failures for a in assets),
        "holds": holds, "weather_hold_epochs": len(weather_hold_hours),
        "charger": {pid: {"wait_h": round(c.wait_h, 2), "charge_h": round(c.charge_h, 1)} for pid, c in chargers.items()},
        "port_cycles": {k: round(v, 1) for k, v in port_cycles.items()},
        "port_hours": {k: round(v, 1) for k, v in port_hours.items()},
        "assets": [{"id": a.id, "type": a.type_id, "port": a.port, "cycles": a.cycles, "busy_h": round(a.busy_h, 1),
                    "status": a.status, "failures": a.failures} for a in assets],
        "events": events[:50], "policy": cfg.policy, "backload": cfg.backload,
        "weather": weather.to_dict(), "weather_change": cfg.weather_change,
        "unavailable_assets": list(cfg.unavailable_assets),
        "cycles_sample": cycles_log[:30],
    }
