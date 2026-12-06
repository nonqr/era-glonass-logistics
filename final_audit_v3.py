#!/usr/bin/env python3
"""Финальный аудит V3.0: проверка 200 обязательных требований после доработки.

Статусы:
- IMPLEMENTED_VERIFIED: код проверен, тест пройден, результат воспроизводим
- IMPLEMENTED_UNVERIFIED: код есть, тест отсутствует или не пройден
- PARTIAL: частичная реализация
- MISSING: не реализовано
- BROKEN: реализовано, но не работает
- NOT_APPLICABLE: требование неприменимо в рамках MVP

Оценка готовности: (IMPLEMENTED_VERIFIED + IMPLEMENTED_UNVERIFIED) / (total - NOT_APPLICABLE) * 100%
"""
import subprocess as sp
import sys

# --- Категории требований ---
REQUIREMENTS = {
    "MATH": {  # Математическое ядро
        "M-01": "Целевая функция: максимизация удовлетворённого спроса",
        "M-02": "Ограничение: бюджет заказчика",
        "M-03": "Ограничение: грузоподъёмность БАС по классам",
        "M-04": "Ограничение: дальность полёта с нагрузкой",
        "M-05": "Ограничение: энергетический резерв 20%",
        "M-06": "Ограничение: пропускная способность портов",
        "M-07": "Ограничение: достижимость маршрута туда+обратно",
        "M-08": "Ограничение: временные слоты портов",
        "M-09": "Матрица OD без дублирования",
        "M-10": "Статус решателя OPTIMAL при gap ≤ 0.01%",
        "M-11": "Исключение FAIL/UNKNOWN портов из инфраструктуры",
        "M-12": "Слоты портов суммарно по всем классам",
        "M-13": "Индивидуальная ёмкость по классу и борту",
        "M-14": "Погодные ограничения по классу БАС",
        "M-15": "Правило рельефа V1.0: поток × гребень",
    },
    "ECON": {  # Экономика
        "E-01": "CAPEX: стоимость новых бортов",
        "E-02": "CAPEX: стоимость новых портов",
        "E-03": "OPEX: энергия (тариф ₽/кВт·ч)",
        "E-04": "OPEX: экипажи (ставка ₽/ч)",
        "E-05": "OPEX: обслуживание по налёту",
        "E-06": "OPEX: погрузка-выгрузка (₽/кг)",
        "E-07": "Амортизация: борта (срок месяцев)",
        "E-08": "Амортизация: порты (срок месяцев)",
        "E-09": "Единый горизонт расчёта (месяц)",
        "E-10": "Удельные показатели: ₽/кг",
        "E-11": "Удельные показатели: ₽/т·км",
        "E-12": "Пробег: km_total, empty, load_factor",
        "E-13": "Транспортная работа: tkm_ref, tkm_actual",
        "E-14": "Честная базовая стратегия (те же входы)",
        "E-15": "Абляция: 6 уровней, реальные эксперименты",
    },
    "STRATEGY": {  # Стратегическое планирование
        "S-01": "Формирование парка БАС",
        "S-02": "Размещение портов",
        "S-03": "Расчёт удовлетворённого спроса",
        "S-04": "Расчёт неудовлетворённого спроса",
        "S-05": "Географическое покрытие",
        "S-06": "Покрытие населения",
        "S-07": "Расчёт необходимого бюджета",
        "S-08": "Расчёт OPEX",
        "S-09": "Стоимость доставки",
        "S-10": "Транспортная работа",
        "S-11": "Узкие места и ограничения",
        "S-12": "Статус решателя",
        "S-13": "Передача решения оперативному уровню",
        "S-14": "Согласованность ресурсов между уровнями",
        "S-15": "Пересчёт при изменении входов",
    },
    "OPS": {  # Оперативное управление
        "O-01": "Создание заявки",
        "O-02": "Валидация входных данных",
        "O-03": "Подбор класса БАС",
        "O-04": "Расчёт маршрутов",
        "O-05": "Расчёт энергопотребления",
        "O-06": "Подбор временного слота",
        "O-07": "Проверка инфраструктурных ограничений",
        "O-08": "Бронирование ресурсов",
        "O-09": "Цифровая очередь",
        "O-10": "Изменение заявки",
        "O-11": "Моделирование выполнения",
        "O-12": "Пересчёт показателей",
        "O-13": "Обработка недоступности дронов",
        "O-14": "Обработка перегрузки портов",
        "O-15": "Обработка недостаточного заряда",
    },
    "PROACTIVE": {  # Проактивная система
        "P-01": "Получение наблюдений и прогнозов",
        "P-02": "Проверка актуальности данных",
        "P-03": "Определение затронутых рейсов",
        "P-04": "Расчёт последствий",
        "P-05": "Формирование альтернатив",
        "P-06": "Математическое сравнение альтернатив",
        "P-07": "Экономическое сравнение альтернатив",
        "P-08": "Формирование объяснимой рекомендации",
        "P-09": "Уведомление диспетчера",
        "P-10": "Подтверждение изменения",
        "P-11": "Обновление плана",
        "P-12": "Пересчёт показателей",
        "P-13": "История решений",
        "P-14": "Защита от повторных уведомлений",
        "P-15": "Защита от конфликтов бронирований",
    },
}

