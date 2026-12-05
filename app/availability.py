"""Availability: which flights/slots are usable given visible events at time T.

Separation of concerns (per case requirements):
- Data state: what is visible (available_at <= T) — information model.
- Forecast assessment: a forecast raises risk and may require confirmation.
- Operator decision: a confirmed closure excludes affected future flights.
- An in-flight incident is shown as an operator event + last valid time;
  monitoring loss, C2 loss and nav quality are distinct statuses;
  monitoring restore alone does NOT close a confirmed incident;
  unknown craft state => dependent future slots require reconciliation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Dict, List, Optional, Tuple

OBSERVATION_MAX_AGE_MIN = 60

from app.models import (
    WeatherObservation,
    Booking,
    Craft,
    CraftRole,
    EventKind,
    IncidentState,
    OperatorEvent,
    OptionKind,
    Site,
    Slot,
    Snapshot,
    WeatherForecast,
    iso,
    utc,
)


@dataclass
class SlotStatus:
    slot: Slot
    available: bool
    reasons: List[str] = field(default_factory=list)
    requires_reconciliation: bool = False   # состояние борта неизвестно → сверка
    risk: int = 0                           # 0..3 из погодно-ландшафтной аналитики
    risk_basis: str = ""                    # наблюдение / прогноз / их отсутствие
    weather_confirmation_required: bool = False


@dataclass
class AvailabilityView:
    now_utc: str
    sector_states: Dict[str, IncidentState]
    craft_states: Dict[str, IncidentState]
    slot_statuses: Dict[str, SlotStatus]
    reconciliation_required: List[str] = field(default_factory=list)  # slot ids


def assess_sector_states(events: List[OperatorEvent]) -> Dict[str, IncidentState]:
    """Из видимых событий → состояние каждого сектора.

    Прогноз повышает риск и может требовать сверки.
    Подтверждённое ограничение исключает затронутые будущие рейсы.
    """
    states: Dict[str, IncidentState] = {}
    for ev in events:
        st = states.setdefault(ev.subject, IncidentState())
        if ev.kind == EventKind.WEATHER_SECTOR_CLOSURE_PREDICTED:
            st.predicted_closure = True
        elif ev.kind == EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED:
            st.confirmed_closure = True
    return states


def assess_craft_states(events: List[OperatorEvent]) -> Dict[str, IncidentState]:
    """Состояния бортов: инциденты, потеря C2/мониторинга/навигации — разные статусы.

    Восстановление мониторинга само по себе не закрывает подтверждённый инцидент.
    Если состояние борта неизвестно — зависимые будущие слоты требуют сверки.
    """
    states: Dict[str, IncidentState] = {}
    for ev in sorted(events, key=lambda e: (e.at_utc, e.id)):
        st = states.setdefault(ev.subject, IncidentState())
        if ev.kind == EventKind.C2_LOSS:
            st.open_incident = True
            st.incident_kind = EventKind.C2_LOSS
            st.last_valid_at_utc = ev.last_valid_at_utc or ev.at_utc
            st.unknown_craft_state = True
        elif ev.kind == EventKind.MONITORING_LOSS:
            st.open_incident = True
            st.incident_kind = EventKind.MONITORING_LOSS
            st.last_valid_at_utc = ev.last_valid_at_utc or ev.at_utc
            st.unknown_craft_state = True
        elif ev.kind == EventKind.NAV_QUALITY_DEGRADED:
            st.open_incident = True
            st.incident_kind = EventKind.NAV_QUALITY_DEGRADED
            st.last_valid_at_utc = ev.last_valid_at_utc or ev.at_utc
            st.unknown_craft_state = False
        elif ev.kind == EventKind.MONITORING_RESTORED:
            st.monitoring_restored_but_incident_open = st.open_incident
            # инцидент НЕ закрывается — требуется решение эксплуатанта
        elif ev.kind == EventKind.OPERATOR_STATUS:
            # имитация отзыва борта — критический операторский статус
            st.open_incident = True
            st.incident_kind = EventKind.OPERATOR_STATUS
        elif ev.kind == EventKind.INCIDENT_CLEARED:
            st.open_incident = False
            st.unknown_craft_state = False
    return states


def weather_risk(forecasts: List[WeatherForecast],
                 observations: List[WeatherObservation], now) -> Tuple[int, bool, str]:
    """Основание риска: актуальное наблюдение (факт) приоритетнее прогноза.

    Наблюдение старше OBSERVATION_MAX_AGE делает риск подтверждённым только
    свесткой: слот требует сверки, а не принимается по устаревшим данным.
    """
    current = [o for o in observations
               if utc(o.obs_time_utc) <= now and utc(o.received_at_utc) <= now
               and now - utc(o.obs_time_utc) <= timedelta(minutes=OBSERVATION_MAX_AGE_MIN)]
    if current:
        worst = max(current, key=lambda o: utc(o.obs_time_utc))
        visibility = worst.visibility_m or 9999
        if visibility < 1000:
            return 3, True, f"METAR {worst.station}: видимость {visibility} м — полёт исключён без подтверждения"
        if visibility < 3000 or worst.quality != "good":
            return 2, True, f"METAR {worst.station}: видимость {visibility} м, качество {worst.quality} — требуется сверка"
        return 1, False, f"METAR {worst.station}: наблюдение {worst.obs_time_utc[11:16]}Z"
    risk, req = 0, False
    for f in forecasts:
        risk = max(risk, f.risk_level)
        req = req or f.requires_confirmation
    if forecasts:
        return risk, req, f"прогноз {forecasts[-1].id} (риск {risk}/3)"
    stale = [o for o in observations if utc(o.obs_time_utc) <= now]
    if stale:
        return 2, True, "наблюдения METAR устарели — требуется сверка"
    return 0, False, "нет актуальных наблюдений и прогнозов"


def slot_availability(snapshot: Snapshot) -> AvailabilityView:
    """Главная функция: какие слоты доступны на момент snapshot.now_utc."""
    now = utc(snapshot.now_utc)
    sector_states = assess_sector_states(snapshot.visible_events)
    craft_states = assess_craft_states(snapshot.visible_events)
    risk_cache = {s.id: weather_risk(
        [f for f in snapshot.visible_forecasts if f.sector_id == s.id],
        snapshot.observations, now) for s in snapshot.sectors}

    sites = {s.id: s for s in snapshot.sites}
    crafts = {c.id: c for c in snapshot.crafts}

    # Занятость бортов уже забронированными слотами (с оборотом): борт может
    # выполнить слот, если его окно с оборотом не пересекается с бронью.
    # Бронь на сам слот не считается занятостью этого же слота (учёт вместимости — отдельно).
    booked_busy: Dict[str, List[Tuple[str, str, str]]] = {}   # craft_id -> [(busy_from, busy_to, slot_id)]
    for b in snapshot.bookings:
        if b.status != "confirmed":
            continue
        c = crafts.get(b.option.craft_id)
        if not c:
            continue
        from datetime import timedelta
        t0 = utc(b.option.departure)
        t1 = utc(b.option.delivery_ready) + timedelta(minutes=c.turnaround_min)
        booked_busy.setdefault(b.option.craft_id, []).append(
            (iso(t0), iso(t1), b.option.slot_id))

    out: Dict[str, SlotStatus] = {}
    recon: List[str] = []
    for slot in snapshot.slots:
        reasons: List[str] = []
        ok = True
        risk = 0
        needs_rec = False
        risk_basis = ""
        weather_confirm = False

        # 1) Время: вылет должен быть в будущем относительно now
        if utc(slot.departure) <= now:
            ok = False
            reasons.append(f"вылет {slot.departure} уже в прошлом относительно {snapshot.now_utc}")

        # 2) Подтверждённое закрытие сектора исключает затронутые будущие рейсы
        for sid in slot.sectors:
            st = sector_states.get(sid)
            r, req, basis = risk_cache.get(sid, (0, False, ""))
            risk = max(risk, r)
            risk_basis = basis
            weather_confirm = weather_confirm or req
            if st and st.confirmed_closure:
                ok = False
                reasons.append(f"сектор {sid}: подтверждённое закрытие (операторское решение)")

        # 3) Состояние борта: открытый инцидент / неизвестное состояние → сверка
        cst = craft_states.get(slot.craft_id)
        if cst and cst.open_incident:
            if cst.unknown_craft_state:
                needs_rec = True
                reasons.append(
                    f"борт {slot.craft_id}: состояние неизвестно "
                    f"(инцидент {cst.incident_kind.value if cst.incident_kind else '?'}), "
                    f"последнее достоверное время {cst.last_valid_at_utc or '—'} — требуется сверка")
            else:
                ok = False
                reasons.append(f"борт {slot.craft_id}: открытый инцидент "
                               f"{cst.incident_kind.value if cst.incident_kind else '?'}")

        # 4) Доступность борта в точке отправления: борт должен быть дома
        craft = crafts.get(slot.craft_id)
        if craft:
            # если борт уже занят другим слотом с пересечением окна+оборот — недоступен
            for (b0, b1, bslot) in booked_busy.get(slot.craft_id, []):
                if bslot == slot.id:
                    continue   # собственная бронь слота не блокирует сам слот
                dep, rdy = utc(slot.departure), utc(slot.delivery_ready)
                if dep < utc(b1) and rdy > utc(b0):
                    ok = False
                    reasons.append(f"борт {slot.craft_id} занят бронью {b0[11:16]}—{b1[11:16]}Z (с оборотом)")

        if ok and weather_confirm and not any(sector_states.get(sid) and
                                             sector_states[sid].confirmed_closure for sid in slot.sectors):
            needs_rec = True
            reasons.append(f"погодно-ландшафтная аналитика: {risk_basis} — прогноз повышает риск, нужна сверка")
        out[slot.id] = SlotStatus(slot=slot, available=ok, reasons=reasons,
                                  requires_reconciliation=needs_rec, risk=risk,
                                  risk_basis=risk_basis, weather_confirmation_required=weather_confirm)
        if needs_rec:
            recon.append(slot.id)

    return AvailabilityView(now_utc=snapshot.now_utc, sector_states=sector_states,
                            craft_states=craft_states, slot_statuses=out,
                            reconciliation_required=recon)


def reserve_deadline_ok(snapshot: Snapshot, slot: Slot, now) -> Tuple[bool, Optional[str]]:
    """Ранний резерв можно зафиксировать только до своего дедлайна брони.
    После дедлайна слот исчезает из планирования (но действующая бронь сохраняется)."""
    if slot.role != CraftRole.RESERVE:
        return True, None
    # дедлайн фиксации брони резерва: из маршрута — window_end
    route = next((r for r in snapshot.routes if r.id == slot.route_id), None)
    if route is None:
        return False, "маршрут не найден"
    dl = utc(f"{snapshot.now_utc[:10]}T{route.window_end}:00Z")
    if now > dl:
        return False, f"дедлайн фиксации брони резерва {route.window_end} UTC истёк"
    return True, None
