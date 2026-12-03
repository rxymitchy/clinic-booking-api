"""
Slot arithmetic and availability.

Slots are computed, not stored: for a given date we expand the doctor's WorkingHours for
that weekday into 30-minute slots (clinic local time), then remove the slots that are
claimed by a booking or by a hold that hasn't expired, and the ones too close to "now".
An appointment can be any number of 30-minute slots long. For a longer one a start time is
only offered if *all* the consecutive slots it needs are free and inside the same working
block, so it never takes more of the day than it needs.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from clinic.models import AppointmentStatus, Doctor, SlotClaim


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime


def clinic_tz() -> ZoneInfo:
    return ZoneInfo(settings.TIME_ZONE)


def slot_length() -> timedelta:
    return timedelta(minutes=settings.CLINIC_SLOT_MINUTES)


def slot_starts(start_at: datetime, duration_minutes: int) -> list[datetime]:
    """Slots an appointment occupies: 10:00 for 60 min -> [10:00, 10:30]."""
    count = duration_minutes // settings.CLINIC_SLOT_MINUTES
    return [start_at + i * slot_length() for i in range(count)]


def earliest_bookable(now: datetime) -> datetime:
    """Bookings must be made at least CLINIC_MIN_BOOKING_LEAD_MINUTES ahead of time."""
    return now + timedelta(minutes=settings.CLINIC_MIN_BOOKING_LEAD_MINUTES)


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    """[start, end) of a calendar day in clinic local time, as aware datetimes."""
    start = datetime.combine(day, time.min, tzinfo=clinic_tz())
    return start, start + timedelta(days=1)


def working_slots(doctor: Doctor, day: date) -> list[Slot]:
    """Every 30-minute slot the doctor works on ``day``, free or not, in order."""
    tz = clinic_tz()
    length = slot_length()
    slots: list[Slot] = []
    for block in doctor.working_hours.filter(weekday=day.weekday()).order_by("start_time"):
        cursor = datetime.combine(day, block.start_time, tzinfo=tz)
        block_end = datetime.combine(day, block.end_time, tzinfo=tz)
        while cursor + length <= block_end:
            slots.append(Slot(start=cursor, end=cursor + length))
            cursor += length
    return slots


def live_claims(now: datetime):
    """Claims that really block a slot: active, and not belonging to a hold that ran out."""
    return SlotClaim.objects.filter(is_active=True).exclude(
        appointment__status=AppointmentStatus.HELD,
        appointment__hold_expires_at__lte=now,
    )


def taken_starts(doctor: Doctor, day: date, now: datetime) -> set[datetime]:
    day_start, day_end = local_day_bounds(day)
    return set(
        live_claims(now)
        .filter(doctor=doctor, start_at__gte=day_start, start_at__lt=day_end)
        .values_list("start_at", flat=True)
    )


def available_slots(
    doctor: Doctor, day: date, duration_minutes: int | None = None, now: datetime | None = None
) -> list[Slot]:
    """
    Start times on ``day`` a patient could book right now for an appointment of the given
    length (default: one 30-minute slot). Inactive doctors and past days give an empty list:
    "no free slots" is a valid answer, not an error.
    """
    if not doctor.is_active:
        return []
    duration_minutes = duration_minutes or settings.CLINIC_SLOT_MINUTES
    now = now or timezone.now()
    cutoff = earliest_bookable(now)
    day_slots = working_slots(doctor, day)
    if duration_minutes // settings.CLINIC_SLOT_MINUTES > len(day_slots):
        return []  # longer than the doctor works that day: nothing can fit
    taken = taken_starts(doctor, day, now)
    # Aware datetimes compare by instant, so UTC values from the DB match local slot starts.
    free = {s.start for s in day_slots if s.start not in taken}

    result = []
    for slot in day_slots:
        needed = slot_starts(slot.start, duration_minutes)
        if slot.start >= cutoff and all(start in free for start in needed):
            result.append(
                Slot(start=slot.start, end=slot.start + timedelta(minutes=duration_minutes))
            )
    return result
