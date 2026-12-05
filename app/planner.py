"""Planner: evaluates the whole request queue in two branches.

Branch "baseline" — штатное расписание (события закрытия не применяются).
Branch "closure"  — подтверждённое закрытие общего сектора (гипотеза на момент T:
                    подтверждение считается известным в now_utc; помечается как assumed).

Rules (rules-1.2.0):
1. Сначала защищает принятые сроки (confirmed bookings держат слот и вместимость).
2. Затем для каждой новой заявки ищет ближайший выполнимый срок:
   candidates = слоты, где delivery_ready <= requested_by; среди них минимум
   стоимости резерва, затем более ранний вылет. Если срок недостижим —
   минимальный delivery_ready среди всех (перенос с объяснением).
3. При равном сроке предпочитает меньшую стоимость резерва.
4. Когда прежние сроки сохранить невозможно — явный конфликт и затронутые заявки.

Joint feasibility: один резервный килограмм нельзя отдать двум заявкам в одной
ветке (гарантируется учётом назначений);跨-ветка проверяется отдельно
(ёмкость резерва для closure-ветки должна удерживаться заранее или быть
фиксируемой после сигнала и до дедлайна).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Dict, List, Optional, Tuple

from app.availability import AvailabilityView, slot_availability, weather_risk
from app.models import (
    Booking,
    BookingOption,
    CraftRole,
    EventKind,
    OptionKind,
    PlanResult,
    Proposal,
    RequestStatus,
    Route,
    Site,
    Slot,
    Snapshot,
    OperatorEvent,
    EventSeverity,
    revision_hash,
    utc,
    iso,
)

RESERVE_COST_BASE_RUB = 900   # условная стоимость резерва (для сравнения вариантов)


def with_confirmed_closure(snapshot: Snapshot, sector_id: str = "S1") -> Snapshot:
    """Closure-ветка: добавляет гипотетическое подтверждение закрытия сектора,
    доступное ровно в now_utc (available_at <= T соблюдён)."""
    now = snapshot.now_utc
    has = any(e.kind == EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED
              and e.subject == sector_id and utc(e.available_at_utc) <= utc(now)
              for e in snapshot.visible_events)
    if has:
        return snapshot
    assumed = OperatorEvent(
        id="EV-ASSUMED-CLOSURE", kind=EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED,
        severity=EventSeverity.CRITICAL, at_utc=now, available_at_utc=now,
        subject=sector_id,
        message="ГИПОТЕЗА ветки: эксплуатант подтвердил закрытие сектора (расчёт устойчивости плана).",
        simulated=True)
    data = snapshot.model_dump()
    data["visible_events"] = [e.model_dump() for e in snapshot.visible_events] + [assumed.model_dump()]
    return Snapshot(**data)


def _active_bookings(snapshot: Snapshot, now) -> List[Booking]:
    """Действующие брони: confirmed и не просроченные (даже до фоновой очистки)."""
    act = []
    for b in snapshot.bookings:
        if b.status != "confirmed":
            continue
        if utc(b.expires_at_utc) <= now:   # просрочена — не действует
            continue
        act.append(b)
    return act


def _busy_intervals(snapshot: Snapshot, av: AvailabilityView, now) -> Dict[str, List[Tuple[str, str, str]]]:
    """Занятость бортов: (busy_from, busy_to, label) из действующих броней, с оборотом.
    Бронь на слот не блокирует другие заявки в этом же слоте — вместимость учитывается отдельно."""
    crafts = {c.id: c for c in snapshot.crafts}
    busy: Dict[str, List[Tuple[str, str, str]]] = {}
    for b in _active_bookings(snapshot, now):
        c = crafts.get(b.option.craft_id)
        if not c:
            continue
        t0 = utc(b.option.departure)
        t1 = utc(b.option.delivery_ready) + timedelta(minutes=c.turnaround_min)
        busy.setdefault(b.option.craft_id, []).append(
            (iso(t0), iso(t1), f"slot:{b.option.slot_id}"))
    return busy


def _slot_used_g(snapshot: Snapshot, now) -> Dict[str, int]:
    """Занятая вместимость слотов действующими бронями (граммы)."""
    reqs = {r.id: r for r in snapshot.requests}
    used: Dict[str, int] = {}
    for b in _active_bookings(snapshot, now):
        r = reqs.get(b.request_id)
        m = r.mass_g if r else 0
        used[b.option.slot_id] = used.get(b.option.slot_id, 0) + m
    return used


def _request_options(snapshot: Snapshot, av: AvailabilityView, req, request_id: str,
                     used_g: Dict[str, int], busy, now, drop_requested: bool,
                     reconciled: Optional[set] = None) -> List[BookingOption]:
    """Все выполнимые варианты заявки на снимке (с учётом занятости)."""
    crafts = {c.id: c for c in snapshot.crafts}
    routes = {r.id: r for r in snapshot.routes}
    sites = {s.id: s for s in snapshot.sites}
    opts: List[BookingOption] = []
    req_mass = req["mass_g"] if isinstance(req, dict) else req.mass_g
    req_ready = req["ready_at_utc"] if isinstance(req, dict) else req.ready_at_utc
    req_pickup = req["pickup_site_id"] if isinstance(req, dict) else req.pickup_site_id
    req_drop = req["drop_site_id"] if isinstance(req, dict) else req.drop_site_id

    for slot_id, st in av.slot_statuses.items():
        slot = st.slot
        if st.requires_reconciliation and slot_id not in (reconciled or set()):
            # Штатный расчёт: слот допускается в план, но фиксация требует сверки
            # (погноз повышает риск); неизвестное состояние борта — исключается.
            if not st.weather_confirmation_required:
                continue
        if not st.available:
            continue   # слот недоступен (закрытие сектора, инцидент борта, занятость)
        route = routes.get(slot.route_id)
        if not route:
            continue
        # площадки: маршрут одноплечевой. Для штатных рейсов старт должен совпадать
        # с pickup заявки. Для независимого резерва груз довозится в узел резерва
        # наземным довозом (допущение MVP, маркируется в объяснении) — требуется
        # только совпадение площадки выдачи.
        if slot.role == CraftRole.RESERVE:
            if route.leg_end != req_drop:
                continue
        else:
            if route.leg_start != req_pickup or route.leg_end != req_drop:
                continue
        # готовность груза к вылету
        if utc(req_ready) > utc(slot.departure):
            continue
        # вместимость с учётом броней и назначений этого расчёта
        if used_g.get(slot.id, 0) + req_mass > slot.capacity_g:
            continue
        # занятость борта (окно с оборотом не пересекается); бронь на сам слот не мешает
        c = crafts[slot.craft_id]
        t0, t1 = utc(slot.departure), utc(slot.delivery_ready) + timedelta(minutes=c.turnaround_min)
        clash = False
        for (b0, b1, blabel) in busy.get(slot.craft_id, []):
            if blabel == f"slot:{slot.id}":
                continue
            if t0 < utc(b1) and t1 > utc(b0):
                clash = True
                break
        if clash:
            continue
        # срок брони резерва: фиксация строго раньше дедлайна
        if slot.role == CraftRole.RESERVE and not drop_requested:
            ok, why = _reserve_deadline_ok(route, now)
            if not ok:
                continue
        cost = RESERVE_COST_BASE_RUB if slot.role == CraftRole.RESERVE else 0
        kind = OptionKind.RESERVE if slot.role == CraftRole.RESERVE else OptionKind.SCHEDULE
        explain = f"Слот {slot.id}: вылет {slot.departure[11:16]}Z, выдача {slot.delivery_ready[11:16]}Z"
        if st.risk >= 2 and kind == OptionKind.SCHEDULE:
            explain += f"; риск сектора {st.risk}/3"
        opts.append(BookingOption(kind=kind, slot_id=slot.id, route_id=slot.route_id,
                                  craft_id=slot.craft_id, departure=slot.departure,
                                  delivery_ready=slot.delivery_ready,
                                  reserve_cost_rub=cost, explain=explain))
    return opts


def _reserve_deadline_ok(route: Route, now) -> Tuple[bool, Optional[str]]:
    if not route.window_end:
        return True, None
    dl = utc(f"{snapshot_date(now)}T{route.window_end}:00Z")
    if now >= dl:   # строго раньше дедлайна
        return False, f"дедлайн фиксации брони {route.window_end}Z истёк (фиксация допускается строго раньше)"
    return True, None


def snapshot_date(now) -> str:
    return now.strftime("%Y-%m-%d")


def _choose(options: List[BookingOption], requested_by: str) -> Tuple[Optional[BookingOption], bool]:
    """Правило выбора: варианты с выдачей <= requested_by предпочтительны;
    среди равных — минимальная стоимость резерва, затем более ранний вылет."""
    if not options:
        return None, False
    dl = utc(requested_by)
    on_time = [o for o in options if utc(o.delivery_ready) <= dl]
    pool = on_time if on_time else options
    best = min(pool, key=lambda o: (o.reserve_cost_rub, utc(o.departure), utc(o.delivery_ready)))
    return best, bool(on_time)


def latest_deadline_strategy(snapshot: Snapshot, branch: str) -> PlanResult:
    """Эталон сравнения: «ближайший дедлайн → самый ранний допустимый рейс».

    Те же снимок, ресурсы и момент доступности информации, что у российского
    планировщика. Отличия политики:
    - ранее принятые сроки не защищаются отдельным проходом — все заявки
      (включая уже подтверждённые) обрабатываются в общем порядке;
    - из доступных рейсов выбирается самый ранний по вылету без учёта стоимости.
    """
    now = utc(snapshot.now_utc)
    if branch == "closure":
        snapshot = with_confirmed_closure(snapshot)
    av = slot_availability(snapshot)
    busy = _busy_intervals(snapshot, av, now)
    used_g = _slot_used_g(snapshot, now)
    booked = {b.request_id: b for b in _active_bookings(snapshot, now)}
    # Эталон работает на тех же входах: все действующие слоты доступны к переоценке.
    reconciled = {sid for sid, st in av.slot_statuses.items() if st.requires_reconciliation} |                  {b.option.slot_id for b in booked.values()}

    proposals: List[Proposal] = []
    queue = sorted(snapshot.requests, key=lambda r: (utc(r.requested_by_utc), r.id))
    for r in queue:
        r_dict = r.model_dump()
        opts = _request_options(snapshot, av, r_dict, r.id, used_g, busy, now,
                                drop_requested=False, reconciled=reconciled)
        if not opts:
            proposals.append(Proposal(
                request_id=r.id, requested_by_utc=r_dict["requested_by_utc"],
                proposed_by_utc=r_dict["requested_by_utc"], feasible=False, option=None,
                conflict_reason="выполнимых вариантов нет", affected_request_ids=[]))
            continue
        best = min(opts, key=lambda o: utc(o.departure))   # «самый ранний рейс»
        used_g[best.slot_id] = used_g.get(best.slot_id, 0) + r_dict["mass_g"]
        on_time = utc(best.delivery_ready) <= utc(r.requested_by_utc)
        proposals.append(Proposal(
            request_id=r.id, requested_by_utc=r_dict["requested_by_utc"],
            proposed_by_utc=best.delivery_ready, feasible=on_time, option=best,
            conflict_reason=None if on_time else "срок недостижим при стратегии «самый ранний рейс»",
            affected_request_ids=[]))
    return PlanResult(branch=branch, revision=snapshot.revision or revision_hash(snapshot),
                      evaluated_at_utc=snapshot.now_utc,
                      rules_version=snapshot.rules_version, solver_version="baseline-strategy",
                      proposals=proposals, conflict=any(not p.feasible for p in proposals),
                      notes=["Стратегия сравнения: ближайший дедлайн → самый ранний допустимый рейс"])


def compare_strategies(snapshot: Snapshot) -> dict:
    """Сравнение планировщика с эталонной стратегией на одинаковых входах."""
    def summarize(plan: PlanResult) -> dict:
        arrivals = {p.request_id: p.proposed_by_utc for p in plan.proposals if p.option}
        book = {b.request_id: b for b in _active_bookings(snapshot, utc(snapshot.now_utc))}
        # Защищённый принятый срок, не требующий переноса, фиксирован в своей брони.
        at_risk = {p.request_id for p in plan.proposals if p.conflict_reason and not p.feasible}
        for rid, b in book.items():
            if rid not in arrivals and rid not in at_risk:
                arrivals[rid] = b.accepted_deadline_utc
        reqs = {r.id: r for r in snapshot.requests}
        lag = 0
        for rid, at in arrivals.items():
            due = book[rid].accepted_deadline_utc if rid in book else reqs[rid].requested_by_utc
            lag += max(0, int((utc(at) - utc(due)).total_seconds() // 60))
        return {
            "requested_met": sum(rid in arrivals and utc(arrivals[rid]) <= utc(reqs[rid].requested_by_utc)
                                 for rid in reqs),
            "accepted_met": sum(rid in arrivals and utc(arrivals[rid]) <= utc(b.accepted_deadline_utc)
                                for rid, b in book.items()),
            "requests": len(reqs),
            "delay_min": lag,
            "reserve_cost_rub": sum(p.option.reserve_cost_rub for p in plan.proposals if p.option),
            "unserved": sorted(r for r in reqs if r not in arrivals),
        }

    result = {}
    for branch in ("baseline", "closure"):
        ours = plan_branch(snapshot, branch)
        ref = latest_deadline_strategy(snapshot, branch)
        result[branch] = {"ours": summarize(ours), "reference": summarize(ref)}
    return result


def plan_branch(snapshot: Snapshot, branch: str) -> PlanResult:
    """Рассчитать одну ветку на снимке."""
    now = utc(snapshot.now_utc)
    if not snapshot.revision:
        snapshot = snapshot.model_copy(update={"revision": revision_hash(snapshot)})
    rev = snapshot.revision or revision_hash(snapshot)
    if branch == "closure":
        snapshot = with_confirmed_closure(snapshot)
        snapshot = snapshot.model_copy(update={"revision": revision_hash(snapshot)})
        rev = snapshot.revision   # ревизия ветки отличается (добавлено событие)

    av = slot_availability(snapshot)
    busy = _busy_intervals(snapshot, av, now)
    used_g = _slot_used_g(snapshot, now)
    reqs = {r.id: r for r in snapshot.requests}

    proposals: List[Proposal] = []
    notes: List[str] = []
    conflict = False
    affected: List[str] = []
    # Сверка эксплуатанта открывает слоты, требующие подтверждения. Штатный расчёт
    # сохраняет принятые сроки и показывает, какие подтверждения нужны; ветка закрытия
    # выполняет сверку и подбирает реальный план, чтобы оценить запас до 08:35.
    reconciled = {slot_id for slot_id, st in av.slot_statuses.items() if st.requires_reconciliation}
    # Штатный расчёт: уже зафиксированные слоты сверены при подтверждении — действующая
    # бронь считается по своим условиям. Новые назначения ею не пользуются.
    if branch == "baseline":
        reconciled = {b.option.slot_id for b in _active_bookings(snapshot, now)}
    weather_basis = [{"sector": s.id, "risk": risk_cache[0], "basis": risk_cache[2]}
                     for s in snapshot.sectors
                     for risk_cache in [weather_risk([f for f in snapshot.visible_forecasts if f.sector_id == s.id],
                                                     snapshot.observations, now)]]

    # --- 1. Защита принятых сроков -----------------------------------------
    at_risk: List[str] = []
    for b in _active_bookings(snapshot, now):
        st = av.slot_statuses.get(b.option.slot_id)
        if st is None:
            continue
        if st.available:
            notes.append(f"Принятый срок {b.request_id} защищён: слот {b.option.slot_id} доступен.")
            continue
        at_risk.append(b.request_id)
        conflict = True
        reason = "; ".join(st.reasons)
        notes.append(f"КОНФЛИКТ: принятый срок заявки {b.request_id} под риском — {reason}. "
                     f"Бронь {b.id} сохраняется по своим условиям, требуется перенос.")
        affected.append(b.request_id)
        # попытка спасения: варианты для этой заявки (кроме занятого слота)
        r = reqs.get(b.request_id)
        if r is not None:
            r_dict = r.model_dump() if hasattr(r, "model_dump") else r
            opts = _request_options(snapshot, av, r_dict, b.request_id, used_g, busy, now,
                                    drop_requested=False, reconciled=reconciled)
            opts = [o for o in opts if o.slot_id != b.option.slot_id]
            best, on_time = _choose(opts, r_dict["requested_by_utc"])
            if best is not None:
                # фиксируем назначение сразу: принятые сроки защищаются первыми,
                # их вместимость и занятость резервируются до обработки очереди
                used_g[best.slot_id] = used_g.get(best.slot_id, 0) + (r.mass_g if hasattr(r, "mass_g") else r_dict["mass_g"])
                cft = {x.id: x for x in snapshot.crafts}[best.craft_id]
                t0, t1 = utc(best.departure), utc(best.delivery_ready) + timedelta(minutes=cft.turnaround_min)
                busy.setdefault(best.craft_id, []).append((iso(t0), iso(t1), f"план {b.request_id}"))
                proposals.append(Proposal(
                    request_id=b.request_id,
                    requested_by_utc=r_dict["requested_by_utc"],
                    proposed_by_utc=best.delivery_ready, feasible=on_time,
                    option=best,
                    conflict_reason=None if on_time else
                        "прежний срок недостижим после события; предложен ближайший выполнимый",
                    affected_request_ids=[b.request_id]))
                if not on_time:
                    conflict = True
            else:
                proposals.append(Proposal(
                    request_id=b.request_id,
                    requested_by_utc=r_dict["requested_by_utc"],
                    proposed_by_utc=r_dict["requested_by_utc"], feasible=False,
                    option=None,
                    conflict_reason="выполнимых вариантов нет (все окна закрыты)",
                    affected_request_ids=[b.request_id]))

    # --- 2. Очередь новых заявок -------------------------------------------
    # Заявки с действующей бронью уже защищены на шаге 1 (их срок не пересчитывается).
    booked_req_ids = {b.request_id for b in _active_bookings(snapshot, now)}
    queue = [r for r in snapshot.requests
             if (r.status in (RequestStatus.SUBMITTED, RequestStatus.PROPOSED, RequestStatus.RESCHEDULED))
             and r.id not in booked_req_ids
             and r.id not in at_risk]
    queue.sort(key=lambda r: (utc(r.requested_by_utc), utc(r.created_at_utc), r.id))

    for r in queue:
        r_dict = r.model_dump()
        opts = _request_options(snapshot, av, r_dict, r.id, used_g, busy, now, drop_requested=False,
                                reconciled=reconciled)
        best, on_time = _choose(opts, r_dict["requested_by_utc"])
        if best is None:
            conflict = True
            blocked_by = _why_blocked(snapshot, av, r_dict, busy, used_g)
            proposals.append(Proposal(
                request_id=r.id, requested_by_utc=r_dict["requested_by_utc"],
                proposed_by_utc=r_dict["requested_by_utc"], feasible=False, option=None,
                conflict_reason=blocked_by, affected_request_ids=_affected_of(snapshot, av)))
            continue
        # резервируем назначение в этом расчёте (один кг — одной заявке в ветке)
        used_g[best.slot_id] = used_g.get(best.slot_id, 0) + r_dict["mass_g"]
        c = {x.id: x for x in snapshot.crafts}[best.craft_id]
        t0, t1 = utc(best.departure), utc(best.delivery_ready) + timedelta(minutes=c.turnaround_min)
        busy.setdefault(best.craft_id, []).append((iso(t0), iso(t1), f"план {r.id}"))
        proposals.append(Proposal(
            request_id=r.id, requested_by_utc=r_dict["requested_by_utc"],
            proposed_by_utc=best.delivery_ready, feasible=True, option=best,
            conflict_reason=None if on_time else
                f"запрошенный срок {r_dict['requested_by_utc'][11:16]}Z недостижим — предложен ближайший выполнимый",
            affected_request_ids=[]))
        if not on_time:
            conflict = True

    # --- 3. Совместная выполнимость внутри ветки ---------------------------
    reserve_use: Dict[str, List[str]] = {}
    for p in proposals:
        if p.option and p.option.kind == OptionKind.RESERVE:
            reserve_use.setdefault(p.option.slot_id, []).append(p.request_id)
    for sid, ids in reserve_use.items():
        if len(ids) > 1:
            conflict = True
            notes.append(f"НАРУШЕНИЕ: резервный слот {sid} назначен двум заявкам в одной ветке: {ids}")
        else:
            slot = next(s for s in snapshot.slots if s.id == sid)
            notes.append(f"Резерв {sid} удержан за {ids[0]} ({slot.capacity_g // 1000} кг).")

    label = "ШТАТНОЕ РАСПИСАНИЕ" if branch == "baseline" else "ПОДТВЕРЖДЁННОЕ ЗАКРЫТИЕ СЕКТОРА"
    notes.insert(0, f"Ветка «{label}», ревизия {rev}, оценка на {snapshot.now_utc} "
                    f"(правила {snapshot.rules_version}, решатель {snapshot.solver_version})")
    if branch == "closure":
        notes.insert(1, "Гипотеза ветки: закрытие сектора считается подтверждённым в момент оценки (assumed).")

    residual = [slot_id for slot_id, st in av.slot_statuses.items() if st.requires_reconciliation]
    if residual:
        notes.append("Требуется сверка эксплуатанта по погодно-ландшафтной аналитике и состоянию бортов: "
                     + "; ".join(f"{sid} ({'; '.join(av.slot_statuses[sid].reasons)})" for sid in residual)
                     + ". В штатном расчёте такие слоты не фиксируются без подтверждения.")
    if reconciled:
        notes.append(f"Сверка эксплуатанта выполнена для ветки закрытия: учтено слотов {len(reconciled)}.")
    for basis in weather_basis:
        notes.append(f"Погодно-ландшафтная основа {basis['sector']}: {basis['basis']} (риск {basis['risk']}/3).")
    return PlanResult(branch=branch, revision=rev, evaluated_at_utc=snapshot.now_utc,
                      rules_version=snapshot.rules_version, solver_version=snapshot.solver_version,
                      proposals=proposals, conflict=conflict, notes=notes,
                      weather_basis=weather_basis,
                      reconciled=sorted(r for r in reconciled if any(
                          p.option and p.option.slot_id == r for p in proposals)))


def _why_blocked(snapshot: Snapshot, av: AvailabilityView, r_dict, busy, used_g) -> str:
    """Причина недоступности сроков для объяснения поставщику/диспетчеру."""
    reasons = []
    for sid, st in av.slot_statuses.items():
        route_leg_ok = True
        for reason in st.reasons:
            reasons.append(f"{sid}: {reason}")
    if not reasons:
        return "нет слотов, подходящих по площадкам/готовности/вместимости"
    seen, out = set(), []
    for x in reasons:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return "; ".join(out[:6])


def _affected_of(snapshot: Snapshot, av: AvailabilityView) -> List[str]:
    ids = []
    for b in _active_bookings(snapshot, utc(snapshot.now_utc)):
        st = av.slot_statuses.get(b.option.slot_id)
        if st and not st.available:
            ids.append(b.request_id)
    return ids


def plan_both(snapshot: Snapshot) -> Tuple[PlanResult, PlanResult]:
    baseline = plan_branch(snapshot, "baseline")
    closure = plan_branch(snapshot, "closure")
    return baseline, closure


def joint_feasibility(snapshot: Snapshot, baseline: PlanResult, closure: PlanResult) -> List[str]:
    """Проверка общего плана: резерв, нужный closure-ветке, должен удерживаться
    заранее (не занят невозвратно в baseline) или быть фиксируемым после сигнала
    и до дедлайна. Возвращает человекочитаемые выводы."""
    notes: List[str] = []
    now = utc(snapshot.now_utc)
    routes = {r.id: r for r in snapshot.routes}

    def reserve_use(res: PlanResult) -> Dict[str, List[str]]:
        m: Dict[str, List[str]] = {}
        for p in res.proposals:
            if p.option and p.option.kind == OptionKind.RESERVE:
                m.setdefault(p.option.slot_id, []).append(p.request_id)
        return m

    cu = reserve_use(closure)
    bu = reserve_use(baseline)
    for sid, ids in cu.items():
        route = routes.get(next(s.route_id for s in snapshot.slots if s.id == sid))
        dl = f"{route.window_end}Z" if route else "?"
        if sid in bu:
            # baseline тоже потребляет резерв: удержание возможно только если
            # бронь baseline можно отменить/переключить после сигнала
            notes.append(f"Пересечение резерва {sid} между ветками ({ids} vs {bu[sid]}): "
                         f"требуется удержание до сигнала или отмена брони baseline после сигнала.")
        else:
            notes.append(f"Резерв {sid} свободен в baseline — удерживается заранее за {ids}; "
                         f"дедлайн фиксации {dl}.")
    if not cu:
        notes.append("Closure-ветка не требует воздушного резерва — конфликтов удержания нет.")
    return notes
