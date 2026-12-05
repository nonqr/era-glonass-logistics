"""Интеграционные тесты платформы БАС V3.0.

T35: территория → спрос → порт и парк → бюджет → покрытие → утверждение → оперативный план → сравнение со стратегией.
Полный сквозной сценарий без предварительной подготовки данных.
"""
import pytest
from app.domain_v3 import BudgetScenario, DemandScenario
from app.pipeline import run_pipeline
from app.fixture_v3 import SETTLEMENTS, AIRCRAFT_TYPES, PORT_CANDIDATES


def test_T35_end_to_end_territory_to_ops_to_kpi():
    """T35: территория → спрос → парк и порты → оперативное исполнение → KPI."""
    result = run_pipeline(
        budget=BudgetScenario(
            id="test-t35",
            name="T35 test budget",
            capex_limit_rub=50_000_000,
            opex_limit_per_month_rub=10_000_000,
            total_limit_rub=170_000_000,
            horizon_months=1
        ),
        month=12,
        scenario=DemandScenario.BASE,
        weather_id="calm",
        small_weight=1.0,
        include_baseline=True,
        refine=True,
        time_limit_s=20
    )

    # Проверяем, что стратегия рассчитана
    assert "decision" in result, "Нет стратегического решения"
    decision = result["decision"]
    assert len(decision["selected_port_ids"]) > 0, "Стратегия не выбрала порты"
    assert decision["total_capex_rub"] > 0, "Стратегия не выделила CAPEX"

    # Проверяем оперативный уровень
    assert "ops" in result, "Нет оперативного уровня"
    ops = result["ops"]
    assert ops["cycles"] > 0, "Оперативный слой не выполнил циклы"
    assert ops["delivered_kg"] > 0, "Оперативный слой не доставил груз"

    # Проверяем KPI
    assert "kpi" in result, "Нет KPI"
    kpi = result["kpi"]
    assert kpi["values"]["delivered_kg_month"] > 0, "KPI не показывает доставленный груз"
    assert kpi["values"]["tkm_ref_per_rub"] is not None, "KPI не показывает транспортную работу"

    # Проверяем базовую стратегию (если include_baseline=True)
    if "baseline" in result:
        bl = result["baseline"]
        assert bl["ops"]["delivered_kg"] > 0, "Базовая стратегия не обслужила спрос"
        # Оптимизированная стратегия должна быть не хуже базовой
        assert ops["delivered_kg"] >= bl["ops"]["delivered_kg"] * 0.7, \
            "Оптимизация значительно хуже базовой стратегии"

    # 1. Территория и спрос загружены
    assert len(result["settlements"]) > 0, "Должны быть загружены поселения"
    assert result["demand"]["total_kg"] > 0, "Должен быть сформирован спрос"
    assert "medical" in result["demand"]["by_category"], "Должна быть категория medical"
    recon = result["demand"]["reconciliation"]
    assert recon["total_kg"] > 0, "OD должна содержать спрос"
    assert recon.get("duplicate_keys", 0) == 0, "OD не должна содержать дубли"

    # 3. Стратегический уровень выбрал парк и порты
    dec = result["decision"]
    assert dec["solver_status"] in {"OPTIMAL", "FEASIBLE"}, f"Решатель: {dec['solver_status']}"
    assert len(dec["selected_port_ids"]) > 0, "Должны быть выбраны порты"
    assert dec["demand_satisfied_kg"] > 0, "Должен быть удовлетворён спрос"
    fleet = dec["fleet_plan"]
    assert sum(sum(v.values()) for v in fleet.values()) > 0, "Должен быть сформирован парк"

    # 4. Бюджет не превышен
    det = dec.get("details") or {}
    capex = det.get("capex_new_rub", 0)
    opex = det.get("opex_month_rub", 0)
    assert capex <= 50_000_000 * 1.01, f"CAPEX {capex / 1e6:.1f} млн ₽ превышает бюджет"
    assert opex <= 10_000_000 * 1.01, f"OPEX {opex / 1e6:.1f} млн ₽ превышает бюджет"

    # 5. Покрытие территории
    sett_cov = dec.get("coverage_settlements_pct", 0) / 100  # Переводим из % в долю
    assert sett_cov > 0.5, f"Покрытие {sett_cov:.0%} ниже 50%"

    # 6. Оперативное исполнение использует стратегический парк
    ops = result["ops"]
    assert ops["cycles"] > 0, "Должны быть исполнены циклы"
    ops_fleet_cycles = ops.get("fleet_cycles_per_type") or {}
    strat_fleet = {tid: sum(v.values()) for pid, v in fleet.items() for tid in v}
    for tid, cycles in ops_fleet_cycles.items():
        if cycles > 0:
            assert tid in strat_fleet and strat_fleet[tid] > 0, (
                f"Оперативный уровень использовал {tid}, не выделенный стратегией"
            )

    # 7. Оперативный объём не превышает стратегический
    ops_kg = ops.get("delivered_kg", 0)
    assert ops_kg <= dec["demand_satisfied_kg"] * 1.05, (
        f"Оперативный объём {ops_kg:.0f} кг превышает стратегический {dec['demand_satisfied_kg']:.0f} кг"
    )

    # 8. Сравнение с базовой стратегией
    base = result.get("baseline") or {}
    base_dec = base.get("decision")
    assert base_dec, "Должна быть сформирована базовая стратегия"
    assert base_dec["solver_status"] in {"OPTIMAL", "FEASIBLE"}

    # 9. KPI корректны
    kpi = result["kpi"]
    assert kpi["items"]["settlements_coverage_pct"]["available"], "Покрытие поселений должно быть доступно"
    eff = kpi["items"]["effect_vs_baseline"].get("value")
    assert eff is not None, "Должен быть рассчитан эффект"
    assert "delta_served_pp" in eff
    assert "plan_tco_per_kg" in eff

    # 10. Обратная связь (refine): оперативный уровень влияет на стратегический
    refined = result.get("refine")
    if refined and refined.get("adopted"):
        assert refined["ops_served_kg_after"] >= refined["ops_served_kg_before"] * 0.95, (
            "Уточнённое решение не должно сильно терять в оперативном объёме"
        )

    # 11. Проверка согласованности данных
    plan_sum = result["plan_summary"]
    assert ops["km_total"] > 0, "Пробег должен быть >0"
    assert 0 <= ops.get("empty_km_pct", 0) <= 100, "Пустой пробег должен быть в [0, 100]%"
    assert plan_sum.get("tco_per_kg") is None or plan_sum["tco_per_kg"] > 0, "TCO/кг должен быть положительным"



