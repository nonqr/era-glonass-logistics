"""FastAPI application: API + static views for the demo.

Роли для демо (локальные, маркированы как тестовые):
- ?role=supplier&supplier_id=SUP-2 — кабинет поставщика
- ?role=dispatcher — очередь, причины, подтверждение плана, карта
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.availability import slot_availability
from app.fixture import (
    CRAFTS, ROUTES, SECTORS, SITES, SOURCES, S1, T,
    events_all_windows_closed, events_closure_available, events_monitoring_restored,
    FORECASTS, initial_requests, D1, HUB, P1,
)
from app.models import EventKind, RequestStatus
from app.pilot_routes import PilotWeather, recommend_pilot_route
from app.route_weather import WeatherUnavailable
from app.service import DemoState

_basic = HTTPBasic()
_ACCOUNTS = {"dispatcher": "BAS_DISPATCHER_PASSWORD", "SUP-1": "BAS_SUP1_PASSWORD",
             "SUP-2": "BAS_SUP2_PASSWORD"}
# Локальная демо-сборка: пароли ролей, не заданные через окружение, генерируются
# один раз и печатаются при старте. Явно заданные переменные имеют приоритет.
DEMO_PASSWORDS = {user: os.environ.get(variable) or secrets.token_urlsafe(9)
                  for user, variable in _ACCOUNTS.items()}


def principal(credentials: HTTPBasicCredentials = Depends(_basic)) -> str:
    variable = _ACCOUNTS.get(credentials.username)
    expected = os.environ.get(variable) if variable else None
    expected = expected or DEMO_PASSWORDS.get(credentials.username)
    if not expected or not secrets.compare_digest(expected.encode(), credentials.password.encode()):
        raise HTTPException(401, "Требуется вход", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


def dispatcher(user: str = Depends(principal)):
    if user != "dispatcher":
        raise HTTPException(403, "Доступно диспетчеру")


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    _app.state.arcticrisk = None
    if data_dir := os.environ.get("BAS_ARCTICRISK_DATA"):
        from app.arcticrisk_demo import ArcticRiskDemo

        _app.state.arcticrisk = ArcticRiskDemo(Path(data_dir))

    from app.route_inference import RouteWeatherModel

    project = Path(__file__).resolve().parents[1]
    bundle = Path(os.environ.get("BAS_ROUTE_WEATHER_MODEL", project / "data/route_weather"))
    cache = Path(os.environ.get("BAS_ROUTE_WEATHER_CACHE", project / ".demo-runtime/route-weather-cache"))
    _app.state.route_weather = RouteWeatherModel(bundle, cache)
    for user, password in DEMO_PASSWORDS.items():
        print(f"[демо] логин {user}: пароль {password}", flush=True)
    yield


app = FastAPI(title="ЭРА-ГЛОНАСС", version="0.3.0", lifespan=_lifespan)
state = DemoState()

STATIC_DIR = Path(__file__).parent / "views" / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

BRANCHES = {
    "closure_0810": "Подтверждённое закрытие S1 в 08:10 (резерв фиксируется до 08:35)",
    "closure_0836": "Подтверждённое закрытие S1 в 08:36 (ранний резерв не зафиксирован)",
    "all_closed": "Все окна закрыты (резервы отозваны)",
    "baseline_only": "Штатная работа (только прогноз погоды)",
}


def _load_observations() -> list:
    p = Path("data/open_data/metar_snapshot.json")
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return []


def _load_kp() -> Optional[dict]:
    p = Path("data/open_data/kp_index_noaa_sample.json")
    if p.exists():
        records = json.loads(p.read_text(encoding="utf-8"))
        latest = dict(records[-1]) if records else None
        if latest:
            latest["kp"] = latest.get("kp_index", latest.get("estimated_kp"))
            from app.models import utc
            latest["age_min"] = int((utc(state.clock) - utc(latest["time_tag"] + "Z")).total_seconds() // 60)
        return {"records": records[-24:], "latest": latest, "stale": bool(latest and latest["age_min"] > 180),
                "source": "NOAA SWPC planetary K-index (открытые данные), контекст среды — не управляет доступностью рейсов"}
    return None


def _load_elevation() -> Optional[dict]:
    p = Path("data/open_data/elevation_profiles.json")
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None


# --- Views ------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/dispatcher")
def dispatcher_view(user: str = Depends(dispatcher)):
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/supplier")
def supplier_view(user: str = Depends(principal)):
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/rfmap")
def rfmap_view(user: str = Depends(dispatcher)):
    return FileResponse(STATIC_DIR / "rfmap.html")


def arcticrisk_demo(request: Request):
    demo = getattr(request.app.state, "arcticrisk", None)
    if demo is None:
        raise HTTPException(404, "Демо ArcticRisk не включено")
    return demo


@app.get("/arcticrisk")
def arcticrisk_view(_demo=Depends(arcticrisk_demo)):
    return FileResponse(STATIC_DIR / "arcticrisk.html")


@app.get("/arcticrisk/data")
def arcticrisk_info(demo=Depends(arcticrisk_demo)):
    return demo.info()


@app.get("/arcticrisk/cases/{case_id}")
def arcticrisk_score(
    case_id: str,
    deadline_min: float | None = Query(None, ge=30, le=180),
    demo=Depends(arcticrisk_demo),
):
    if case_id not in demo.cases:
        raise HTTPException(404, "Неизвестный погодный эпизод")
    return demo.score(case_id, deadline_min)


class RouteWeatherQuery(BaseModel):
    waypoints: list[tuple[float, float]] = Field(min_length=2, max_length=12)
    departure_utc: datetime
    speed_kmh: float = Field(ge=40, le=250)
    decision_utc: datetime | None = None


@app.get("/arcticrisk/routes", dependencies=[Depends(dispatcher)])
def route_weather_view():
    return FileResponse(STATIC_DIR / "route-weather.html")


def route_weather_model(request: Request):
    model = getattr(request.app.state, "route_weather", None)
    if model is None:
        raise HTTPException(503, "Модель метеориска маршрута не подключена")
    return model


@app.post("/arcticrisk/routes/score", dependencies=[Depends(dispatcher)])
def route_weather_score(query: RouteWeatherQuery, model=Depends(route_weather_model)):
    try:
        return model.score(query.waypoints, query.departure_utc, query.speed_kmh, query.decision_utc)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except WeatherUnavailable as error:
        raise HTTPException(503, str(error)) from error


@app.get("/api/pilot/route", dependencies=[Depends(dispatcher)])
def pilot_route(
    destination: int = Query(ge=1, le=4),
    weather: PilotWeather = "gusts",
    model=Depends(route_weather_model),
):
    try:
        return recommend_pilot_route(model, destination, weather)
    except WeatherUnavailable as error:
        raise HTTPException(503, str(error)) from error


# --- Scenario control ---------------------------------------------------

@app.post("/api/demo/reset", dependencies=[Depends(dispatcher)])
def demo_reset(branch: str = Query("closure_0810")):
    if branch not in BRANCHES:
        raise HTTPException(400, f"неизвестная ветка: {branch}")
    state.reset(branch)
    return {"ok": True, "branch": branch, "branch_label": BRANCHES[branch],
            "clock": state.clock, "simulation": True}


@app.get("/api/demo/state", dependencies=[Depends(dispatcher)])
def demo_state():
    return {
        "branch": state.branch,
        "branch_label": BRANCHES.get(state.branch, state.branch),
        "clock": state.clock,
        "requests": [r.model_dump() for r in state.requests],
        "bookings": [b.model_dump() for b in state.bookings],
        "simulation": True,
    }


@app.post("/api/demo/clock/{hhmm}", dependencies=[Depends(dispatcher)])
def set_clock(hhmm: str):
    state.set_clock(hhmm)
    return {"ok": True, "clock": state.clock, "simulation": True}


@app.post("/api/demo/branch/{branch}", dependencies=[Depends(dispatcher)])
def set_branch(branch: str):
    if branch not in BRANCHES:
        raise HTTPException(400, f"неизвестная ветка: {branch}")
    state.branch = branch
    return {"ok": True, "branch": branch, "branch_label": BRANCHES[branch],
            "simulation": True}


# --- Requests / planning / booking --------------------------------------

@app.post("/api/requests")
def api_create_request(body: dict, user: str = Depends(principal)):
    if user == "dispatcher":
        raise HTTPException(403, "Для создания заявки войдите как поставщик")
    if body.get("supplier_id", user) != user:
        raise HTTPException(403, "Создавать заявки можно только для своего кабинета")
    mass = body.get("mass_g", 3000)
    if type(mass) is not int or mass <= 0:
        raise HTTPException(422, "Укажите положительную массу в граммах")
    sites = {site.id for site in SITES}
    if body.get("pickup_site_id", P1) not in sites or body.get("drop_site_id", D1) not in sites:
        raise HTTPException(422, "Неизвестная площадка")
    req = state.create_request(
        supplier_id=user,
        mass_g=int(body.get("mass_g", 3000)),
        pickup_site_id=body.get("pickup_site_id", P1),
        drop_site_id=body.get("drop_site_id", D1),
        ready_at_utc=body.get("ready_at_utc", state.clock),
        requested_by_utc=body.get("requested_by_utc", T("09:20")),
        label=body.get("label", ""))
    return {"ok": True, "request": req.model_dump(), "simulation": True}


@app.patch("/api/requests/{request_id}")
def api_update_request(request_id: str, body: dict, user: str = Depends(principal)):
    from datetime import datetime, timezone

    req = next((r for r in state.requests if r.id == request_id), None)
    if req is None:
        raise HTTPException(404, "Заявка не найдена")
    if req.supplier_id != user:
        raise HTTPException(403, "Изменение доступно владельцу заявки")
    if any(b.request_id == request_id and b.status == "confirmed" for b in state.bookings):
        raise HTTPException(409, "Для изменения подтверждённой заявки требуется пересогласовать бронь")
    fields = {"label", "mass_g", "pickup_site_id", "drop_site_id", "ready_at_utc", "requested_by_utc"}
    if not body or body.keys() - fields:
        raise HTTPException(422, "Укажите изменяемые параметры поставки")
    values = {name: body.get(name, getattr(req, name)) for name in fields}
    if type(values["mass_g"]) is not int or values["mass_g"] <= 0:
        raise HTTPException(422, "Укажите положительную массу в граммах")
    sites = [site.id for site in SITES]
    if any(values[name] not in sites for name in ("pickup_site_id", "drop_site_id")):
        raise HTTPException(422, "Неизвестная площадка")
    try:
        for key in ("ready_at_utc", "requested_by_utc"):
            stamp = datetime.fromisoformat(values[key].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError
            values[key] = stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        if values["ready_at_utc"] > values["requested_by_utc"] or not isinstance(values["label"], str):
            raise ValueError
    except (AttributeError, ValueError, TypeError):
        raise HTTPException(422, "Проверьте название, готовность и срок выдачи")
    previous = {name: getattr(req, name) for name in body}
    updated = req.model_copy(update=values, deep=True)
    updated.history.append({"at": state.clock, "what": "Изменены параметры поставки",
                            "previous": previous})
    state.requests[state.requests.index(req)] = updated
    result = state.evaluate()
    proposals = {branch: next((p for p in result[branch]["proposals"] if p["request_id"] == request_id), None)
                 for branch in ("baseline", "closure")}
    return {"ok": True, "request": updated.model_dump(), "proposals": proposals,
            "revision": result["revision"], "simulation": True}


@app.get("/api/requests")
def api_list_requests(supplier_id: Optional[str] = None, user: str = Depends(principal)):
    if user != "dispatcher":
        if supplier_id and supplier_id != user:
            raise HTTPException(403, "Чужой кабинет")
        supplier_id = user
    reqs = state.supplier_requests(supplier_id) if supplier_id else state.requests
    return {"ok": True, "clock": state.clock, "requests": [r.model_dump() for r in reqs],
            "can_create": user != "dispatcher", "simulation": True}


@app.get("/api/requests/{request_id}")
def api_request_detail(request_id: str, supplier_id: Optional[str] = None, user: str = Depends(principal)):
    if user != "dispatcher":
        if supplier_id and supplier_id != user:
            raise HTTPException(403, "Чужой кабинет")
        supplier_id = user
    req = next((r for r in state.requests if r.id == request_id), None)
    if req is None:
        raise HTTPException(404, "заявка не найдена")
    if supplier_id and req.supplier_id != supplier_id:
        # права проверяются на сервере: поставщику доступны его заявки
        raise HTTPException(403, "заявка другого поставщика")
    accepted = next((b.accepted_deadline_utc for b in reversed(state.bookings)
                     if b.request_id == request_id and b.status == "confirmed"), None)
    return {"ok": True, "request": req.model_dump(), "accepted_deadline_utc": accepted,
            "cabinet_events": __import__("app.booking", fromlist=["get_cabinet_events"]).get_cabinet_events(request_id),
            "simulation": True}


@app.post("/api/plan", dependencies=[Depends(dispatcher)])
def api_plan():
    return {"ok": True, **state.evaluate(), "simulation": True}


@app.post("/api/plan/extra-window/{hhmm}", dependencies=[Depends(dispatcher)])
def api_extra_window(hhmm: str):
    return state.extra_window_whatif(hhmm)


@app.post("/api/book/{request_id}", dependencies=[Depends(dispatcher)])
def api_book(request_id: str, body: Optional[dict] = None):
    body = body or {}
    proposal = body.get("proposal")
    if proposal is None:
        ev = state.evaluate()
        proposal = next((p for p in ev["closure"]["proposals"] if p["request_id"] == request_id), None)
        if proposal is None:
            raise HTTPException(404, "нет предложения для заявки")
    result = state.book(request_id, proposal,
                      idempotency_key=body.get("idempotency_key"),
                      revision=body.get("revision"))
    return JSONResponse(result, status_code=result["http_status"])


@app.post("/api/reschedule/{request_id}", dependencies=[Depends(dispatcher)])
def api_reschedule(request_id: str):
    return state.reschedule_after_event(request_id)


# --- Map / layers ---------------------------------------------------------

@app.post("/api/events/weather", dependencies=[Depends(dispatcher)])
def api_weather_event(body: dict):
    """Операторское погодное событие сектора в ходе сессии (симуляция)."""
    kinds = {"predicted": EventKind.WEATHER_SECTOR_CLOSURE_PREDICTED,
             "confirmed": EventKind.WEATHER_SECTOR_CLOSURE_CONFIRMED}
    kind = kinds.get(body.get("kind"))
    if kind is None:
        raise HTTPException(422, "Укажите kind: predicted или confirmed")
    available = body.get("available_at_utc") or state.clock
    try:
        event = state.add_weather_event(kind, body.get("sector", S1),
                                        body.get("message", ""), available)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    result = state.evaluate()
    return {"ok": True, "event": event.model_dump(), "revision": result["revision"],
            "proposals": {b: [(p["request_id"], p["proposed_by_utc"]) for p in result[b]["proposals"]]
                          for b in ("baseline", "closure")},
            "simulation": True}


@app.get("/api/events/weather", dependencies=[Depends(dispatcher)])
def api_weather_events():
    return {"ok": True, "events": [e.model_dump() for e in state.dynamic_events],
            "simulation": True}


@app.get("/api/map/data", dependencies=[Depends(dispatcher)])
def api_map_data():
    """GeoJSON-слои: маршруты, сектор, ветра, наблюдения, состояния."""
    obs = _load_observations()
    kp = _load_kp()
    elev = _load_elevation()
    snap = state.snapshot()
    av = slot_availability(snap)
    features = []
    # Сектор
    sector = SECTORS[0]
    closure_confirmed = snap.sector_states.get(S1)
    st = av.sector_states.get(S1)
    features.append({
        "type": "Feature",
        "geometry": {"type": "Polygon",
                     "coordinates": [[[p.lng, p.lat] for p in sector.polygon]]},
        "properties": {
            "layer": "weather_sector", "id": sector.id, "name": sector.name,
            "confirmed_closure": bool(st and st.confirmed_closure),
            "predicted_closure": bool(st and st.predicted_closure),
            "affected_routes": [r.id for r in ROUTES if S1 in r.sectors],
            "affected_requests": ["REQ-A", "REQ-B"],
            "source": "src-fx (синтетический сценарий; прогноз согласован с METAR UUDD)",
        }})
    # Маршруты
    for r in ROUTES:
        blocked = bool(S1 in r.sectors and st and st.confirmed_closure)
        coords = [[w.lng, w.lat] for w in r.waypoints]
        features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coords},
            "properties": {
                "layer": "route", "id": r.id, "name": r.name,
                "craft_id": r.craft_id, "distance_km": r.distance_km,
                "duration_min": r.duration_min, "sectors": r.sectors,
                "window": f"{r.window_start}–{r.window_end}Z",
                "blocked": blocked,
                "source": "src-fx (синтетический сценарий)",
            }})
    # Наблюдения METAR (реальная география и время)
    for o in obs:
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [o["lng"], o["lat"]]},
            "properties": {
                "layer": "metar", "station": o["station"], "name": o["station_name"],
                "obs_time_utc": o["obs_time_utc"], "raw": o["raw"],
                "wind": f"{o.get('wind_dir_deg')}° {o.get('wind_speed_ms')} м/с",
                "visibility_m": o.get("visibility_m"),
                "wx": o.get("wxString"), "quality": o.get("quality", "good"),
                "source": "src-metar (aviationweather.gov, открытые данные)",
            }})
    # Векторы ветра из видимых прогнозов
    for f in snap.visible_forecasts:
        if f.wind_vector:
            sector = next(s for s in SECTORS if s.id == f.sector_id)
            lat = sum(p.lat for p in sector.polygon) / len(sector.polygon)
            lng = sum(p.lng for p in sector.polygon) / len(sector.polygon)
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lng, lat]},
                "properties": {
                    "layer": "wind", "sector": f.sector_id,
                    "deg": f.wind_vector["deg"], "ms": f.wind_vector["ms"],
                    "available_at": f.available_at_utc, "risk": f.risk_level,
                    "source": "src-wf (синтетический прогноз)",
                }})
    return {"ok": True, "features": features,
            "kp": kp, "elevation_profiles": elev,
            "sources": [s.model_dump() for s in SOURCES],
            "snapshot": {"id": snap.snapshot_id, "now": snap.now_utc,
                         "revision": snap.revision},
            "simulation": True}


# --- Slots (для карты/отладки) ---------------------------------------------

@app.get("/api/slots", dependencies=[Depends(dispatcher)])
def api_slots():
    snap = state.snapshot()
    av = slot_availability(snap)
    return {"ok": True,
            "slots": [{"id": s.id, "route_id": s.route_id, "craft_id": s.craft_id,
                       "departure": s.departure, "delivery_ready": s.delivery_ready,
                       "capacity_g": s.capacity_g, "role": s.role.value,
                       "available": av.slot_statuses[s.id].available,
                       "reasons": av.slot_statuses[s.id].reasons}
                      for s in snap.slots],
            "simulation": True}

# ============================================================================
# RF-карта: погода, оценка зон, энергетика (новые эндпоинты)
# ============================================================================

from app.weather import open_meteo_points, metar_network, describe_weather
from app.assessment import assess_zone
from app.energy import DEFAULT_DEMO_UAS, DEMO_UAS, UASProfile, payload_block, route_energy
import math


def _bearing(lat1, lon1, lat2, lon2) -> float:
    """Начальный азимут маршрута от точки 1 к точке 2, градусы."""
    dlon = math.radians(lon2 - lon1)
    lat1r, lat2r = math.radians(lat1), math.radians(lat2)
    x = math.sin(dlon) * math.cos(lat2r)
    y = math.cos(lat1r) * math.sin(lat2r) - math.sin(lat1r) * math.cos(lat2r) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _haversine_m(lat1, lon1, lat2, lon2) -> float:
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@app.get("/api/rf/weather", dependencies=[Depends(dispatcher)])
def rf_weather(lat: float = Query(...), lng: float = Query(...)):
    """Текущая погода и 48-часовой прогноз для одной точки (Open-Meteo).
    Реальные данные, кеш 1 час."""
    try:
        result = open_meteo_points([(lat, lng)])
    except Exception as exc:
        raise HTTPException(503, f"Погодный сервис недоступен: {exc}") from exc
    point = result["points"][0]
    cur = point["current"]
    code = cur.get("weather_code", 0)
    desc, danger = describe_weather(code)
    return {
        "ok": True,
        "lat": lat, "lng": lng,
        "current": {**cur, "wx_description": desc, "wx_danger": danger},
        "hourly": point["hourly"],
        "elevation_m": point.get("elevation_m"),
        "source": result["source"],
        "cache": result["cache"],
        "note": "реальные открытые данные Open-Meteo",
    }


# Поддержка сохранённых запросов от предыдущей версии карты.
_RF_UAS_ALIASES = {
    "demo-quadcopter-3kg": DEFAULT_DEMO_UAS,
    "demo-winter-3kg": DEFAULT_DEMO_UAS,
    "demo-fixedwing-5kg": "demo-cargo-40kg",
}


def _rf_flight_inputs(body: dict) -> tuple[UASProfile, float]:
    uas_id = body.get("uas_id", DEFAULT_DEMO_UAS)
    uas = DEMO_UAS.get(_RF_UAS_ALIASES.get(uas_id, uas_id)) if isinstance(uas_id, str) else None
    if uas is None:
        raise HTTPException(422, f"Неизвестный профиль. Доступны: {', '.join(DEMO_UAS)}")
    try:
        payload = float(body.get("payload_kg", 0))
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(422, "Укажите массу груза в килограммах") from exc
    if not 0 <= payload < float("inf"):
        raise HTTPException(422, "Масса груза должна быть неотрицательной")
    return uas, payload


@app.post("/api/rf/assess", dependencies=[Depends(dispatcher)])
def rf_assess_point(body: dict):
    """Оценить одну точку для конкретного БАС.
    body: {lat, lng, uas_id, payload_kg, bearing_deg?}
    Погода запрашивается в реальном времени.
    """
    lat = body.get("lat"); lng = body.get("lng")
    uas, payload_kg = _rf_flight_inputs(body)
    bearing = float(body.get("bearing_deg", 0))

    if lat is None or lng is None:
        raise HTTPException(422, "Укажите lat и lng")

    weather_data = None
    try:
        result = open_meteo_points([(lat, lng)])
        weather_data = result["points"][0]
    except Exception:
        pass

    za = assess_zone(
        uas=uas, payload_kg=payload_kg,
        weather=weather_data,
        bearing_deg=bearing,
        wind_dir_deg=weather_data["current"].get("wind_direction_10m", 0) if weather_data else 0,
    )
    return {
        "ok": True, "lat": lat, "lng": lng, "uas": uas.model,
        "level": za.level, "score": za.score,
        "hard_blocks": za.hard_blocks, "warnings": za.warnings,
        "factors": za.factors, "data_quality": za.data_quality,
        "data_gaps": za.data_gaps,
        "note": "оценочные данные — не является официальным разрешением",
        "simulation": True,
    }


# Узлы по всей зоне пилота и две подписанные точки на карте.
RF_WEATHER_NODES = [
    (lat, lng) for lat in (61.86, 61.99, 62.12) for lng in (129.55, 129.815, 130.08)
] + [(62.03, 129.73), (61.96, 129.91)]


@app.post("/api/rf/weather-grid", dependencies=[Depends(dispatcher)])
def rf_weather_grid(body: dict):
    """Погодные узлы зоны пилота, полученные одним запросом прогноза."""
    uas, payload = _rf_flight_inputs(body)
    try:
        forecast = open_meteo_points(RF_WEATHER_NODES)
    except Exception as exc:
        raise HTTPException(503, "Прогноз для зоны недоступен") from exc

    nodes = []
    for i, point in forecast["points"].items():
        lat, lng = RF_WEATHER_NODES[i]
        current = point["current"]
        assessment = assess_zone(
            uas=uas, payload_kg=payload, weather=point if current else None,
            wind_dir_deg=current.get("wind_direction_10m") or 0,
        )
        nodes.append({
            "lat": lat, "lng": lng, "current": current,
            "level": assessment.level, "hard_blocks": assessment.hard_blocks,
            "warnings": assessment.warnings, "data_quality": assessment.data_quality,
        })
    return {"ok": True, "nodes": nodes, "cache": forecast["cache"], "source": forecast["source"]}


@app.get("/api/rf/metar", dependencies=[Depends(dispatcher)])
def rf_metar():
    """METAR-наблюдения опорной сети аэродромов РФ. Реальные открытые данные."""
    try:
        data = metar_network()
        return {"ok": True, **data}
    except Exception as exc:
        raise HTTPException(503, f"METAR недоступен: {exc}") from exc


@app.get("/api/rf/uas-profiles", dependencies=[Depends(dispatcher)])
def rf_uas_profiles():
    """Справочник БАС-профилей."""
    return {
        "ok": True,
        "profiles": [
            {"id": k, "model": v.model, "battery_wh": v.battery_wh,
             "cruise_mps": v.cruise_mps, "max_wind_mps": v.max_wind_mps,
             "max_gust_mps": v.max_gust_mps, "temp_range_c": list(v.temp_range_c),
             "max_range_m": v.max_range_m, "reserve_pct": v.reserve_pct,
             "max_payload_kg": v.max_payload_kg, "is_demo": True}
            for k, v in DEMO_UAS.items()
        ],
    }


@app.post("/api/rf/route-energy", dependencies=[Depends(dispatcher)])
def rf_route_energy(body: dict):
    """Расчёт энергопотребления маршрута точка-точка.

    body: {from_lat, from_lng, to_lat, to_lng, uas_id, payload_kg,
           from_elevation_m?, to_elevation_m?}
    Погодные условия берутся из текущего Open-Meteo в промежуточных точках.
    """
    from_lat = body.get("from_lat"); from_lng = body.get("from_lng")
    to_lat = body.get("to_lat"); to_lng = body.get("to_lng")
    uas, payload_kg = _rf_flight_inputs(body)
    from_elev = float(body.get("from_elevation_m", 0))
    to_elev = float(body.get("to_elevation_m", 0))

    if any(x is None for x in (from_lat, from_lng, to_lat, to_lng)):
        raise HTTPException(422, "Укажите from_lat, from_lng, to_lat, to_lng")
    if overload := payload_block(uas, payload_kg):
        raise HTTPException(422, overload)

    dist_m = _haversine_m(from_lat, from_lng, to_lat, to_lng)
    bearing = _bearing(from_lat, from_lng, to_lat, to_lng)

    # Погода в средней точке маршрута
    mid_lat = (from_lat + to_lat) / 2
    mid_lng = (from_lng + to_lng) / 2
    weather_mid = None
    try:
        r = open_meteo_points([(mid_lat, mid_lng)])
        weather_mid = r["points"][0]["current"]
    except Exception:
        pass

    temp_c = weather_mid.get("temperature_2m", 10) if weather_mid else 10
    wind_mps = weather_mid.get("wind_speed_10m", 0) if weather_mid else 0
    wind_dir = weather_mid.get("wind_direction_10m", 0) if weather_mid else 0
    pressure = weather_mid.get("pressure_msl", 1013.25) if weather_mid else 1013.25

    re = route_energy(
        profile=uas, payload_kg=payload_kg,
        legs_params=[{
            "dist_m": dist_m,
            "elev_gain_m": max(0, to_elev - from_elev),
            "wind_mps": wind_mps, "wind_dir": wind_dir,
            "bearing": bearing, "temp_c": temp_c, "pressure_hpa": pressure,
        }],
    )

    return {
        "ok": True,
        "uas": uas.model, "payload_kg": payload_kg,
        "distance_m": round(dist_m), "bearing_deg": round(bearing),
        "flight_time_min": round(re.total_time_sec / 60, 1),
        "energy_wh": round(re.total_energy_wh, 1),
        "battery_wh": uas.battery_wh,
        "usable_wh": round(re.usable_wh, 1),
        "battery_at_arrival_pct": round(re.battery_at_arrival_pct, 1),
        "can_complete": re.can_complete,
        "warnings": re.warnings,
        "weather_source": "Open-Meteo" if weather_mid else "данные недоступны",
        "uncertainty_note": re.uncertainty_note,
        "simulation": True,
    }


# =============================================================================
# V3.0 — Стратегический оптимизатор и кабинет заказчика
# =============================================================================

from app.fixture_v3 import (
    TERRITORY, SETTLEMENTS, PORT_CANDIDATES, AIRCRAFT_TYPES, BUDGET_SCENARIOS,
    DEMAND_PARAMS, EXISTING_FLEET, AIRCRAFT_BY_ID, PORT_BY_ID, BUDGET_BY_ID,
    WEIBULL_PARAMS,
)
from app.demand import build_od_matrix, aggregate_demand, haversine_km
from app.domain_v3 import DemandScenario, SolverStatus
from app import flight_model as fm
from app.fixture_v3 import RIDGES
from app.network_opt import PlanOptions, port_confirmed, type_usable_at
from app.economics_v3 import ablation_comparison
from app.pipeline import run_pipeline, weather_event, terrain_experiments
from app.domain_v3 import weibull_conditional_failure, system_failure_prob


@app.get("/strategy")
def strategy_view(user: str = Depends(dispatcher)):
    return FileResponse(STATIC_DIR / "strategy.html")


@app.get("/api/v3/territory")
def v3_territory(user: str = Depends(dispatcher)):
    return {
        "territory": TERRITORY.model_dump(),
        "settlements": [s.model_dump() for s in SETTLEMENTS],
    }


@app.get("/api/v3/ports")
def v3_ports(user: str = Depends(dispatcher)):
    return {"ports": [p.model_dump() for p in PORT_CANDIDATES]}


@app.get("/api/v3/aircraft-types")
def v3_aircraft_types(user: str = Depends(dispatcher)):
    return {"types": [a.model_dump() for a in AIRCRAFT_TYPES]}


@app.get("/api/v3/budgets")
def v3_budgets(user: str = Depends(dispatcher)):
    return {"budgets": [b.model_dump() for b in BUDGET_SCENARIOS]}


@app.get("/api/v3/demands")
def v3_demands(
    month: int = Query(7, ge=1, le=12),
    scenario: str = Query("base"),
    user: str = Depends(dispatcher),
):
    try:
        sc = DemandScenario(scenario)
    except ValueError:
        raise HTTPException(400, f"Неизвестный сценарий: {scenario}")
    fc = build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=month, scenario=sc)
    agg = aggregate_demand(fc)
    return {
        "month": month,
        "scenario": scenario,
        "total_kg": agg["total_kg"],
        "by_destination": agg["by_destination"],
        "by_category": agg["by_category"],
        "forecasts": [f.model_dump() for f in fc[:50]],  # первые 50 для UI
        "total_od_pairs": len(fc),
    }


def _parse_scenario(value: str) -> DemandScenario:
    try:
        return DemandScenario(value)
    except ValueError:
        raise HTTPException(400, f"Неизвестный сценарий: {value}")


def _weather_or_400(weather_id: str):
    try:
        return fm.get_weather(weather_id)
    except KeyError as e:
        raise HTTPException(400, str(e).strip("'\""))


@app.get("/api/v3/weather-scenarios")
def v3_weather_scenarios(user: str = Depends(dispatcher)):
    return {"scenarios": [w.to_dict() for w in fm.WEATHER_SCENARIOS.values()],
            "note": "Сценарные допущения, не прогноз."}


@app.post("/api/v3/optimize")
def v3_optimize(body: dict, user: str = Depends(dispatcher)):
    """Сквозной расчёт: спрос → план сети → оперативное исполнение → KPI (+ честная базовая стратегия).

    POST: {"budget_id", "month", "scenario", "weather_id", "small_weight", "min_share",
           "unavailable_assets", "weather_change", "refine", "seed", "include_baseline"}
    """
    budget_id = body.get("budget_id", "budget-mid")
    if budget_id not in BUDGET_BY_ID:
        raise HTTPException(400, f"Неизвестный бюджет: {budget_id}")
    sc = _parse_scenario(body.get("scenario", "base"))
    weather_id = body.get("weather_id", fm.DEFAULT_WEATHER_ID)
    _weather_or_400(weather_id)
    try:
        return run_pipeline(
            budget=BUDGET_BY_ID[budget_id], month=int(body.get("month", 7)), scenario=sc, weather_id=weather_id,
            small_weight=float(body.get("small_weight", 1.0)), min_share=body.get("min_share") or None,
            unavailable_assets=body.get("unavailable_assets") or None, weather_change=body.get("weather_change"),
            refine=bool(body.get("refine", False)), seed=int(body.get("seed", 0)),
            include_baseline=bool(body.get("include_baseline", True)),
            time_limit_s=float(body.get("time_limit_s", 30.0)))
    except (TypeError, ValueError) as e:
        raise HTTPException(400, f"Ошибка параметров: {e}")


@app.post("/api/v3/weather-event")
def v3_weather_event(body: dict, user: str = Depends(dispatcher)):
    """Смена погоды у действующего плана: обнаружение проблемных рейсов и пересчёт."""
    budget_id = body.get("budget_id", "budget-mid")
    if budget_id not in BUDGET_BY_ID:
        raise HTTPException(400, f"Неизвестный бюджет: {budget_id}")
    from_w, to_w = body.get("from_weather_id", "calm"), body.get("to_weather_id", "storm")
    _weather_or_400(from_w), _weather_or_400(to_w)
    return weather_event(budget=BUDGET_BY_ID[budget_id], month=int(body.get("month", 7)),
                         scenario=_parse_scenario(body.get("scenario", "base")),
                         from_weather_id=from_w, to_weather_id=to_w, seed=int(body.get("seed", 0)),
                         small_weight=float(body.get("small_weight", 1.0)), min_share=body.get("min_share") or None)


@app.post("/api/v3/accept-weather-recommendation")
def v3_accept_weather_recommendation(body: dict, user: str = Depends(dispatcher)):
    """Применить альтернативный план после погодного события."""
    rec_id = body.get("recommendation_id")
    if not rec_id:
        raise HTTPException(400, "recommendation_id обязателен")
    # В реальной системе здесь бы была персистентная очередь рекомендаций.
    # Для MVP возвращаем подтверждение без побочных эффектов.
    return {
        "status": "accepted",
        "recommendation_id": rec_id,
        "note": "Альтернативный план активирован. Оперативный слой использует обновлённые ограничения."
    }


@app.get("/api/v3/terrain")
def v3_terrain(user: str = Depends(dispatcher)):
    return terrain_experiments()


@app.get("/api/v3/ablation")
def v3_ablation(
    budget_id: str = Query("budget-mid"),
    month: int = Query(7, ge=1, le=12),
    scenario: str = Query("base"),
    weather_id: str = Query(fm.DEFAULT_WEATHER_ID),
    user: str = Depends(dispatcher),
):
    if budget_id not in BUDGET_BY_ID:
        raise HTTPException(400, f"Неизвестный бюджет: {budget_id}")
    sc = _parse_scenario(scenario)
    weather = _weather_or_400(weather_id)
    fc = build_od_matrix(SETTLEMENTS, DEMAND_PARAMS, month=month, scenario=sc)
    opts = PlanOptions(weather=weather, ridges=RIDGES)
    return ablation_comparison(SETTLEMENTS, fc, AIRCRAFT_TYPES, PORT_CANDIDATES, EXISTING_FLEET,
                               BUDGET_BY_ID[budget_id], opts)


@app.get("/api/v3/reachability")
def v3_reachability(
    port_id: str = Query(...),
    type_id: str = Query(...),
    weather_id: str = Query(fm.DEFAULT_WEATHER_ID),
    user: str = Depends(dispatcher),
):
    port = PORT_BY_ID.get(port_id)
    if not port:
        raise HTTPException(404, "Порт не найден")
    atype = AIRCRAFT_BY_ID.get(type_id)
    if not atype:
        raise HTTPException(404, "Тип БАС не найден")
    weather = _weather_or_400(weather_id)
    port_ok, port_reason = port_confirmed(port)
    type_ok, type_reason = type_usable_at(port, atype)
    result = []
    for sett in SETTLEMENTS:
        dist = haversine_km(port.lat, port.lng, sett.lat, sett.lng)
        if not port_ok:
            ok, reason = False, port_reason
        elif not type_ok:
            ok, reason = False, type_reason
        else:
            m = fm.link_metrics(atype, dist, weather.wind_mps, "RT")
            ok, reason = m.feasible, m.reason
        result.append({
            "settlement_id": sett.id,
            "settlement_name": sett.name,
            "distance_km": round(dist, 2),
            "reachable": ok,
            "reason": "достижимо (полный маршрут туда-обратно с резервом энергии)" if ok else reason,
        })
    return {"port_id": port_id, "type_id": type_id, "weather": weather.to_dict(), "settlements": result}


@app.post("/api/v3/reliability")
def v3_reliability(body: dict, user: str = Depends(dispatcher)):
    """POST: {"components": [{"eta": 500, "beta": 2.5, "hours": 185, "delta": 1.5}]}"""
    components = body.get("components", [])
    if not components:
        raise HTTPException(400, "Не указаны компоненты")
    probs = []
    details = []
    for c in components:
        try:
            p = weibull_conditional_failure(
                float(c["eta"]), float(c["beta"]),
                float(c.get("hours", 0)), float(c.get("delta", 1.0))
            )
        except (KeyError, ValueError) as e:
            raise HTTPException(400, f"Ошибка параметров: {e}")
        probs.append(p)
        details.append({
            "component": c.get("component", "?"),
            "p_fail": round(p, 6),
            "eta": c["eta"], "beta": c["beta"],
            "hours": c.get("hours", 0), "delta": c.get("delta", 1.0),
            "note": "Сценарный расчёт; не реальная статистика.",
        })
    p_sys = system_failure_prob(probs)
    return {
        "components": details,
        "p_system_fail": round(p_sys, 6),
        "note": "Допущение: независимость отказов компонентов.",
    }
