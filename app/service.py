"""Demo service: builds snapshots for scenario branches and wires booking.

Одинаковые входы и один планировщик работают в API, интерфейсе и воспроизведении.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from app import booking as bk
from app.fixture import (
    ALL_SLOTS, ALL_SLOTS_WITH_EXTRA, EXTRA_WINDOW_ROUTE, CRAFTS, D1, FORECASTS, HUB, P1, RESERVE_BOOKING_DEADLINE,
    ROUTES, SECTORS, SITES, SLOT_EXTRA, S1, T,
    events_all_windows_closed, events_closure_available, events_monitoring_restored,
    initial_booking_a, initial_requests, SOURCES,
)
from app.models import (
    Booking, BookingAttempt, BookingOption, DeliveryRequest, EventKind, EventSeverity,
    OperatorEvent, WeatherObservation,
    PlanResult, RequestStatus, Site, Slot, Snapshot, utc, visible_at, iso, revision_hash,
)
from app import booking as _booking_module
from app.planner import compare_strategies, joint_feasibility, plan_branch

def _load_observations() -> List[WeatherObservation]:
    path = Path("data/open_data/metar_snapshot.json")
    if not path.exists():
        return []
    return [WeatherObservation(**o, id=f"obs-{o['station']}-{i}", source_id="src-metar")
            for i, o in enumerate(json.loads(path.read_text(encoding="utf-8")))]


def _load_elevation() -> Dict[str, list]:
    path = Path("data/open_data/elevation_profiles.json")
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("profiles", {})


STATUS_LABEL = {
    RequestStatus.SUBMITTED: "принята от поставщика",
    RequestStatus.PROPOSED: "предложен срок",
    RequestStatus.ACCEPTED: "срок зафиксирован",
    RequestStatus.AT_RISK: "под риском",
    RequestStatus.RESCHEDULED: "перенос",
    RequestStatus.CONFLICT: "конфликт",
    RequestStatus.CANCELLED: "отменена",
}


class DemoState:
    """Состояние демо: заявки, брони, выбранная ветка событий, часы сценария."""

    def __init__(self) -> None:
        self.requests: List[DeliveryRequest] = []
        self.bookings: List[Booking] = []
        self.branch: str = "closure_0810"     # какая ветка сценария включена
        self.clock: str = T("08:05")
        self._extra_slots: bool = False
        bk.init_db()
        self.reset("closure_0810")

    def reset(self, branch: str = "closure_0810") -> None:
        """Сброс демо в исходное состояние 08:00 (заявка A принята)."""
        bk.reset_db()
        self.branch = branch
        self.clock = T("08:05")
        self._extra_slots = False
        self.dynamic_events: List[OperatorEvent] = []
        self.requests = [DeliveryRequest(**r, status=RequestStatus.SUBMITTED)
                         for r in initial_requests()]
        self.requests[0].status = RequestStatus.ACCEPTED
        self.requests[0].history.append({"at": T("08:00"), "what": "Срок зафиксирован: выдача до 09:20 (штатный рейс 08:38)"})
        self.bookings = [initial_booking_a()]
        bk.record_revision("rev-initial", T("08:00"), "{}")
        bk.add_cabinet_event("REQ-A", "booking_accepted",
                             "Исходная бронь: штатный рейс 08:38, выдача до 09:20", T("08:00"),
                             {"booking_id": "BK-A-1", "accepted": T("09:20")})

    # --- часы сценария ------------------------------------------------------

    def set_clock(self, hhmm: str) -> str:
        self.clock = T(hhmm)
        return self.clock

    def add_weather_event(self, kind: EventKind, subject: str, message: str,
                          available_at: Optional[str] = None) -> OperatorEvent:
        """Операторская погодная сводка в ходе сессии (симуляция).

        Событие становится видимым ровно с available_at (по умолчанию — часы сценария),
        поэтому расчёт на более ранний момент его не учитывает, а каждая оценка на
        момент T видит только то, что известно на T.
        """
        if kind not in (EventKind.WEATHER_SECTOR_CLOSURE_PREDICTED,
                        EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED):
            raise ValueError("допустимы только погодные события секторов")
        subject_ids = {s.id for s in SECTORS}
        if subject not in subject_ids:
            raise ValueError(f"неизвестный сектор: {subject}")
        at = available_at or self.clock
        event = OperatorEvent(
            id=f"EV-DYN-{len(self.dynamic_events) + 1}", kind=kind,
            severity=EventSeverity.CRITICAL if kind == EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED
            else EventSeverity.WARNING,
            at_utc=at, available_at_utc=at, subject=subject,
            message=message or ("Эксплуатант: сектор закрыт" if kind ==
                                EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED else "Прогноз ухудшения"),
            simulated=True)
        self.dynamic_events.append(event)
        _booking_module.add_cabinet_event(
            "SECTOR", "weather_event", event.message, at,
            {"event_id": event.id, "kind": kind.value, "sector": subject})
        return event

    # --- заявки -------------------------------------------------------------

    def create_request(self, supplier_id: str, mass_g: int, pickup_site_id: str,
                       drop_site_id: str, ready_at_utc: str, requested_by_utc: str,
                       label: str = "", created_at_utc: Optional[str] = None) -> DeliveryRequest:
        n = len(self.requests) + 1
        rid = f"REQ-{n:02d}"
        req = DeliveryRequest(
            id=rid, supplier_id=supplier_id, mass_g=int(mass_g),
            pickup_site_id=pickup_site_id, drop_site_id=drop_site_id,
            ready_at_utc=ready_at_utc, requested_by_utc=requested_by_utc,
            label=label or f"Груз {rid}", created_at_utc=created_at_utc or self.clock,
            status=RequestStatus.SUBMITTED)
        self.requests.append(req)
        return req

    def supplier_requests(self, supplier_id: str) -> List[DeliveryRequest]:
        return [r for r in self.requests if r.supplier_id == supplier_id]

    # --- снимки -------------------------------------------------------------

    def _events_for_branch(self, now) -> List:
        """Видимые события текущей ветки на время now (информационная модель)."""
        if self.branch == "closure_0810":
            return visible_at(events_closure_available(T("08:10")), now)
        if self.branch == "closure_0836":
            return visible_at(events_closure_available(T("08:36")), now)
        if self.branch == "all_closed":
            return visible_at(events_all_windows_closed(T("08:10")), now)
        return []

    def snapshot(self, now_hhmm: Optional[str] = None) -> Snapshot:
        now = utc(T(now_hhmm) if now_hhmm else self.clock)
        evs = sorted(self._events_for_branch(now) + visible_at(self.dynamic_events, now),
                     key=lambda e: (e.available_at_utc, e.id))
        # baseline-ветка: реальные факты (только прогноз, без подтверждения)
        evs_baseline = [e for e in evs if e.kind != EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED]
        slots = ALL_SLOTS_WITH_EXTRA if self._extra_slots else ALL_SLOTS
        snap = Snapshot(
            snapshot_id=f"demo-{self.branch}-{self.clock[11:16]}",
            now_utc=iso(now),
            sites=SITES, sectors=SECTORS, crafts=CRAFTS, routes=ROUTES,
            slots=slots,
            requests=self.requests,
            bookings=self.bookings,
            visible_events=evs,
            visible_forecasts=visible_at([f for f in FORECASTS if not (
                f.superseded_at_utc and utc(f.superseded_at_utc) <= now)], now),
            observations=_load_observations(), elevation_profiles=_load_elevation(),
            sources=SOURCES)
        snap = snap.model_copy(update={"revision": revision_hash(snap)})
        return snap

    # --- расчёт -------------------------------------------------------------

    def evaluate(self, now_hhmm: Optional[str] = None) -> Dict:
        snap = self.snapshot(now_hhmm)
        baseline = plan_branch(snap, "baseline")
        closure = plan_branch(snap, "closure")
        jf = joint_feasibility(snap, baseline, closure)
        result = {
            "snapshot_id": snap.snapshot_id,
            "revision": snap.revision,
            "evaluated_at_utc": snap.now_utc,
            "rules_version": snap.rules_version,
            "solver_version": snap.solver_version,
            "baseline": baseline.model_dump(),
            "closure": closure.model_dump(),
            "joint_feasibility": jf,
            "strategies": compare_strategies(snap),
        }
        # регистрируем ревизии обеих веток для последующих фиксаций
        bk.record_revision(baseline.revision, snap.now_utc, json.dumps({"branch": "baseline"}))
        bk.record_revision(closure.revision, snap.now_utc, json.dumps({"branch": "closure"}))
        return result

    # --- бронирование -------------------------------------------------------

    def book(self, request_id: str, proposal: Dict, idempotency_key: Optional[str] = None,
             revision: Optional[str] = None) -> Dict:
        """Зафиксировать предложенный срок. Все проверки — в транзакции."""
        req = next((r for r in self.requests if r.id == request_id), None)
        if req is None:
            return {"ok": False, "http_status": 404, "reason": "заявка не найдена"}
        opt = BookingOption(**proposal["option"])
        key = idempotency_key or f"demo-{request_id}-{opt.slot_id}"
        now = utc(self.clock)
        # актуальность ревизии: указанная или текущая ревизия closure-ветки
        snap = self.snapshot()
        closure = plan_branch(snap, "closure")
        basis = revision or closure.revision
        fresh, why = bk.revision_is_fresh(basis, now)
        # статус слота и операторские проверки — из свежего расчёта closure-ветки
        from app.availability import slot_availability
        av = slot_availability(snap)
        st = av.slot_statuses.get(opt.slot_id)
        slot_ok = bool(st and st.available)
        slot = next((s for s in snap.slots if s.id == opt.slot_id), None)
        current = next((p for p in closure.proposals if p.request_id == request_id), None)
        matches_plan = bool(current and current.option == opt)
        used = self._used_g(snap, closure, request_id)
        capacity_ok = bool(slot and used.get(slot.id, 0) + req.mass_g <= slot.capacity_g)
        route = next((r for r in snap.routes if slot and r.id == slot.route_id), None)
        cutoff = min(slot.departure, T(route.window_end)) if route and slot else opt.departure
        dl_ok = now < utc(cutoff)
        fresh = fresh and basis == closure.revision and matches_plan
        attempt = BookingAttempt(
            request_id=request_id, idempotency_key=key, option=opt,
            accepted_deadline_utc=opt.delivery_ready, pickup_deadline_utc=cutoff,
            revision_basis=basis, payload_fingerprint=bk.payload_fingerprint(req))
        booking, out = bk.attempt_booking(attempt, req, snap.now_utc,
                                          slot_ok, True, capacity_ok, False,
                                          dl_ok, fresh, now)
        if not out.ok:
            return {"ok": False, "http_status": out.http_status, "reason": out.reason,
                    "conflict_kind": out.conflict_kind}
        if not out.replay:
            # обновляем состояние демо и кабинет
            self.bookings = [b for b in self.bookings if b.id != booking.id] + [booking]
            self._mark_status(request_id, RequestStatus.ACCEPTED,
                              f"Срок зафиксирован: выдача до {opt.delivery_ready[11:16]}Z ({opt.slot_id})")
        return {"ok": True, "http_status": 200, "booking_id": booking.id,
                "replay": out.replay, "accepted_deadline_utc": booking.accepted_deadline_utc}

    def _used_g(self, snap: Snapshot, closure: PlanResult, request_id: str) -> Dict[str, int]:
        used: Dict[str, int] = {}
        for b in self.bookings:
            if b.status != "confirmed" and utc(b.expires_at_utc) > utc(snap.now_utc):
                continue
            if b.status != "confirmed":
                continue
            r = next((x for x in self.requests if x.id == b.request_id), None)
            if r:
                used[b.option.slot_id] = used.get(b.option.slot_id, 0) + r.mass_g
        for p in closure.proposals:
            if p.option and p.request_id != request_id and p.request_id not in [b.request_id for b in self.bookings]:
                r = next((x for x in self.requests if x.id == p.request_id), None)
                if r:
                    used[p.option.slot_id] = used.get(p.option.slot_id, 0) + r.mass_g
        return used

    def _mark_status(self, request_id: str, status: RequestStatus, what: str) -> None:
        for r in self.requests:
            if r.id == request_id:
                r.status = status
                r.history.append({"at": self.clock, "what": what})

    def reschedule_after_event(self, request_id: str) -> Dict:
        """Записать предложенный перенос (после подтверждения закрытия) в кабинет."""
        ev = self.evaluate()
        prop = next((p for p in ev["closure"]["proposals"] if p["request_id"] == request_id), None)
        if prop is None:
            return {"ok": False, "reason": "нет расчёта для заявки"}
        if prop["option"] is None:
            self._mark_status(request_id, RequestStatus.CONFLICT,
                              f"Подтверждённого варианта выдачи сейчас нет: {prop['conflict_reason']}")
            bk.add_cabinet_event(request_id, "no_option",
                                 f"Подтверждённого варианта выдачи сейчас нет: {prop['conflict_reason']}",
                                 self.clock)
            return {"ok": False, "conflict": True, "proposal": prop}
        old = prop["requested_by_utc"][11:16]
        new = prop["proposed_by_utc"][11:16]
        self._mark_status(request_id, RequestStatus.RESCHEDULED,
                          f"Перенос с {old}Z на {new}Z после подтверждения закрытия сектора: {prop['option']['explain']}")
        bk.add_cabinet_event(request_id, "rescheduled",
                             f"Перенос срока: исходный запрос {old}Z → предложено {new}Z. "
                             f"Причина: {prop.get('conflict_reason') or 'закрытие сектора'}",
                             self.clock, {"proposed": prop["proposed_by_utc"]})
        return {"ok": True, "proposal": prop}

    # --- доп. окно ----------------------------------------------------------

    def extra_window_whatif(self, departure_hhmm: str) -> Dict:
        """«Что даст дополнительное воздушное окно?» — расчёт на копии снимка.
        Реальные записи демо не изменяются."""
        snap = self.snapshot()
        slot = next((s for s in ALL_SLOTS_WITH_EXTRA if s.id == SLOT_EXTRA.id), None)
        if slot is None:
            return {"ok": False, "reason": "доп. слот не сконфигурирован"}
        dep = utc(T(departure_hhmm))
        dur = EXTRA_WINDOW_ROUTE.duration_min
        from datetime import timedelta
        arr = dep + timedelta(minutes=dur)
        ready = arr + timedelta(minutes=next(s.handling_min for s in SITES if s.id == D1))
        trial_slot = slot.model_copy(update={
            "departure": iso(dep), "arrival": iso(arr), "delivery_ready": iso(ready),
            "id": f"{slot.id}@{departure_hhmm}"})
        data = snap.model_dump()
        data["routes"].append(EXTRA_WINDOW_ROUTE.model_dump())
        data["slots"] = [s.model_dump() for s in snap.slots if s.id != slot.id] + [trial_slot.model_dump()]
        trial = Snapshot(**data)
        trial = trial.model_copy(update={"revision": revision_hash(trial) + "-trial"})
        b = plan_branch(trial, "baseline")
        c = plan_branch(trial, "closure")
        # сравнение с текущим расчётом
        current = plan_branch(snap, "closure")
        accepted = {booking.request_id: booking for booking in snap.bookings
                    if booking.status == "confirmed" and booking.expires_at_utc > snap.now_utc}

        def metrics(plan):
            options = {rid: booking.option for rid, booking in accepted.items()}
            options.update({p.request_id: p.option for p in plan.proposals})
            arrivals = {rid: option.delivery_ready for rid, option in options.items() if option}
            costs = {option.slot_id: option.reserve_cost_rub for option in options.values() if option}
            return arrivals, {
                "requested_kept": sum(r.id in arrivals and arrivals[r.id] <= r.requested_by_utc
                                      for r in snap.requests),
                "accepted_kept": sum(rid in arrivals and arrivals[rid] <= booking.accepted_deadline_utc
                                     for rid, booking in accepted.items()),
                "reserve_cost_rub": sum(costs.values()),
            }

        before, base_metrics = metrics(current)
        after, trial_metrics = metrics(c)
        wins = [rid for rid, arrival in after.items() if rid not in before or arrival < before[rid]]
        return {
            "ok": True,
            "trial_departure": iso(dep),
            "delivery_ready": iso(ready),
            "deadline_note": "Подтверждение у эксплуатанта нужно запросить до вылета; расчёт — на копии снимка",
            "baseline": b.model_dump(),
            "closure": c.model_dump(),
            "accepted_kept": trial_metrics["accepted_kept"],
            "before": before, "after": after,
            "before_metrics": base_metrics, "after_metrics": trial_metrics,
            # Плоские поля для удобства UI/документации:
            "requested_kept_before": base_metrics["requested_kept"],
            "requested_kept_after": trial_metrics["requested_kept"],
            "accepted_kept_before": base_metrics["accepted_kept"],
            "accepted_kept_after": trial_metrics["accepted_kept"],
            "reserve_cost_before": base_metrics["reserve_cost_rub"],
            "reserve_cost_after": trial_metrics["reserve_cost_rub"],
            "winning_requests": wins,
            "confirm_before_utc": min(iso(dep), T(EXTRA_WINDOW_ROUTE.window_end)),
            "b_wins": wins,
            "reserve_cost_rub": trial_metrics["reserve_cost_rub"],
            "simulation": True,
        }

    def enable_extra_window(self) -> None:
        self._extra_slots = True
