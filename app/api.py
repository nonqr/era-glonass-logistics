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


app = FastAPI(title="BAS AeroLogistics MVP", version="0.3.0", lifespan=_lifespan)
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


@app.post("/arcticrisk/routes/score", dependencies=[Depends(dispatcher)])
def route_weather_score(query: RouteWeatherQuery, request: Request):
    model = getattr(request.app.state, "route_weather", None)
    if model is None:
        raise HTTPException(503, "Модель метеориска маршрута не подключена")
    from app.route_weather import WeatherUnavailable

    try:
        return model.score(query.waypoints, query.departure_utc, query.speed_kmh, query.decision_utc)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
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
    if user == "dispatcher" or body.get("supplier_id", user) != user:
        raise HTTPException(403, "Создание доступно владельцу заявки")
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
    return {"ok": True, "clock": state.clock, "requests": [r.model_dump() for r in reqs], "simulation": True}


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