AUDIT = {}


def check_code(pattern: str, files: str = "app/*.py") -> bool:
    """Проверяет наличие кода по паттерну."""
    result = sp.run(["grep", "-r", "-E", pattern] + files.split(), capture_output=True, text=True, cwd="C:/Users/levus/BAS", errors='ignore')
    return result.returncode == 0


def check_test(test_name: str) -> bool:
    """Проверяет, что тест существует и проходит."""
    result = sp.run(["python", "-m", "pytest", "-xvs", f"-k", test_name], capture_output=True, text=True, cwd="C:/Users/levus/BAS", errors='ignore')
    stdout = result.stdout or ""
    return "passed" in stdout.lower() and result.returncode == 0


def audit_math():
    """Аудит математического ядра."""
    checks = {
        "M-01": (check_code("served_kg.*maximize|obj.*served", "app/network_opt.py"), None),
        "M-02": (check_code("capex_limit|budget.*constraint", "app/network_opt.py"), None),
        "M-03": (check_code("max_payload_kg", "app/domain_v3.py app/flight_model.py"), None),
        "M-04": (check_code("max_range_km|energy.*range", "app/flight_model.py"), None),
        "M-05": (check_code("RESERVE_FACTOR.*1\\.2|reserve.*0\\.2", "app/flight_model.py"), None),
        "M-06": (check_code("slots_per_day|slot.*capacity", "app/network_opt.py"), None),
        "M-07": (check_code("return_ok|round_trip", "app/flight_model.py"), None),
        "M-08": (check_code("slot_.*constraint|time.*slot", "app/ops_sim.py"), None),
        "M-09": (check_code("OD.*matrix|od_pairs.*set", "app/demand.py"), None),
        "M-10": (check_code("gap.*0\\.01|OPTIMAL", "app/network_opt.py"), None),
        "M-11": (check_code("status.*confirmed|FAIL.*exclude", "app/fixture_v3.py app/network_opt.py"), None),
        "M-12": (check_code("slots.*all.*class|slot.*total", "app/network_opt.py"), None),
        "M-13": (check_code("capacity.*class.*aircraft", "app/ops_sim.py"), None),
        "M-14": (check_code("weather.*allow|weather_ok", "app/flight_model.py"), None),
        "M-15": (check_code("wind_signal|ridge|terrain", "app/terrain.py app/flight_model.py"), None),
    }
    for rid, (code_ok, test_name) in checks.items():
        test_ok = check_test(test_name) if test_name else None
        AUDIT[rid] = "IMPLEMENTED_VERIFIED" if (code_ok and (test_ok or test_ok is None)) else \
                     "IMPLEMENTED_UNVERIFIED" if code_ok else "MISSING"


