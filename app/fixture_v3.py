"""Синтетическая фикстура V3.0: Сахалинский кластер поселений
(кандидатная линия Корсаков — Озёрское + соседние поселения).

Данные синтетические. Реальное население — из публичных источников Росстата,
скорректировано для прототипа. Электроснабжение, мощность и площадки требуют
натурного обследования и помечены UNKNOWN/PASS в соответствии с публичными
сведениями о наличии посёлков-городских типов и крупных объектов.

Не выдавать за подтверждённые партнёрские данные.
"""
from __future__ import annotations

from app.domain_v3 import (
    AircraftType, BudgetScenario, ComponentState, CrewMember, DemandParameters,
    DemandScenario, FleetAsset, NetworkDecision, NetworkPlan, PortCandidate,
    PortStatus, PowerStatus, Settlement, SettlementSize, Territory, UASClass,
    WeibullParams,
)

# ---------------------------------------------------------------------------
# Территория и поселения
# ---------------------------------------------------------------------------

TERRITORY = Territory(
    id="sakhalin-south",
    name="Южный Сахалин — пилотный кластер",
    region="Сахалинская область",
    source="synthetic_rosstat_2020",
)

SETTLEMENTS = [
    Settlement(
        id="korsakov", name="Корсаков", lat=46.633, lng=142.767,
        population=35_000, size=SettlementSize.LARGE,
        has_ground_access=True, medical_facility=True,
        candidate_landing_sites=3,
        notes="Порт, городской округ. Дронопорт-кандидат — территория порта.",
    ),
    Settlement(
        id="ozersky", name="Озёрское", lat=46.717, lng=142.767,
        population=1_200, size=SettlementSize.SMALL,
        remote=True, has_ground_access=True, medical_facility=False,
        candidate_landing_sites=1,
        notes="Целевая точка доставки. Отдалённое поселение; дорога сезонная.",
    ),
    Settlement(
        id="prigorodnoye", name="Пригородное", lat=46.60, lng=142.80,
        population=2_300, size=SettlementSize.SMALL,
        has_ground_access=True, medical_facility=False,
        candidate_landing_sites=2,
        notes="Промышленная зона, кандидат порта.",
    ),
    Settlement(
        id="novoaleksandrovsk", name="Новоалександровск", lat=46.73, lng=142.84,
        population=700, size=SettlementSize.MICRO,
        remote=True, has_ground_access=False, medical_facility=False,
        candidate_landing_sites=1,
        notes="Малое отдалённое поселение; наземный доступ ограничен.",
    ),
    Settlement(
        id="troitskoye", name="Троицкое", lat=46.68, lng=142.72,
        population=1_100, size=SettlementSize.SMALL,
        remote=False, has_ground_access=True, medical_facility=False,
        candidate_landing_sites=1,
    ),
    Settlement(
        id="sokolniki", name="Соколники", lat=46.65, lng=142.90,
        population=450, size=SettlementSize.MICRO,
        remote=True, has_ground_access=False, medical_facility=False,
        candidate_landing_sites=1,
        notes="Отрезано в период распутицы.",
    ),
    Settlement(
        id="chekhov", name="Чехов", lat=46.75, lng=143.08,
        population=11_000, size=SettlementSize.MEDIUM,
        has_ground_access=True, medical_facility=True,
        candidate_landing_sites=2,
    ),
    Settlement(
        id="starodubskoye", name="Стародубское", lat=46.80, lng=142.76,
        population=950, size=SettlementSize.SMALL,
        remote=False, has_ground_access=True, medical_facility=False,
        candidate_landing_sites=1,
    ),
]

# Добавляем поселения в территорию
TERRITORY.settlements = SETTLEMENTS

# ---------------------------------------------------------------------------
# Параметры модели спроса (синтетика, q в кг/чел/мес)
# ---------------------------------------------------------------------------

