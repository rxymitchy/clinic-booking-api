"""
Booking use cases: hold, confirm, book, cancel, reschedule, release, and a patient's
upcoming appointments.

How a time is protected
-----------------------
An appointment occupies one or more 30-minute slots, and each occupied slot is one
SlotClaim row. The database allows only one *active* claim per doctor per slot. So:

* Patient picks 10:00 -> a HOLD claims the slot for 15 minutes; everyone else stops
  seeing it. Confirming the hold with the patient's details turns it into a BOOKING.
* A hold that isn't confirmed in time stops counting immediately (availability ignores
  it) and is tidied up the next time anyone tries to use that slot -- no cron job needed.
* If two requests race for the same slot, the friendly pre-checks may both pass, but the
  unique index lets only one INSERT succeed; the loser gets a clean 409, never a 500.
* Cancel / reschedule / confirm lock the appointment row (SELECT ... FOR UPDATE), so two
  operations on the same appointment cannot interleave.
"""

import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from clinic import errors
from clinic.models import (
    Appointment,
    AppointmentEvent,
    Doctor,
    Patient,
    SlotClaim,
)
from clinic.models import AppointmentEventType as Event
from clinic.models import AppointmentStatus as Status
from clinic.services.availability import (
    clinic_tz,
    earliest_bookable,
    slot_starts,
    working_slots,
)

PATIENT_CONSTRAINT = "uniq_active_claim_per_patient_slot"


def _local(value: datetime) -> str:
    return value.astimezone(clinic_tz()).isoformat()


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


def _locked_appointments():
    """
    Lock only the appointment row. ``patient`` is nullable (a hold has no patient yet), so
    joining it would be an outer join, which PostgreSQL refuses to lock FOR UPDATE.
    """
    return Appointment.objects.select_for_update(of=("self",)).select_related("doctor")


def _lock_appointment(appointment_id: int) -> Appointment:
    try:
        return _locked_appointments().get(pk=appointment_id)
    except Appointment.DoesNotExist:
        raise errors.AppointmentNotFound(appointment_id=appointment_id) from None


def _lock_hold(hold_token: uuid.UUID) -> Appointment:
    try:
        return _locked_appointments().get(hold_token=hold_token)
    except Appointment.DoesNotExist:
        raise errors.HoldNotFound() from None


def _log(appointment: Appointment, event_type: str, previous=None, new=None, note="") -> None:
    AppointmentEvent.objects.create(
        appointment=appointment,
        event_type=event_type,
        previous_start_at=previous,
        new_start_at=new,
        note=note,
    )


# --- validation -----------------------------------------------------------------------
def validate_duration(duration_minutes: int) -> None:
    """
    Any whole number of slots: 30, 60, 90, 120, 150 ... minutes. There is no fixed maximum;
    the doctor's working hours are the limit (see validate_slot).
    """
    slot = settings.CLINIC_SLOT_MINUTES
    if duration_minutes < slot or duration_minutes % slot:
        raise errors.InvalidDuration(
            f"Appointments last {slot} minutes or longer, in steps of {slot} minutes.",
            duration_minutes=duration_minutes,
        )


