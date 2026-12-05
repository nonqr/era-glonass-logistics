"""Доменные модели V3.0: территория, поселения, прогноз спроса,
каталог БАС, дронопорты, сетевой план и экономика.

Соглашения (наследует от V2.0):
- Время UTC ISO-8601 ("2026-12-05T08:00:00Z").
- Масса в килограммах (стратегический уровень), граммы — в оперативном.
- UNKNOWN — явный статус при отсутствии данных, не 0 и не PASS.
- Провенанс: source, observed_at, available_at, quality у каждого значения.
- Проектный порт не бронируется до подтверждения ввода.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Общие перечисления
# ---------------------------------------------------------------------------


class PowerStatus(str, Enum):
    PASS = "PASS"       # 220 В подтверждено с достаточной мощностью
    FAIL = "FAIL"       # явное отсутствие или отказ
    UNKNOWN = "UNKNOWN" # данных нет — нельзя считать PASS


class PortStatus(str, Enum):
    CANDIDATE = "candidate"     # проектный кандидат
    APPROVED = "approved"       # одобрен к строительству
    ACTIVE = "active"           # введён в эксплуатацию
    INACTIVE = "inactive"       # выведен из эксплуатации


class UASClass(str, Enum):
    SMALL = "small"       # 0 < payload ≤ 10 кг
    MEDIUM = "medium"     # 10 < payload ≤ 50 кг
    LARGE = "large"       # 50 < payload ≤ 150 кг


class SettlementSize(str, Enum):
    MICRO = "micro"       # < 500 жителей
    SMALL = "small"       # 500 – 2 000
    MEDIUM = "medium"     # 2 000 – 20 000
    LARGE = "large"       # > 20 000


class DemandScenario(str, Enum):
    LOW = "low"
    BASE = "base"
    HIGH = "high"


class SolverStatus(str, Enum):
    OPTIMAL = "OPTIMAL"
    FEASIBLE = "FEASIBLE"
    INFEASIBLE = "INFEASIBLE"
    UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# Территория и поселения
# ---------------------------------------------------------------------------


class Settlement(BaseModel):
    """Населённый пункт — источник и получатель спроса."""
    id: str
    name: str
    lat: float
    lng: float
    population: int                     # зафиксировать дату переписи
    size: SettlementSize
    remote: bool = False                # труднодоступное
    has_ground_access: bool = True      # наземный транспорт
    medical_facility: bool = False      # мед. учреждение (повышает спрос)
    candidate_landing_sites: int = 1    # числов безопасных площадок
    source: str = "synthetic"
    population_date: str = "2020"
    notes: Optional[str] = None


class Territory(BaseModel):
    """Территория проектирования сети."""
    id: str
    name: str
    region: str
    settlements: List[Settlement] = Field(default_factory=list)
    source: str = "synthetic"
    version: str = "1.0"


# ---------------------------------------------------------------------------
# Прогноз спроса
# ---------------------------------------------------------------------------


class DemandForecast(BaseModel):
    """Прогноз среднемесячного спроса OD i→j для категории g в сценарии s."""
    origin_id: str
    destination_id: str
    category: str                           # medical | cargo | postal | commercial
    scenario: DemandScenario
    month: int                              # 1–12
    demand_kg: float                        # D[i,j,g,m,s], кг/месяц
    demand_orders: float                    # λ — математическое ожидание заявок
    mean_mass_kg: float                     # средняя масса одной заявки
    peak_factor: float = 1.5               # пиковый месячный множитель
    source: str = "parametric_model"
    version: str = "1.0"
    notes: Optional[str] = None             # если синтетика — явно указать


class DemandParameters(BaseModel):
    """Коэффициенты модели спроса: q — кг/чел/месяц по категории."""
    category: str
    q_base_kg_per_person: float             # базовый спрос
    q_medical_boost: float = 0.5           # прибавка для поселений с медучреждением
    q_remote_boost: float = 0.3            # прибавка для труднодоступных
    org_demand_kg: float = 0.0             # D_org: дополнительный спрос организаций
    seasonality: Dict[int, float] = Field( # k_season по месяцам (1–12)
        default_factory=lambda: {m: 1.0 for m in range(1, 13)})
    low_factor: float = 0.6
    high_factor: float = 1.5
    source: str = "assumption"


# ---------------------------------------------------------------------------
# Каталог БАС
# ---------------------------------------------------------------------------


class AircraftType(BaseModel):
    """Паспорт модели БАС — общий для всех экземпляров данного типа."""
    id: str
    name: str
    manufacturer: str = "unknown"
    uas_class: UASClass
    max_payload_kg: float                   # жёсткий предел, из паспорта
    mtom_kg: float                         # максимальная взлётная масса
    # Дальность (зависит от нагрузки): кусочная линейная [(payload_kg, range_km)]
    range_payload_curve: List[Tuple[float, float]] = Field(default_factory=list)
    cruise_mps: float = 15.0               # крейсерская скорость, м/с
    battery_wh: float = 500.0              # номинальная ёмкость АКБ
    max_wind_mps: float = 10.0             # из паспорта оператора
    max_gust_mps: float = 14.0
    min_visibility_m: float = 500.0
    temp_range_c: Tuple[float, float] = (-20.0, 45.0)
    charge_time_min: float = 60.0          # от 20% до 100% (типично)
    landing_pad_m: float = 2.0             # минимальный размер площадки
    unit_capex_rub: float = 1_000_000.0    # закупочная цена
    service_cost_per_hour_rub: float = 500.0  # переменные затраты ТО, ₽/л·ч
    crew_per_flight: int = 1               # минимально необходимый персонал
    max_range_m: float = 50_000.0          # максимальная дальность (метры)
    source: str = "synthetic_passport"
    notes: Optional[str] = None


class ComponentState(BaseModel):
    """Состояние компонента БАС — наработка, диагностика, ресурс."""
    component: str           # battery | motor | propeller | bearing | esc | frame | nav | comms | cargo_mechanism
    hours: float = 0.0
    cycles: int = 0
    limit_hours: Optional[float] = None
    limit_cycles: Optional[int] = None
    health_pct: float = 100.0  # 0–100, аналитический индекс
    critical_defect: bool = False
    last_inspection: Optional[str] = None  # UTC ISO
    next_maintenance: Optional[str] = None
    source: str = "manual_inspection"
    notes: Optional[str] = None


class FleetAsset(BaseModel):
    """Индивидуальный экземпляр БАС с техническим паспортом."""
    id: str
    aircraft_type_id: str
    registration: str = ""
    home_port_id: str
    current_port_id: str
    status: str = "available"      # available | in_maintenance | grounded | decommissioned
    battery_soc_pct: float = 100.0  # State of Charge
    battery_soh_pct: float = 100.0  # State of Health
    components: List[ComponentState] = Field(default_factory=list)
    total_hours: float = 0.0
    total_flights: int = 0
    acquired: Optional[str] = None  # дата ввода / закупки
    is_existing: bool = False       # уже в парке (не новая закупка)
    capex_already_paid: bool = False  # не включать в новый CAPEX
    source: str = "operator_data"
    notes: Optional[str] = None

    @property
    def health_index(self) -> float:
        """H = среднее по компонентам; не заменяет допуск."""
        if not self.components:
            return self.battery_soh_pct
        weights = {"battery": 3, "motor": 2, "propeller": 1, "bearing": 1,
                   "esc": 1, "frame": 1, "nav": 2, "comms": 1, "cargo_mechanism": 1}
        total_w, total_wh = 0.0, 0.0
        for c in self.components:
            w = weights.get(c.component, 1)
            total_w += w
            total_wh += w * c.health_pct
        return round(total_wh / total_w, 1) if total_w > 0 else 100.0

    @property
    def has_critical_defect(self) -> bool:
        return any(c.critical_defect for c in self.components)

    def available_energy_wh(self, aircraft_type: AircraftType) -> float:
        """Доступная энергия с учётом SoC, SoH."""
        return aircraft_type.battery_wh * (self.battery_soc_pct / 100.0) * (self.battery_soh_pct / 100.0)


# ---------------------------------------------------------------------------
# Дронопорт и инфраструктура
# ---------------------------------------------------------------------------


class PortCandidate(BaseModel):
    """Кандидатная точка размещения дронопорта."""
    id: str
    name: str
    settlement_id: str
    lat: float
    lng: float
    power_220v: PowerStatus
    available_power_kw: Optional[float] = None
    charger_slots: int = 0
    landing_slots: int = 2
    compatible_classes: List[UASClass] = Field(default_factory=list)
    capex_rub: float = 500_000.0
    opex_per_month_rub: float = 30_000.0
    can_charge: bool = False
    status: PortStatus = PortStatus.CANDIDATE
    source: str = "assessment"
    notes: Optional[str] = None

    def validate_charger(self, aircraft_type: "AircraftType") -> bool:
        if not self.can_charge:
            return False
        if self.power_220v != PowerStatus.PASS:
            return False
        if aircraft_type.uas_class not in self.compatible_classes:
            return False
        return self.charger_slots >= 1


# ---------------------------------------------------------------------------
# Экипажи
# ---------------------------------------------------------------------------


class CrewMember(BaseModel):
    id: str
    name: str
    role: str
    base_port_id: str
    qualified_types: List[str] = Field(default_factory=list)
    shift_start_utc: Optional[str] = None
    shift_end_utc: Optional[str] = None
    max_simultaneous: int = 1
    hourly_rate_rub: float = 1_500.0
    source: str = "operator_data"


# ---------------------------------------------------------------------------
# Бюджетный сценарий и сетевой план
# ---------------------------------------------------------------------------


class BudgetScenario(BaseModel):
    id: str
    name: str
    capex_limit_rub: float
    opex_limit_per_month_rub: float
    total_limit_rub: float
    horizon_months: int = 12
    demand_scenario: DemandScenario = DemandScenario.BASE
    notes: Optional[str] = None


class NetworkDecision(BaseModel):
    selected_port_ids: List[str] = Field(default_factory=list)
    fleet_plan: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    total_capex_rub: float = 0.0
    total_opex_per_month_rub: float = 0.0
    solver_status: SolverStatus = SolverStatus.UNKNOWN
    objective_vector: List[float] = Field(default_factory=list)
    gap_pct: Optional[float] = None
    runtime_ms: int = 0
    demand_satisfied_kg: float = 0.0
    demand_total_kg: float = 0.0
    coverage_pct: float = 0.0
    coverage_settlements_pct: float = 0.0
    uncovered_settlements: List[str] = Field(default_factory=list)
    tkm_ref: float = 0.0
    cost_per_kg_rub: Optional[float] = None
    cost_per_tkm_rub: Optional[float] = None
    kg_per_km: Optional[float] = None
    explanations: List[str] = Field(default_factory=list)
    excluded_candidates: Dict[str, str] = Field(default_factory=dict)
    details: Dict[str, Any] = Field(default_factory=dict)   # расширенные результаты расчёта
    version: str = "2.0"


class NetworkPlan(BaseModel):
    id: str
    territory_id: str
    budget_scenario_id: str
    decision: NetworkDecision
    created_at_utc: str
    status: str = "draft"
    notes: Optional[str] = None


# ---------------------------------------------------------------------------
# Экономика и KPI
# ---------------------------------------------------------------------------


class CostLedger(BaseModel):
    capex_rub: float = 0.0
    opex_energy_rub: float = 0.0
    opex_crew_rub: float = 0.0
    opex_port_service_rub: float = 0.0
    opex_fleet_service_rub: float = 0.0
    opex_handling_rub: float = 0.0
    opex_software_rub: float = 0.0
    opex_other_rub: float = 0.0
    expected_delay_loss_rub: float = 0.0
    expected_non_delivery_loss_rub: float = 0.0
    sla_penalty_rub: float = 0.0
    horizon_months: int = 12

    @property
    def total_opex_rub(self) -> float:
        return (self.opex_energy_rub + self.opex_crew_rub + self.opex_port_service_rub
                + self.opex_fleet_service_rub + self.opex_handling_rub
                + self.opex_software_rub + self.opex_other_rub)

    @property
    def total_cash_rub(self) -> float:
        return self.capex_rub + self.total_opex_rub

    @property
    def total_expected_losses_rub(self) -> float:
        return (self.expected_delay_loss_rub + self.expected_non_delivery_loss_rub
                + self.sla_penalty_rub)

    @property
    def tco_rub(self) -> float:
        return self.total_cash_rub + self.total_expected_losses_rub


class KPIReport(BaseModel):
    demand_total_kg: float = 0.0
    demand_served_kg: float = 0.0
    demand_served_pct: float = 0.0
    demand_served_pct_weighted: float = 0.0
    demand_ontime_pct: float = 0.0
    population_total: int = 0
    population_covered: int = 0
    population_coverage_pct: float = 0.0
    settlements_total: int = 0
    settlements_covered: int = 0
    settlements_coverage_pct: float = 0.0
    small_settlements_coverage_pct: float = 0.0
    tkm_ref: float = 0.0
    tkm_actual: float = 0.0
    total_km: float = 0.0
    empty_km_pct: float = 0.0
    kg_per_km: Optional[float] = None
    cost_per_kg_rub: Optional[float] = None
    cost_per_tkm_rub: Optional[float] = None
    cost_per_km_rub: Optional[float] = None
    budget_utilization_pct: float = 0.0
    fleet_utilization_pct: float = 0.0
    baseline_demand_served_pct: Optional[float] = None
    baseline_cost_per_kg_rub: Optional[float] = None
    notes: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Параметрическая надёжность (Вейбулл)
# ---------------------------------------------------------------------------


class WeibullParams(BaseModel):
    component: str
    eta: float
    beta: float
    source: str = "scenario_assumption"
    notes: str = "Сценарные параметры; реальная калибровка требует данных."


def weibull_conditional_failure(eta: float, beta: float,
                                current_hours: float, delta_hours: float) -> float:
    """p = 1 − exp(−[(a+Δa)^β − a^β] / η^β). При Δa=0 → p=0."""
    import math
    if eta <= 0 or beta <= 0 or delta_hours < 0:
        raise ValueError(f"eta={eta}, beta={beta}, delta={delta_hours}")
    if delta_hours == 0:
        return 0.0
    a = max(current_hours, 0.0)
    term = ((a + delta_hours) / eta) ** beta - (a / eta) ** beta
    return 1.0 - math.exp(-term)


def system_failure_prob(component_probs: List[float]) -> float:
    """p_fail = 1 − Π(1 − p_j). Допущение: независимость."""
    p_success = 1.0
    for p in component_probs:
        p_success *= (1.0 - p)
    return 1.0 - p_success
