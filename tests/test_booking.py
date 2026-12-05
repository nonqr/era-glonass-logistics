"""Tests for critical booking module cases (per acceptance criteria)."""
from __future__ import annotations

import os
import tempfile

import pytest

# Ensure isolated DB for tests
_tmp = tempfile.mkdtemp(prefix="bas-test-")
os.environ["BAS_DB"] = os.path.join(_tmp, "test.db")

from app.booking import (  # noqa: E402
    init_db, attempt_booking, revision_is_fresh, record_revision,
    add_cabinet_event, get_cabinet_events, expire_stale_bookings,
    reset_db, payload_fingerprint,
)
from app.models import BookingAttempt, BookingOption, DeliveryRequest, RequestStatus, utc, iso  # noqa: E402
from datetime import timedelta  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_db():
    reset_db()
    yield
    reset_db()


@pytest.fixture
def req_a():
    return DeliveryRequest(
        id="REQ-A", supplier_id="SUP-1", mass_g=3000,
        pickup_site_id="P1", drop_site_id="D1",
        ready_at_utc="2026-12-05T08:00:00Z", requested_by_utc="2026-12-05T09:20:00Z",
        label="Груз A", created_at_utc="2026-12-05T07:40:00Z",
        status=RequestStatus.SUBMITTED)


@pytest.fixture
def opt_r1():
    return BookingOption(
        kind="schedule", slot_id="SL-RT-1", route_id="RT-1", craft_id="UAV-01",
        departure="2026-12-05T08:38:00Z", delivery_ready="2026-12-05T09:12:00Z",
        reserve_cost_rub=0, explain="test")


def _attempt(req, opt, key, revision="rev-x1", now=None, deadline=None):
    from app.models import iso
    now = now or utc("2026-12-05T08:05:00Z")
    return BookingAttempt(
        request_id=req.id, idempotency_key=key, option=opt,
        accepted_deadline_utc=deadline or opt.delivery_ready,
        pickup_deadline_utc="2026-12-05T08:30:00Z",
        revision_basis=revision,
        payload_fingerprint=payload_fingerprint(req))


def test_replay_same_key_same_payload(req_a, opt_r1):
    init_db()
    record_revision("rev-x1", "2026-12-05T08:05:00Z", "{}")
    a = _attempt(req_a, opt_r1, "key-1")
    b1, out1 = attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                               True, True, True, False, True, True,
                               utc("2026-12-05T08:05:00Z"))
    assert out1.ok and not out1.replay
    # replay
    b2, out2 = attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                               True, True, True, False, True, True,
                               utc("2026-12-05T08:06:00Z"))
    assert out2.ok and out2.replay
    assert b2.id == b1.id


def test_same_key_changed_payload_conflict(req_a, opt_r1):
    init_db()
    record_revision("rev-x1", "2026-12-05T08:05:00Z", "{}")
    a1 = _attempt(req_a, opt_r1, "key-2")
    b1, out1 = attempt_booking(a1, req_a, "2026-12-05T08:05:00Z",
                               True, True, True, False, True, True,
                               utc("2026-12-05T08:05:00Z"))
    assert out1.ok
    # same key, changed mass
    req_changed = req_a.model_copy(update={"mass_g": 2500})
    a2 = _attempt(req_changed, opt_r1, "key-2")
    b2, out2 = attempt_booking(a2, req_changed, "2026-12-05T08:05:00Z",
                               True, True, True, False, True, True,
                               utc("2026-12-05T08:06:00Z"))
    assert not out2.ok and out2.http_status == 409
    assert out2.conflict_kind == "payload_changed"


def test_stale_revision_409(req_a, opt_r1):
    init_db()
    record_revision("rev-old", "2026-12-05T07:00:00Z", "{}")
    a = _attempt(req_a, opt_r1, "key-3", revision="rev-old")
    now = utc("2026-12-05T08:10:00Z")   # 70 минут после расчёта > TTL 5 минут
    b, out = attempt_booking(a, req_a, "2026-12-05T08:10:00Z",
                             True, True, True, False, True, False,
                             now)
    assert not out.ok and out.http_status == 409
    assert out.conflict_kind == "stale_revision"


