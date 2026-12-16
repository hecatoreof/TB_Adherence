# Веб-интерфейс лечащего врача (FastAPI + Jinja2).
#
# Предоставляет врачу:
# - приоритезированную очередь пациентов (Красный -> Жёлтый -> Зелёный);
# - форму постановки нового пациента на учёт с автоматическим назначением препаратов режима;
# - карту мониторинга пациента с историей опросов и разбором побочных эффектов;
# - инструменты управления: переключение фазы, заметки врача, внеплановая отправка
#   приглашения в VK и сброс тестовой истории опросов.


from datetime import date, timedelta
from pathlib import Path
import random

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, delete
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.analyzer import TB_RED_FLAG_CODES, TB_SYMPTOMS_CATALOG

from app.config import VK_API_VERSION, VK_BOT_TOKEN
from app.db.database import get_db
from app.db.models import (
    CourseDrug,
    Doctor,
    Drug,
    Patient,
    Regimen,
    ReportedSideEffect,
    SurveySession,
    TreatmentCourse,
)
from app.db.seed_clinical import REGIMEN_DEFAULT_DRUGS

app = FastAPI(title="Мониторинг приверженности лечению ТБ — Кабинет врача")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Словари локализации технических кодов БД для отображения в HTML-шаблонах
TRIAGE_LABELS = {
    "red": "Срочно к врачу",
    "yellow": "Требует внимания",
    "green": "Норма",
    "none": "Нет опросов",
}

VERDICT_LABELS = {
    "probable_drug": "Высокая вероятность (препарат)",
    "possible": "Возможная связь с препаратом",
    "unlikely_external": "Вероятнее внешний фактор",
}

CONFOUNDER_LABELS = {
    "empty_stomach": "Приём натощак / мало воды",
    "diet_error": "Погрешность в диете / отравление",
    "alcohol_nsaids": "Алкоголь или НПВП / парацетамол",
    "alcohol": "Алкоголь за последние 7–14 дней",
    "other_meds": "Сторонние лекарства без согласования",
    "caffeine_stress": "Кофеин / энергетики / переутомление",
    "dehydration": "Обезвоживание (рвота / диарея)",
    "mechanical": "Тесная обувь / неудобная поза / травма",
    "missed_b6": "Пропуск витамина B6",
    "injury": "Ушибы / нагрузки / антикоагулянты",
    "life_stress": "Острый стресс / недосып",
    "stimulants": "Алкоголь / стимуляторы",
    "external_ent_eye": "ОРВИ / отит / шум / нагрузка на глаза",
    "sun_exposure": "Открытое солнце без защиты",
    "allergen": "Новые продукты / косметика / порошок",
    "sleep_cold": "Смена режима / болезни ЩЖ в анамнезе",
}

TB_SYMPTOM_LABELS = {item["code"]: item["label"] for item in TB_SYMPTOMS_CATALOG}

# Делаем словари перевода глобально доступными во всех шаблонах Jinja2
templates.env.globals.update(
    TRIAGE_LABELS=TRIAGE_LABELS,
    VERDICT_LABELS=VERDICT_LABELS,
    CONFOUNDER_LABELS=CONFOUNDER_LABELS,
    TB_SYMPTOM_LABELS=TB_SYMPTOM_LABELS,
    TB_RED_FLAG_CODES=TB_RED_FLAG_CODES,
)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    # Главная страница кабинета врача (GET /).
    #     Загружает всех активных пациентов, извлекает их последнюю сессию опроса
    #     и сортирует таблицу по клиническому приоритету:
    #     1) статус триажа (red -> yellow -> green -> none);
    #     2) наличие непросмотренного врачом отчёта;
    #     3) потеря связи в VK (запрет сообщений);
    #     4) ФИО по алфавиту.
    patients = db.scalars(
        select(Patient)
        .options(
            selectinload(Patient.courses).joinedload(TreatmentCourse.regimen),
            selectinload(Patient.sessions),
        )
        .where(Patient.is_active.is_(True))
    ).all()

    rows = []
    for p in patients:
        last_session = p.sessions[0] if p.sessions else None
        active_course = next((c for c in p.courses if c.status == "active"), None)
        triage = last_session.triage_level if last_session else "none"
        unreviewed = bool(last_session and not last_session.doctor_reviewed)
        rows.append(
            {
                "patient": p,
                "course": active_course,
                "last_session": last_session,
                "triage": triage,
                "unreviewed": unreviewed,
            }
        )

    # Приоритет: Красный -> Жёлтый -> Зелёный, затем непросмотренные, затем потеря связи в VK
    rows.sort(
        key=lambda r: (
            TRIAGE_RANK.get(r["triage"], 3),
            not r["unreviewed"],
            r["patient"].vk_messages_allowed,
            r["patient"].full_name,
        )
    )

    regimens = db.scalars(select(Regimen).order_by(Regimen.id)).all()
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={"rows": rows, "regimens": regimens},
    )


# Веса сортировки статусов: чем меньше число, тем выше пациент в очереди врача
TRIAGE_RANK = {"red": 0, "yellow": 1, "green": 2, "none": 3}


