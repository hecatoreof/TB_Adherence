# Чат-бот ВК с FSM и планировщиком рассылок.
#
# Реализует диалоговые сценарии пациента:
# - привязка VK-аккаунта к карте пациента по коду врача;
# - Этап 0 (постановка на учёт): сбор исходного состояния и настройка напоминаний;
# - Ежемесячный опрос из 4 блоков: режим/пропуски -> общие ощущения с наводками ->
#   выбор побочных эффектов (приоритизированный под активные препараты) ->
#   уточнение тяжести, длительности, связи с приёмом и реальных бытовых действий;
# - ежечасная проверка графика плановых опросов через APScheduler.

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from vkbottle import BaseMiddleware, BaseStateGroup, EMPTY_KEYBOARD, Keyboard, KeyboardButtonColor, Text, VKAPIError
from vkbottle.bot import Bot, Message

from app.config import VK_BOT_TOKEN
from app.core.analyzer import SideEffectInput, TB_SYMPTOMS_CATALOG, calculate_triage
from app.db.database import SessionLocal
from app.db.models import (
    CourseDrug,
    Drug,
    Patient,
    ReportedSideEffect,
    SideEffect,
    SurveySession,
    TreatmentCourse,
)

bot = Bot(token=VK_BOT_TOKEN)
# Игнорируем регистр команд, чтобы работали «начать», «Начать», «START» и т.п.
bot.labeler.vbml_ignore_case = True
scheduler = AsyncIOScheduler()


class AutoReadAndLogMiddleware(BaseMiddleware[Message]):
    # Промежуточный обработчик (middleware) для всех входящих сообщений VK.
    #     Выводит лог в консоль и принудительно отмечает диалог
    #     прочитанным, так как боты ВК не делают этого автоматически (?)
    # [так какая-то дичь была со связями, т.к. бот от лица сообщества работает только]
    async def pre(self):
        print(
            f"[VK IN] from={self.event.from_id} "
            f"text={self.event.text!r} payload={self.event.payload}"
        )
        try:
            await bot.api.messages.mark_as_read(
                peer_id=self.event.peer_id,
                mark_conversation_as_read=True,
            )
        except Exception:
            # Ошибка прочтения не должна прерывать обработку самого сообщения
            pass


bot.labeler.message_view.register_middleware(AutoReadAndLogMiddleware)


class BotState(BaseStateGroup):
    # Перечисление состояний конечного автомата (FSM) диалога с пациентом

    # Привязка к карте
    WAIT_BIND_CODE = "wait_bind_code"

    # Этап 0: постановка на учёт
    REG_SYMPTOMS = "reg_symptoms"
    REG_HABITS = "reg_habits"
    REG_REMINDER_HOUR = "reg_reminder_hour"

    # Ежемесячный опрос
    M_MISSED_DAYS = "m_missed_days"
    M_MISS_REASON = "m_miss_reason"
    M_ADMIN_RULES = "m_admin_rules"
    M_WELLBEING = "m_wellbeing"
    M_TB_SYMPTOMS = "m_tb_symptoms"
    M_SE_SELECT = "m_se_select"
    M_SE_SEVERITY = "m_se_severity"
    M_SE_DURATION = "m_se_duration"
    M_SE_INTAKE_LINK = "m_se_intake_link"
    M_SE_CONFOUNDER = "m_se_confounder"


# Вспомогательные запросы к БД

def get_patient_by_vk(vk_user_id: int) -> Optional[Patient]:
    # Загружает пациента по его идентификатору ВКонтакте вместе со связанными данными.
    #     Использует жадную загрузку (selectinload / joinedload), чтобы курсы,
    #     препараты и история опросов были доступны после закрытия сессии БД.
    #     Аргументы:
    #         vk_user_id: Числовой ID пользователя ВКонтакте.
    #     Возвращает:
    #         Объект Patient или None, если аккаунт ещё не привязан.
    with SessionLocal() as db:
        return db.scalar(
            select(Patient)
            .where(Patient.vk_user_id == vk_user_id)
            .options(
                selectinload(Patient.courses)
                .joinedload(TreatmentCourse.regimen),
                selectinload(Patient.courses)
                .selectinload(TreatmentCourse.course_drugs)
                .joinedload(CourseDrug.drug)
                .selectinload(Drug.side_effects),
                selectinload(Patient.sessions),
            )
        )


def get_active_course(patient: Patient) -> Optional[TreatmentCourse]:
    # Возвращает текущий активный курс лечения пациента или None.
    for c in patient.courses:
        if c.status == "active":
            return c
    return None


