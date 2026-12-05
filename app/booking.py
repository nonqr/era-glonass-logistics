"""Booking module: transactional slot fixation via SQLite BEGIN IMMEDIATE.

Checks inside one immediate transaction: idempotency key, revision freshness,
deadline, operator status, capacity, resource conflicts. Then stores the
booking, the accepted deadline and a cabinet event. Stale computation -> 409
with reason. Replay of a successful request -> same result. Same key with a
changed payload -> payload_changed conflict. Expired booking stops being valid
even before background cleanup.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from app.models import Booking, BookingAttempt, BookingOption, utc, iso

DB_PATH = os.environ.get("BAS_DB", "data/demo.db")
REV_TTL_SECONDS = 300  # ревизия считается актуальной 5 минут после расчёта


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_fingerprint TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    craft_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    departure TEXT NOT NULL,
    delivery_ready TEXT NOT NULL,
    accepted_deadline_utc TEXT NOT NULL,
    pickup_deadline_utc TEXT NOT NULL,
    reserve_cost_rub INTEGER NOT NULL DEFAULT 0,
    revision_basis TEXT NOT NULL,
    revision_computed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    explain TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cabinet_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_utc TEXT NOT NULL,
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS revisions (
    revision TEXT PRIMARY KEY,
    computed_at_utc TEXT NOT NULL,
    snapshot_json TEXT NOT NULL
);
"""


def init_db() -> None:
    with _conn() as c:
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        if "mass_g" not in {row["name"] for row in c.execute("PRAGMA table_info(bookings)")}:
            c.execute("ALTER TABLE bookings ADD COLUMN mass_g INTEGER CHECK(mass_g > 0)")


def record_revision(revision: str, computed_at_utc: str, snapshot_json: str) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO revisions VALUES (?,?,?)",
                  (revision, computed_at_utc, snapshot_json))


def revision_is_fresh(revision: str, now: datetime) -> Tuple[bool, Optional[str]]:
    row = None
    with _conn() as c:
        row = c.execute("SELECT computed_at_utc FROM revisions WHERE revision=?",
                        (revision,)).fetchone()
    if row is None:
        return False, f"ревизия {revision} неизвестна (сначала выполните расчёт)"
    computed = utc(row["computed_at_utc"])
    if (now - computed) > timedelta(seconds=REV_TTL_SECONDS):
        return False, f"ревизия {revision} устарела (рассчитана {row['computed_at_utc']})"
    return True, None


def get_booking_by_key(idempotency_key: str) -> Optional[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM bookings WHERE idempotency_key=?",
                         (idempotency_key,)).fetchone()


def get_bookings_for_request(request_id: str) -> List[sqlite3.Row]:
    with _conn() as c:
        return c.execute(
            "SELECT * FROM bookings WHERE request_id=? ORDER BY created_at_utc",
            (request_id,)).fetchall()