def validate_slot(doctor: Doctor, start_at: datetime, duration_minutes: int, now: datetime) -> None:
    """
    Every rule a time must satisfy to be bookable, except "is it free?" (see _ensure_free).
    Shared by hold, book and reschedule, so all three are validated identically.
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
            earliest_allowed=_local(earliest_bookable(now)),
        )
    horizon = settings.CLINIC_BOOKING_HORIZON_DAYS
    if local.date() > now.astimezone(clinic_tz()).date() + timedelta(days=horizon):
        raise errors.SlotTooFarAhead(f"Appointments can be booked at most {horizon} days ahead.")
    # Every 30-minute piece must be a working slot of that day. This is what limits a long
    # appointment: it can't run into a lunch break or past the end of the doctor's hours.
    # (Counting first means an absurd duration is rejected without building a huge list.)
    working = {slot.start for slot in working_slots(doctor, local.date())}
    if duration_minutes // minutes > len(working) or not all(
        s in working for s in slot_starts(start_at, duration_minutes)
    ):
        message = None
        if duration_minutes > minutes:
            message = (
                f"A {duration_minutes}-minute appointment at this time would run outside "
                "the doctor's working hours."
            )
        raise errors.OutsideWorkingHours(message, start_at=local.isoformat(), doctor_id=doctor.pk)


# --- slot claims ----------------------------------------------------------------------
def _expire(hold: Appointment) -> None:
    hold.status = Status.EXPIRED
    hold.save(update_fields=["status", "updated_at"])
    hold.claims.filter(is_active=True).update(is_active=False)
    _log(hold, Event.EXPIRED, previous=hold.start_at)


def _release_expired_holds(doctor: Doctor, starts: list[datetime], now: datetime) -> None:
    """Tidy up holds on these slots whose 15 minutes are over, so they stop blocking."""
    ids = set(
        SlotClaim.objects.filter(
            doctor=doctor,
            start_at__in=starts,
            is_active=True,
            appointment__status=Status.HELD,
            appointment__hold_expires_at__lte=now,
        ).values_list("appointment_id", flat=True)
    )
    stale = Appointment.objects.select_for_update().filter(
        pk__in=ids, status=Status.HELD, hold_expires_at__lte=now
    )
    for hold in stale.order_by("pk"):
        _expire(hold)


def _ensure_free(
    doctor: Doctor,
    starts: list[datetime],
    patient: Patient | None = None,
    exclude_id: int | None = None,
) -> None:
    """Friendly pre-check that explains *why* a time is unavailable."""
    claims = SlotClaim.objects.filter(is_active=True, start_at__in=starts).select_related(
        "appointment"
    )
    if exclude_id is not None:
        claims = claims.exclude(appointment_id=exclude_id)
    blocking = claims.filter(doctor=doctor).order_by("start_at").first()
    if blocking is not None:
        details = {"doctor_id": doctor.pk, "start_at": _local(blocking.start_at)}
        if blocking.appointment.status == Status.HELD:
            raise errors.SlotHeld(**details)
        raise errors.SlotTaken(**details)
    if patient is not None and claims.filter(patient=patient).exists():
        raise errors.PatientDoubleBooked(patient_id=patient.pk, start_at=_local(starts[0]))


def _claim(appointment: Appointment, starts: list[datetime], patient: Patient | None) -> None:
    """
    Insert one claim per 30-minute slot. This is the race-proof step: if another request
    claimed one of these slots a moment ago, the unique index rejects the insert.
    """
    try:
        with transaction.atomic():  # savepoint, so we can still query after a clash
            SlotClaim.objects.bulk_create(
                [
                    SlotClaim(
                        appointment=appointment,
                        doctor_id=appointment.doctor_id,
                        patient=patient,
                        start_at=start,
                    )
                    for start in starts
                ]
            )
    except IntegrityError as exc:
        # We lost a race. Re-check to tell the caller exactly what happened.
        _ensure_free(appointment.doctor, starts, patient, exclude_id=appointment.pk)
        if PATIENT_CONSTRAINT in str(exc):
            raise errors.PatientDoubleBooked(start_at=_local(starts[0])) from exc
        raise errors.SlotTaken(doctor_id=appointment.doctor_id, start_at=_local(starts[0])) from exc


def _deactivate_claims(appointment: Appointment) -> None:
    appointment.claims.filter(is_active=True).update(is_active=False)


# --- use cases ------------------------------------------------------------------------
@transaction.atomic
def hold_slot(
    *,
    doctor_id: int,
    start_at: datetime,
    duration_minutes: int | None = None,
    now: datetime | None = None,
) -> Appointment:
    """Reserve a time for CLINIC_HOLD_MINUTES while the patient fills in their details."""
    now = now or timezone.now()
    duration_minutes = duration_minutes or settings.CLINIC_SLOT_MINUTES
    doctor = get_doctor(doctor_id)
    validate_duration(duration_minutes)
    validate_slot(doctor, start_at, duration_minutes, now)
    starts = slot_starts(start_at, duration_minutes)
    _release_expired_holds(doctor, starts, now)
    _ensure_free(doctor, starts)

    hold = Appointment.objects.create(
        doctor=doctor,
        start_at=start_at,
        end_at=start_at + timedelta(minutes=duration_minutes),
        status=Status.HELD,
        hold_token=uuid.uuid4(),
        hold_expires_at=now + timedelta(minutes=settings.CLINIC_HOLD_MINUTES),
    )
    _claim(hold, starts, patient=None)
    _log(hold, Event.HELD, new=start_at)
    return hold


@transaction.atomic
def release_hold(*, hold_token: uuid.UUID) -> Appointment:
    """The patient gave up before confirming: free the time immediately."""
    hold = _lock_hold(hold_token)
    if hold.status == Status.BOOKED:
        raise errors.HoldAlreadyConfirmed(appointment_id=hold.pk)
    if hold.status != Status.HELD:
        raise errors.HoldNotActive(status=hold.status)
    hold.status = Status.RELEASED
    hold.save(update_fields=["status", "updated_at"])
    _deactivate_claims(hold)
    _log(hold, Event.RELEASED, previous=hold.start_at)
    return hold


@transaction.atomic
def book_appointment(
    *,
    patient_id: int,
    doctor_id: int | None = None,
    start_at: datetime | None = None,
    duration_minutes: int | None = None,
    hold_token: uuid.UUID | None = None,
    reason: str = "",
    now: datetime | None = None,
) -> Appointment:
    """
    Book an appointment, either by confirming a hold (the normal website flow) or
    directly from doctor + time (e.g. a receptionist booking over the phone).
    """
    now = now or timezone.now()
    patient = get_patient(patient_id)
    if hold_token is not None:
        return _confirm_hold(hold_token, patient, reason, now)

    duration_minutes = duration_minutes or settings.CLINIC_SLOT_MINUTES
    doctor = get_doctor(doctor_id)
    validate_duration(duration_minutes)
    validate_slot(doctor, start_at, duration_minutes, now)
    starts = slot_starts(start_at, duration_minutes)
    _release_expired_holds(doctor, starts, now)
    _ensure_free(doctor, starts, patient)

    appointment = Appointment.objects.create(
        doctor=doctor,
        patient=patient,
        start_at=start_at,
        end_at=start_at + timedelta(minutes=duration_minutes),
        status=Status.BOOKED,
        reason=reason,
    )
    _claim(appointment, starts, patient)
    _log(appointment, Event.BOOKED, new=start_at)
    return appointment


def _confirm_hold(
    hold_token: uuid.UUID, patient: Patient, reason: str, now: datetime
) -> Appointment:
    hold = _lock_hold(hold_token)
    if hold.status == Status.BOOKED:
        raise errors.HoldAlreadyConfirmed(appointment_id=hold.pk)
    if hold.status == Status.RELEASED:
        raise errors.HoldNotActive(status=hold.status)

    starts = slot_starts(hold.start_at, hold.duration_minutes)
    if hold.status == Status.HELD and hold.hold_expires_at > now:
        # Hold still valid: the time is ours. Only the patient must not be busy elsewhere.
        if SlotClaim.objects.filter(is_active=True, patient=patient, start_at__in=starts).exists():
            raise errors.PatientDoubleBooked(patient_id=patient.pk, start_at=_local(starts[0]))
        try:
            with transaction.atomic():
                hold.claims.filter(is_active=True).update(patient=patient)
        except IntegrityError as exc:
            raise errors.PatientDoubleBooked(patient_id=patient.pk) from exc
    else:
        # The 15 minutes ran out. If nobody took the time meanwhile, book it anyway.
        if hold.status == Status.HELD:
            _expire(hold)
        validate_slot(hold.doctor, hold.start_at, hold.duration_minutes, now)
        _release_expired_holds(hold.doctor, starts, now)
        try:
            _ensure_free(hold.doctor, starts, patient)
            _claim(hold, starts, patient)
        except (errors.SlotTaken, errors.SlotHeld) as exc:
            raise errors.HoldExpired(start_at=_local(hold.start_at)) from exc

    hold.patient = patient
    hold.status = Status.BOOKED
    hold.reason = reason
    hold.save(update_fields=["patient", "status", "reason", "updated_at"])
    _log(hold, Event.BOOKED, new=hold.start_at)
    return hold


@transaction.atomic
def cancel_appointment(
    *, appointment_id: int, reason: str, now: datetime | None = None
) -> Appointment:
    now = now or timezone.now()
    appointment = _lock_appointment(appointment_id)
    if appointment.status == Status.CANCELLED:
        raise errors.AppointmentAlreadyCancelled(
            appointment_id=appointment.pk,
            cancelled_at=_local(appointment.cancelled_at) if appointment.cancelled_at else None,
        )
    if appointment.status != Status.BOOKED:
        raise errors.AppointmentNotBooked(appointment_id=appointment.pk, status=appointment.status)
    if appointment.start_at <= now:
        raise errors.AppointmentAlreadyStarted(appointment_id=appointment.pk)

    appointment.status = Status.CANCELLED
    appointment.cancellation_reason = reason
    appointment.cancelled_at = now
    appointment.save(update_fields=["status", "cancellation_reason", "cancelled_at", "updated_at"])
    _deactivate_claims(appointment)  # every slot it held is bookable again
    _log(appointment, Event.CANCELLED, previous=appointment.start_at, note=reason)
    return appointment


@transaction.atomic
def reschedule_appointment(
    *, appointment_id: int, new_start_at: datetime, reason: str = "", now: datetime | None = None
) -> Appointment:
    """
    Move a booking to a new time with the same doctor and the same length. The old slots
    are freed and the new ones claimed in one transaction; the id stays the same.
    """
    now = now or timezone.now()
    appointment = _lock_appointment(appointment_id)
    if appointment.status == Status.CANCELLED:
        raise errors.AppointmentCancelled(appointment_id=appointment.pk)
    if appointment.status != Status.BOOKED:
        raise errors.AppointmentNotBooked(appointment_id=appointment.pk, status=appointment.status)
    if appointment.start_at <= now:
        raise errors.AppointmentAlreadyStarted(appointment_id=appointment.pk)
    if new_start_at == appointment.start_at:
        raise errors.SameSlot(appointment_id=appointment.pk)

    duration = appointment.duration_minutes
    doctor = appointment.doctor
    validate_slot(doctor, new_start_at, duration, now)
    starts = slot_starts(new_start_at, duration)
    _release_expired_holds(doctor, starts, now)
    _ensure_free(doctor, starts, appointment.patient, exclude_id=appointment.pk)

    previous_start_at = appointment.start_at
    _deactivate_claims(appointment)
    _claim(appointment, starts, appointment.patient)
    appointment.start_at = new_start_at
    appointment.end_at = new_start_at + timedelta(minutes=duration)
    appointment.save(update_fields=["start_at", "end_at", "updated_at"])
    _log(
        appointment,
        Event.RESCHEDULED,
        previous=previous_start_at,
        new=new_start_at,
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
        Appointment.objects.filter(patient=patient, status=Status.BOOKED, start_at__gt=now)
        .select_related("doctor", "patient")
        .order_by("start_at", "id")
    )