def get_prioritized_side_effects(active_drug_ids: List[int]) -> List[Dict]:
    # Формирует справочник побочных эффектов, отсортированный под схему пациента.
    #     Побочные эффекты, которые могут вызываться активными препаратами пациента,
    #     поднимаются в начало списка и получают непустой список matched_drugs.
    #     Аргументы:
    #         active_drug_ids: Список ID препаратов, которые сейчас принимает пациент.
    #     Возвращает:
    #         Список словарей с описаниями побочных эффектов и вопросами-конфаундерами.
    with SessionLocal() as db:
        effects = db.scalars(
            select(SideEffect).options(selectinload(SideEffect.drugs))
        ).all()

        result = []
        for se in effects:
            matched = [d.name for d in se.drugs if d.id in active_drug_ids]
            result.append(
                {
                    "id": se.id,
                    "code": se.code,
                    "short_label": se.short_label,
                    "name": se.name,
                    "prompt": se.patient_prompt,
                    "is_red_flag": se.is_red_flag,
                    "confounders": se.confounder_questions,
                    "matched_drugs": matched,
                }
            )
        # Сортируем: сначала эффекты, совпадающие с активной схемой пациента
        result.sort(key=lambda x: (len(x["matched_drugs"]) == 0, x["id"]))
        return result


# Клавиатуры

def kb_main_menu() -> str:
    # Возвращает JSON постоянной клавиатуры главного меню пациента.
    return (
        Keyboard(one_time=False, inline=False)
        .add(Text("Пройти опрос"), color=KeyboardButtonColor.POSITIVE)
        .add(Text("Моя схема"), color=KeyboardButtonColor.PRIMARY)
        .get_json()
    )


def kb_tb_symptoms(selected: List[str]) -> str:
    # Строит клавиатуру множественного выбора общих симптомов туберкулёза.
    #     Повторное нажатие снимает отметку; критические симптомы при выборе
    #     подсвечиваются красным цветом (NEGATIVE).
    #     Аргументы:
    #         selected: Список кодов уже отмеченных пользователем симптомов.
    kb = Keyboard(one_time=False, inline=False)
    for idx, item in enumerate(TB_SYMPTOMS_CATALOG):
        is_on = item["code"] in selected
        prefix = "✅ " if is_on else ""
        color = KeyboardButtonColor.NEGATIVE if (is_on and item["red_flag"]) else (
            KeyboardButtonColor.PRIMARY if is_on else KeyboardButtonColor.SECONDARY
        )
        # Обрезаем подпись до 39 символов под ограничение VK API (макс. 40)
        kb.add(Text(f"{prefix}{item['label']}"[:39], payload={"tb_sym": item["code"]}), color=color)
        if idx % 2 == 1:
            kb.row()
    if len(TB_SYMPTOMS_CATALOG) % 2 == 1:
        kb.row()
    kb.add(Text("Готово — далее", payload={"tb_done": True}), color=KeyboardButtonColor.POSITIVE)
    return kb.get_json()


def kb_side_effects(effects: List[Dict], selected_ids: List[int]) -> str:
    # Строит клавиатуру множественного выбора побочных эффектов.
    #     Эффекты, характерные для текущих препаратов пациента, помечаются точкой «•».
    #     Аргументы:
    #         effects: Приоритизированный список побочных эффектов.
    #         selected_ids: Список ID уже выбранных эффектов.
    kb = Keyboard(one_time=False, inline=False)
    # VK допускает до 10 строк => по 2 кнопки в ряд
    for idx, se in enumerate(effects[:10]):
        is_on = se["id"] in selected_ids
        mark = "✅ " if is_on else ("• " if se["matched_drugs"] else "")
        color = KeyboardButtonColor.PRIMARY if is_on else KeyboardButtonColor.SECONDARY
        kb.add(Text(f"{mark}{se['short_label']}"[:39], payload={"se_id": se["id"]}), color=color)
        if idx % 2 == 1:
            kb.row()
    if len(effects[:10]) % 2 == 1:
        kb.row()
    kb.add(Text("Завершить выбор / Далее", payload={"se_done": True}), color=KeyboardButtonColor.POSITIVE)
    return kb.get_json()


# ---------- Служебка, вход и привязка ----------

# Обработчик отмены регистрируется ВЫШЕ всех state-хендлеров, чтобы перехватывать
# команду «Сброс» на любом шаге незавершённой анкеты
@bot.on.message(text=["Сброс", "Отмена", "/reset"])
async def cmd_reset_state(message: Message):
    if await bot.state_dispenser.get(message.peer_id):
        await bot.state_dispenser.delete(message.peer_id)
    await message.answer(
        "Текущий опрос отменён. Вы можете начать заново кнопкой «Пройти опрос» или командой «Начать».",
        keyboard=kb_main_menu(),
    )


