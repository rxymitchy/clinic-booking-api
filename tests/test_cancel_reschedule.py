import pytest

from clinic.models import Appointment

from .conftest import at

pytestmark = pytest.mark.django_db


def error_code(response):
    return response.json()["error"]["code"]


@pytest.fixture
def appointment(book, doctor, patient):
    res = book(doctor, patient, at(8, 10))
    assert res.status_code == 201
    return Appointment.objects.get(pk=res.json()["id"])


def available(api, doctor, date="2030-01-08"):
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": date})
    return [slot["start"] for slot in res.json()["slots"]]


# --- cancel ---------------------------------------------------------------------------
def test_cancel_frees_the_slot(api, doctor, other_patient, appointment, book):
    res = api.patch(
        f"/appointments/{appointment.pk}/cancel", {"reason": "Feeling better"}, format="json"
    )

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "cancelled"
    assert body["cancellation_reason"] == "Feeling better"
    assert body["cancelled_at"] is not None
    assert "2030-01-08T10:00:00+03:00" in available(api, doctor)
    # ...and someone else can now book it.
    assert book(doctor, other_patient, at(8, 10)).status_code == 201


def test_cancelling_twice_is_409(api, appointment):
    url = f"/appointments/{appointment.pk}/cancel"
    api.patch(url, {"reason": "First"}, format="json")

    res = api.patch(url, {"reason": "Second"}, format="json")

    assert res.status_code == 409
    assert error_code(res) == "APPOINTMENT_ALREADY_CANCELLED"
    appointment.refresh_from_db()
    assert appointment.cancellation_reason == "First"


@pytest.mark.parametrize("payload", [{}, {"reason": ""}, {"reason": "   "}])
def test_cancel_requires_a_reason(api, appointment, payload):
    res = api.patch(f"/appointments/{appointment.pk}/cancel", payload, format="json")

    assert res.status_code == 400
    assert "reason" in res.json()["error"]["details"]


def test_cancel_unknown_appointment_is_404(api, db):
    res = api.patch("/appointments/999/cancel", {"reason": "x"}, format="json")

    assert res.status_code == 404
    assert error_code(res) == "APPOINTMENT_NOT_FOUND"


def test_cannot_cancel_an_appointment_that_already_started(api, appointment, frozen_now):
    frozen_now.move_to(at(8, 10, 5))

    res = api.patch(f"/appointments/{appointment.pk}/cancel", {"reason": "late"}, format="json")

    assert res.status_code == 409
    assert error_code(res) == "APPOINTMENT_ALREADY_STARTED"


# --- reschedule -----------------------------------------------------------------------
def test_reschedule_moves_the_appointment_and_frees_the_old_slot(api, doctor, appointment):
    res = api.patch(
        f"/appointments/{appointment.pk}/reschedule",
        {"start_at": at(8, 15).isoformat(), "reason": "Clashes with work"},
        format="json",
    )

    assert res.status_code == 200
    assert res.json()["id"] == appointment.pk  # same appointment, new time
    assert res.json()["start_at"] == "2030-01-08T15:00:00+03:00"
    assert res.json()["end_at"] == "2030-01-08T15:30:00+03:00"
    slots = available(api, doctor)
    assert "2030-01-08T10:00:00+03:00" in slots
    assert "2030-01-08T15:00:00+03:00" not in slots
    event = appointment.events.last()
    assert event.event_type == "rescheduled"
    assert event.previous_start_at == at(8, 10)
    assert event.new_start_at == at(8, 15)


def test_reschedule_to_another_day(api, appointment):
    res = api.patch(
        f"/appointments/{appointment.pk}/reschedule",
        {"start_at": at(10, 9).isoformat()},
        format="json",
    )
    assert res.status_code == 200
    assert res.json()["start_at"] == "2030-01-10T09:00:00+03:00"


def test_reschedule_a_cancelled_appointment_is_409(api, appointment):
    api.patch(f"/appointments/{appointment.pk}/cancel", {"reason": "x"}, format="json")

    res = api.patch(
        f"/appointments/{appointment.pk}/reschedule",
        {"start_at": at(8, 15).isoformat()},
        format="json",
    )

    assert res.status_code == 409
    assert error_code(res) == "APPOINTMENT_CANCELLED"


def test_reschedule_into_a_taken_slot_is_409_and_changes_nothing(
    api, book, doctor, other_patient, appointment
):
    assert book(doctor, other_patient, at(8, 11)).status_code == 201

    res = api.patch(
        f"/appointments/{appointment.pk}/reschedule",
        {"start_at": at(8, 11).isoformat()},
        format="json",
    )

    assert res.status_code == 409
    assert error_code(res) == "SLOT_TAKEN"
    appointment.refresh_from_db()
    assert appointment.start_at == at(8, 10)


@pytest.mark.parametrize(
    "start_at, code",
    [
        (at(8, 13), "OUTSIDE_WORKING_HOURS"),
        (at(8, 10, 10), "SLOT_NOT_ALIGNED"),
        (at(6, 10), "SLOT_IN_PAST"),
        (at(7, 6, 30), "SLOT_TOO_SOON"),
        (at(8, 10), "SAME_SLOT"),
    ],
)
def test_reschedule_validates_new_slot_like_a_fresh_booking(api, appointment, start_at, code):
    res = api.patch(
        f"/appointments/{appointment.pk}/reschedule",
        {"start_at": start_at.isoformat()},
        format="json",
    )

    assert res.status_code == 400
    assert error_code(res) == code


def test_reschedule_requires_start_at(api, appointment):
    res = api.patch(f"/appointments/{appointment.pk}/reschedule", {}, format="json")
    assert res.status_code == 400
    assert "start_at" in res.json()["error"]["details"]


def test_reschedule_unknown_appointment_is_404(api, db):
    res = api.patch(
        "/appointments/999/reschedule", {"start_at": at(8, 15).isoformat()}, format="json"
    )
    assert res.status_code == 404


# --- bonus: patient's upcoming appointments ---------------------------------------------
def test_patient_upcoming_appointments_sorted_by_date(api, book, doctor, patient, frozen_now):
    book(doctor, patient, at(9, 14))
    book(doctor, patient, at(8, 11))
    cancelled = book(doctor, patient, at(8, 9)).json()["id"]
    api.patch(f"/appointments/{cancelled}/cancel", {"reason": "x"}, format="json")
    book(doctor, patient, at(7, 9))  # today 09:00 -- will be in the past shortly

    frozen_now.move_to(at(7, 9, 15))
    res = api.get(f"/patients/{patient.pk}/appointments")

    assert res.status_code == 200
    assert [a["start_at"] for a in res.json()] == [
        "2030-01-08T11:00:00+03:00",
        "2030-01-09T14:00:00+03:00",
    ]


def test_patient_appointments_unknown_patient_is_404(api, db):
    res = api.get("/patients/999/appointments")
    assert res.status_code == 404
    assert error_code(res) == "PATIENT_NOT_FOUND"
