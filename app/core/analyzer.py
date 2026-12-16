# Аналитический модуль (система поддержки принятия решений на основе правил).
#
# Отвечает за:
# - расчёт процента приверженности лечению за период;
# - оценку вероятности того, что побочный эффект вызван именно препаратом,
#   а не бытовыми/внешними факторами (конфаундерами);
# - определение уровня приоритета (green / yellow / red)
#   и генерацию рекомендации для пациента.

from dataclasses import dataclass
from typing import Dict, List, Tuple

# Справочник общих симптомов туберкулёза для наводящих кнопок в боте и перевода в кабинете врача
TB_SYMPTOMS_CATALOG = [
    {"code": "fever_low", "label": "Температура к вечеру (37–38°C)", "red_flag": False},
    {"code": "fever_high", "label": "Температура 39°C и выше", "red_flag": True},
    {"code": "night_sweats", "label": "Ночная потливость", "red_flag": False},
    {"code": "weakness", "label": "Сильная слабость / усталость", "red_flag": False},
    {"code": "weight_loss", "label": "Пропал аппетит / похудение", "red_flag": False},
    {"code": "cough_worse", "label": "Кашель усилился", "red_flag": False},
    {"code": "hemoptysis", "label": "Кровь в мокроте", "red_flag": True},
    {"code": "dyspnea", "label": "Сильная одышка / боль в груди", "red_flag": True},
]

# Множество кодов критических симптомов, немедленно переводящих сессию в статус «red»
TB_RED_FLAG_CODES = {item["code"] for item in TB_SYMPTOMS_CATALOG if item["red_flag"]}


@dataclass
class SideEffectInput:
    # Входные данные об одном побочном эффекте, собранные чат-ботом у пациента
    #     Атрибуты:
    #         side_effect_id: ID побочного эффекта в таблице side_effects.
    #         name: Полное название побочного эффекта.
    #         is_red_flag: Является ли симптом критическим («красным флагом»).
    #         severity: Выраженность по шкале 1 (лёгкая) .. 3 (сильная).
    #         days_duration: Длительность проявления симптома в днях.
    #         linked_to_intake_time: Усиливается ли симптом вскоре после приёма таблеток.
    #         matched_patient_drugs: Препараты активного курса пациента, способные вызвать этот эффект.
    #         confounder_answers: Словарь ответов на уточняющие вопросы о реальных действиях
    #                             вида {"empty_stomach": True, "alcohol": False}.
    side_effect_id: int
    name: str
    is_red_flag: bool
    severity: int                           # 1 - лёгкая, 2 - умеренная, 3 - выраженная
    days_duration: int
    linked_to_intake_time: bool
    matched_patient_drugs: List[str]        # препараты активной схемы, способные дать этот эффект
    confounder_answers: Dict[str, bool]     # {"натощак": True, ...}


def evaluate_side_effect(se: SideEffectInput) -> Tuple[int, str, List[str]]:
    # Рассчитывает балл и вердикт вероятной лекарственной связи для одного симптома.
    #     Модель начисления баллов (rule-based):
    #         +2 — симптом входит в профиль токсичности активных препаратов пациента;
    #         +2 — есть временная связь с приёмом таблеток;
    #         +1 — длительность >= 3 дней либо умеренная/выраженная тяжесть;
    #         -2 — подтверждены внешние/бытовые факторы (если симптом не «red»).
    #
    #     Аргументы:
    #         se: Структура SideEffectInput с ответами пациента.
    #
    #     Возвращает:
    #         Кортеж (score, verdict, external_factors):
    #             score — итоговый числовой балл;
    #             verdict — код вердикта ('probable_drug', 'possible', 'unlikely_external');
    #             external_factors — список ключей сработавших бытовых факторов.
    score = 0
    if se.matched_patient_drugs:
        score += 2
    if se.linked_to_intake_time:
        score += 2
    if se.days_duration >= 3 or se.severity >= 2:
        score += 1

    # Отбираем только те внешние факторы, на которые пациент ответил «Да»
    external_factors = [k for k, v in se.confounder_answers.items() if v]

    # Если есть явные внешние/бытовые факторы и нет критического «красного флага», снижаем вероятность вины препарата
    if external_factors and not se.is_red_flag:
        score -= 2

    if score >= 3:
        verdict = "probable_drug"       # высокая вероятность связи с препаратом
    elif score >= 1:
        verdict = "possible"            # возможная связь, нужно наблюдение/уточнение
    else:
        verdict = "unlikely_external"   # вероятнее связано с бытовыми/внешними действиями

    return score, verdict, external_factors


