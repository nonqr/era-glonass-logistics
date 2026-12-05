"""Автоматизированная проверка демонстрационного сценария Якутска."""
import pytest
from app.pipeline import run_pipeline
from app.domain_v3 import BudgetScenario, DemandScenario


def test_yakutsk_demo_scenario():
    """Полный демонстрационный сценарий Якутска из DEMO_SCENARIO.md."""

    # Сценарий: бюджет 10M₽, Якутская область, декабрь (высокий спрос)
    result = run_pipeline(
        budget=BudgetScenario(
            id="yakutsk-demo",
            name="Якутский демонстрационный сценарий",
            capex_limit_rub=10_000_000,
            opex_limit_per_month_rub=350_000,
            total_limit_rub=10_350_000,
            horizon_months=1
        ),
        month=12,  # Декабрь
        scenario=DemandScenario.BASE,
        weather_id="calm",
        include_baseline=True,
        refine=True,
        time_limit_s=20
    )

    # 1. Территория и спрос загружены
    assert len(result["settlements"]) > 0, "Должны быть загружены поселения"
    assert result["demand"]["total_kg"] > 0, "Должен быть сформирован спрос"
    assert "medical" in result["demand"]["by_category"], "Должна быть категория medical"

    # 2. Стратегическое планирование
    dec = result["decision"]
    assert dec["solver_status"] in {"OPTIMAL", "FEASIBLE"}, f"Решатель: {dec['solver_status']}"
    assert len(dec["selected_port_ids"]) > 0, "Должны быть выбраны порты"

    fleet_total = sum(sum(v.values()) for v in dec["fleet_plan"].values())
    assert fleet_total > 0, "Должен быть сформирован парк"

    det = dec.get("details", {})
    assert det.get("capex_new_rub", 0) <= 10_000_000 * 1.01, "CAPEX не должен превышать лимит"
    assert det.get("opex_month_rub", 0) <= 350_000 * 1.01, "OPEX не должен превышать лимит"

    # 3. Оперативное управление
    ops = result["ops"]
    assert ops["cycles"] > 0, "Должны быть выполнены рейсы"
    assert ops["delivered_kg"] > 0, "Должен быть доставлен груз"
    assert ops.get("load_factor_pct", 0) > 0, "Загрузка флота должна быть положительной"
    assert ops.get("var_cost_rub", 0) > 0, "Переменные затраты должны быть положительными"

    # 4. Сравнение с базовой стратегией
    assert "baseline" in result, "Должна быть базовая стратегия"
    base = result["baseline"]
    base_ops = base["ops"]

    # Оптимизированная стратегия не должна быть значительно хуже базовой
    assert ops["delivered_kg"] >= base_ops["delivered_kg"] * 0.7, \
        f"Оптимизация значительно хуже базовой: {ops['delivered_kg']:.0f} vs {base_ops['delivered_kg']:.0f} кг"

    # 5. KPI корректны
    kpi = result.get("kpi", {})
    assert kpi, "Должны быть рассчитаны KPI"
    vals = kpi.get("values", {})
    assert vals.get("delivered_kg_month", 0) > 0, "KPI должны показывать доставленный груз"

    # 6. Экономический эффект
    effect = kpi["items"].get("effect_vs_baseline", {}).get("value", {})
    assert effect is not None, "Должен быть рассчитан экономический эффект"
    assert "delta_served_pp" in effect, "Эффект должен содержать изменение обслуживания"

    print(f"\n{'='*70}")
    print("ДЕМОНСТРАЦИОННЫЙ СЦЕНАРИЙ ЯКУТСКА - ПРОЙДЕН")
    print(f"{'='*70}")
    print(f"Поселений: {len(result['settlements'])}")
    print(f"Спрос: {result['demand']['total_kg']:.0f} кг")
    print(f"Портов: {len(dec['selected_port_ids'])}")
    print(f"Парк: {fleet_total} бортов")
    print(f"CAPEX: {det.get('capex_new_rub', 0)/1e6:.2f} млн руб")
    print(f"OPEX: {det.get('opex_month_rub', 0)/1e3:.0f} тыс. руб/мес")
    print(f"Рейсов: {ops['cycles']}")
    print(f"Доставлено: {ops['delivered_kg']:.0f} кг ({ops.get('load_factor_pct', 0):.1f}% загрузка)")
    print(f"Базовая: {base_ops['delivered_kg']:.0f} кг")
    improvement = ((ops['delivered_kg'] - base_ops['delivered_kg']) / base_ops['delivered_kg'] * 100) if base_ops['delivered_kg'] > 0 else 0
    print(f"Улучшение: {improvement:+.1f}%")
    print(f"{'='*70}")