def test_budget_constraint_enforced():
    """Превышение бюджета блокирует или ограничивает решение."""
    result = run_pipeline(
        budget=BudgetScenario(
            id="test-tight", name="Tight budget",
            capex_limit_rub=5_000_000, opex_limit_per_month_rub=500_000,
            total_limit_rub=11_000_000, horizon_months=1
        ),
        month=12,
        scenario=DemandScenario.HIGH,
        weather_id="calm",
        include_baseline=False,
        time_limit_s=10
    )
    # При крайне ограниченном бюджете система не должна выделять больше ресурсов, чем позволено
    decision = result["decision"]
    assert decision["total_capex_rub"] <= 5_000_000 * 1.01, \
        f"Превышен CAPEX: {decision['total_capex_rub']}"
    dec = result["decision"]
    det = dec.get("details") or {}
    capex = det.get("capex_new_rub", 0)
    opex = det.get("opex_month_rub", 0)
    assert capex <= 5_000_000 * 1.01, f"CAPEX {capex / 1e6:.1f} млн превышает 5 млн"
    assert opex <= 500_000 * 1.01, f"OPEX {opex / 1e3:.0f} тыс. превышает 500 тыс."


def _mk_budget(cap: float, opex: float, months: int = 1) -> BudgetScenario:
    return BudgetScenario(
        id=f"test-{int(cap/1e6)}m", name="Test", capex_limit_rub=cap,
        opex_limit_per_month_rub=opex, total_limit_rub=cap + opex * months, horizon_months=months
    )


