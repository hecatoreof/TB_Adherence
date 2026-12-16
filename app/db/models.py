# Реляционная модель данных (ORM SQLAlchemy) для PostgreSQL.
#
# Содержит три логических слоя таблиц:
# 1. Учётные данные врачей и пациентов (doctors, patients).
# 2. Клинические справочники режимов, препаратов и побочных эффектов
#    (regimens, drugs, side_effects, drug_side_effects).
# 3. Активные назначения и журнал прохождения опросов
#    (treatment_courses, course_drugs, survey_sessions, reported_side_effects).

from datetime import date, datetime
from typing import List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Table,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base

# Вспомогательная таблица связи «многие-ко-многим» между препаратами
# и характерными для них побочными эффектами
drug_side_effects = Table(
    "drug_side_effects",
    Base.metadata,
    Column("drug_id", ForeignKey("drugs.id", ondelete="CASCADE"), primary_key=True),
    Column("side_effect_id", ForeignKey("side_effects.id", ondelete="CASCADE"), primary_key=True),
    Column("risk_weight", SmallInteger, default=2),
)


class Doctor(Base):
    # Лечащий врач-фтизиатр, ведущий пациентов в системе
    __tablename__ = "doctors"

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)

    patients: Mapped[List["Patient"]] = relationship(back_populates="doctor")


class Patient(Base):
    # Карта пациента, поставленного на диспансерный учёт.
    #    Привязка к мессенджеру выполняется по одноразовому коду bind_code,
    #    который врач передаёт пациенту при регистрации.

    __tablename__ = "patients"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"), nullable=False)
    bind_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)             # код, назначенный врачом (пример: TB-1001)
    vk_user_id: Mapped[Optional[int]] = mapped_column(BigInteger, unique=True, nullable=True)   # vk id пациента (после того, как он прошёл нулевой опрос), автоматически подцепляется
    vk_messages_allowed: Mapped[bool] = mapped_column(Boolean, default=True)                    # становится False, если пациент запретил сообщения от сообщества (ошибка VK 901)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)                         # полное имя пацента
    birth_date: Mapped[date] = mapped_column(Date, nullable=False)                              # дата рождения
    registration_date: Mapped[date] = mapped_column(Date, default=date.today)                   # дата регистрации
    registration_group: Mapped[str] = mapped_column(String(60), default="впервые выявленный")   # регистрационная группа: врервые выявленные/рецидивы/после неэффективого курса/после прерывания курса/переведённые/прочие
    hiv_status: Mapped[bool] = mapped_column(Boolean, default=False)                            # наличие ВИЧ
    takes_art: Mapped[bool] = mapped_column(Boolean, default=False)                             #
    comorbidities: Mapped[list] = mapped_column(JSONB, default=list)                            # сопутствующие заболевания
    preferred_reminder_hour: Mapped[int] = mapped_column(SmallInteger, default=10)              # предпочтительное время опроса (на нулевом опросе устанавливается)
    next_survey_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)               # дата следующего опроса
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)                              # флаг активности (там разные сценарии)

    doctor: Mapped["Doctor"] = relationship(back_populates="patients")
    courses: Mapped[List["TreatmentCourse"]] = relationship(
        back_populates="patient", cascade="all, delete-orphan"
    )
    sessions: Mapped[List["SurveySession"]] = relationship(
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="desc(SurveySession.completed_at)",
    )


class Regimen(Base):
    # Справочник стандартных режимов химиотерапии туберкулёза (ЛЧ, ИР, МЛУ, пре-ШЛУ, ШЛУ).
    __tablename__ = "regimens"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)          # Коды: HR_TB, MDR_6M,...
    name: Mapped[str] = mapped_column(String(180), nullable=False)                      # Полные названия : Изониазид-резистентный ТБ (от 6 мес.), МЛУ ТБ (укороченный, 6 мес.)
    intensive_phase_months: Mapped[int] = mapped_column(Integer, nullable=False)        # кол-во месяцев интенсивной фазы
    continuation_phase_months: Mapped[int] = mapped_column(Integer, nullable=False)


class Drug(Base):
    # Справочник противотуберкулёзных препаратов и правил их приёма. Приложение А3.1-3
    __tablename__ = "drugs"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)             # Изониазид, Рифампицин, Этамбутол и т.д. из PDF
    line_group: Mapped[str] = mapped_column(String(30), nullable=False)                     # ряд: препараты певого ряда,
    default_doses_per_day: Mapped[int] = mapped_column(SmallInteger, default=1)             # доза в день
    food_instruction: Mapped[str] = mapped_column(Text, default="по назначению врача")      # приём с пищей

    side_effects: Mapped[List["SideEffect"]] = relationship(
        secondary=drug_side_effects, back_populates="drugs"
    )


