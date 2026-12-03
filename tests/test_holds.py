"""
The 15-minute hold: a patient clicks a time, it is kept for them while they register,
and nobody else can take it in the meantime.
"""

from datetime import timedelta

import pytest

from clinic.models import Appointment, SlotClaim

from .conftest import at

pytestmark = pytest.mark.django_db


def error_code(response):
    return response.json()["error"]["code"]


@pytest.fixture
def hold(api):
    def _hold(doctor, start_at, **extra):
        payload = {"doctor_id": doctor.pk, "start_at": start_at.isoformat()} | extra
        return api.post("/holds", payload, format="json")

    return _hold


@pytest.fixture
def confirm(api):
    def _confirm(token, patient, **extra):
        payload = {"hold_token": token, "patient_id": patient.pk} | extra
        return api.post("/appointments", payload, format="json")

    return _confirm


def available(api, doctor, date="2030-01-08"):
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": date})
    return [slot["start"] for slot in res.json()["slots"]]


def test_clicking_a_time_holds_it_for_15_minutes(hold, doctor):
    res = hold(doctor, at(8, 10))

    assert res.status_code == 201
    body = res.json()
    assert body["status"] == "held"
    assert body["start_at"] == "2030-01-08T10:00:00+03:00"
    assert body["expires_at"] == "2030-01-07T06:15:00+03:00"  # now (06:00) + 15 min
    assert body["hold_token"]


def test_held_time_disappears_for_everyone_else(api, hold, doctor):
    hold(doctor, at(8, 10))

    assert "2030-01-08T10:00:00+03:00" not in available(api, doctor)


def test_second_patient_cannot_hold_a_held_time(hold, doctor):
    hold(doctor, at(8, 10))

    res = hold(doctor, at(8, 10))

    assert res.status_code == 409
    assert error_code(res) == "SLOT_HELD"
    assert "choose a different time" in res.json()["error"]["message"]


def test_direct_booking_cannot_steal_a_held_time(book, hold, doctor, other_patient):
    hold(doctor, at(8, 10))

    res = book(doctor, other_patient, at(8, 10))

    assert res.status_code == 409
    assert error_code(res) == "SLOT_HELD"


def test_patient_registers_then_confirms_the_hold(api, hold, confirm, doctor, frozen_now):
    token = hold(doctor, at(8, 10)).json()["hold_token"]
    frozen_now.tick(timedelta(minutes=10))  # patient takes 10 minutes to register
    patient_id = api.post(
        "/patients",
        {"first_name": "Faith", "last_name": "Chebet", "email": "faith@example.com"},
        format="json",
    ).json()["id"]

    res = api.post(
        "/appointments",
        {"hold_token": token, "patient_id": patient_id, "reason": "Check-up"},
        format="json",
    )

    assert res.status_code == 201
    assert res.json()["status"] == "booked"
    assert res.json()["patient_id"] == patient_id
    assert res.json()["reason"] == "Check-up"
    assert SlotClaim.objects.get(is_active=True).patient_id == patient_id
    events = list(Appointment.objects.get().events.values_list("event_type", flat=True))
    assert events == ["held", "booked"]


def test_hold_is_respected_even_if_now_under_one_hour_away(
    hold, confirm, doctor, patient, frozen_now
):
    """Held at 09:00 for 10:00; confirmed at 09:10 (50 min away). The hold guaranteed it."""
    frozen_now.move_to(at(7, 9))
    token = hold(doctor, at(7, 10)).json()["hold_token"]
    frozen_now.move_to(at(7, 9, 10))

    assert confirm(token, patient).status_code == 201


def test_confirming_twice_is_409(hold, confirm, doctor, patient):
    token = hold(doctor, at(8, 10)).json()["hold_token"]
    confirm(token, patient)

    res = confirm(token, patient)

    assert res.status_code == 409
    assert error_code(res) == "HOLD_ALREADY_CONFIRMED"


def test_expired_hold_stops_blocking_the_time(api, hold, doctor, frozen_now):
    hold(doctor, at(8, 10))
    frozen_now.tick(timedelta(minutes=15))

    assert "2030-01-08T10:00:00+03:00" in available(api, doctor)
    assert hold(doctor, at(8, 10)).status_code == 201  # someone else can hold it now
    assert Appointment.objects.filter(status="expired").count() == 1


