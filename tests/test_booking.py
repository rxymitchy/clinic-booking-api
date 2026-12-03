from datetime import UTC, datetime, time

import pytest
from django.db import IntegrityError, transaction

from clinic import errors
from clinic.models import (
    Appointment,
    AppointmentEvent,
    AppointmentStatus,
    Doctor,
    Patient,
    SlotClaim,
    WorkingHours,
)
from clinic.services import booking

from .conftest import EAT, at

pytestmark = pytest.mark.django_db


def error_code(response):
    return response.json()["error"]["code"]


def test_books_a_free_slot(book, doctor, patient):
    res = book(doctor, patient, at(8, 9, 30), reason="Annual check-up")

    assert res.status_code == 201
    body = res.json()
    assert body["status"] == "booked"
    assert body["start_at"] == "2030-01-08T09:30:00+03:00"
    assert body["end_at"] == "2030-01-08T10:00:00+03:00"
    assert body["doctor_id"] == doctor.pk
    assert body["patient_id"] == patient.pk
    assert body["reason"] == "Annual check-up"
    assert Appointment.objects.get().events.get().event_type == "booked"


def test_accepts_utc_input_for_the_same_instant(book, doctor, patient):
    res = book(doctor, patient, at(8, 9).astimezone(UTC))

    assert res.status_code == 201
    assert res.json()["start_at"] == "2030-01-08T09:00:00+03:00"


def test_naive_datetime_is_interpreted_as_clinic_local_time(api, doctor, patient):
    payload = {"doctor_id": doctor.pk, "patient_id": patient.pk, "start_at": "2030-01-08T09:00:00"}

    res = api.post("/appointments", payload, format="json")

    assert res.status_code == 201
    assert res.json()["start_at"] == "2030-01-08T09:00:00+03:00"


def test_slot_already_taken_is_409(book, doctor, patient, other_patient):
    assert book(doctor, patient, at(8, 10)).status_code == 201

    res = book(doctor, other_patient, at(8, 10))

    assert res.status_code == 409
    assert error_code(res) == "SLOT_TAKEN"


def test_patient_cannot_be_double_booked_across_doctors(book, doctor, patient):
    other_doctor = Doctor.objects.create(first_name="Brian", last_name="Kamau")
    WorkingHours.objects.create(
        doctor=other_doctor, weekday=1, start_time=time(9), end_time=time(12)
    )
    assert book(doctor, patient, at(8, 10)).status_code == 201

    res = book(other_doctor, patient, at(8, 10))

    assert res.status_code == 409
    assert error_code(res) == "PATIENT_DOUBLE_BOOKED"


@pytest.mark.parametrize(
    "start_at, code",
    [
        (at(8, 8, 30), "OUTSIDE_WORKING_HOURS"),  # before the doctor starts
        (at(8, 13), "OUTSIDE_WORKING_HOURS"),  # lunch break
        (at(8, 17), "OUTSIDE_WORKING_HOURS"),  # would run past 17:00
        (at(12, 10), "OUTSIDE_WORKING_HOURS"),  # Saturday: no working hours
        (at(8, 9, 15), "SLOT_NOT_ALIGNED"),  # not on a :00/:30 boundary
        (at(6, 10), "SLOT_IN_PAST"),  # yesterday
        (at(7, 6, 30), "SLOT_TOO_SOON"),  # within 1 hour of "now" (06:00)
    ],
)
def test_invalid_slots_are_rejected_with_400(book, doctor, patient, start_at, code):
    res = book(doctor, patient, start_at)

    assert res.status_code == 400
    assert error_code(res) == code
    assert res.json()["error"]["message"]
    assert not Appointment.objects.exists()


def test_booking_exactly_one_hour_ahead_is_allowed(book, doctor, patient, frozen_now):
    frozen_now.move_to(at(7, 9))

    assert error_code(book(doctor, patient, at(7, 9, 30))) == "SLOT_TOO_SOON"
    assert book(doctor, patient, at(7, 10)).status_code == 201


def test_too_far_in_the_future_is_rejected(book, doctor, patient):
    res = book(doctor, patient, datetime(2030, 6, 3, 9, tzinfo=EAT))  # > 90 days ahead

    assert res.status_code == 400
    assert error_code(res) == "SLOT_TOO_FAR_AHEAD"


def test_inactive_doctor_cannot_be_booked(book, doctor, patient):
    doctor.is_active = False
    doctor.save()

    res = book(doctor, patient, at(8, 10))

    assert res.status_code == 400
    assert error_code(res) == "DOCTOR_INACTIVE"


def test_unknown_doctor_or_patient_is_404(book, doctor, patient):
    res_doctor = book(Doctor(pk=999), patient, at(8, 10))
    res_patient = book(doctor, Patient(pk=999), at(8, 10))

    assert (res_doctor.status_code, error_code(res_doctor)) == (404, "DOCTOR_NOT_FOUND")
    assert (res_patient.status_code, error_code(res_patient)) == (404, "PATIENT_NOT_FOUND")


def test_invalid_field_types_return_field_level_errors(api, db):
    res = api.post("/appointments", {"doctor_id": "abc"}, format="json")

    assert res.status_code == 400
    assert error_code(res) == "VALIDATION_ERROR"
    assert set(res.json()["error"]["details"]) == {"doctor_id", "patient_id"}


def test_direct_booking_needs_doctor_and_time(api, patient):
    res = api.post("/appointments", {"patient_id": patient.pk}, format="json")

    assert res.status_code == 400
    assert set(res.json()["error"]["details"]) == {"doctor_id", "start_at"}


def _claim(appointment, start, active=True):
    return SlotClaim.objects.create(
        appointment=appointment,
        doctor=appointment.doctor,
        patient=appointment.patient,
        start_at=start,
        is_active=active,
    )


def _appointment(doctor, patient, status=AppointmentStatus.BOOKED):
    return Appointment.objects.create(
        doctor=doctor, patient=patient, start_at=at(8, 10), end_at=at(8, 10, 30), status=status
    )


def test_database_rejects_two_active_claims_on_one_slot(doctor, patient, other_patient):
    """The partial unique index is the real guarantee against races."""
    _claim(_appointment(doctor, patient), at(8, 10))
    with pytest.raises(IntegrityError), transaction.atomic():
        _claim(_appointment(doctor, other_patient), at(8, 10))


def test_database_allows_reclaiming_a_freed_slot(doctor, patient, other_patient):
    _claim(_appointment(doctor, patient, AppointmentStatus.CANCELLED), at(8, 10), active=False)
    _claim(_appointment(doctor, other_patient), at(8, 10))

    assert SlotClaim.objects.filter(start_at=at(8, 10)).count() == 2


def test_lost_race_is_reported_as_slot_taken(doctor, patient, other_patient, monkeypatch):
    """
    Simulate two requests passing the 'is it free?' check at the same moment: with the
    friendly pre-check disabled, only the DB constraint stands in the way -- and the
    resulting IntegrityError must surface as a clean SLOT_TAKEN, not a 500.
    """
    booking.book_appointment(doctor_id=doctor.pk, patient_id=patient.pk, start_at=at(8, 10))
    monkeypatch.setattr(booking, "_ensure_free", lambda *a, **k: None)

    with pytest.raises(errors.SlotTaken):
        booking.book_appointment(
            doctor_id=doctor.pk, patient_id=other_patient.pk, start_at=at(8, 10)
        )

    assert Appointment.objects.count() == 1
    assert AppointmentEvent.objects.count() == 1