class SideEffect(Base):
    # Справочник побочных эффектов.
    #     Поле confounder_questions (JSONB) хранит список уточняющих вопросов о реальных
    #     бытовых действиях пациента, чтобы отличить реакцию на препарат от внешней причины.
    __tablename__ = "side_effects"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    body_system: Mapped[str] = mapped_column(String(60), nullable=False)
    short_label: Mapped[str] = mapped_column(String(36), nullable=False)  # <= 40 симв. для кнопок VK
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    patient_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    is_red_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    confounder_questions: Mapped[list] = mapped_column(JSONB, default=list)

    drugs: Mapped[List["Drug"]] = relationship(
        secondary=drug_side_effects, back_populates="side_effects"
    )


class TreatmentCourse(Base):
    # Конкретный курс лечения пациента с текущей фазой (интенсивная / продолжения).
    __tablename__ = "treatment_courses"

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"))
    regimen_id: Mapped[int] = mapped_column(ForeignKey("regimens.id"))
    current_phase: Mapped[str] = mapped_column(String(20), default="intensive")                     # текущая фаза
    start_date: Mapped[date] = mapped_column(Date, default=date.today)                              # дата начала
    status: Mapped[str] = mapped_column(String(30), default="active")

    patient: Mapped["Patient"] = relationship(back_populates="courses")
    regimen: Mapped["Regimen"] = relationship()
    course_drugs: Mapped[List["CourseDrug"]] = relationship(
        back_populates="course", cascade="all, delete-orphan"
    )


class CourseDrug(Base):
    # Назначенный препарат в рамках конкретного курса лечения пациента.
    __tablename__ = "course_drugs"

    id: Mapped[int] = mapped_column(primary_key=True)
    course_id: Mapped[int] = mapped_column(ForeignKey("treatment_courses.id", ondelete="CASCADE"))
    drug_id: Mapped[int] = mapped_column(ForeignKey("drugs.id"))
    daily_dose_mg: Mapped[Optional[float]] = mapped_column(Numeric(7, 2), nullable=True)
    doses_per_day: Mapped[int] = mapped_column(SmallInteger, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    course: Mapped["TreatmentCourse"] = relationship(back_populates="course_drugs")
    drug: Mapped["Drug"] = relationship()


class SurveySession(Base):
    # Запись о пройденном опросе (этап 0 «постановка на учёт» либо ежемесячный контроль).
    #     Хранит рассчитанную приверженность, отмеченные симптомы, итоговый уровень
    #     приоритета (green / yellow / red) и статус просмотра отчёта врачом.
    __tablename__ = "survey_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"))
    course_id: Mapped[Optional[int]] = mapped_column(ForeignKey("treatment_courses.id"), nullable=True)
    stage_type: Mapped[str] = mapped_column(String(30), nullable=False)  # registration / monthly_intensive / monthly_continuation
    month_number: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    missed_days_last_month: Mapped[int] = mapped_column(Integer, default=0)
    miss_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    adherence_percent: Mapped[Optional[float]] = mapped_column(Numeric(5, 2), nullable=True)
    correct_administration: Mapped[bool] = mapped_column(Boolean, default=True)
    general_wellbeing_score: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    tb_symptoms: Mapped[list] = mapped_column(JSONB, default=list)
    baseline_notes: Mapped[dict] = mapped_column(JSONB, default=dict)

    triage_level: Mapped[str] = mapped_column(String(15), default="green")  # green / yellow / red
    patient_recommendation: Mapped[str] = mapped_column(Text, default="")
    doctor_reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    doctor_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    patient: Mapped["Patient"] = relationship(back_populates="sessions")
    reported_side_effects: Mapped[List["ReportedSideEffect"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )


class ReportedSideEffect(Base):
    # Детализация отдельного побочного эффекта, отмеченного пациентом в конкретном опросе.
    #     Включает ответы на уточняющие вопросы о бытовых действиях, совпавшие препараты
    #     из активной схемы и расчётный вердикт вероятности связи с терапией.
    __tablename__ = "reported_side_effects"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("survey_sessions.id", ondelete="CASCADE"))
    side_effect_id: Mapped[int] = mapped_column(ForeignKey("side_effects.id"))
    severity: Mapped[int] = mapped_column(SmallInteger, default=1)  # 1-лёгкая, 2-умеренная, 3-выраженная
    days_duration: Mapped[int] = mapped_column(Integer, default=1)
    linked_to_intake_time: Mapped[bool] = mapped_column(Boolean, default=False)
    confounder_answers: Mapped[dict] = mapped_column(JSONB, default=dict)
    suspected_drugs: Mapped[list] = mapped_column(JSONB, default=list)
    causality_score: Mapped[int] = mapped_column(Integer, default=0)
    causality_verdict: Mapped[str] = mapped_column(String(30), default="possible")

    session: Mapped["SurveySession"] = relationship(back_populates="reported_side_effects")
    side_effect: Mapped["SideEffect"] = relationship()