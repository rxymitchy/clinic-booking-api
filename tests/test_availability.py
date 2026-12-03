from datetime import UTC, datetime, time

import pytest

from clinic.models import WorkingHours

from .conftest import EAT, at

pytestmark = pytest.mark.django_db


def starts(response):
    return [slot["start"] for slot in response.json()["slots"]]


def test_lists_all_30_minute_slots_within_working_hours(api, doctor):
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-08"})

    assert res.status_code == 200
    body = res.json()
    assert body["timezone"] == "Africa/Nairobi"
    assert body["slot_minutes"] == 30
    # 09:00-13:00 = 8 slots, 14:00-17:00 = 6 slots; nothing in the lunch break.
    assert len(body["slots"]) == 14
    assert body["slots"][0] == {
        "start": "2030-01-08T09:00:00+03:00",
        "end": "2030-01-08T09:30:00+03:00",
    }
    assert body["slots"][-1]["start"] == "2030-01-08T16:30:00+03:00"
    assert "2030-01-08T13:00:00+03:00" not in starts(res)


def test_booked_slot_is_not_listed(api, doctor, patient, book):
    assert book(doctor, patient, at(8, 10)).status_code == 201

    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-08"})

    assert "2030-01-08T10:00:00+03:00" not in starts(res)
    assert len(res.json()["slots"]) == 13


def test_slots_within_the_next_hour_are_hidden(api, doctor, frozen_now):
    frozen_now.move_to(at(7, 9, 10))  # Monday 09:10

    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-07"})

    # 09:00 is past and 09:30/10:00 are within an hour of 09:10; 10:30 is the first bookable.
    assert starts(res)[0] == "2030-01-07T10:30:00+03:00"


def test_day_with_no_working_hours_returns_empty_list(api, doctor):
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-12"})  # Saturday

    assert res.status_code == 200
    assert res.json()["slots"] == []


def test_past_date_returns_empty_list(api, doctor):
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2029-12-31"})

    assert res.status_code == 200
    assert res.json()["slots"] == []


def test_block_not_ending_on_slot_boundary_only_yields_whole_slots(api, doctor):
    WorkingHours.objects.create(doctor=doctor, weekday=5, start_time=time(9), end_time=time(10, 45))
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-12"})
    assert starts(res) == [
        "2030-01-12T09:00:00+03:00",
        "2030-01-12T09:30:00+03:00",
        "2030-01-12T10:00:00+03:00",
    ]


@pytest.mark.parametrize("query", [{}, {"date": "tomorrow"}, {"date": "2030-02-30"}])
def test_missing_or_invalid_date_is_400(api, doctor, query):
    res = api.get(f"/doctors/{doctor.pk}/availability", query)

    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "date" in res.json()["error"]["details"]


def test_unknown_doctor_is_404(api, db):
    res = api.get("/doctors/999/availability", {"date": "2030-01-08"})

    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DOCTOR_NOT_FOUND"


def test_inactive_doctor_has_no_availability(api, doctor):
    doctor.is_active = False
    doctor.save()
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-08"})
    assert res.json()["slots"] == []


def test_slot_times_are_correct_instants(api, doctor):
    """09:00 Nairobi (UTC+3) must be 06:00 UTC -- guards against timezone bugs."""
    res = api.get(f"/doctors/{doctor.pk}/availability", {"date": "2030-01-08"})

    first = datetime.fromisoformat(res.json()["slots"][0]["start"])
    assert first.astimezone(UTC).hour == 6
    assert first.astimezone(EAT).hour == 9