def get_confirmed_bookings() -> List[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM bookings WHERE status='confirmed'").fetchall()


def payload_fingerprint(request) -> str:
    import hashlib
    d = request.model_dump() if hasattr(request, "model_dump") else dict(request)
    d.pop("history", None)
    d.pop("status", None)
    raw = json.dumps(d, sort_keys=True, ensure_ascii=False).encode()
    return "fp-" + hashlib.sha256(raw).hexdigest()[:12]


def add_cabinet_event(request_id: str, kind: str, message: str, at_utc: str,
                      payload: Optional[dict] = None) -> None:
    with _conn() as c:
        c.execute("INSERT INTO cabinet_events (at_utc, request_id, kind, message, payload) "
                  "VALUES (?,?,?,?,?)",
                  (at_utc, request_id, kind, message, json.dumps(payload or {}, ensure_ascii=False)))


def get_cabinet_events(request_id: str) -> List[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM cabinet_events WHERE request_id=? ORDER BY id",
                         (request_id,)).fetchall()
    return [dict(r) for r in rows]


def expire_stale_bookings(now: datetime) -> int:
    """Фоновая очистка. Но: просроченная бронь перестаёт действовать даже до неё —
    поэтому планировщик проверяет expires_at_utc независимо."""
    with _conn() as c:
        cur = c.execute("UPDATE bookings SET status='expired' "
                        "WHERE status='confirmed' AND expires_at_utc <= ?",
                        (iso(now),))
        return cur.rowcount


def attempt_booking(attempt: BookingAttempt, request, snapshot_now_utc: str,
                    slot_status_available: bool, operator_ok: bool,
                    capacity_ok: bool, resource_conflict: bool,
                    request_dl_ok: bool, revision_ok: bool,
                    now: datetime):
    """Зафиксировать бронь. Все проверки — внутри BEGIN IMMEDIATE транзакции.
    Возвращает (Booking | None, BookOutcome)."""
    from app.models import BookOutcome

    from app.fixture import ALL_SLOTS_WITH_EXTRA
    import uuid

    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT * FROM bookings WHERE idempotency_key=?",
                                (attempt.idempotency_key,)).fetchone()
        if existing is not None:
            prior = _row_to_booking(existing)
            if (existing["payload_fingerprint"] != payload_fingerprint(request)
                    or prior.option != attempt.option
                    or prior.accepted_deadline_utc != attempt.accepted_deadline_utc
                    or prior.pickup_deadline_utc != attempt.pickup_deadline_utc):
                return None, BookOutcome(ok=False, http_status=409, conflict_kind="payload_changed",
                                         reason="нагрузка повторного запроса изменилась")
            if prior.status != "confirmed" or utc(prior.expires_at_utc) <= now:
                return None, BookOutcome(ok=False, http_status=409, conflict_kind="expired",
                                         reason="бронь истекла")
            return prior, BookOutcome(ok=True, http_status=200, booking_id=prior.id, replay=True)

        slot = next((s for s in ALL_SLOTS_WITH_EXTRA if s.id == attempt.option.slot_id), None)
        if slot:
            used = conn.execute(
                "SELECT COALESCE(SUM(COALESCE(mass_g, ?)), 0) FROM bookings "
                "WHERE slot_id=? AND status='confirmed' AND expires_at_utc > ?",
                (slot.capacity_g, slot.id, iso(now))).fetchone()[0]
            capacity_ok = capacity_ok and 0 < request.mass_g <= slot.capacity_g - used
        else:
            capacity_ok = False
        outcome_checks = []
        if not slot_status_available:
            outcome_checks.append(("operator_status", "слот недоступен по состоянию секторов/бортов на момент оценки"))
        if not operator_ok:
            outcome_checks.append(("operator_status", "операторский статус эксплуатанта запрещает фиксацию"))
        if not request_dl_ok:
            outcome_checks.append(("deadline", "дедлайн заявки не соблюдается выбранным слотом"))
        if not capacity_ok:
            outcome_checks.append(("capacity", "вместимость слота исчерпана (учтены другие брони)"))
        if not revision_ok:
            outcome_checks.append(("stale_revision", "устаревшая ревизия расчёта"))
        if resource_conflict:
            outcome_checks.append(("operator_conflict", "ресурсный конфликт борта (пересечение окна с оборотом)"))

        if outcome_checks:
            kind, reason = outcome_checks[0]
            return None, BookOutcome(ok=False, http_status=409, reason=reason, conflict_kind=kind)

        booking_id = f"BK-{uuid.uuid4().hex}"
        conn.execute(
            "INSERT INTO bookings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (booking_id, attempt.request_id, attempt.idempotency_key,
             attempt.payload_fingerprint, attempt.option.slot_id, attempt.option.route_id,
             attempt.option.craft_id, attempt.option.kind.value, attempt.option.departure,
             attempt.option.delivery_ready, attempt.accepted_deadline_utc,
             attempt.pickup_deadline_utc, attempt.option.reserve_cost_rub,
             attempt.revision_basis, iso(now), "confirmed", iso(now),
             attempt.accepted_deadline_utc, attempt.option.explain, request.mass_g))
        conn.execute("INSERT INTO cabinet_events (at_utc, request_id, kind, message, payload) "
                     "VALUES (?,?,?,?,?)",
                     (iso(now), attempt.request_id, "booking_accepted",
                      f"Срок зафиксирован: выдача до {attempt.accepted_deadline_utc} "
                      f"(слот {attempt.option.slot_id}, вылет {attempt.option.departure[11:16]}Z)",
                      json.dumps({"booking_id": booking_id,
                                  "accepted": attempt.accepted_deadline_utc}, ensure_ascii=False)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    b = _get_booking(booking_id=booking_id)
    return b, BookOutcome(ok=True, http_status=200, booking_id=booking_id, replay=False)


def _row_to_booking(r: sqlite3.Row) -> Booking:
    return Booking(
        id=r["id"], request_id=r["request_id"], idempotency_key=r["idempotency_key"],
        option=BookingOption(
            kind=r["kind"], slot_id=r["slot_id"], route_id=r["route_id"],
            craft_id=r["craft_id"], departure=r["departure"],
            delivery_ready=r["delivery_ready"], reserve_cost_rub=r["reserve_cost_rub"],
            explain=r["explain"]),
        accepted_deadline_utc=r["accepted_deadline_utc"],
        pickup_deadline_utc=r["pickup_deadline_utc"],
        revision_basis=r["revision_basis"], status=r["status"],
        created_at_utc=r["created_at_utc"], expires_at_utc=r["expires_at_utc"])


def _get_booking(booking_id: Optional[str] = None,
                 idempotency_key: Optional[str] = None) -> Booking:
    with _conn() as c:
        if booking_id:
            row = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
        else:
            row = c.execute("SELECT * FROM bookings WHERE idempotency_key=?",
                            (idempotency_key,)).fetchone()
    return _row_to_booking(row)


def reset_db() -> None:
    """Демо-сброс: удаляет все брони и события кабинета."""
    init_db()
    with _conn() as c:
        c.execute("DELETE FROM bookings")
        c.execute("DELETE FROM cabinet_events")