# Двойной декоратор (работает как OR): ловит и системный payload кнопки VK
# Начать / Start, и ручной ввод приветственной команды
@bot.on.message(payload={"command": "start"})
@bot.on.message(text=["Начать", "начать", "/start", "Старт"])
async def cmd_start(message: Message):
    # Точка входа в диалог.
    #     Проверяет, привязан ли VK-аккаунт к карте пациента:
    #     - если нет — переводит в состояние ожидания кода привязки;
    #     - если привязан, но не пройден Этап 0 — запускает первичный опрос;
    #     - иначе — показывает главное меню.
    patient = get_patient_by_vk(message.from_id)
    if not patient:
        await bot.state_dispenser.set(message.peer_id, BotState.WAIT_BIND_CODE)
        await message.answer(
            "Здравствуйте! Я помощник мониторинга лечения туберкулёза.\n"
            "Для привязки к вашей медицинской карте введите код, выданный врачом (например: TB-1001).",
            keyboard=EMPTY_KEYBOARD,
        )
        return

    has_reg = any(s.stage_type == "registration" for s in patient.sessions)
    if not has_reg:
        await start_registration_survey(message, patient)
    else:
        await message.answer(
            f"Здравствуйте, {patient.full_name}!\n"
            "Нажмите «Пройти опрос», чтобы сообщить о самочувствии, или «Моя схема» для просмотра назначений.",
            keyboard=kb_main_menu(),
        )


@bot.on.message(state=BotState.WAIT_BIND_CODE)
async def handle_bind_code(message: Message):
    # Ищет пациента в БД по коду привязки, сохраняет его vk_user_id и запускает Опрос 0.
    code = message.text.strip().upper()
    with SessionLocal() as db:
        patient = db.scalar(select(Patient).where(Patient.bind_code == code))
        if not patient:
            await message.answer(
                f"Код «{code}» не найден. Проверьте правильность ввода (пример: TB-1001) или уточните у врача."
            )
            return
        patient.vk_user_id = message.from_id
        patient.vk_messages_allowed = True
        db.commit()

    await bot.state_dispenser.delete(message.peer_id)
    patient = get_patient_by_vk(message.from_id)
    await message.answer(f"Карта успешно привязана: {patient.full_name}.")
    await start_registration_survey(message, patient)


@bot.on.message(text=["Моя схема"])
async def cmd_my_regimen(message: Message):
    # Выводит пациенту его текущий режим, фазу лечения, препараты и правила их приёма.
    patient = get_patient_by_vk(message.from_id)
    if not patient:
        await message.answer("Сначала нажмите «Начать» и привяжите вашу карту по коду врача.")
        return
    course = get_active_course(patient)
    if not course:
        await message.answer("Активный курс лечения не назначен. Обратитесь к врачу.", keyboard=kb_main_menu())
        return

    phase_ru = "Интенсивная фаза" if course.current_phase == "intensive" else "Фаза продолжения"
    lines = [
        f"📋 Режим: {course.regimen.name}",
        f"Этап: {phase_ru} (начало: {course.start_date.strftime('%d.%m.%Y')})",
        "Назначенные препараты:",
    ]
    for cd in course.course_drugs:
        if cd.is_active:
            lines.append(f"• {cd.drug.name} — {cd.doses_per_day} р/день ({cd.drug.food_instruction})")
    await message.answer("\n".join(lines), keyboard=kb_main_menu())


# ---------- Этап 0: Постановка на учёт ----------

async def start_registration_survey(message: Message, patient: Patient):
    await bot.state_dispenser.set(
        message.peer_id,
        BotState.REG_SYMPTOMS,
        patient_id=patient.id,
        selected_tb=[],
    )
    await message.answer(
        "Этап 0 — Постановка на учёт.\n"
        "Зафиксируем ваше исходное состояние до/в начале терапии, чтобы дальше оценивать динамику.\n\n"
        "Отметьте симптомы, которые беспокоят вас сейчас (можно выбрать несколько, затем нажмите «Готово — далее»):",
        keyboard=kb_tb_symptoms([]),
    )