def test_late_confirmation_still_books_if_nobody_took_the_time(
    hold, confirm, doctor, patient, frozen_now
):
    token = hold(doctor, at(8, 10)).json()["hold_token"]
    frozen_now.tick(timedelta(minutes=20))

    res = confirm(token, patient)

    assert res.status_code == 201
    assert res.json()["status"] == "booked"
    assert SlotClaim.objects.filter(is_active=True).count() == 1


def test_late_confirmation_fails_clearly_if_time_was_taken(
    hold, confirm, book, doctor, patient, other_patient, frozen_now
):
    token = hold(doctor, at(8, 10)).json()["hold_token"]
    frozen_now.tick(timedelta(minutes=20))
    assert book(doctor, other_patient, at(8, 10)).status_code == 201

    res = confirm(token, patient)

    assert res.status_code == 409
    assert error_code(res) == "HOLD_EXPIRED"


def test_releasing_a_hold_frees_the_time(api, hold, doctor):
    token = hold(doctor, at(8, 10)).json()["hold_token"]

    res = api.delete(f"/holds/{token}")

    assert res.status_code == 204
    assert "2030-01-08T10:00:00+03:00" in available(api, doctor)
    assert api.delete(f"/holds/{token}").status_code == 409  # already released


def test_released_hold_cannot_be_confirmed(api, hold, confirm, doctor, patient):
    token = hold(doctor, at(8, 10)).json()["hold_token"]
    api.delete(f"/holds/{token}")

    res = confirm(token, patient)

    assert res.status_code == 409
    assert error_code(res) == "HOLD_NOT_ACTIVE"


def test_confirmed_hold_cannot_be_released(api, hold, confirm, doctor, patient):
    token = hold(doctor, at(8, 10)).json()["hold_token"]
    confirm(token, patient)

    res = api.delete(f"/holds/{token}")

    assert res.status_code == 409
    assert error_code(res) == "HOLD_ALREADY_CONFIRMED"


def test_unknown_hold_token_is_404(api, confirm, patient):
    token = "00000000-0000-0000-0000-000000000000"

    assert error_code(confirm(token, patient)) == "HOLD_NOT_FOUND"
    assert api.delete(f"/holds/{token}").status_code == 404


def test_confirm_rejects_patient_already_busy_at_that_time(hold, confirm, book, doctor, patient):
    from clinic.models import Doctor, WorkingHours

    other_doctor = Doctor.objects.create(first_name="Brian", last_name="Kamau")
    WorkingHours.objects.create(
        doctor=other_doctor, weekday=1, start_time=at(8, 9).time(), end_time=at(8, 12).time()
    )
    assert book(other_doctor, patient, at(8, 10)).status_code == 201
    token = hold(doctor, at(8, 10)).json()["hold_token"]

    res = confirm(token, patient)

    assert res.status_code == 409
    assert error_code(res) == "PATIENT_DOUBLE_BOOKED"


def test_hold_is_validated_like_a_booking(hold, doctor):
    assert error_code(hold(doctor, at(8, 13))) == "OUTSIDE_WORKING_HOURS"
    assert error_code(hold(doctor, at(7, 6, 30))) == "SLOT_TOO_SOON"


def test_hold_and_direct_fields_cannot_be_mixed(api, patient, doctor):
    res = api.post(
        "/appointments",
        {
            "hold_token": "00000000-0000-0000-0000-000000000000",
            "patient_id": patient.pk,
            "doctor_id": doctor.pk,
        },
        format="json",
    )
    assert res.status_code == 400
    assert "doctor_id" in res.json()["error"]["details"]


def test_holds_cannot_be_cancelled_or_rescheduled_as_bookings(api, hold, doctor):
    hold(doctor, at(8, 10))
    appointment_id = Appointment.objects.get().pk

    cancel = api.patch(f"/appointments/{appointment_id}/cancel", {"reason": "x"}, format="json")
    move = api.patch(
        f"/appointments/{appointment_id}/reschedule",
        {"start_at": at(8, 11).isoformat()},
        format="json",
    )

    assert error_code(cancel) == "APPOINTMENT_NOT_BOOKED"
    assert error_code(move) == "APPOINTMENT_NOT_BOOKED"