@app.post("/patients/create")
def create_patient(
    full_name: str = Form(...),
    birth_date: date = Form(...),
    registration_group: str = Form("впервые выявленный"),
    regimen_code: str = Form(...),
    hiv_status: bool = Form(False),
    db: Session = Depends(get_db),
):
    # Регистрирует нового пациента (POST /patients/create).
    #     Генерирует уникальный код привязки к VK (вида TB-XXXX), создаёт активный курс
    #     лечения в интенсивной фазе и автоматически прикрепляет типовой набор препаратов
    #     для выбранного режима. После сохранения перенаправляет в карту пациента.
    doctor = db.scalar(select(Doctor))
    regimen = db.scalar(select(Regimen).where(Regimen.code == regimen_code))
    if not doctor or not regimen:
        raise HTTPException(status_code=400, detail="Сначала запустите seed_clinical.py")

    bind_code = f"TB-{random.randint(1002, 9999)}"
    patient = Patient(
        doctor_id=doctor.id,
        bind_code=bind_code,
        full_name=full_name.strip(),
        birth_date=birth_date,
        registration_date=date.today(),
        registration_group=registration_group,
        hiv_status=hiv_status,
        next_survey_date=date.today() + timedelta(days=30),
    )
    db.add(patient)
    db.flush()

    course = TreatmentCourse(
        patient_id=patient.id,
        regimen_id=regimen.id,
        current_phase="intensive",
        start_date=date.today(),
    )
    db.add(course)
    db.flush()

    default_drugs = REGIMEN_DEFAULT_DRUGS.get(regimen_code, [])
    drugs = db.scalars(select(Drug).where(Drug.name.in_(default_drugs))).all()
    for d in drugs:
        db.add(CourseDrug(course_id=course.id, drug_id=d.id, doses_per_day=d.default_doses_per_day))

    db.commit()
    return RedirectResponse(url=f"/patients/{patient.id}", status_code=303)


@app.get("/patients/{patient_id}", response_class=HTMLResponse)
def patient_detail(patient_id: int, request: Request, db: Session = Depends(get_db)):
    # Страница детальной карты мониторинга пациента (GET /patients/{patient_id}).
    #     Выводит текущий режим, препараты и полную хронологию пройденных опросов
    #     с таблицами дифференциации побочных эффектов.
    patient = db.scalar(
        select(Patient)
        .where(Patient.id == patient_id)
        .options(
            selectinload(Patient.courses)
            .joinedload(TreatmentCourse.regimen),
            selectinload(Patient.courses)
            .selectinload(TreatmentCourse.course_drugs)
            .joinedload(CourseDrug.drug),
            selectinload(Patient.sessions)
            .selectinload(SurveySession.reported_side_effects)
            .joinedload(ReportedSideEffect.side_effect),
        )
    )
    if not patient:
        raise HTTPException(status_code=404, detail="Пациент не найден")

    active_course = next((c for c in patient.courses if c.status == "active"), None)
    return templates.TemplateResponse(
        request=request,
        name="patient_detail.html",
        context={"patient": patient, "course": active_course}
    )


@app.post("/patients/{patient_id}/switch_phase")
def switch_phase(patient_id: int, db: Session = Depends(get_db)):
    course = db.scalar(
        select(TreatmentCourse).where(
            TreatmentCourse.patient_id == patient_id,
            TreatmentCourse.status == "active",
        )
    )
    if not course:
        raise HTTPException(status_code=404, detail="Активный курс не найден")
    course.current_phase = "continuation" if course.current_phase == "intensive" else "intensive"
    db.commit()
    return RedirectResponse(url=f"/patients/{patient_id}", status_code=303)


@app.post("/sessions/{session_id}/review")
def mark_reviewed(
    session_id: int,
    doctor_notes: str = Form(""),
    db: Session = Depends(get_db),
):
    sess = db.get(SurveySession, session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Сессия не найдена")
    sess.doctor_reviewed = True
    sess.doctor_notes = doctor_notes.strip() or None
    db.commit()
    return RedirectResponse(url=f"/patients/{sess.patient_id}", status_code=303)


@app.post("/patients/{patient_id}/trigger_vk_survey")
def trigger_vk_survey(patient_id: int, db: Session = Depends(get_db)):
    """Кнопка для врача (и демонстрации на защите): немедленно отправить приглашение в VK."""
    patient = db.get(Patient, patient_id)
    if not patient or not patient.vk_user_id:
        raise HTTPException(status_code=400, detail="Пациент ещё не привязал аккаунт ВКонтакте")

    resp = httpx.post(
        "https://api.vk.com/method/messages.send",
        data={
            "peer_id": patient.vk_user_id,
            "message": "Врач направил вам внеплановый/ежемесячный опрос. Нажмите «Пройти опрос».",
            "random_id": 0,
            "access_token": VK_BOT_TOKEN,
            "v": VK_API_VERSION,
        },
        timeout=10.0,
    ).json()

    if "error" in resp and resp["error"].get("error_code") == 901:
        patient.vk_messages_allowed = False
        db.commit()

    return RedirectResponse(url=f"/patients/{patient_id}", status_code=303)


@app.post("/patients/{patient_id}/reset_surveys")
def reset_surveys(
    patient_id: int,
    unbind_vk: bool = Form(False),
    db: Session = Depends(get_db),
):
    patient = db.get(Patient, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Пациент не найден")

    db.execute(delete(SurveySession).where(SurveySession.patient_id == patient_id))

    if unbind_vk:
        patient.vk_user_id = None
        patient.vk_messages_allowed = True

    patient.next_survey_date = date.today() + timedelta(days=30)
    db.commit()
    return RedirectResponse(url=f"/patients/{patient_id}", status_code=303)