DEMAND_PARAMS: list[DemandParameters] = [
    DemandParameters(
        category="medical",
        q_base_kg_per_person=0.03,
        q_medical_boost=0.08,
        q_remote_boost=0.05,
        org_demand_kg=20.0,
        seasonality={1: 1.3, 2: 1.3, 3: 1.1, 4: 1.0, 5: 0.9, 6: 0.9,
                     7: 0.8, 8: 0.8, 9: 1.0, 10: 1.1, 11: 1.2, 12: 1.3},
        low_factor=0.6, high_factor=1.5,
        source="assumption_based",
    ),
    DemandParameters(
        category="cargo",
        q_base_kg_per_person=0.15,
        q_medical_boost=0.0,
        q_remote_boost=0.1,
        org_demand_kg=50.0,
        seasonality={m: 1.0 for m in range(1, 13)},
        low_factor=0.5, high_factor=1.8,
        source="assumption_based",
    ),
    DemandParameters(
        category="postal",
        q_base_kg_per_person=0.05,
        q_medical_boost=0.0,
        q_remote_boost=0.03,
        org_demand_kg=10.0,
        seasonality={m: 1.0 for m in range(1, 13)},
        low_factor=0.7, high_factor=1.3,
        source="assumption_based",
    ),
]

# ---------------------------------------------------------------------------
# Каталог типов БАС (три класса, синтетические паспорта)
# ---------------------------------------------------------------------------

AIRCRAFT_TYPES: list[AircraftType] = [
    AircraftType(
        id="uas-small-5kg",
        name="Малый коптер 5 кг (синтетический)",
        manufacturer="Synthetic",
        uas_class=UASClass.SMALL,
        max_payload_kg=5.0,
        mtom_kg=10.0,
        range_payload_curve=[(0.0, 60.0), (3.0, 50.0), (5.0, 35.0)],
        cruise_mps=15.0,
        battery_wh=400.0,
        max_wind_mps=10.0,
        max_gust_mps=14.0,
        min_visibility_m=500.0,
        temp_range_c=(-20.0, 45.0),
        charge_time_min=45.0,
        landing_pad_m=2.0,
        unit_capex_rub=800_000.0,
        service_cost_per_hour_rub=400.0,
        crew_per_flight=1,
        max_range_m=60_000.0,
        source="synthetic_passport",
    ),
    AircraftType(
        id="uas-medium-20kg",
        name="Средний мультиротор 20 кг (синтетический)",
        manufacturer="Synthetic",
        uas_class=UASClass.MEDIUM,
        max_payload_kg=20.0,
        mtom_kg=50.0,
        range_payload_curve=[(0.0, 90.0), (10.0, 70.0), (20.0, 50.0)],
        cruise_mps=20.0,
        battery_wh=2_000.0,
        max_wind_mps=12.0,
        max_gust_mps=16.0,
        min_visibility_m=800.0,
        temp_range_c=(-25.0, 45.0),
        charge_time_min=75.0,
        landing_pad_m=4.0,
        unit_capex_rub=3_500_000.0,
        service_cost_per_hour_rub=1_200.0,
        crew_per_flight=1,
        max_range_m=90_000.0,
        source="synthetic_passport",
    ),
    AircraftType(
        id="uas-large-80kg",
        name="Крупный грузовой БАС 80 кг (синтетический)",
        manufacturer="Synthetic",
        uas_class=UASClass.LARGE,
        max_payload_kg=80.0,
        mtom_kg=150.0,
        range_payload_curve=[(0.0, 70.0), (40.0, 55.0), (80.0, 40.0)],
        cruise_mps=18.0,
        battery_wh=8_000.0,
        max_wind_mps=10.0,
        max_gust_mps=14.0,
        min_visibility_m=1_000.0,
        temp_range_c=(-15.0, 40.0),
        charge_time_min=120.0,
        landing_pad_m=6.0,
        unit_capex_rub=12_000_000.0,
        service_cost_per_hour_rub=3_000.0,
        crew_per_flight=1,
        max_range_m=70_000.0,
        source="synthetic_passport",
    ),
]

AIRCRAFT_BY_ID: dict[str, AircraftType] = {a.id: a for a in AIRCRAFT_TYPES}

# ---------------------------------------------------------------------------
# Кандидатные дронопорты
# ---------------------------------------------------------------------------

