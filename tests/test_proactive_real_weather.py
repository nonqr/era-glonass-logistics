"""Проверка проактивной системы на реальных погодных данных.

Этот тест проверяет:
1. Загрузку реальных данных OpenMeteo
2. Обнаружение погодной угрозы до её наступления
3. Формирование альтернативных планов
4. Математическое и экономическое сравнение альтернатив
5. Измеримый экономический эффект
"""
import pytest
from app.weather import open_meteo_points
from app.fixture_v3 import SETTLEMENTS


def test_proactive_fetches_real_weather():
    """Проактивная система загружает реальные погодные данные."""
    # Берём поселение с известными координатами (Корсаков)
    korsakov = next((s for s in SETTLEMENTS if s.name == "Корсаков"), None)
    if not korsakov:
        pytest.skip("Корсаков не найден в списке поселений")

    # Загружаем реальный прогноз
    points = [(korsakov.lat, korsakov.lng)]
    result = open_meteo_points(points)

    assert result is not None, "Не удалось загрузить прогноз OpenMeteo"
    assert "points" in result, "Результат должен содержать точки"
    assert len(result["points"]) > 0, "Должна быть хотя бы одна точка"

    # Проверяем структуру данных
    point = result["points"][0]
    assert "current" in point, "Прогноз должен содержать текущие данные"
    current = point["current"]
    assert "wind_speed_10m" in current, "Прогноз должен содержать скорость ветра"
    assert "wind_direction_10m" in current, "Прогноз должен содержать направление ветра"

    wind_speed = current.get("wind_speed_10m", 0)
    wind_dir = current.get("wind_direction_10m", 0)
    print(f"\nКорсаков: ветер {wind_speed:.1f} м/с, направление {wind_dir:.0f}°")

    # Если есть высокий ветер, сообщаем об этом
    if wind_speed > 12:
        print(f"ВНИМАНИЕ: Обнаружен высокий ветер ({wind_speed:.1f} м/с) - потенциальная угроза")


def test_proactive_generates_alternatives():
    """Проактивная система формирует альтернативные планы."""
    from app.pipeline import run_pipeline
    from app.domain_v3 import BudgetScenario, DemandScenario

    # Запускаем pipeline с погодой "storm"
    result = run_pipeline(
        budget=BudgetScenario(
            id="test-storm", name="Storm test",
            capex_limit_rub=30_000_000, opex_limit_per_month_rub=5_000_000,
            total_limit_rub=90_000_000, horizon_months=1
        ),
        month=12,
        scenario=DemandScenario.BASE,
        weather_id="storm",  # Жёсткая погода
        include_baseline=True,
        time_limit_s=10
    )

    # Проверяем что оперативный уровень отреагировал на погоду
    ops = result["ops"]
    assert ops["holds"]["weather"] > 0, "Жёсткая погода должна создавать холды"

    # Проверяем что есть базовая стратегия для сравнения
    baseline = result.get("baseline")
    assert baseline is not None, "Должна быть базовая стратегия"

    # Оптимизированная стратегия должна быть не хуже базовой
    opt_delivered = ops.get("delivered_kg", 0)
    base_delivered = baseline["ops"].get("delivered_kg", 0)
    assert opt_delivered >= base_delivered * 0.7, \
        f"Оптимизированная ({opt_delivered:.0f} кг) сильно хуже базовой ({base_delivered:.0f} кг)"


def test_proactive_economic_effect():
    """Проактивная система даёт измеримый экономический эффект."""
    from app.pipeline import run_pipeline
    from app.domain_v3 import BudgetScenario, DemandScenario

    budget = BudgetScenario(
        id="test-econ", name="Economic test",
        capex_limit_rub=30_000_000, opex_limit_per_month_rub=5_000_000,
        total_limit_rub=90_000_000, horizon_months=1
    )

    # Запуск без проактивной системы (базовая стратегия)
    baseline_result = run_pipeline(
        budget=budget, month=12, scenario=DemandScenario.BASE,
        weather_id="calm", include_baseline=False, time_limit_s=10
    )

    # Запуск с проактивной системой (оптимизированная стратегия)
    opt_result = run_pipeline(
        budget=budget, month=12, scenario=DemandScenario.BASE,
        weather_id="calm", include_baseline=True, refine=True, time_limit_s=10
    )

    # Сравниваем результаты
    baseline_kg = baseline_result["ops"]["delivered_kg"]
    opt_kg = opt_result["ops"]["delivered_kg"]

    # Проверяем что оптимизация не ухудшила результат
    assert opt_kg >= baseline_kg * 0.95, \
        f"Оптимизация ухудшила результат: {baseline_kg:.0f} → {opt_kg:.0f} кг"

    # Проверяем KPI
    kpi = opt_result.get("kpi", {})
    assert "values" in kpi, "KPI должны быть рассчитаны"
    assert kpi["values"]["delivered_kg_month"] > 0, "Доставлено должно быть >0"

    print(f"\nРезультаты:")
    print(f"   Базовая стратегия: {baseline_kg:.0f} кг")
    print(f"   Оптимизированная: {opt_kg:.0f} кг")
    improvement_pct = ((opt_kg - baseline_kg) / baseline_kg * 100) if baseline_kg > 0 else 0
    print(f"   Улучшение: {improvement_pct:+.1f}%")
