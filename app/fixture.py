"""Scenario fixture: sites, sectors, crafts, routes, slots, requests, events.

Scenario clock: 2026-12-05, all times UTC ("время сценария"). Weights in grams.
The fixture is built so that every dependency in the case statement is checkable:
- two early line flights (08:38, 08:45) share one weather sector S1 and both deliver ≤ 09:20;
- an independent early reserve holds 3 kg, delivers 09:18, booking deadline 08:35;
- a late independent flight delivers 10:00 and also holds 3 kg;
- accepted request A (3 kg, until 09:20) exists at 08:00; supplier B requests 09:20 for 3 kg.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional

from app.models import (
    Booking,
    BookingOption,
    Craft,
    CraftRole,
    EventKind,
    EventSeverity,
    LatLng,
    OperatorEvent,
    OptionKind,
    Route,
    Sector,
    Site,
    Slot,
    SourceRef,
    WeatherForecast,
    utc,
)

D = "2026-12-05"

def T(hhmm: str) -> str:
    """Сценарное время → UTC ISO string."""
    return f"{D}T{hhmm}:00Z"

# --- Площадки (синтетическая география) ---------------------------------------
# Дистанции заданы под цифры кейса и пересчитаны в координаты:
#   P1→D1 = 21.0 км @ 45 км/ч = 28 мин полёта → вылеты 08:38/08:45 дают
#           выдачу 09:12/09:19 (обе ≤ 09:20, вторая впритык);
#   HUB→D1 = 30.25 км @ 55 км/ч = 33 мин полёта → резерв 08:39 выдаёт 09:18,
#           поздний рейс 09:21 выдаёт 10:00.
P1 = "P1"    # площадка поставщика (юг)
D1 = "D1"    # площадка выдачи (юг Москвы)
HUB = "HUB"  # узел запуска воздушного резерва (восток, вне S1)

KM_PER_DEG_LAT = 111.2

def _km_per_deg_lng(lat: float) -> float:
    import math as _m
    return 111.2 * _m.cos(_m.radians(lat))


def _place(lat0: float, lng0: float, bearing_deg: float, dist_km: float):
    """Точка на дистанции dist_km от (lat0, lng0) по азимуту (плоская аппроксимация)."""
    import math as _m
    dlat = dist_km * _m.cos(_m.radians(bearing_deg)) / KM_PER_DEG_LAT
    dlng = dist_km * _m.sin(_m.radians(bearing_deg)) / _km_per_deg_lng(lat0)
    return round(lat0 + dlat, 5), round(lng0 + dlng, 5)


D1_LAT, D1_LNG = 55.56, 37.61
P1_LAT, P1_LNG = _place(D1_LAT, D1_LNG, 180.0, 21.0)   # строго юг
HUB_LAT, HUB_LNG = _place(D1_LAT, D1_LNG, 80.0, 30.25)  # восток-северо-восток

SITES: List[Site] = [
    Site(id=P1, name="Площадка поставщика (южная)", kind="supplier",
         lat=P1_LAT, lng=P1_LNG, elevation_m=170, handling_min=8),
    Site(id=D1, name="Площадка выдачи (Юг Москвы)", kind="drop",
         lat=D1_LAT, lng=D1_LNG, elevation_m=180, handling_min=6),
    Site(id=HUB, name="Узел воздушного резерва (восточный)", kind="hub",
         lat=HUB_LAT, lng=HUB_LNG, elevation_m=165, handling_min=6),
]

# --- Общий погодный сектор S1: коридор P1→D1 проходит через него -------------
# Полигон покрывает коридор P1→D1 (55.37–55.56) и НЕ покрывает коридор HUB→D1
# (проходит по lat 55.56+ и lng 37.61–38.08, юго-восточнее верхней кромки).
S1 = "S1"
SECTORS: List[Sector] = [
    Sector(id=S1, name="Общий погодный сектор S1 (южный коридор)",
           polygon=[
               LatLng(lat=55.36, lng=37.50),
               LatLng(lat=55.36, lng=37.72),
               LatLng(lat=55.55, lng=37.72),
               LatLng(lat=55.55, lng=37.50),
           ],
           max_alt_m=300),
]

# --- Борта -------------------------------------------------------------------
CRAFTS: List[Craft] = [
    Craft(id="UAV-01", name="Борт UAV-01 (штатный)", role=CraftRole.LINE,
          home_site_id=P1, capacity_g=3000, turnaround_min=10, cruise_kmh=45.0),
    Craft(id="UAV-02", name="Борт UAV-02 (штатный)", role=CraftRole.LINE,
          home_site_id=P1, capacity_g=3000, turnaround_min=10, cruise_kmh=45.0),
    Craft(id="UAV-R1", name="Резерв UAV-R1 (ранний)", role=CraftRole.RESERVE,
          home_site_id=HUB, capacity_g=3000, turnaround_min=10, cruise_kmh=55.0),
    Craft(id="UAV-R2", name="Резерв UAV-R2 (поздний)", role=CraftRole.RESERVE,
          home_site_id=HUB, capacity_g=3000, turnaround_min=10, cruise_kmh=55.0),
    Craft(id="UAV-RX", name="Доп. окно UAV-RX (гипотеза)", role=CraftRole.RESERVE,
          home_site_id=HUB, capacity_g=3000, turnaround_min=10, cruise_kmh=55.0),
]

# --- Маршруты (одноплечевые, утверждённые) -----------------------------------
# window_end резервного маршрута = 08:35 (дедлайн фиксации брони из кейса).
# Фиксация допускается СТРОГО раньше: в 08:34:59 — да, в 08:35:00 — нет.

def _dist_km(a: LatLng, b: LatLng) -> float:
    r = 6371.0
    la1, la2 = math.radians(a.lat), math.radians(b.lat)
    dla = math.radians(b.lat - a.lat)
    dlo = math.radians(b.lng - a.lng)
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _mk_route(id: str, craft_id: str, role: CraftRole, start: str, end: str,
              waypoints: List[LatLng], window_start: str, window_end: str,
              sectors: List[str], name: str) -> Route:
    dist = sum(_dist_km(waypoints[i], waypoints[i + 1]) for i in range(len(waypoints) - 1))
    cruise = next(c.cruise_kmh for c in CRAFTS if c.id == craft_id)
    return Route(id=id, name=name, craft_id=craft_id, role=role,
                 leg_start=start, leg_end=end, waypoints=waypoints,
                 distance_km=round(dist, 2),
                 duration_min=round(dist / cruise * 60.0, 1),
                 sectors=sectors, window_start=window_start, window_end=window_end)


# Коридор P1→D1 через сектор S1 (прямой, ровно 21.0 км)
WP_P1_D1 = [LatLng(lat=P1_LAT, lng=P1_LNG), LatLng(lat=D1_LAT, lng=D1_LNG)]
# Коридор HUB→D1 — геометрически вне сектора S1 (восточнее её границы lng=37.80),
# прямой, ровно 30.25 км
WP_HUB_D1 = [LatLng(lat=HUB_LAT, lng=HUB_LNG), LatLng(lat=D1_LAT, lng=D1_LNG)]

ROUTES: List[Route] = [
    _mk_route("RT-1", "UAV-01", CraftRole.LINE, P1, D1, WP_P1_D1,
              "08:30", "08:50", [S1], "Штатный рейс 1: P1→D1 (вылет 08:38)"),
    _mk_route("RT-2", "UAV-02", CraftRole.LINE, P1, D1, WP_P1_D1,
              "08:30", "08:50", [S1], "Штатный рейс 2: P1→D1 (вылет 08:45)"),
    _mk_route("RT-R1", "UAV-R1", CraftRole.RESERVE, HUB, D1, WP_HUB_D1,
              "08:20", "08:35", [], "Независимый ранний резерв (бронь строго до 08:35)"),
    _mk_route("RT-R2", "UAV-R2", CraftRole.RESERVE, HUB, D1, WP_HUB_D1,
              "09:00", "09:30", [], "Поздний независимый рейс (выдача 10:00)"),
]

# Допустимый дополнительный слот для функции «Что даст дополнительное окно?»
# Вылет подобран так, чтобы выдача была между 09:19 и 10:00 (~09:4x).
EXTRA_WINDOW_ROUTE = _mk_route("RT-RX", "UAV-RX", CraftRole.RESERVE, HUB, D1, WP_HUB_D1,
                               "08:50", "09:05", [], "Доп. воздушное окно (по запросу диспетчера)")

# --- Слоты -------------------------------------------------------------------

def _mk_slot(route: Route, dep: str, extra_id_suffix: str = "") -> Slot:
    from datetime import timedelta
    dep_dt = utc(dep)
    craft = next(c for c in CRAFTS if c.id == route.craft_id)
    arr_dt = dep_dt + timedelta(minutes=route.duration_min)
    site_end = next(s for s in SITES if s.id == route.leg_end)
    ready_dt = arr_dt + timedelta(minutes=site_end.handling_min)
    sid = f"SL-{route.id}{extra_id_suffix}"
    return Slot(id=sid, route_id=route.id, craft_id=route.craft_id,
                departure=dep, arrival=arr_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                delivery_ready=ready_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                capacity_g=craft.capacity_g, role=route.role, sectors=list(route.sectors))


# Конкретные вылеты сценария (времена выдачи вычисляются из расстояний)
SLOT_R1 = _mk_slot(ROUTES[0], T("08:38"))     # штатный рейс 1 → выдача 09:12
SLOT_R2 = _mk_slot(ROUTES[1], T("08:45"))     # штатный рейс 2 → выдача 09:19 (впритык к 09:20)
SLOT_RES = _mk_slot(ROUTES[2], T("08:39"))    # ранний резерв → выдача 09:18, бронь строго до 08:35
SLOT_LATE = _mk_slot(ROUTES[3], T("09:21"))   # поздний резерв → выдача 10:00
SLOT_EXTRA = _mk_slot(EXTRA_WINDOW_ROUTE, T("08:58"))  # доп. окно → выдача ~09:37

ALL_SLOTS: List[Slot] = [SLOT_R1, SLOT_R2, SLOT_RES, SLOT_LATE]
ALL_SLOTS_WITH_EXTRA: List[Slot] = ALL_SLOTS + [SLOT_EXTRA]

RESERVE_BOOKING_DEADLINE = T("08:35")   # дедлайн фиксации брони раннего резерва
RESERVE_PICKUP_FIX = T("08:34")         # фиксация строго раньше 08:35

# --- Источники данных (происхождение каждого набора) -------------------------
SOURCES: List[SourceRef] = [
    SourceRef(id="src-metar", kind="metar", title="METAR-наблюдения (aviationweather.gov)",
              origin="https://aviationweather.gov/api/data/metar — открытые данные, реальная география и время",
              coverage_note="станции UUWW/UUDD/UUEE, снимок 2026-12-04 21:00Z, зафиксирован локально"),
    SourceRef(id="src-kp", kind="noaa", title="Планетарный индекс Kp (NOAA SWPC)",
              origin="https://services.swpc.noaa.gov/json/planetary_k_index_1m.json — открытые данные, зафиксирован локально",
              coverage_note="снимок 2026-12-04 15:13–21:10Z"),
    SourceRef(id="src-elev", kind="elevation", title="Профиль рельефа по коридорам (SRTM 30m)",
              origin="https://api.opentopodata.org/v1/srtm30m — открытые данные, зафиксирован локально"),
    SourceRef(id="src-fx", kind="synthetic", title="Сценарий чемпиона: площадки, борта, рейсы",
              origin="СИНТЕТИЧЕСКИЕ данные кейса Т1 (география имитирует московский узел)"),
    SourceRef(id="src-op", kind="operator_sim", title="Операторские статусы и подтверждения эксплуатанта",
              origin="СИМУЛЯЦИЯ: имитация подтверждений эксплуатанта БАС в демо"),
    SourceRef(id="src-wf", kind="synthetic", title="Прогноз погоды по секторам",
              origin="СИНТЕТИЧЕСКИЙ прогноз (имитация поставщика метеоданных)"),
]

# --- Заявки ------------------------------------------------------------------
# A принята в 08:00 на SLOT_R1 (выдача до 09:20); B запрашивает 09:20 для 3 кг.

REQ_A_ID = "REQ-A"
REQ_B_ID = "REQ-B"

def initial_requests() -> List[Dict]:
    return [
        {"id": REQ_A_ID, "supplier_id": "SUP-1", "mass_g": 3000,
         "pickup_site_id": P1, "drop_site_id": D1,
         "ready_at_utc": T("08:00"), "requested_by_utc": T("09:20"),
         "label": "Груз A (медизделия, 3 кг)", "created_at_utc": T("07:40")},
        {"id": REQ_B_ID, "supplier_id": "SUP-2", "mass_g": 3000,
         "pickup_site_id": P1, "drop_site_id": D1,
         "ready_at_utc": T("08:10"), "requested_by_utc": T("09:20"),
         "label": "Груз B (запчасти, 3 кг)", "created_at_utc": T("08:00")},
    ]


def initial_booking_a() -> Booking:
    """Принятая заявка A: бронь слота штатного рейса 1, зафиксирована в 08:00."""
    opt = BookingOption(
        kind=OptionKind.SCHEDULE, slot_id=SLOT_R1.id, route_id=SLOT_R1.route_id,
        craft_id=SLOT_R1.craft_id, departure=SLOT_R1.departure,
        delivery_ready=SLOT_R1.delivery_ready, reserve_cost_rub=0,
        explain="Штатный рейс 08:38, выдача до 09:20")
    return Booking(
        id="BK-A-1", request_id=REQ_A_ID, idempotency_key="demo-key-A-1",
        option=opt, accepted_deadline_utc=T("09:20"),
        pickup_deadline_utc=T("08:30"), revision_basis="rev-initial",
        created_at_utc=T("08:00"), expires_at_utc=T("09:20"))


# --- События / прогнозы (ветки сценария) -------------------------------------

def events_closure_available(available_at: str) -> List[OperatorEvent]:
    """Ветка: подтверждённое закрытие S1, известное диспетчеру с available_at.
    08:02 — прогноз (риск, требует сверки); available_at — подтверждение."""
    evs = [
        OperatorEvent(id="EV-FX-1", kind=EventKind.WEATHER_SECTOR_CLOSURE_PREDICTED,
                      severity=EventSeverity.WARNING, at_utc=T("08:01"),
                      available_at_utc=T("08:02"), subject=S1,
                      message="Прогноз: ухудшение в S1 (туман, видимость ~2 км по METAR UUDD) — риск закрытия сектора. Требуется сверка с эксплуатантом.",
                      simulated=True),
        OperatorEvent(id="EV-OP-1", kind=EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED,
                      severity=EventSeverity.CRITICAL, at_utc=available_at,
                      available_at_utc=available_at, subject=S1,
                      message="Эксплуатант подтвердил закрытие общего сектора S1 (имитация операторского статуса).",
                      simulated=True),
    ]
    return evs


def events_monitoring_restored(available_at: str) -> List[OperatorEvent]:
    """Проверка: восстановление потока мониторинга не закрывает инцидент."""
    return [
        OperatorEvent(id="EV-MON-1", kind=EventKind.MONITORING_LOSS,
                      severity=EventSeverity.WARNING, at_utc=T("08:20"),
                      available_at_utc=T("08:21"), subject="UAV-01",
                      last_valid_at_utc=T("08:19"),
                      message="Потеря телеметрии мониторинга UAV-01 (последнее достоверное время 08:19).",
                      simulated=True),
        OperatorEvent(id="EV-MON-2", kind=EventKind.MONITORING_RESTORED,
                      severity=EventSeverity.INFO, at_utc=T("08:30"),
                      available_at_utc=T("08:31"), subject="UAV-01",
                      message="Поток мониторинга UAV-01 восстановлен. Инцидент остаётся открытым до решения эксплуатанта.",
                      simulated=True),
    ]


def events_all_windows_closed(available_at: str) -> List[OperatorEvent]:
    """Ветка «все окна закрыты»: закрытие S1 + резервы недоступны."""
    evs = events_closure_available(available_at)
    evs.append(OperatorEvent(id="EV-OP-2", kind=EventKind.OPERATOR_STATUS,
                             severity=EventSeverity.CRITICAL, at_utc=available_at,
                             available_at_utc=available_at, subject="UAV-R1",
                             message="Эксплуатант: резервный борт UAV-R1 отозван на другую задачу (имитация). Ранний резерв недоступен.",
                             simulated=True))
    evs.append(OperatorEvent(id="EV-OP-3", kind=EventKind.OPERATOR_STATUS,
                             severity=EventSeverity.CRITICAL, at_utc=available_at,
                             available_at_utc=available_at, subject="UAV-R2",
                             message="Эксплуатант: поздний резерв UAV-R2 отозван (имитация). Все окна закрыты.",
                             simulated=True))
    return evs


FORECASTS: List[WeatherForecast] = [
    WeatherForecast(id="WF-1", source_id="src-wf", sector_id=S1,
                    issued_at_utc=T("07:55"), available_at_utc=T("08:02"),
                    valid_from_utc=T("08:30"), valid_to_utc=T("10:30"),
                    risk_level=2, requires_confirmation=True,
                    wind_vector={"deg": 240.0, "ms": 6.0},
                    note="Туман в коридоре, видимость падает до 2 км (согласуется с METAR UUDD 2026-12-04 21:00Z: 3400 BR OVC008)"),
    WeatherForecast(id="WF-2", source_id="src-wf", sector_id=S1,
                    issued_at_utc=T("08:00"), available_at_utc=T("08:10"),
                    valid_from_utc=T("08:30"), valid_to_utc=T("10:30"),
                    risk_level=3, requires_confirmation=False,
                    wind_vector={"deg": 240.0, "ms": 7.0},
                    superseded_at_utc=T("08:01"),  # с 08:02 актуально наблюдение/операторское событие, прогноз заменён
                    note="Подтверждённое закрытие: полёты через S1 исключены"),
]


def sector_crafts_map() -> Dict[str, List[str]]:
    """Какие борта зависят от сектора (для объяснений)."""
    m: Dict[str, List[str]] = {}
    for r in ROUTES:
        for s in r.sectors:
            m.setdefault(s, [])
            if r.craft_id not in m[s]:
                m[s].append(r.craft_id)
    return m
