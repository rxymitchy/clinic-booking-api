from datetime import time

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command

from clinic.models import Doctor, Patient, WorkingHours

from .conftest import at

pytestmark = pytest.mark.django_db


def test_root_redirects_to_api_docs(api):
    res = api.get("/")
    assert res.status_code == 302
    assert res["Location"] == "/docs"


def test_health(api):
    res = api.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_get_appointment_by_id(api, book, doctor, patient):
    appt_id = book(doctor, patient, at(8, 10)).json()["id"]

    assert api.get(f"/appointments/{appt_id}").json()["doctor_name"] == "Dr. Amina Otieno"
    missing = api.get("/appointments/999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "APPOINTMENT_NOT_FOUND"


def test_framework_errors_use_the_same_envelope(api, db):
    res = api.delete("/appointments")  # method not allowed
    assert res.status_code == 405
    assert res.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_list_doctors_and_create_patient(api, doctor):
    doctors = api.get("/doctors").json()["results"]
    assert doctors[0]["working_hours"][0]["weekday_name"] == "Monday"

    res = api.post(
        "/patients",
        {"first_name": "Faith", "last_name": "Chebet", "email": "faith@example.com"},
        format="json",
    )
    assert res.status_code == 201
    dup = api.post(
        "/patients",
        {"first_name": "F", "last_name": "C", "email": "faith@example.com"},
        format="json",
    )
    assert dup.status_code == 400


@pytest.mark.parametrize(
    "start, end, message",
    [
        (time(9, 15), time(12), "boundary"),
        (time(12), time(9), "before"),
        (time(12), time(14), "Overlaps"),  # overlaps the fixture's 09:00-13:00 block
    ],
)
def test_working_hours_validation(doctor, start, end, message):
    block = WorkingHours(doctor=doctor, weekday=0, start_time=start, end_time=end)
    with pytest.raises(ValidationError, match=message):
        block.full_clean()


def test_seed_command_is_idempotent(db):
    call_command("seed_clinic")
    call_command("seed_clinic")
    assert Doctor.objects.count() == 5
    assert Patient.objects.count() == 3
    for doctor in Doctor.objects.all():
        for block in doctor.working_hours.all():
            block.full_clean()  # seeded schedules obey our own rules
