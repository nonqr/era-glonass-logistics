"""Scenario tests: two branches, joint feasibility, boundary deadline,
single-craft conflict, future/stale events, monitoring restore."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.fixture import (
    ALL_SLOTS, CRAFTS, D1, FORECASTS, HUB, P1, ROUTES, SECTORS, SITES, S1, T,
    events_all_windows_closed, events_closure_available, events_monitoring_restored,
    initial_booking_a, initial_requests,
)
from app.models import (
    DeliveryRequest, EventKind, RequestStatus, Snapshot, utc, visible_at,
)
from app.planner import joint_feasibility, plan_branch


def make_snapshot(now_hhmm: str, confirmation_at: str | None = None,
                  include_b: bool = True, slots=None, events_extra=None,
                  bookings=None):
    reqs = [DeliveryRequest(**r, status=RequestStatus.SUBMITTED)
            for r in initial_requests()]
    reqs[0].status = RequestStatus.ACCEPTED
    if not include_b:
        reqs = reqs[:1]
    now = utc(T(now_hhmm))
    evs = []
    if confirmation_at:
        fx = events_closure_available(confirmation_at)
        # baseline: only the forecast is a real fact at now; confirmation visibility
        # is governed by available_at <= now
        evs = visible_at(fx, now)
    if events_extra:
        evs = evs + visible_at(events_extra, now)
    return Snapshot(
        snapshot_id=f"snap-{now_hhmm.replace(':', '')}",
        now_utc=T(now_hhmm),
        sites=SITES, sectors=SECTORS, crafts=CRAFTS, routes=ROUTES,
        slots=slots if slots is not None else ALL_SLOTS,
        requests=reqs,
        bookings=bookings if bookings is not None else [initial_booking_a()],
        visible_events=evs,
        visible_forecasts=visible_at(FORECASTS, now),
        observations=[], sources=[])


def test_baseline_at_0805_b_gets_second_line_flight():
    snap = make_snapshot("08:05")
    b = plan_branch(snap, "baseline")
    assert not b.conflict
    prop_b = next(p for p in b.proposals if p.request_id == "REQ-B")
    assert prop_b.option.slot_id == "SL-RT-2"
    assert prop_b.proposed_by_utc <= "2026-12-05T09:20:00Z"


def test_closure_at_0805_a_uses_early_reserve_b_gets_late():
    snap = make_snapshot("08:05", confirmation_at=T("08:15"))
    c = plan_branch(snap, "closure")
    # A под риском (её рейс в закрытом секторе) — это фиксируется, но план найден:
    # A на раннем резерве 09:18, B на позднем 10:00 с объяснением переноса.
    prop_a = next(p for p in c.proposals if p.request_id == "REQ-A")
    assert prop_a.option.slot_id == "SL-RT-R1"
    assert prop_a.proposed_by_utc == "2026-12-05T09:18:00Z"
    prop_b = next(p for p in c.proposals if p.request_id == "REQ-B")
    assert prop_b.option.slot_id == "SL-RT-R2"
    assert prop_b.proposed_by_utc == "2026-12-05T10:00:00Z"
    # исходный запрос B сохраняется в proposal
    assert prop_b.requested_by_utc == "2026-12-05T09:20:00Z"


def test_two_requests_last_3kg_single_reserve_conflict():
    """Обе заявки на последние 3 кг резерва: в одной ветке резерв не может
    достаться двум. Проверяем, что решение детерминировано: A защищена первой,
    B получает перенос; и что нарушений нет."""
    snap = make_snapshot("08:05", confirmation_at=T("08:15"))
    c = plan_branch(snap, "closure")
    reserve_assign = [p.request_id for p in c.proposals
                      if p.option and p.option.slot_id == "SL-RT-R1"]
    assert reserve_assign == ["REQ-A"]   # один килограмм — одной заявке


def test_late_signal_0836_reserve_deadline_missed():
    """Сигнал в 08:36, ранний резерв не зафиксирован к 08:35:
    прежний срок A под риском; действующая бронь сохраняет условия."""
    snap = make_snapshot("08:36", confirmation_at=T("08:36"))
    c = plan_branch(snap, "closure")
    prop_a = next(p for p in c.proposals if p.request_id == "REQ-A")
    assert prop_a.option is not None
    assert prop_a.option.slot_id == "SL-RT-R2"      # перенос на 10:00
    assert prop_a.feasible is False                 # прежний срок недостижим
    assert prop_a.requested_by_utc == "2026-12-05T09:20:00Z"


def test_deadline_boundary_strictly_before_0835():
    """Бронь резерва фиксируется строго раньше 08:35: в 08:34 — можно,
    в 08:35 — нельзя."""
    from app.planner import _reserve_deadline_ok
    route_r1 = next(r for r in ROUTES if r.id == "RT-R1")
    ok_0834, _ = _reserve_deadline_ok(route_r1, utc(T("08:34")))
    ok_0835, _ = _reserve_deadline_ok(route_r1, utc(T("08:35")))
    assert ok_0834 is True
    assert ok_0835 is False


def test_both_branches_feasible_but_reserve_shared():
    """Обе ветки выполнимы по отдельности, но общий план требует удержания
    резерва: joint_feasibility обязан показать пересечение требований."""
    snap = make_snapshot("08:05", confirmation_at=T("08:15"))
    b = plan_branch(snap, "baseline")
    c = plan_branch(snap, "closure")
    jf = joint_feasibility(snap, b, c)
    assert any("SL-RT-R1" in n for n in jf)   # удержание раннего резерва отражено


def test_future_event_not_visible():
    """Сообщение из будущего (available_at > T) не влияет на расчёт в T."""
    snap = make_snapshot("08:05", confirmation_at=T("08:36"))  # подтверждение из будущего
    b = plan_branch(snap, "baseline")
    # baseline без подтверждения: SL-RT-2 доступен
    prop_b = next(p for p in b.proposals if p.request_id == "REQ-B")
    assert prop_b.option.slot_id == "SL-RT-2"


def test_monitoring_restored_but_incident_open():
    """Восстановление мониторинга не закрывает инцидент: зависимые будущие
    слоты борта требуют сверки и не планируются без неё."""
    extra = events_monitoring_restored(T("08:36"))
    snap = make_snapshot("08:31", events_extra=extra)
    av_ok = plan_branch(snap, "baseline")
    # UAV-01 has open incident with unknown state at 08:31 (loss visible, restore not yet)
    # SL-RT-1 belongs to UAV-01 -> must require reconciliation
    st = None
    from app.availability import slot_availability
    av = slot_availability(snap)
    st = av.slot_statuses["SL-RT-1"]
    assert st.requires_reconciliation is True
    # proposals must not use SL-RT-1
    used = {p.option.slot_id for p in av_ok.proposals if p.option}
    assert "SL-RT-1" not in used


def test_all_windows_closed():
    """Ветка «все окна закрыты»: явный конфликт, варианты нет, история сохранена."""
    extra = events_all_windows_closed(T("08:10"))
    snap = make_snapshot("08:10", confirmation_at=T("08:10"), events_extra=extra)
    c = plan_branch(snap, "closure")
    assert c.conflict is True
    for p in c.proposals:
        assert p.option is None or p.option.kind == "reserve"
    prop_a = next(p for p in c.proposals if p.request_id == "REQ-A")
    # A: нет вариантов вообще (резервы отозваны)
    assert prop_a.option is None
    assert "все окна закрыты" in (prop_a.conflict_reason or "") or prop_a.conflict_reason


def test_operator_event_craft_recall_blocks_reserve():
    """Отзыв резервного борта эксплуатантом (операторский статус) исключает его слоты."""
    from app.models import OperatorEvent, EventSeverity
    recall = [OperatorEvent(id="EV-RCL-1", kind=EventKind.OPERATOR_STATUS,
                            severity=EventSeverity.CRITICAL, at_utc=T("08:12"),
                            available_at_utc=T("08:12"), subject="UAV-R1",
                            message="Эксплуатант: UAV-R1 отозван (имитация)", simulated=True)]
    snap = make_snapshot("08:12", confirmation_at=T("08:12"), events_extra=recall)
    c = plan_branch(snap, "closure")
    used = {p.option.craft_id for p in c.proposals if p.option}
    assert "UAV-R1" not in used


def test_weather_event_applies_from_its_availability_only(monkeypatch, tmp_path):
    from app import booking
    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "weather.db"))
    from app.service import DemoState
    from app.models import EventKind

    state = DemoState()
    state.add_weather_event(EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED, "S1",
                            "Эксплуатант: S1 закрыт", available_at="2026-12-05T08:10:00Z")
    state.set_clock("08:05")
    early = state.evaluate()["closure"]["proposals"]
    assert next(p for p in early if p["request_id"] == "REQ-A")["proposed_by_utc"].endswith("09:18:00Z")
    state.set_clock("08:10")
    late = {p["request_id"]: p for p in state.evaluate()["closure"]["proposals"]}
    assert late["REQ-A"]["option"]["slot_id"] == "SL-RT-R1"
    assert late["REQ-B"]["proposed_by_utc"].endswith("10:00:00Z")
    with pytest.raises(ValueError):
        state.add_weather_event(EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED, "S-UNKNOWN", "x")


def test_strategy_comparison_is_honest(monkeypatch, tmp_path):
    from app import booking
    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "strategy.db"))
    from app.service import DemoState

    state = DemoState()
    state.set_clock("08:05")
    cmp = state.evaluate()["strategies"]["baseline"]
    assert cmp["ours"]["requested_met"] == cmp["reference"]["requested_met"] == 2
    assert cmp["ours"]["accepted_met"] == cmp["reference"]["accepted_met"] == 1
    assert cmp["ours"]["reserve_cost_rub"] <= cmp["reference"]["reserve_cost_rub"]
    state.set_clock("08:10")
    after = state.evaluate()["strategies"]["closure"]
    assert after["ours"]["unserved"] == after["reference"]["unserved"] == []
