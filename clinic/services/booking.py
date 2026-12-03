"""
Booking use cases: book, cancel, reschedule, and list a patient's upcoming appointments.

Concurrency strategy
--------------------
Two patients may try to grab the same slot at the same moment. We do a friendly
"is it taken?" check first (to return a clear error in the common case), but the real
guarantee is the partial unique index on (doctor, start_at) WHERE status = 'booked'.
If two transactions race past the check, the database rejects the second INSERT/UPDATE
with an IntegrityError, which we translate into the same 409 SLOT_TAKEN error.
Cancel and reschedule lock the appointment row (SELECT ... FOR UPDATE) so that, e.g.,
a cancel and a reschedule of the same appointment cannot interleave.
"""

from datetime import datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from clinic import errors
from clinic.models import (
    Appointment,
    AppointmentEvent,
    AppointmentEventType,
    AppointmentStatus,
    Doctor,
    Patient,
)
from clinic.services.availability import (
    clinic_tz,
    earliest_bookable,
    is_working_slot,
    slot_length,
)

PATIENT_CONSTRAINT = "uniq_active_booking_per_patient_slot"


# --- lookups --------------------------------------------------------------------------
def get_doctor(doctor_id: int) -> Doctor:
    try:
        return Doctor.objects.get(pk=doctor_id)
    except Doctor.DoesNotExist:
        raise errors.DoctorNotFound(doctor_id=doctor_id) from None


def get_patient(patient_id: int) -> Patient:
    try:
        return Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        raise errors.PatientNotFound(patient_id=patient_id) from None


def _lock_appointment(appointment_id: int) -> Appointment:
    try:
        return (
            Appointment.objects.select_for_update()
            .select_related("doctor", "patient")
            .get(pk=appointment_id)
        )
    except Appointment.DoesNotExist:
        raise errors.AppointmentNotFound(appointment_id=appointment_id) from None


# --- validation -----------------------------------------------------------------------
def validate_slot(doctor: Doctor, start_at: datetime, now: datetime) -> None:
    """
    Every rule a slot must satisfy to be bookable, except "not already taken"
    (that one depends on who is asking -- see _ensure_free). Shared by book and reschedule
    so a reschedule is validated exactly like a fresh booking.
    """
    if timezone.is_naive(start_at):
        raise errors.InvalidSlot("start_at must include a timezone.")
    if not doctor.is_active:
        raise errors.DoctorInactive(doctor_id=doctor.pk)

    local = start_at.astimezone(clinic_tz())
    minutes = settings.CLINIC_SLOT_MINUTES
    if local.minute % minutes or local.second or local.microsecond:
        raise errors.SlotNotAligned(
            f"Appointments start on {minutes}-minute boundaries (e.g. 09:00, 09:30).",
            start_at=local.isoformat(),
        )
    if start_at <= now:
        raise errors.SlotInPast(start_at=local.isoformat())
    if start_at < earliest_bookable(now):
        lead = settings.CLINIC_MIN_BOOKING_LEAD_MINUTES
        raise errors.SlotTooSoon(
            f"Appointments must be booked at least {lead} minutes in advance.",
            earliest_allowed=earliest_bookable(now).astimezone(clinic_tz()).isoformat(),
        )
    horizon = settings.CLINIC_BOOKING_HORIZON_DAYS
    if local.date() > now.astimezone(clinic_tz()).date() + timedelta(days=horizon):
        raise errors.SlotTooFarAhead(f"Appointments can be booked at most {horizon} days ahead.")
    if not is_working_slot(doctor, start_at):
        raise errors.OutsideWorkingHours(start_at=local.isoformat(), doctor_id=doctor.pk)


def _ensure_free(
    doctor: Doctor, patient: Patient, start_at: datetime, exclude_id: int | None = None
) -> None:
    booked = Appointment.objects.filter(status=AppointmentStatus.BOOKED, start_at=start_at)
    if exclude_id is not None:
        booked = booked.exclude(pk=exclude_id)
    if booked.filter(doctor=doctor).exists():
        raise errors.SlotTaken(doctor_id=doctor.pk, start_at=start_at.isoformat())
    if booked.filter(patient=patient).exists():
        raise errors.PatientDoubleBooked(patient_id=patient.pk, start_at=start_at.isoformat())