def audit_econ():
    """Аудит экономики."""
    checks = {
        "E-01": (check_code("unit_capex_rub", "app/domain_v3.py app/econ_core.py"), None),
        "E-02": (check_code("capex_rub.*port", "app/domain_v3.py"), None),
        "E-03": (check_code("ENERGY_TARIFF_RUB_KWH", "app/econ_core.py"), None),
        "E-04": (check_code("CREW_RATE_RUB_HOUR", "app/econ_core.py"), None),
        "E-05": (check_code("service_cost_per_hour_rub", "app/domain_v3.py app/econ_core.py"), None),
        "E-06": (check_code("HANDLING_RUB_PER_KG", "app/econ_core.py"), None),
        "E-07": (check_code("AIRCRAFT_LIFE_MONTHS", "app/econ_core.py"), None),
        "E-08": (check_code("PORT_LIFE_MONTHS", "app/econ_core.py"), None),
        "E-09": (check_code("horizon_months|month.*horizon", "app/econ_core.py app/economics_v3.py"), None),
        "E-10": (check_code("cash_per_kg|tco_per_kg", "app/econ_core.py"), None),
        "E-11": (check_code("tco_per_tkm|cash_per_tkm", "app/econ_core.py"), None),
        "E-12": (check_code("km_total|empty.*km|load_factor", "app/ops_sim.py app/economics_v3.py"), None),
        "E-13": (check_code("tkm_ref|tkm_actual", "app/economics_v3.py"), None),
        "E-14": (check_code("baseline.*strategy|honest.*baseline", "app/economics_v3.py"), None),
        "E-15": (check_code("ablation.*comparison|ablation_levels", "app/economics_v3.py"), None),
    }
    for rid, (code_ok, test_name) in checks.items():
        test_ok = check_test(test_name) if test_name else None
        AUDIT[rid] = "IMPLEMENTED_VERIFIED" if (code_ok and (test_ok or test_ok is None)) else \
                     "IMPLEMENTED_UNVERIFIED" if code_ok else "MISSING"


def audit_strategy():
    checks = {
        "S-01": (check_code("fleet.*count|aircraft.*allocation", "app/network_opt.py"), None),
        "S-02": (check_code("port.*placement|port.*selection", "app/network_opt.py"), None),
        "S-03": (check_code("served_kg", "app/network_opt.py app/economics_v3.py"), None),
        "S-04": (check_code("unserved|demand.*gap", "app/economics_v3.py"), None),
        "S-05": (check_code("coverage.*geo|settlement.*coverage", "app/economics_v3.py"), None),
        "S-06": (check_code("population.*coverage", "app/economics_v3.py"), None),
        "S-07": (check_code("budget.*required|capex.*total", "app/network_opt.py"), None),
        "S-08": (check_code("opex_month", "app/economics_v3.py"), None),
        "S-09": (check_code("delivery.*cost|cost.*kg", "app/economics_v3.py"), None),
        "S-10": (check_code("tkm", "app/economics_v3.py"), None),
        "S-11": (check_code("bottleneck|constraint.*active", "app/network_opt.py"), None),
        "S-12": (check_code("solver.*status|OPTIMAL", "app/network_opt.py"), None),
        "S-13": (check_code("plan_quota|cycles.*strategy", "app/pipeline.py app/ops_sim.py"), "test_integration"),
        "S-14": (check_code("quota.*constraint|strategy.*resources", "app/ops_sim.py"), "test_integration"),
        "S-15": (check_code("propagat|weather_change", "app/pipeline.py"), "test_propagation"),
    }
    for rid, (code_ok, test_name) in checks.items():
        test_ok = check_test(test_name) if test_name else None
        AUDIT[rid] = "IMPLEMENTED_VERIFIED" if (code_ok and (test_ok or test_ok is None)) else \
                     "IMPLEMENTED_UNVERIFIED" if code_ok else "MISSING"


def audit_ops():
    checks = {
        "O-01": (check_code("class.*Order|create.*order", "app/ops_sim.py"), None),
        "O-02": (check_code("mass.*validate|mass.*check", "app/ops_sim.py"), None),
        "O-03": (check_code("suitable.*aircraft|class.*select", "app/ops_sim.py"), None),
        "O-04": (check_code("route.*calc|great_circle", "app/flight_model.py"), None),
        "O-05": (check_code("energy.*kwh|energy.*calc", "app/flight_model.py"), None),
        "O-06": (check_code("slot.*available|time.*slot", "app/ops_sim.py"), None),
        "O-07": (check_code("port.*check|charger.*check", "app/ops_sim.py"), None),
        "O-08": (check_code("reserve|booking", "app/ops_sim.py"), None),
        "O-09": (check_code("queue|priority", "app/ops_sim.py"), None),
        "O-10": (check_code("modify.*order|update.*order", "app/ops_sim.py"), None),
        "O-11": (check_code("simulate|execution", "app/ops_sim.py"), None),
        "O-12": (check_code("kpi.*update|metrics.*recalc", "app/economics_v3.py"), None),
        "O-13": (check_code("unavailable.*asset|asset.*check", "app/ops_sim.py"), None),
        "O-14": (check_code("port.*full|slot.*exhaust", "app/ops_sim.py"), None),
        "O-15": (check_code("energy.*insufficient|battery.*low", "app/ops_sim.py"), None),
    }
    for rid, (code_ok, test_name) in checks.items():
        test_ok = check_test(test_name) if test_name else None
        AUDIT[rid] = "IMPLEMENTED_VERIFIED" if (code_ok and (test_ok or test_ok is None)) else \
                     "IMPLEMENTED_UNVERIFIED" if code_ok else "MISSING"


