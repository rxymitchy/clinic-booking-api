"""
Real concurrency: many threads, each with its own DB connection, try to book the same
slot at once. Exactly one must win. Runs against PostgreSQL in CI (SQLite serialises
writers with a file lock, so the test is skipped there).
"""

import threading

import pytest
from django.db import connection, connections

from clinic import errors
from clinic.models import Appointment, Patient
from clinic.services import booking

from .conftest import at

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgres_only]


@pytest.fixture(autouse=True)
def require_postgres():
    if connection.vendor != "postgresql":
        pytest.skip("concurrency test needs PostgreSQL")


def test_only_one_of_many_concurrent_bookings_wins(doctor):
    attempts = 8
    patients = [
        Patient.objects.create(first_name=f"P{i}", last_name="Test", email=f"p{i}@example.com")
        for i in range(attempts)
    ]
    barrier = threading.Barrier(attempts)
    results: list[str] = []
    lock = threading.Lock()

    def attempt(patient):
        try:
            barrier.wait()
            booking.book_appointment(doctor_id=doctor.pk, patient_id=patient.pk, start_at=at(8, 10))
            outcome = "booked"
        except errors.SlotTaken:
            outcome = "taken"
        finally:
            connections.close_all()
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=attempt, args=(p,)) for p in patients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == ["booked"] + ["taken"] * (attempts - 1)
    assert Appointment.objects.filter(doctor=doctor, start_at=at(8, 10)).count() == 1