def _translate_integrity_error(exc: IntegrityError, doctor: Doctor, start_at: datetime):
    """We lost a race: map the violated constraint back to a domain error."""
    if PATIENT_CONSTRAINT in str(exc):
        return errors.PatientDoubleBooked(start_at=start_at.isoformat())
    return errors.SlotTaken(doctor_id=doctor.pk, start_at=start_at.isoformat())


# --- use cases ------------------------------------------------------------------------
@transaction.atomic
def book_appointment(
    *,
    doctor_id: int,
    patient_id: int,
    start_at: datetime,
    reason: str = "",
    now: datetime | None = None,
) -> Appointment:
    now = now or timezone.now()
    doctor = get_doctor(doctor_id)
    patient = get_patient(patient_id)
    validate_slot(doctor, start_at, now)
    _ensure_free(doctor, patient, start_at)
    try:
        with transaction.atomic():  # savepoint, so the outer transaction survives a clash
            appointment = Appointment.objects.create(
                doctor=doctor,
                patient=patient,
                start_at=start_at,
                end_at=start_at + slot_length(),
                reason=reason,
            )
    except IntegrityError as exc:
        raise _translate_integrity_error(exc, doctor, start_at) from exc
    AppointmentEvent.objects.create(
        appointment=appointment, event_type=AppointmentEventType.BOOKED, new_start_at=start_at
    )
    return appointment


@transaction.atomic
def cancel_appointment(
    *, appointment_id: int, reason: str, now: datetime | None = None
) -> Appointment:
    now = now or timezone.now()
    appointment = _lock_appointment(appointment_id)
    if appointment.is_cancelled:
        raise errors.AppointmentAlreadyCancelled(
            appointment_id=appointment.pk,
            cancelled_at=appointment.cancelled_at.isoformat() if appointment.cancelled_at else None,
        )
    if appointment.start_at <= now:
        raise errors.AppointmentAlreadyStarted(appointment_id=appointment.pk)

    appointment.status = AppointmentStatus.CANCELLED
    appointment.cancellation_reason = reason
    appointment.cancelled_at = now
    appointment.save(update_fields=["status", "cancellation_reason", "cancelled_at", "updated_at"])
    AppointmentEvent.objects.create(
        appointment=appointment,
        event_type=AppointmentEventType.CANCELLED,
        previous_start_at=appointment.start_at,
        note=reason,
    )
    return appointment


@transaction.atomic
def reschedule_appointment(
    *, appointment_id: int, new_start_at: datetime, reason: str = "", now: datetime | None = None
) -> Appointment:
    """
    Move an appointment to a new slot with the same doctor.

    Updating the existing row (rather than cancel + create) keeps the appointment's id
    stable for the patient and frees the old slot in the same atomic write.
    """
    now = now or timezone.now()
    appointment = _lock_appointment(appointment_id)
    if appointment.is_cancelled:
        raise errors.AppointmentCancelled(appointment_id=appointment.pk)
    if appointment.start_at <= now:
        raise errors.AppointmentAlreadyStarted(appointment_id=appointment.pk)
    if new_start_at == appointment.start_at:
        raise errors.SameSlot(appointment_id=appointment.pk)

    doctor = appointment.doctor
    validate_slot(doctor, new_start_at, now)
    _ensure_free(doctor, appointment.patient, new_start_at, exclude_id=appointment.pk)

    previous_start_at = appointment.start_at
    appointment.start_at = new_start_at
    appointment.end_at = new_start_at + slot_length()
    try:
        with transaction.atomic():
            appointment.save(update_fields=["start_at", "end_at", "updated_at"])
    except IntegrityError as exc:
        raise _translate_integrity_error(exc, doctor, new_start_at) from exc
    AppointmentEvent.objects.create(
        appointment=appointment,
        event_type=AppointmentEventType.RESCHEDULED,
        previous_start_at=previous_start_at,
        new_start_at=new_start_at,
        note=reason,
    )
    return appointment


def upcoming_appointments_for_patient(
    patient_id: int, now: datetime | None = None
) -> QuerySet[Appointment]:
    """Booked appointments that haven't started yet, soonest first."""
    now = now or timezone.now()
    patient = get_patient(patient_id)
    return (
        Appointment.objects.filter(
            patient=patient, status=AppointmentStatus.BOOKED, start_at__gt=now
        )
        .select_related("doctor", "patient")
        .order_by("start_at", "id")
    )