@bot.on.message(state=BotState.REG_SYMPTOMS)
async def reg_symptoms(message: Message):
    # Обрабатывает множественный выбор исходных симптомов на Этапе 0.
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    selected = list(data.get("selected_tb", []))

    if payload.get("tb_sym"):
        code = payload["tb_sym"]
        if code in selected:
            selected.remove(code)
        else:
            selected.append(code)
        data["selected_tb"] = selected
        await bot.state_dispenser.set(message.peer_id, BotState.REG_SYMPTOMS, **data)
        await message.answer(f"Выбрано симптомов: {len(selected)}. Выберите ещё или нажмите «Готово — далее».",
                             keyboard=kb_tb_symptoms(selected))
        return

    if not payload.get("tb_done"):
        await message.answer("Используйте кнопки ниже для выбора симптомов.", keyboard=kb_tb_symptoms(selected))
        return

    kb = (
        Keyboard(one_time=True)
        .add(Text("Не курю и не употребляю алкоголь", payload={"habits": "none"}), color=KeyboardButtonColor.POSITIVE)
        .row()
        .add(Text("Курю", payload={"habits": "smoking"}))
        .add(Text("Иногда алкоголь", payload={"habits": "alcohol"}))
        .row()
        .add(Text("Курю и употребляю алкоголь", payload={"habits": "both"}), color=KeyboardButtonColor.NEGATIVE)
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.REG_HABITS, **data)
    await message.answer(
        "Уточним факторы, влияющие на переносимость препаратов (алкоголь усиливает нагрузку на печень):",
        keyboard=kb,
    )


@bot.on.message(state=BotState.REG_HABITS)
async def reg_habits(message: Message):
    # сохраняет сведения о вредных привычках и удобный час напоминаний
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    data["habits"] = payload.get("habits", message.text)

    kb = (
        Keyboard(one_time=True)
        .add(Text("Утром (09:00)", payload={"hour": 9}))
        .add(Text("Днём (13:00)", payload={"hour": 13}))
        .add(Text("Вечером (19:00)", payload={"hour": 19}))
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.REG_REMINDER_HOUR, **data)
    await message.answer("В какое время вам удобнее получать ежемесячные напоминания об опросе?", keyboard=kb)


@bot.on.message(state=BotState.REG_REMINDER_HOUR)
async def reg_finish(message: Message):
    # завершает Этап 0: оценивает исходные красные флаги, сохраняет сессию и планирует следующий опрос
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    hour = int(payload.get("hour", 10))
    tb_codes = data.get("selected_tb", [])

    with SessionLocal() as db:
        patient = db.get(Patient, data["patient_id"])
        course = db.scalar(
            select(TreatmentCourse).where(
                TreatmentCourse.patient_id == patient.id,
                TreatmentCourse.status == "active",
            )
        )
        patient.preferred_reminder_hour = hour
        patient.next_survey_date = date.today() + timedelta(days=30)

        triage = calculate_triage(
            missed_days=0,
            correct_administration=True,
            tb_symptom_codes=tb_codes,
            side_effects=[],
        )
        session_row = SurveySession(
            patient_id=patient.id,
            course_id=course.id if course else None,
            stage_type="registration",
            month_number=0,
            completed_at=datetime.now(),
            adherence_percent=100.0,
            correct_administration=True,
            tb_symptoms=tb_codes,
            baseline_notes={"habits": data.get("habits"), "reminder_hour": hour},
            triage_level=triage["triage_level"],
            patient_recommendation="Первичный учёт завершён. Исходные данные переданы врачу.",
        )
        db.add(session_row)
        db.commit()

    await bot.state_dispenser.delete(message.peer_id)
    await message.answer(
        "✅ Постановка на учёт в боте завершена! Исходное состояние передано вашему лечащему врачу.\n"
        "Я напомню вам о плановом опросе через месяц. Вы также можете нажать «Пройти опрос» в любой момент, "
        "если почувствуете побочные эффекты.",
        keyboard=kb_main_menu(),
    )


# ---------- Ежемесячный опрос (4 блока) ----------