PORT_CANDIDATES: list[PortCandidate] = [
    PortCandidate(
        id="port-korsakov-main",
        name="Корсаков — территория морского порта",
        settlement_id="korsakov",
        lat=46.630, lng=142.771,
        power_220v=PowerStatus.PASS,
        available_power_kw=30.0,
        charger_slots=4,
        landing_slots=4,
        compatible_classes=[UASClass.SMALL, UASClass.MEDIUM, UASClass.LARGE],
        capex_rub=1_200_000.0,
        opex_per_month_rub=60_000.0,
        can_charge=True,
        status=PortStatus.CANDIDATE,
        source="public_assessment",
        notes="Крупный объект инфраструктуры с подтверждённым электропитанием.",
    ),
    PortCandidate(
        id="port-prigorodnoye",
        name="Пригородное — промышленный парк",
        settlement_id="prigorodnoye",
        lat=46.600, lng=142.803,
        power_220v=PowerStatus.PASS,
        available_power_kw=15.0,
        charger_slots=2,
        landing_slots=2,
        compatible_classes=[UASClass.SMALL, UASClass.MEDIUM],
        capex_rub=800_000.0,
        opex_per_month_rub=40_000.0,
        can_charge=True,
        status=PortStatus.CANDIDATE,
        source="public_assessment",
        notes="Промышленная зона с достаточной мощностью для малых/средних БАС.",
    ),
    PortCandidate(
        id="port-chekhov",
        name="Чехов — логистический центр",
        settlement_id="chekhov",
        lat=46.748, lng=143.079,
        power_220v=PowerStatus.PASS,
        available_power_kw=25.0,
        charger_slots=3,
        landing_slots=3,
        compatible_classes=[UASClass.SMALL, UASClass.MEDIUM, UASClass.LARGE],
        capex_rub=1_000_000.0,
        opex_per_month_rub=50_000.0,
        can_charge=True,
        status=PortStatus.CANDIDATE,
        source="public_assessment",
    ),
    PortCandidate(
        id="port-ozersky-delivery",
        name="Озёрское — площадка выдачи груза",
        settlement_id="ozersky",
        lat=46.717, lng=142.767,
        power_220v=PowerStatus.UNKNOWN,
        available_power_kw=None,
        charger_slots=0,
        landing_slots=1,
        compatible_classes=[UASClass.SMALL, UASClass.MEDIUM],
        capex_rub=200_000.0,
        opex_per_month_rub=10_000.0,
        can_charge=False,          # зарядки нет — нужна достаточная энергия в оба конца
        status=PortStatus.CANDIDATE,
        source="estimated",
        notes="UNKNOWN: 220 В не подтверждено. Только пункт выдачи без зарядки.",
    ),
    PortCandidate(
        id="port-novoaleks",
        name="Новоалександровск — потенциальная площадка",
        settlement_id="novoaleksandrovsk",
        lat=46.730, lng=142.838,
        power_220v=PowerStatus.FAIL,
        available_power_kw=None,
        charger_slots=0,
        landing_slots=1,
        compatible_classes=[UASClass.SMALL],
        capex_rub=350_000.0,       # включая автономное питание (если решат)
        opex_per_month_rub=20_000.0,
        can_charge=False,
        status=PortStatus.CANDIDATE,
        source="field_assessment",
        notes="FAIL: Централизованная сеть 220 В не подведена. Только пункт с запасом энергии.",
    ),
]

PORT_BY_ID: dict[str, PortCandidate] = {p.id: p for p in PORT_CANDIDATES}

# ---------------------------------------------------------------------------
# Существующий парк (условно — два малых БАС уже есть)
# ---------------------------------------------------------------------------

EXISTING_FLEET: list[FleetAsset] = [
    FleetAsset(
        id="asset-s1",
        aircraft_type_id="uas-small-5kg",
        registration="RA-BAS-01",
        home_port_id="port-korsakov-main",
        current_port_id="port-korsakov-main",
        status="available",
        battery_soc_pct=100.0,
        battery_soh_pct=92.0,
        total_hours=185.0,
        total_flights=312,
        is_existing=True,
        capex_already_paid=True,
        components=[
            ComponentState(component="battery", hours=185, cycles=312,
                           limit_hours=500, health_pct=92.0),
            ComponentState(component="motor", hours=185, limit_hours=1000,
                           health_pct=96.0),
        ],
        source="operator_data",
    ),
    FleetAsset(
        id="asset-s2",
        aircraft_type_id="uas-small-5kg",
        registration="RA-BAS-02",
        home_port_id="port-korsakov-main",
        current_port_id="port-korsakov-main",
        status="available",
        battery_soc_pct=100.0,
        battery_soh_pct=85.0,
        total_hours=310.0,
        total_flights=490,
        is_existing=True,
        capex_already_paid=True,
        components=[
            ComponentState(component="battery", hours=310, cycles=490,
                           limit_hours=500, health_pct=85.0),
            ComponentState(component="motor", hours=310, limit_hours=1000,
                           health_pct=90.0),
        ],
        source="operator_data",
    ),
]

