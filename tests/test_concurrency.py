"""
Real concurrency: many threads, each with its own DB connection, go for the same time
at once. Exactly one must win. Runs against PostgreSQL in CI (SQLite serialises writers
with a file lock, so these tests are skipped there).
"""

import threading

import pytest
from django.db import connection, connections

from clinic import errors
from clinic.models import Patient, SlotClaim
from clinic.services import booking

from .conftest import at

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgres_only]


@pytest.fixture(autouse=True)
def require_postgres():
    if connection.vendor != "postgresql":
        pytest.skip("concurrency test needs PostgreSQL")


def race(attempts, action):
    """Run ``action(i)`` in ``attempts`` threads released at the same instant."""
    barrier = threading.Barrier(attempts)
    results: list[str] = []
    lock = threading.Lock()

    def run(i):
        try:
            barrier.wait()
            action(i)
            outcome = "won"
        except (errors.SlotTaken, errors.SlotHeld):
            outcome = "lost"
        finally:
            connections.close_all()
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(attempts)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(results, reverse=True)


def test_only_one_of_many_simultaneous_holds_wins(doctor):
    results = race(8, lambda i: booking.hold_slot(doctor_id=doctor.pk, start_at=at(8, 10)))

    assert results == ["won"] + ["lost"] * 7
    assert SlotClaim.objects.filter(doctor=doctor, is_active=True).count() == 1


def test_only_one_of_many_simultaneous_bookings_wins(doctor):
    patients = [
        Patient.objects.create(first_name=f"P{i}", last_name="Test", email=f"p{i}@example.com")
        for i in range(8)
    ]

    results = race(
        8,
        lambda i: booking.book_appointment(
            doctor_id=doctor.pk, patient_id=patients[i].pk, start_at=at(8, 10)
        ),
    )

    assert results == ["won"] + ["lost"] * 7
    assert SlotClaim.objects.filter(doctor=doctor, is_active=True).count() == 1


def test_overlapping_long_and_short_requests_never_both_win(doctor):
    """A 2-hour hold at 10:00 and a 30-minute hold at 11:00 race; they overlap at 11:00."""
    requests = [
        lambda: booking.hold_slot(doctor_id=doctor.pk, start_at=at(8, 10), duration_minutes=120),
        lambda: booking.hold_slot(doctor_id=doctor.pk, start_at=at(8, 11)),
    ]

    results = race(2, lambda i: requests[i]())

    assert results == ["won", "lost"]
    starts = list(
        SlotClaim.objects.filter(doctor=doctor, is_active=True).values_list("start_at", flat=True)
    )
    assert len(starts) == len(set(starts))  # no slot claimed twice