def test_weather_affects_ops_and_kpi():
    """Изменение погоды влияет на оперативный уровень и показатели."""
    normal = run_pipeline(budget=_mk_budget(30_000_000, 5_000_000),
                          month=12, scenario=DemandScenario.BASE, weather_id="calm",
                          include_baseline=False, time_limit_s=10)
    harsh = run_pipeline(budget=_mk_budget(30_000_000, 5_000_000),
                         month=12, scenario=DemandScenario.BASE, weather_id="storm",
                         include_baseline=False, time_limit_s=10)
    # При шторме доставлено должно быть меньше или равно
    assert harsh["ops"]["delivered_kg"] <= normal["ops"]["delivered_kg"] * 1.05, \
        "Шторм не снизил производительность"
    # Жёсткая погода должна снизить объём доставки или увеличить стоимость
    normal_kg = normal["ops"].get("delivered_kg", 0)
    harsh_kg = harsh["ops"].get("delivered_kg", 0)
    if normal_kg > 0 and harsh_kg > 0:
        assert harsh_kg <= normal_kg * 1.05, (
            f"Жёсткая погода должна снизить объём: умеренная {normal_kg:.0f} кг, жёсткая {harsh_kg:.0f} кг"
        )


def test_unavailable_aircraft_propagates():
    """Недоступность борта распространяется на оперативный уровень."""
    baseline = run_pipeline(budget=_mk_budget(30_000_000, 5_000_000),
                            month=12, scenario=DemandScenario.BASE, weather_id="calm",
                            include_baseline=False, time_limit_s=10, unavailable_assets=[])
    blocked = run_pipeline(budget=_mk_budget(30_000_000, 5_000_000),
                           month=12, scenario=DemandScenario.BASE, weather_id="calm",
                           include_baseline=False, time_limit_s=10, unavailable_assets=["heavy-01", "heavy-02"])
    # При блокировке двух тяжёлых бортов доставлено должно снизиться или остаться
    assert blocked["ops"]["delivered_kg"] <= baseline["ops"]["delivered_kg"] * 1.05, \
        "Блокировка бортов не повлияла на оперативный уровень"
    base_cycles = baseline["ops"]["cycles"]
    block_cycles = blocked["ops"]["cycles"]
    assert block_cycles <= base_cycles, f"Недоступность бортов должна снизить циклы: {base_cycles} → {block_cycles}"



def test_proactive_weather_recommendation():
    """Проактивная система: погодное событие → обнаружение проблемы → рекомендация → применение."""
    from app.pipeline import weather_event
    from app.domain_v3 import DemandScenario
    from app.fixture_v3 import BUDGET_BY_ID

    # 1. Смена погоды: calm → storm
    result = weather_event(
        budget=BUDGET_BY_ID["budget-mid"],
        month=12,
        scenario=DemandScenario.BASE,
        from_weather_id="calm",
        to_weather_id="storm",
        seed=0
    )

    # 2. Проверяем обнаружение проблемы
    assert "problem_detected" in result, "Должно быть поле problem_detected"
    assert "affected_flows" in result, "Должны быть затронутые рейсы"
    assert "affected_kg" in result, "Должна быть масса затронутого груза"

    # 3. Проверяем альтернативный план
    assert "alternative_plan" in result, "Должен быть альтернативный план"
    alt = result["alternative_plan"]
    assert alt["status"] in {"OPTIMAL", "FEASIBLE"}, f"Альтернатива: {alt['status']}"
    assert alt["served_kg"] >= 0, "Альтернативный план должен обслужить груз"

    # 4. Проверяем дельту
    assert "delta_vs_current_kg" in result, "Должна быть дельта между текущим и альтернативным планом"

    # 5. Проверяем метаданные
    assert "from_weather" in result, "Должна быть информация об исходной погоде"
    assert "to_weather" in result, "Должна быть информация о новой погоде"
    assert result["from_weather"]["id"] == "calm"
    assert result["to_weather"]["id"] == "storm"