FLEET_BY_ID: dict[str, FleetAsset] = {a.id: a for a in EXISTING_FLEET}

# ---------------------------------------------------------------------------
# Параметры Вейбулла для ключевых компонентов (сценарные)
# ---------------------------------------------------------------------------

WEIBULL_PARAMS: list[WeibullParams] = [
    WeibullParams(component="battery", eta=500.0, beta=2.5,
                  notes="Сценарный β>1: риск растёт с наработкой. Не реальная статистика."),
    WeibullParams(component="motor", eta=1200.0, beta=2.0,
                  notes="Сценарный параметр."),
    WeibullParams(component="propeller", eta=800.0, beta=1.5,
                  notes="Сценарный параметр."),
]

WEIBULL_BY_COMPONENT: dict[str, WeibullParams] = {w.component: w for w in WEIBULL_PARAMS}

# ---------------------------------------------------------------------------
# Бюджетные сценарии
# ---------------------------------------------------------------------------

BUDGET_SCENARIOS: list[BudgetScenario] = [
    BudgetScenario(
        id="budget-low",
        name="Минимальный (5 млн ₽)",
        capex_limit_rub=3_000_000.0,
        opex_limit_per_month_rub=150_000.0,
        total_limit_rub=5_000_000.0,
        horizon_months=12,
        demand_scenario=DemandScenario.LOW,
    ),
    BudgetScenario(
        id="budget-mid",
        name="Базовый (12 млн ₽)",
        capex_limit_rub=8_000_000.0,
        opex_limit_per_month_rub=350_000.0,
        total_limit_rub=12_000_000.0,
        horizon_months=12,
        demand_scenario=DemandScenario.BASE,
    ),
    BudgetScenario(
        id="budget-high",
        name="Расширенный (25 млн ₽)",
        capex_limit_rub=18_000_000.0,
        opex_limit_per_month_rub=600_000.0,
        total_limit_rub=25_000_000.0,
        horizon_months=12,
        demand_scenario=DemandScenario.HIGH,
    ),
]

BUDGET_BY_ID: dict[str, BudgetScenario] = {b.id: b for b in BUDGET_SCENARIOS}

# ---------------------------------------------------------------------------
# Экипажи (демо)
# ---------------------------------------------------------------------------

CREW: list[CrewMember] = [
    CrewMember(
        id="crew-01", name="Пилот Иванов", role="pilot",
        base_port_id="port-korsakov-main",
        qualified_types=["uas-small-5kg", "uas-medium-20kg"],
        max_simultaneous=2, hourly_rate_rub=2_000.0,
    ),
    CrewMember(
        id="crew-02", name="Пилот Петров", role="pilot",
        base_port_id="port-chekhov",
        qualified_types=["uas-small-5kg"],
        max_simultaneous=1, hourly_rate_rub=1_800.0,
    ),
]


# ---------------------------------------------------------------------------
# Синтетический гребень для правила V1.0 «поток × гребень» (§4 архитектуры)
# ---------------------------------------------------------------------------
from app.terrain import RidgeSegment  # noqa: E402

RIDGES: list[RidgeSegment] = [
    RidgeSegment(
        id="ridge-demo-ns", name="синтетический гребень (север–юг) между Корсаковом и Чеховом",
        p1=(46.55, 142.93), p2=(46.88, 142.93),
        note="Демонстрационный профиль по образцу стенда спецификации; реальный рельеф и "
             "пригодность окна подтверждает эксплуатант.",
    ),
]