def test_deadline_violation_409(req_a, opt_r1):
    init_db()
    a = _attempt(req_a, opt_r1, "key-4", deadline="2026-12-05T09:00:00Z")
    # слот выдаёт 09:12, а дедлайн 09:00 → нарушение
    b, out = attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                             True, True, True, False, False, True,
                             utc("2026-12-05T08:05:00Z"))
    assert not out.ok and out.http_status == 409
    assert out.conflict_kind == "deadline"


def test_operator_status_block(req_a, opt_r1):
    init_db()
    a = _attempt(req_a, opt_r1, "key-5")
    b, out = attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                             False, True, True, False, True, True,
                             utc("2026-12-05T08:05:00Z"))
    assert not out.ok and out.http_status == 409
    assert out.conflict_kind == "operator_status"


def test_expired_booking_not_replayable(req_a, opt_r1):
    init_db()
    a = _attempt(req_a, opt_r1, "key-6")
    now = utc("2026-12-05T08:05:00Z")
    b1, out1 = attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                               True, True, True, False, True, True, now)
    assert out1.ok
    # фон: бронь истекла в 09:20; попытка повтора в 09:25
    late = utc("2026-12-05T09:25:00Z")
    n = expire_stale_bookings(late)
    assert n == 1
    b2, out2 = attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                               True, True, True, False, True, True, late)
    assert not out2.ok and out2.http_status == 409
    assert out2.conflict_kind == "expired"


def test_cabinet_events_written(req_a, opt_r1):
    init_db()
    a = _attempt(req_a, opt_r1, "key-7")
    attempt_booking(a, req_a, "2026-12-05T08:05:00Z",
                    True, True, True, False, True, True,
                    utc("2026-12-05T08:05:00Z"))
    evs = get_cabinet_events("REQ-A")
    assert any(e["kind"] == "booking_accepted" for e in evs)


@pytest.mark.parametrize("same_key", [False, True])
def test_simultaneous_last_capacity(req_a, opt_r1, same_key):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.booking import get_confirmed_bookings
    from app.fixture import SLOT_RES

    gate = Barrier(2)
    option = opt_r1.model_copy(update={"slot_id": SLOT_RES.id})
    def submit(i):
        rid = req_a.id if same_key else f"REQ-{i}"
        req = req_a.model_copy(update={"id": rid})
        attempt = _attempt(req, option, rid)
        now = utc("2026-12-05T08:05:00Z")
        gate.wait(timeout=5)
        return attempt_booking(attempt, req, iso(now), True, True, True, False, True, True, now)[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    rows = get_confirmed_bookings()
    assert len(rows) == 1 and rows[0]["mass_g"] == SLOT_RES.capacity_g == 3000
    assert len(get_cabinet_events(rows[0]["request_id"])) == 1
    if same_key:
        assert all(r.ok and r.booking_id == rows[0]["id"] for r in results)
        assert sum(r.replay for r in results) == 1
    else:
        assert sorted(r.http_status for r in results) == [200, 409]
        assert next(r for r in results if not r.ok).conflict_kind == "capacity"


def test_event_write_failure_rolls_back_booking(req_a, opt_r1):
    import sqlite3
    from app import booking

    with sqlite3.connect(booking.DB_PATH) as conn:
        conn.execute("CREATE TRIGGER fail_event BEFORE INSERT ON cabinet_events "
                     "BEGIN SELECT RAISE(ABORT, 'event failure'); END")
    try:
        now = utc("2026-12-05T08:05:00Z")
        with pytest.raises(sqlite3.IntegrityError, match="event failure"):
            attempt_booking(_attempt(req_a, opt_r1, "rollback"), req_a, iso(now),
                            True, True, True, False, True, True, now)
        assert booking.get_confirmed_bookings() == []
        assert get_cabinet_events(req_a.id) == []
    finally:
        with sqlite3.connect(booking.DB_PATH) as conn:
            conn.execute("DROP TRIGGER fail_event")
