"""Единые ставки и формулы себестоимости сети (V3.0 §9).

Модуль не зависит от оптимизатора и планировщика: им пользуются оба, поэтому одна и та
же формула стоит на всех уровнях (стратегия, оперативное исполнение, KPI).

Все ставки — явные допущения (синтетика), меняются здесь в одном месте. Горизонт расчёта —
месяц; деньги за H месяцев получаются умножением OPEX на H, CAPEX — разовый платёж.
"""
from __future__ import annotations

from typing import Dict, Iterable, Tuple

from app.domain_v3 import AircraftType, PortCandidate

ENERGY_TARIFF_RUB_KWH = 6.0       # ₽/кВт·ч из сети (уже с КПД зарядки: считаем энергию из сети)
CREW_RATE_RUB_HOUR = 2_000.0      # ₽/ч дежурства одного члена экипажа
HANDLING_RUB_PER_KG = 5.0         # ₽/кг погрузка-выгрузка (переменная часть порта)
AIRCRAFT_LIFE_MONTHS = 60         # срок амортизации БАС (допущение)
PORT_LIFE_MONTHS = 120            # срок амортизации порта (допущение)


def cycle_var_cost(atype: AircraftType, t_flight_h: float, energy_grid_kwh: float,
                   handling_min: float = 10.0) -> float:
    """Переменные затраты одного цикла, ₽: обслуживание по налёту + экипаж + энергия.

    Экипаж оплачивается на время полёта и погрузки/выгрузки на двух концах; зарядка автоматическая
    и дежурства не требует (допущение: один пилот не привязан к борту на время зарядки).
    """
    crew_h = t_flight_h + 2.0 * handling_min / 60.0
    return (atype.service_cost_per_hour_rub * t_flight_h
            + atype.crew_per_flight * CREW_RATE_RUB_HOUR * crew_h
            + energy_grid_kwh * ENERGY_TARIFF_RUB_KWH)


def amortization_month(ports: Iterable[PortCandidate],
                       fleet_counts: Dict[str, int],
                       atype_map: Dict[str, AircraftType]) -> float:
    """Амортизация сети ₽/мес: порты и ВСЕ борта (включая уже оплаченные — это не cash)."""
    a = sum(p.capex_rub for p in ports) / PORT_LIFE_MONTHS
    for tid, cnt in fleet_counts.items():
        if tid in atype_map:
            a += atype_map[tid].unit_capex_rub * cnt / AIRCRAFT_LIFE_MONTHS
    return a


def unit_costs(*, capex_new_rub: float, opex_month_rub: float, amortization_month_rub: float,
               horizon_months: int, served_kg_month: float, tkm_ref_month: float,
               tkm_actual_month: float, km_total_month: float) -> Dict[str, Dict]:
    """Удельная стоимость на ОДНОМ горизонте (месяц). Нулевой знаменатель — недоступно (None).

    Два базиса: денежный (cash: OPEX + CAPEX, равномерно распределённый на горизонт) и
    экономический TCO (OPEX + амортизация). Все пары «рубли / объём» относятся к месяцу.
    """
    def div(a: float, b: float):
        return round(a / b, 2) if b and b > 1e-9 else None

    cash_m = opex_month_rub + capex_new_rub / max(1, horizon_months)
    tco_m = opex_month_rub + amortization_month_rub
    return {
        "cash_month_rub": round(cash_m, 2),
        "tco_month_rub": round(tco_m, 2),
        "cash_per_kg": div(cash_m, served_kg_month),
        "tco_per_kg": div(tco_m, served_kg_month),
        "cash_per_tkm_ref": div(cash_m, tkm_ref_month),
        "tco_per_tkm_ref": div(tco_m, tkm_ref_month),
        "tco_per_tkm_actual": div(tco_m, tkm_actual_month),
        "tco_per_km": div(tco_m, km_total_month),
        "opex_per_km": div(opex_month_rub, km_total_month),
        "kg_per_rub_cash": round(served_kg_month / cash_m, 6) if cash_m > 1e-9 else None,
        "tkm_ref_per_rub_cash": round(tkm_ref_month / cash_m, 8) if cash_m > 1e-9 else None,
    }