@bot.on.message(text=["Пройти опрос", "пройти опрос"])
async def start_monthly_survey(message: Message):
    # Запускает плановый или внеплановый ежемесячный опрос (Блок 1: режим и пропуски).
    #     Автоматически определяет порядковый номер месяца, подставляет активные препараты
    #     и на 2–3 месяце интенсивной фазы добавляет напоминание о контрольных обследованиях.
    patient = get_patient_by_vk(message.from_id)
    if not patient:
        await cmd_start(message)
        return

    course = get_active_course(patient)
    if not course:
        await message.answer("Активный курс лечения не найден. Сообщите лечащему врачу.", keyboard=kb_main_menu())
        return

    monthly_count = sum(1 for s in patient.sessions if s.stage_type != "registration")
    next_month = monthly_count + 1
    active_drugs = [cd.drug for cd in course.course_drugs if cd.is_active]
    drug_names = ", ".join(d.name for d in active_drugs)

    kb = (
        Keyboard(one_time=True)
        .add(Text("Не пропускал(а)", payload={"missed": 0}), color=KeyboardButtonColor.POSITIVE)
        .row()
        .add(Text("1–2 дня", payload={"missed": 2}), color=KeyboardButtonColor.PRIMARY)
        .add(Text("3–5 дней", payload={"missed": 4}), color=KeyboardButtonColor.SECONDARY)
        .row()
        .add(Text("Более 5 дней", payload={"missed": 7}), color=KeyboardButtonColor.NEGATIVE)
        .get_json()
    )

    await bot.state_dispenser.set(
        message.peer_id,
        BotState.M_MISSED_DAYS,
        patient_id=patient.id,
        course_id=course.id,
        phase=course.current_phase,
        month_number=next_month,
        active_drug_ids=[d.id for d in active_drugs],
        selected_tb=[],
        selected_se_ids=[],
        se_results=[],
    )

    stage_note = ""
    if next_month in (2, 3) and course.current_phase == "intensive":
        stage_note = "\n📌 Контрольный этап интенсивной фазы: не забудьте сдать плановый анализ мокроты и контрольный рентген."

    await message.answer(
        f"🗓 Ежемесячный опрос (Месяц {next_month}).\n"
        f"Ваша схема ({course.regimen.name}): {drug_names}.{stage_note}\n\n"
        "Блок 1/4 — Режим приёма:\nСколько дней за последний месяц были пропуски приёма таблеток?",
        keyboard=kb,
    )


@bot.on.message(state=BotState.M_MISSED_DAYS)
async def m_missed_days(message: Message):
    # Фиксирует число пропущенных дней.
    #     Принимает как нажатие кнопки, так и числовой ввод вручную.
    #     Если пропусков больше 0 — уточняет причину, иначе сразу переходит к способу применения.
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    missed = payload.get("missed")
    if missed is None:
        if message.text.strip().isdigit():
            missed = min(30, int(message.text.strip()))
        else:
            await message.answer("Выберите вариант на кнопках или введите число дней цифрой (например, 0).")
            return

    data["missed_days"] = missed
    if missed > 0:
        kb = (
            Keyboard(one_time=True)
            .add(Text("Забыл(а) / не успел(а)", payload={"reason": "забывчивость"}))
            .row()
            .add(Text("Плохо после таблеток", payload={"reason": "побочные эффекты"}),
                 color=KeyboardButtonColor.NEGATIVE)
            .row()
            .add(Text("Закончились препараты", payload={"reason": "нет препаратов"}))
            .add(Text("Другое", payload={"reason": "другая причина"}))
            .get_json()
        )
        await bot.state_dispenser.set(message.peer_id, BotState.M_MISS_REASON, **data)
        await message.answer("Что чаще всего мешало принять препараты в пропущенные дни?", keyboard=kb)
    else:
        data["miss_reason"] = None
        await ask_admin_rules(message, data)


@bot.on.message(state=BotState.M_MISS_REASON)
async def m_miss_reason(message: Message):
    # Сохраняет причину пропусков приёма и переходит к проверке способа применения
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    data["miss_reason"] = payload.get("reason", message.text[:100])
    await ask_admin_rules(message, data)


async def ask_admin_rules(message: Message, data: dict):
    # Задаёт вопрос о соблюдении способа применения препаратов (кратность, полная доза, еда)
    kb = (
        Keyboard(one_time=True)
        .add(Text("Да, строго по схеме", payload={"admin_ok": True}), color=KeyboardButtonColor.POSITIVE)
        .row()
        .add(Text("Делю дозу / меняю время", payload={"admin_ok": False}), color=KeyboardButtonColor.NEGATIVE)
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.M_ADMIN_RULES, **data)
    await message.answer(
        "Соблюдаете ли вы способ применения (рекомендованное число приёмов в день, полная доза, связь с едой)?",
        keyboard=kb,
    )


@bot.on.message(state=BotState.M_ADMIN_RULES)
async def m_admin_rules(message: Message):
    # Сохраняет флаг соблюдения правил приёма и переходит к Блоку 2 (общее самочувствие)
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    data["correct_admin"] = bool(payload.get("admin_ok", True))

    kb = Keyboard(one_time=True)
    for score, label in [(5, "5 — Отлично"), (4, "4 — Хорошо"), (3, "3 — Терпимо"), (2, "2 — Плохо"),
                         (1, "1 — Очень плохо")]:
        kb.add(Text(label, payload={"wb": score}))
        if score in (4, 2):
            kb.row()

    await bot.state_dispenser.set(message.peer_id, BotState.M_WELLBEING, **data)
    await message.answer(
        "Блок 2/4 — Общее самочувствие:\nОцените ваше состояние за последний месяц по шкале от 1 до 5:",
        keyboard=kb.get_json(),
    )