def calculate_triage(
    missed_days: int,
    correct_administration: bool,
    tb_symptom_codes: List[str],
    side_effects: List[SideEffectInput],
    days_in_period: int = 30,
) -> Dict:
    # Выполняет комплексный анализ завершённого опроса и присваивает статус «светофора».
    #
    #     Правила триажа:
    #         - red     — любой «red» (ТБ или побочный эффект) либо тяжесть 3/3.
    #         - yellow  — приверженность < 90%, нарушение способа приёма, вероятная лекарственная
    #                      побочка (probable_drug) или 3 и более общих симптомов ТБ.
    #         - green   — стабильное течение, жалоб нет либо они объясняются внешними факторами.
    #
    #     Аргументы:
    #         missed_days: Число пропущенных дней за отчётный период.
    #         correct_administration: Соблюдает ли пациент кратность и правила приёма.
    #         tb_symptom_codes: Список кодов отмеченных общих симптомов туберкулёза.
    #         side_effects: Список разобранных побочных эффектов (SideEffectInput).
    #         days_in_period: Длительность расчётного периода в днях (по умолчанию 30).
    #
    #     Возвращает:
    #         Словарь с полями adherence_percent, triage_level, patient_recommendation
    #         и списком analyzed_effects для сохранения в БД.

    adherence = round(max(0, days_in_period - missed_days) / days_in_period * 100, 1)
    tb_red_flags = [c for c in tb_symptom_codes if c in TB_RED_FLAG_CODES]

    has_red_flag = bool(tb_red_flags)
    has_probable_drug_se = False
    has_possible_se = False
    analyzed_effects = []

    for se in side_effects:
        score, verdict, ext_factors = evaluate_side_effect(se)
        if se.is_red_flag or se.severity == 3:
            has_red_flag = True
        if verdict == "probable_drug":
            has_probable_drug_se = True
        elif verdict == "possible":
            has_possible_se = True

        analyzed_effects.append(
            {
                "side_effect_id": se.side_effect_id,
                "name": se.name,
                "severity": se.severity,
                "days_duration": se.days_duration,
                "linked_to_intake_time": se.linked_to_intake_time,
                "confounder_answers": se.confounder_answers,
                "suspected_drugs": se.matched_patient_drugs,
                "external_factors": ext_factors,
                "causality_score": score,
                "causality_verdict": verdict,
            }
        )

    if has_red_flag:
        level = "red"
        message = (
            "🔴 Внимание: по вашим ответам выявлены симптомы, требующие срочной оценки врача.\n"
            "Пожалуйста, свяжитесь с вашим фтизиатром сегодня (при резком ухудшении — вызовите скорую помощь).\n"
            "Не прекращайте лечение самостоятельно без указания врача. Отчёт уже передан в кабинет врача."
        )
    elif adherence < 90.0 or not correct_administration or has_probable_drug_se or len(tb_symptom_codes) >= 3:
        level = "yellow"
        reasons = []
        if adherence < 90.0:
            reasons.append(f"пропуски приёма (приверженность {adherence}%)")
        if not correct_administration:
            reasons.append("отклонение от рекомендованного способа приёма препаратов")
        if has_probable_drug_se:
            reasons.append("симптомы с высокой вероятностью побочного действия препаратов")
        if len(tb_symptom_codes) >= 3:
            reasons.append("сохранение нескольких общих симптомов")
        reason_text = "; ".join(reasons)
        message = (
            f"🟡 Рекомендуется плановая консультация лечащего врача в ближайшие 1–3 дня.\n"
            f"На что обратить внимание: {reason_text}.\n"
            f"Продолжайте приём по схеме до консультации — врач поможет скорректировать режим или назначить поддержку. "
            f"Все данные сохранены для врача."
        )
    else:
        level = "green"
        extra = ""
        if has_possible_se or analyzed_effects:
            extra = (
                "\nОтмеченные лёгкие жалобы вероятнее связаны с внешними факторами (режим питания, нагрузки и т.п.), "
                "однако мы всё равно зафиксировали их в карте — если они усилятся, напишите боту «Пройти опрос» раньше срока."
            )
        message = (
            f"🟢 Всё стабильно! Приверженность за период — {adherence}%, серьёзных побочных эффектов не выявлено."
            f"{extra}\nПродолжайте приём по назначенной схеме. Мы напомним о следующем контроле через месяц."
        )

    return {
        "adherence_percent": adherence,
        "triage_level": level,
        "patient_recommendation": message,
        "analyzed_effects": analyzed_effects,
    }