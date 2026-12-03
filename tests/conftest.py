"""
Shared fixtures. Time is frozen at Monday 2030-01-07 06:00 Nairobi time so every
"is it in the past / within an hour" rule is deterministic.
"""

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from rest_framework.test import APIClient

from clinic.models import Doctor, Patient, Weekday, WorkingHours

EAT = ZoneInfo("Africa/Nairobi")
NOW = datetime(2030, 1, 7, 6, 0, tzinfo=EAT)  # a Monday


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A datetime in January 2030, clinic local time."""
    return datetime(2030, 1, day, hour, minute, tzinfo=EAT)


@pytest.fixture(autouse=True)
def frozen_now():
    with freeze_time(NOW) as frozen:
        yield frozen


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def doctor(db):
    """Works Mon-Fri 09:00-13:00 and 14:00-17:00 (lunch break 13:00-14:00)."""
    doc = Doctor.objects.create(first_name="Amina", last_name="Otieno", specialty="GP")
    for weekday in range(Weekday.MONDAY, Weekday.FRIDAY + 1):
        WorkingHours.objects.create(
            doctor=doc, weekday=weekday, start_time=time(9), end_time=time(13)
        )
        WorkingHours.objects.create(
            doctor=doc, weekday=weekday, start_time=time(14), end_time=time(17)
        )
    return doc


@pytest.fixture
def patient(db):
    return Patient.objects.create(first_name="Wambui", last_name="Kariuki", email="w@example.com")


@pytest.fixture
def other_patient(db):
    return Patient.objects.create(first_name="Kevin", last_name="Odhiambo", email="k@example.com")


@pytest.fixture
def book(api):
    """POST /appointments and return the response."""

    def _book(doctor, patient, start_at, **extra):
        payload = {
            "doctor_id": doctor.pk,
            "patient_id": patient.pk,
            "start_at": start_at.isoformat(),
        }
        return api.post("/appointments", payload | extra, format="json")

    return _book