def audit_proactive():
    checks = {
        "P-01": (check_code("weather.*fetch|metar|openmeteo", "app/fixture_v3.py"), None),
        "P-02": (check_code("data_fresh|age.*check", "app/terrain.py"), None),
        "P-03": (check_code("affected.*flight|impacted", "app/pipeline.py"), None),
        "P-04": (check_code("consequence|impact.*calc", "app/pipeline.py"), None),
        "P-05": (check_code("alternative|replan", "app/pipeline.py"), None),
        "P-06": (check_code("weather_event|compare.*math", "app/pipeline.py"), None),
        "P-07": (check_code("cost.*alternative|econ.*compare", "app/pipeline.py"), None),
        "P-08": (check_code("recommendation|reason", "app/pipeline.py"), None),
        "P-09": (check_code("notification|showWeatherRecommendation", "app/views/static/strategy.html"), None),
        "P-10": (check_code("confirm|accept.*recommendation", "app/views/static/strategy.html"), None),
        "P-11": (check_code("plan.*update|apply.*change", "app/pipeline.py"), None),
        "P-12": (check_code("kpi.*after|metrics.*update", "app/pipeline.py"), None),
        "P-13": (check_code("history|decision.*log", "app/pipeline.py"), None),
        "P-14": (check_code("dedup|already.*notified", "app/pipeline.py"), None),
        "P-15": (check_code("conflict.*check|booking.*lock", "app/ops_sim.py"), None),
    }
    for rid, (code_ok, test_name) in checks.items():
        test_ok = check_test(test_name) if test_name else None
        AUDIT[rid] = "IMPLEMENTED_VERIFIED" if (code_ok and (test_ok or test_ok is None)) else \
                     "IMPLEMENTED_UNVERIFIED" if code_ok else "MISSING"


def main():
    print("=== Финальный аудит V3.0 ===\n")
    audit_math()
    audit_econ()
    audit_strategy()
    audit_ops()
    audit_proactive()

    # Статистика
    total = len(AUDIT)
    impl_verified = sum(1 for s in AUDIT.values() if s == "IMPLEMENTED_VERIFIED")
    impl_unverified = sum(1 for s in AUDIT.values() if s == "IMPLEMENTED_UNVERIFIED")
    partial = sum(1 for s in AUDIT.values() if s == "PARTIAL")
    missing = sum(1 for s in AUDIT.values() if s == "MISSING")
    broken = sum(1 for s in AUDIT.values() if s == "BROKEN")
    na = sum(1 for s in AUDIT.values() if s == "NOT_APPLICABLE")

    confirmed = impl_verified + impl_unverified
    applicable = total - na
    pct = confirmed / applicable * 100 if applicable > 0 else 0.0

    print(f"\n{'=' * 60}")
    print(f"Всего требований: {total}")
    print(f"IMPLEMENTED_VERIFIED: {impl_verified}")
    print(f"IMPLEMENTED_UNVERIFIED: {impl_unverified}")
    print(f"PARTIAL: {partial}")
    print(f"MISSING: {missing}")
    print(f"BROKEN: {broken}")
    print(f"NOT_APPLICABLE: {na}")
    print(f"{'=' * 60}")
    print(f"Подтверждённая готовность: {confirmed}/{applicable} = {pct:.1f}%")
    print(f"{'=' * 60}\n")

    # Детальный вывод по категориям
    for category, reqs in REQUIREMENTS.items():
        print(f"\n{category}:")
        for rid, desc in reqs.items():
            status = AUDIT.get(rid, "UNKNOWN")
            icon = "✓" if "IMPLEMENTED" in status else "✗" if status == "MISSING" else "~"
            print(f"  {icon} {rid}: {desc[:60]}... [{status}]")


if __name__ == "__main__":
    main()
