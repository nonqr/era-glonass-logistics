"""Domain models and typed contracts for the ERA-GLONASS T1 drone logistics MVP.

Conventions:
- All times are UTC ISO-8601 strings ("2026-12-05T08:00:00Z").
- Weights are integers in grams.
- Every computation result references a planning_revision, evaluated_at, rules_version and scenario.
- At evaluation time T, only events/predictions with available_at <= T are visible (information model).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

SCENARIO = "mai-case-t1"
RULES_VERSION = "rules-1.2.0"
SOLVER_VERSION = "solver-1.2.0"


# ---------------------------------------------------------------------------
# Enums / small types
# ---------------------------------------------------------------------------


class EventKind(str, Enum):
    WEATHER_SECTOR_CLOSURE_PREDICTED = "weather_sector_closure_predicted"
    WEATHER_SECTOR_CLOSURE_CONFIRMED = "weather_sector_closure_confirmed"
    OPERATOR_STATUS = "operator_status"
    C2_LOSS = "c2_loss"
    NAV_QUALITY_DEGRADED = "nav_quality_degraded"
    MONITORING_LOSS = "monitoring_loss"
    MONITORING_RESTORED = "monitoring_restored"
    INCIDENT_CLEARED = "incident_cleared"


class EventSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class RequestStatus(str, Enum):
    SUBMITTED = "submitted"          # поставщик создал заявку
    PROPOSED = "proposed"            # планировщик предложил срок
    ACCEPTED = "accepted"            # срок зафиксирован (бронь)
    AT_RISK = "at_risk"              # принято, но под риском
    RESCHEDULED = "rescheduled"      # перенос предложен/записан после события
    CONFLICT = "conflict"            # нет выполнимого варианта
    CANCELLED = "cancelled"


class OptionKind(str, Enum):
    SCHEDULE = "schedule"            # штатное расписание
    RESERVE = "reserve"              # независимый воздушный резерв


class CraftRole(str, Enum):
    LINE = "line"                    # зависимые (основные) рейсы
    RESERVE = "reserve"              # независимый резерв


# ---------------------------------------------------------------------------
# Base / shared
# ---------------------------------------------------------------------------


class Named(BaseModel):
    id: str
    name: str


class LatLng(BaseModel):
    lat: float
    lng: float


# ---------------------------------------------------------------------------
# Scenario static data
# ---------------------------------------------------------------------------


class Site(Named):
    kind: str = "site"                # supplier | drop | hub
    lat: float
    lng: float
    elevation_m: int = 140
    handling_min: int = 5             # выдача после посадки
    notes: Optional[str] = None


class Sector(Named):
    kind: str = "sector"
    polygon: List[LatLng]             # общий погодный сектор (один в MVP)
    max_alt_m: int = 300


class Craft(Named):
    kind: str = "craft"
    role: CraftRole
    home_site_id: str                 # доступность борта в точке отправления
    capacity_g: int                   # целые граммы
    turnaround_min: int = 10          # занятость борта с оборотом
    cruise_kmh: float = 40.0


class Route(Named):
    """Одноплечевой утверждённый рейс: последовательность участков от точки старта."""
    kind: str = "route"
    craft_id: str
    role: CraftRole
    leg_start: str                    # стартовая площадка (site id)
    leg_end: str                      # конечная площадка
    waypoints: List[LatLng] = Field(default_factory=list)
    distance_km: float = 0.0          # заполнится из waypoints
    duration_min: float = 0.0
    sectors: List[str] = Field(default_factory=list)   # пересекаемые секторы
    window_start: str                  # UTC-часы сценария, "HH:MM"
    window_end: str                    # "HH:MM" — до какого времени вылет допустим


class Slot(BaseModel):
    """Конкретное окно рейса в сценарном времени (UTC, минутная дискретизация)."""
    id: str
    route_id: str
    craft_id: str
    departure: str                    # "2026-12-05T08:38:00Z"
    arrival: str
    delivery_ready: str               # arrival + handling
    capacity_g: int
    role: CraftRole
    sectors: List[str]


# ---------------------------------------------------------------------------
# Sources / information model
# ---------------------------------------------------------------------------


class SourceRef(BaseModel):
    """Происхождение данных — обязательный атрибут слоя карты и расчёта."""
    id: str
    kind: str                          # metar | synthetic | operator_sim | noaa | elevation
    title: str
    origin: str                        # откуда данные (URL/описание/«симуляция»)
    coverage_note: Optional[str] = None


class WeatherObservation(BaseModel):
    """Реальное открытое метеонаблюдение с его реальной географией и временем."""
    id: str
    source_id: str                     # ref to SourceRef
    station: str                       # "UUWW"
    station_name: str
    lat: float
    lng: float
    obs_time_utc: str
    received_at_utc: str
    raw: str                           # исходный METAR
    wind_dir_deg: Optional[int] = None
    wind_speed_ms: Optional[float] = None
    visibility_m: Optional[int] = None
    clouds_base_m: Optional[int] = None
    wxString: Optional[str] = None     # pylint: disable=invalid-name
    quality: str = "good"              # good | degraded
    gaps: Optional[str] = None         # описание пропусков


class WeatherForecast(BaseModel):
    """Синтетический прогноз (имитация поставщика погодных данных)."""
    id: str
    source_id: str
    sector_id: str
    issued_at_utc: str
    available_at_utc: str              # когда диспетчер реально видит
    valid_from_utc: str
    valid_to_utc: str
    superseded_at_utc: Optional[str] = None  # когда прогноз перестал быть основанием задолго до valid_to
    risk_level: int = 0                # 0..3 (0 — нет, 3 — подтверждённое закрытие)
    requires_confirmation: bool = False
    wind_vector: Optional[Dict[str, float]] = None  # {"deg":..., "ms":...}
    note: str = ""


class OperatorEvent(BaseModel):
    """Операторское событие (имитация статусов эксплуатанта)."""
    id: str
    kind: EventKind
    severity: EventSeverity
    at_utc: str                        # время события
    available_at_utc: str              # когда стало известно
    subject: str                       # sector_id / craft_id
    last_valid_at_utc: Optional[str] = None   # последнее достоверное время (для инцидентов в полёте)
    message: str
    simulated: bool = True             # маркировка симуляции


class IncidentState(BaseModel):
    """Агрегированное состояние: инцидент/прогноз/подтверждение."""
    open_incident: bool = False
    incident_kind: Optional[EventKind] = None
    confirmed_closure: bool = False
    predicted_closure: bool = False
    last_valid_at_utc: Optional[str] = None
    monitoring_restored_but_incident_open: bool = False
    unknown_craft_state: bool = False


# ---------------------------------------------------------------------------
# Requests / booking
# ---------------------------------------------------------------------------


class DeliveryRequest(BaseModel):
    """Заявка поставщика: масса, площадки, готовность, желаемый срок."""
    id: str
    supplier_id: str
    mass_g: int                        # целые граммы
    pickup_site_id: str
    drop_site_id: str
    ready_at_utc: str                  # груз готов к передаче
    requested_by_utc: str              # желаемый срок выдачи (дедлайн)
    label: str = ""
    created_at_utc: str
    status: RequestStatus = RequestStatus.SUBMITTED
    history: List[Dict[str, Any]] = Field(default_factory=list)


class BookingOption(BaseModel):
    """Конкретный вариант исполнения заявки."""
    kind: OptionKind
    slot_id: str
    route_id: str
    craft_id: str
    departure: str
    delivery_ready: str
    reserve_cost_rub: int = 0          # стоимость резерва (условная, для сравнения)
    explain: str = ""


class Proposal(BaseModel):
    request_id: str
    requested_by_utc: str              # исходный запрос поставщика
    proposed_by_utc: str               # предложенный срок
    feasible: bool
    option: Optional[BookingOption] = None
    conflict_reason: Optional[str] = None
    affected_request_ids: List[str] = Field(default_factory=list)


class Booking(BaseModel):
    id: str
    request_id: str
    idempotency_key: str
    option: BookingOption
    accepted_deadline_utc: str         # принятый срок
    pickup_deadline_utc: str           # до какого времени бронируется слот (08:35)
    revision_basis: str                # planning_revision, на основе которого брали
    status: str = "confirmed"          # confirmed | expired
    created_at_utc: str
    expires_at_utc: str


class BookingAttempt(BaseModel):
    """Вход транзакции фиксации."""
    request_id: str
    idempotency_key: str
    option: BookingOption
    accepted_deadline_utc: str
    pickup_deadline_utc: str
    revision_basis: str
    payload_fingerprint: str           # масса+площадки+дедлайн запроса


# ---------------------------------------------------------------------------
# Planning snapshot / result
# ---------------------------------------------------------------------------


class Snapshot(BaseModel):
    """Снимок входов планировщика на момент T."""
    snapshot_id: str
    scenario: str = SCENARIO
    now_utc: str                       # «часы сценария», подставляемые для воспроизведения
    revision: str = ""                 # planning_revision (hash от содержимого; вычисляется)
    rules_version: str = RULES_VERSION
    solver_version: str = SOLVER_VERSION
    sites: List[Site]
    sectors: List[Sector]
    crafts: List[Craft]
    routes: List[Route]
    slots: List[Slot]
    requests: List[DeliveryRequest]
    bookings: List[Booking]
    visible_events: List[OperatorEvent]      # available_at <= now
    visible_forecasts: List[WeatherForecast]
    observations: List[WeatherObservation] = Field(default_factory=list)
    elevation_profiles: Dict[str, list] = Field(default_factory=dict)
    sources: List[SourceRef] = Field(default_factory=list)
    sector_states: Dict[str, IncidentState] = Field(default_factory=dict)


class PlanResult(BaseModel):
    """Результат одной ветки планирования."""
    branch: str                        # "baseline" | "closure"
    revision: str
    evaluated_at_utc: str
    rules_version: str
    solver_version: str
    proposals: List[Proposal]
    conflict: bool = False             # есть неразрешимые конфликты
    notes: List[str] = Field(default_factory=list)
    weather_basis: List[dict] = Field(default_factory=list)   # основание риска по секторам
    reconciled: List[str] = Field(default_factory=list)       # слоты, принятые после сверки


class BranchPair(BaseModel):
    """Две ветки на одном снимке."""
    snapshot_id: str
    revision: str
    evaluated_at_utc: str
    baseline: PlanResult
    closure: PlanResult


class BookOutcome(BaseModel):
    ok: bool
    http_status: int = 200
    booking_id: Optional[str] = None
    reason: Optional[str] = None
    replay: bool = False               # повтор успешного запроса
    conflict_kind: Optional[str] = None  # stale_revision | deadline | capacity | operator_status | payload_changed | operator_conflict


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def utc(s: str) -> datetime:
    """Parse ISO-8601 UTC string ("2026-12-05T08:38:00Z" / with offset)."""
    t = s.replace("Z", "+00:00")
    d = datetime.fromisoformat(t)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hhmm(d: datetime) -> str:
    return d.strftime("%H:%M")


def revision_hash(snapshot: "Snapshot") -> str:
    """planning_revision — детерминированный хэш содержимого снимка."""
    payload = {
        "requests": [r.model_dump() for r in sorted(snapshot.requests, key=lambda r: r.id)],
        "bookings": [b.model_dump() for b in sorted(snapshot.bookings, key=lambda b: b.id)],
        "slots": [s.id for s in snapshot.slots],
        "visible_events": [e.id for e in sorted(snapshot.visible_events, key=lambda e: e.id)],
        "visible_forecasts": [f.id for f in sorted(snapshot.visible_forecasts, key=lambda f: f.id)],
        "now_utc": snapshot.now_utc,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    return "rev-" + hashlib.sha256(raw).hexdigest()[:12]


def visible_at(items: List[Any], now: datetime, attr: str = "available_at_utc") -> List[Any]:
    """Информационная модель: в расчёт на момент T допускаются только
    события/прогнозы с available_at <= T."""
    return [x for x in items if utc(getattr(x, attr)) <= now]