@bot.on.message(state=BotState.M_WELLBEING)
async def m_wellbeing(message: Message):
    # Сохраняет субъективную оценку самочувствия (1..5) и предлагает кнопки-наводки по симптомам ТБ
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    wb = payload.get("wb")
    if wb is None:
        wb = int(message.text[0]) if message.text and message.text[0] in "12345" else 3
    data["wellbeing"] = wb

    await bot.state_dispenser.set(message.peer_id, BotState.M_TB_SYMPTOMS, **data)
    await message.answer(
        "Чтобы легче сформулировать жалобы, отметьте общие симптомы, которые появлялись за месяц "
        "(если ничего не беспокоило — сразу нажмите «Готово — далее»):",
        keyboard=kb_tb_symptoms([]),
    )


@bot.on.message(state=BotState.M_TB_SYMPTOMS)
async def m_tb_symptoms(message: Message):
    # Обрабатывает выбор общих симптомов ТБ и переходит к Блоку 3 (побочки)
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    selected = list(data.get("selected_tb", []))

    if payload.get("tb_sym"):
        code = payload["tb_sym"]
        if code in selected:
            selected.remove(code)
        else:
            selected.append(code)
        data["selected_tb"] = selected
        await bot.state_dispenser.set(message.peer_id, BotState.M_TB_SYMPTOMS, **data)
        await message.answer(f"Отмечено общих симптомов: {len(selected)}.", keyboard=kb_tb_symptoms(selected))
        return

    if not payload.get("tb_done"):
        await message.answer("Отметьте симптомы кнопками или нажмите «Готово — далее».",
                             keyboard=kb_tb_symptoms(selected))
        return

    effects = get_prioritized_side_effects(data["active_drug_ids"])
    data["se_catalog"] = effects
    await bot.state_dispenser.set(message.peer_id, BotState.M_SE_SELECT, **data)
    await message.answer(
        "Блок 3/4 — Побочные эффекты:\n"
        "Точкой (•) отмечены реакции, наиболее актуальные для ваших препаратов.\n"
        "Выберите всё, что беспокоило вас за последний месяц, затем нажмите «Завершить выбор / Далее»:",
        keyboard=kb_side_effects(effects, []),
    )


@bot.on.message(state=BotState.M_SE_SELECT)
async def m_se_select(message: Message):
    # Обрабатывает множественный выбор побочных эффектов.
    #     Если ни один эффект не отмечен — сразу финализирует опрос.
    #     Иначе ставит выбранные ID в очередь se_queue и запускает Блок 4 (детальный разбор).
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    effects = data["se_catalog"]
    selected_ids = list(data.get("selected_se_ids", []))

    if payload.get("se_id"):
        se_id = int(payload["se_id"])
        if se_id in selected_ids:
            selected_ids.remove(se_id)
        else:
            selected_ids.append(se_id)
        data["selected_se_ids"] = selected_ids
        await bot.state_dispenser.set(message.peer_id, BotState.M_SE_SELECT, **data)
        await message.answer(f"Выбрано побочных эффектов: {len(selected_ids)}.",
                             keyboard=kb_side_effects(effects, selected_ids))
        return

    if not payload.get("se_done"):
        await message.answer("Выберите эффекты кнопками или нажмите «Завершить выбор / Далее».",
                             keyboard=kb_side_effects(effects, selected_ids))
        return

    if not selected_ids:
        await finalize_monthly_survey(message, data)
        return

    data["se_queue"] = list(selected_ids)
    await process_next_side_effect(message, data)


# ---------- Блок 4: Уточнение каждого побочного эффекта и соотнесение с реальными действиями ----------

