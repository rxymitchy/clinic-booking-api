"""
Appointments longer than 30 minutes, with no fixed maximum: the doctor's working hours
are the limit. A 2-hour appointment at 10:00 occupies four
30-minute slots (10:00, 10:30, 11:00, 11:30); the slots before and after stay bookable.
"""

import pytest

from clinic.models import SlotClaim

from .conftest import at

pytestmark = pytest.mark.django_db


def error_code(response):
    return response.json()["error"]["code"]


def available(api, doctor, date="2030-01-08", **params):
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": date} | params)
    assert res.status_code == 200, res.json()
    return [slot["start"][11:16] for slot in res.json()["slots"]]


def test_two_hour_booking_takes_four_slots_and_leaves_the_rest(api, book, doctor, patient):
    res = book(doctor, patient, at(8, 10), duration_minutes=120)

    assert res.status_code == 201
    assert res.json()["end_at"] == "2030-01-08T12:00:00+03:00"
    assert res.json()["duration_minutes"] == 120
    assert SlotClaim.objects.filter(is_active=True).count() == 4
    # Morning was 09:00..12:30 (8 slots). 10:00-11:30 are gone; 09:00, 09:30, 12:00, 12:30 remain.
    assert available(api, doctor)[:4] == ["09:00", "09:30", "12:00", "12:30"]


def test_other_patient_cannot_book_inside_a_long_appointment(book, doctor, patient, other_patient):
    book(doctor, patient, at(8, 10), duration_minutes=120)

    res = book(doctor, other_patient, at(8, 11, 30))

    assert res.status_code == 409
    assert error_code(res) == "SLOT_TAKEN"


def test_long_booking_cannot_overlap_an_existing_one(book, doctor, patient, other_patient):
    book(doctor, other_patient, at(8, 11))

    res = book(doctor, patient, at(8, 10), duration_minutes=120)  # would cover 11:00

    assert res.status_code == 409
    assert error_code(res) == "SLOT_TAKEN"
    assert SlotClaim.objects.filter(is_active=True).count() == 1  # nothing half-booked


def test_long_appointment_cannot_run_into_lunch_or_after_hours(book, doctor, patient):
    lunch = book(doctor, patient, at(8, 12), duration_minutes=90)  # 12:00-13:30, lunch at 13:00
    too_late = book(doctor, patient, at(8, 16, 30), duration_minutes=60)  # ends 17:30
    fits = book(doctor, patient, at(8, 16), duration_minutes=60)  # 16:00-17:00

    assert error_code(lunch) == "OUTSIDE_WORKING_HOURS"
    assert "90-minute" in lunch.json()["error"]["message"]
    assert error_code(too_late) == "OUTSIDE_WORKING_HOURS"
    assert fits.status_code == 201


@pytest.mark.parametrize("minutes", [0, 15, 45, 100])
def test_duration_must_be_whole_30_minute_slots(book, doctor, patient, minutes):
    res = book(doctor, patient, at(8, 10), duration_minutes=minutes)

    assert res.status_code == 400
    assert error_code(res) in {"INVALID_DURATION", "VALIDATION_ERROR"}


def test_no_fixed_maximum_a_three_hour_session_fits_the_afternoon(api, book, doctor, patient):
    """Longer than 2 hours is fine as long as it fits the working block (14:00-17:00)."""
    res = book(doctor, patient, at(8, 14), duration_minutes=180)

    assert res.status_code == 201
    assert res.json()["end_at"] == "2030-01-08T17:00:00+03:00"
    assert SlotClaim.objects.filter(is_active=True).count() == 6
    # Only the afternoon is taken; the whole morning is still bookable.
    assert available(api, doctor) == [
        "09:00", "09:30", "10:00", "10:30", "11:00", "11:30", "12:00", "12:30"
    ]  # fmt: skip


def test_four_hour_session_fills_the_morning_block_only(api, book, doctor, patient):
    res = book(doctor, patient, at(8, 9), duration_minutes=240)  # 09:00-13:00

    assert res.status_code == 201
    assert available(api, doctor)[0] == "14:00"  # afternoon untouched


@pytest.mark.parametrize("minutes", [270, 480, 9_999_990])
def test_longer_than_the_working_block_is_rejected_not_spread_over_the_day(
    book, doctor, patient, minutes
):
    """09:00 + 4h30 would cross lunch; a whole day or an absurd value can never fit."""
    res = book(doctor, patient, at(8, 9), duration_minutes=minutes)

    assert res.status_code == 400
    assert error_code(res) == "OUTSIDE_WORKING_HOURS"
    assert not SlotClaim.objects.exists()


def test_availability_for_a_two_hour_appointment(api, book, doctor, other_patient):
    book(doctor, other_patient, at(8, 11))

    starts = available(api, doctor, duration_minutes=120)

    # Morning 09:00-13:00 with 11:00 taken: only 09:00-11:00 fits (09:30 would hit 11:00,
    # and 11:30-13:00 is just 90 minutes). Afternoon 14:00-17:00: 14:00, 14:30 and 15:00.
    assert starts == ["09:00", "14:00", "14:30", "15:00"]


@pytest.mark.parametrize("value", ["45", "0", "100", "abc"])
def test_availability_rejects_bad_duration(api, doctor, value):
    res = api.get(
        f"/doctors/{doctor.pk}/availability", {"date": "2030-01-08", "duration_minutes": value}
    )
    assert res.status_code == 400
    assert "duration_minutes" in res.json()["error"]["details"]


def test_availability_for_long_sessions(api, doctor):
    assert available(api, doctor, duration_minutes=180) == ["09:00", "09:30", "10:00", "14:00"]
    assert available(api, doctor, duration_minutes=240) == ["09:00"]
    assert available(api, doctor, duration_minutes=270) == []  # nothing that long fits
    assert available(api, doctor, duration_minutes=9_999_990) == []


def test_two_hour_hold_blocks_all_four_slots(api, doctor):
    res = api.post(
        "/holds",
        {"doctor_id": doctor.pk, "start_at": at(8, 14).isoformat(), "duration_minutes": 120},
        format="json",
    )

    assert res.status_code == 201
    assert not {"14:00", "14:30", "15:00", "15:30"} & set(available(api, doctor))
    assert {"16:00", "16:30"} <= set(available(api, doctor))


def test_cancelling_a_long_appointment_frees_every_slot(api, book, doctor, patient):
    appointment_id = book(doctor, patient, at(8, 10), duration_minutes=120).json()["id"]

    api.patch(f"/appointments/{appointment_id}/cancel", {"reason": "x"}, format="json")

    assert {"10:00", "10:30", "11:00", "11:30"} <= set(available(api, doctor))


def test_rescheduling_keeps_the_length_and_can_overlap_its_own_old_time(api, book, doctor, patient):
    appointment_id = book(doctor, patient, at(8, 10), duration_minutes=120).json()["id"]

    res = api.patch(
        f"/appointments/{appointment_id}/reschedule",
        {"start_at": at(8, 10, 30).isoformat()},
        format="json",
    )

    assert res.status_code == 200
    assert res.json()["start_at"] == "2030-01-08T10:30:00+03:00"
    assert res.json()["end_at"] == "2030-01-08T12:30:00+03:00"
    assert "10:00" in available(api, doctor)
    active = SlotClaim.objects.filter(is_active=True).order_by("start_at")
    assert [c.start_at for c in active] == [at(8, 10, 30), at(8, 11), at(8, 11, 30), at(8, 12)]