async def process_next_side_effect(message: Message, data: dict):
    # Извлекает следующий побочный эффект из очереди se_queue и запускает цикл его оценки.
    #     Когда очередь опустошается, вызывает finalize_monthly_survey для расчёта триажа и записи в БД.
    queue = list(data.get("se_queue", []))
    if not queue:
        await finalize_monthly_survey(message, data)
        return

    se_id = queue.pop(0)
    data["se_queue"] = queue
    se_info = next(x for x in data["se_catalog"] if x["id"] == se_id)
    data["current_se"] = {
        "info": se_info,
        "severity": 1,
        "days_duration": 1,
        "linked_to_intake_time": False,
        "confounder_answers": {},
        "conf_idx": 0,
    }

    kb = (
        Keyboard(one_time=True)
        .add(Text("Лёгкая (не мешает делам)", payload={"sev": 1}), color=KeyboardButtonColor.POSITIVE)
        .row()
        .add(Text("Умеренная (мешает, терпимо)", payload={"sev": 2}), color=KeyboardButtonColor.PRIMARY)
        .row()
        .add(Text("Сильная / выраженная", payload={"sev": 3}), color=KeyboardButtonColor.NEGATIVE)
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.M_SE_SEVERITY, **data)
    await message.answer(
        f"Блок 4/4 — Разбор жалобы:\n«{se_info['name']}»\n({se_info['prompt']})\n\n"
        "Насколько сильно проявлялся этот симптом?",
        keyboard=kb,
    )


@bot.on.message(state=BotState.M_SE_SEVERITY)
async def m_se_severity(message: Message):
    # Сохраняет тяжесть текущего побочного эффекта (1..3) и запрашивает его длительность
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    data["current_se"]["severity"] = int(payload.get("sev", 2))

    kb = (
        Keyboard(one_time=True)
        .add(Text("1–2 дня (разово)", payload={"days": 1}))
        .add(Text("3–7 дней", payload={"days": 5}))
        .row()
        .add(Text("Больше недели / постоянно", payload={"days": 14}), color=KeyboardButtonColor.NEGATIVE)
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.M_SE_DURATION, **data)
    await message.answer("Как долго держался этот симптом?", keyboard=kb)


@bot.on.message(state=BotState.M_SE_DURATION)
async def m_se_duration(message: Message):
    # Сохраняет длительность симптома и спрашивает о временной связи с приёмом таблеток
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    data["current_se"]["days_duration"] = int(payload.get("days", 3))

    kb = (
        Keyboard(one_time=True)
        .add(Text("Да, через 1–3 ч после таблеток", payload={"linked": True}), color=KeyboardButtonColor.NEGATIVE)
        .row()
        .add(Text("Нет, в любое время / не связано", payload={"linked": False}), color=KeyboardButtonColor.SECONDARY)
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.M_SE_INTAKE_LINK, **data)
    await message.answer("Замечали ли вы, что симптом появляется или усиливается вскоре после приёма таблеток?",
                         keyboard=kb)


@bot.on.message(state=BotState.M_SE_INTAKE_LINK)
async def m_se_intake_link(message: Message):
    # Сохраняет наличие связи с приёмом и запускает вопросы о реальных действиях (конфаундерах)
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    data["current_se"]["linked_to_intake_time"] = bool(payload.get("linked", False))
    await ask_next_confounder(message, data)


async def ask_next_confounder(message: Message, data: dict):
    # Последовательно задаёт уточняющие вопросы о бытовых действиях для текущего побочного эффекта.
    #     По завершении всех вопросов сохраняет собранную структуру в se_results
    #     и переходит к следующему эффекту из очереди.
    cur = data["current_se"]
    confounders = cur["info"]["confounders"]
    idx = cur["conf_idx"]

    if idx >= len(confounders):
        # Закончили уточнять этот побочный эффект — сохраняем в буфер и идём к следующему
        results = list(data.get("se_results", []))
        results.append(cur)
        data["se_results"] = results
        await process_next_side_effect(message, data)
        return

    q = confounders[idx]
    kb = (
        Keyboard(one_time=True)
        .add(Text("Да, было такое", payload={"conf_val": True}), color=KeyboardButtonColor.PRIMARY)
        .add(Text("Нет", payload={"conf_val": False}), color=KeyboardButtonColor.SECONDARY)
        .get_json()
    )
    await bot.state_dispenser.set(message.peer_id, BotState.M_SE_CONFOUNDER, **data)
    await message.answer(f"Уточнение (реальные действия): {q['text']}", keyboard=kb)


@bot.on.message(state=BotState.M_SE_CONFOUNDER)
async def m_se_confounder(message: Message):
    # Записывает ответ Да/Нет на текущий вопрос-конфаундер и сдвигает счётчик на следующий
    data = dict(message.state_peer.payload)
    payload = message.get_payload_json() or {}
    cur = data["current_se"]
    q = cur["info"]["confounders"][cur["conf_idx"]]
    cur["confounder_answers"][q["key"]] = bool(payload.get("conf_val", False))
    cur["conf_idx"] += 1
    data["current_se"] = cur
    await ask_next_confounder(message, data)


async def finalize_monthly_survey(message: Message, data: dict):
    # Завершает ежемесячный опрос: запускает аналитический модуль, сохраняет результаты
    # в PostgreSQL (survey_sessions + reported_side_effects) и отправляет вердикт пациенту.
    se_inputs = []
    for item in data.get("se_results", []):
        info = item["info"]
        se_inputs.append(
            SideEffectInput(
                side_effect_id=info["id"],
                name=info["name"],
                is_red_flag=info["is_red_flag"],
                severity=item["severity"],
                days_duration=item["days_duration"],
                linked_to_intake_time=item["linked_to_intake_time"],
                matched_patient_drugs=info["matched_drugs"],
                confounder_answers=item["confounder_answers"],
            )
        )

    result = calculate_triage(
        missed_days=data["missed_days"],
        correct_administration=data["correct_admin"],
        tb_symptom_codes=data.get("selected_tb", []),
        side_effects=se_inputs,
    )

    stage_type = "monthly_intensive" if data["phase"] == "intensive" else "monthly_continuation"

    with SessionLocal() as db:
        session_row = SurveySession(
            patient_id=data["patient_id"],
            course_id=data["course_id"],
            stage_type=stage_type,
            month_number=data["month_number"],
            completed_at=datetime.now(),
            missed_days_last_month=data["missed_days"],
            miss_reason=data.get("miss_reason"),
            adherence_percent=result["adherence_percent"],
            correct_administration=data["correct_admin"],
            general_wellbeing_score=data["wellbeing"],
            tb_symptoms=data.get("selected_tb", []),
            triage_level=result["triage_level"],
            patient_recommendation=result["patient_recommendation"],
        )
        db.add(session_row)
        db.flush()

        for eff in result["analyzed_effects"]:
            db.add(
                ReportedSideEffect(
                    session_id=session_row.id,
                    side_effect_id=eff["side_effect_id"],
                    severity=eff["severity"],
                    days_duration=eff["days_duration"],
                    linked_to_intake_time=eff["linked_to_intake_time"],
                    confounder_answers=eff["confounder_answers"],
                    suspected_drugs=eff["suspected_drugs"],
                    causality_score=eff["causality_score"],
                    causality_verdict=eff["causality_verdict"],
                )
            )

        patient = db.get(Patient, data["patient_id"])
        patient.next_survey_date = date.today() + timedelta(days=30)
        db.commit()

    await bot.state_dispenser.delete(message.peer_id)
    await message.answer(result["patient_recommendation"], keyboard=kb_main_menu())


# резервный обработчик регистрируется ПОСЛЕДНИМ, чтобы отвечать на произвольные
# сообщения вне активного сценария
@bot.on.message()
async def fallback_handler(message: Message):
    await cmd_start(message)


# --------------- Планировщик ежемесячных рассылок ---------------


async def check_due_surveys():
    # Фоновая задача APScheduler: раз в час проверяет, у кого наступил срок опроса.
    #     Отправляет приглашение в VK в предпочтительный для пациента час.
    #     При ошибке VK 901 (пациент запретил сообщения сообщества) выставляет флаг
    #     vk_messages_allowed = False для предупреждения лечащего врача.
    today = date.today()
    current_hour = datetime.now().hour
    with SessionLocal() as db:
        due_patients = db.scalars(
            select(Patient).where(
                Patient.is_active.is_(True),
                Patient.vk_user_id.is_not(None),
                Patient.vk_messages_allowed.is_(True),
                Patient.next_survey_date <= today,
                Patient.preferred_reminder_hour == current_hour,
            )
        ).all()

        for p in due_patients:
            try:
                await bot.api.messages.send(
                    peer_id=p.vk_user_id,
                    message=(
                        f"Здравствуйте, {p.full_name}! Наступило время планового ежемесячного контроля лечения.\n"
                        "Нажмите «Пройти опрос» — это займёт 2–3 минуты."
                    ),
                    keyboard=kb_main_menu(),
                    random_id=0,
                )
                # Сдвигаем на +3 дня, чтобы не спамить каждый час, если пациент ответит позже
                p.next_survey_date = today + timedelta(days=3)
            except VKAPIError as exc:
                if exc.code == 901:
                    # Пользователь запретил сообщения от сообщества — фиксируем сигнал для врача
                    p.vk_messages_allowed = False
            db.commit()


async def start_scheduler():
    # Регистрирует ежечасную задачу рассылки и запускает планировщик при старте бота.
    scheduler.add_job(check_due_surveys, "interval", hours=1)
    scheduler.start()


bot.loop_wrapper.on_startup.append(start_scheduler())
