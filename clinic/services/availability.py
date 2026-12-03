"""
Slot arithmetic and availability.

Slots are computed, not stored: for a given date we expand the doctor's WorkingHours for
that weekday into fixed-length slots (clinic local time), then remove the ones already
held by a BOOKED appointment and the ones that are too close to "now" to book.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from clinic.models import Appointment, AppointmentStatus, Doctor


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime


def clinic_tz() -> ZoneInfo:
    return ZoneInfo(settings.TIME_ZONE)


def slot_length() -> timedelta:
    return timedelta(minutes=settings.CLINIC_SLOT_MINUTES)


def earliest_bookable(now: datetime) -> datetime:
    """Bookings must be made at least CLINIC_MIN_BOOKING_LEAD_MINUTES ahead of time."""
    return now + timedelta(minutes=settings.CLINIC_MIN_BOOKING_LEAD_MINUTES)


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    """[start, end) of a calendar day in clinic local time, as aware datetimes."""
    tz = clinic_tz()
    start = datetime.combine(day, time.min, tzinfo=tz)
    return start, start + timedelta(days=1)


def working_slots(doctor: Doctor, day: date) -> list[Slot]:
    """Every slot the doctor works on ``day``, booked or not, in chronological order."""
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


def is_working_slot(doctor: Doctor, start_at: datetime) -> bool:
    local_start = start_at.astimezone(clinic_tz())
    return any(slot.start == local_start for slot in working_slots(doctor, local_start.date()))


def booked_starts(doctor: Doctor, day: date) -> set[datetime]:
    day_start, day_end = local_day_bounds(day)
    return set(
        Appointment.objects.filter(
            doctor=doctor,
            status=AppointmentStatus.BOOKED,
            start_at__gte=day_start,
            start_at__lt=day_end,
        ).values_list("start_at", flat=True)
    )


def available_slots(doctor: Doctor, day: date, now: datetime | None = None) -> list[Slot]:
    """
    Slots on ``day`` that a patient could book right now.

    Inactive doctors and past days simply yield an empty list: "no free slots" is a
    valid answer to the question being asked, not an error.
    """
    if not doctor.is_active:
        return []
    now = now or timezone.now()
    cutoff = earliest_bookable(now)
    taken = booked_starts(doctor, day)
    # Aware datetimes compare by instant, so UTC values from the DB match local slot starts.
    return [s for s in working_slots(doctor, day) if s.start not in taken and s.start >= cutoff]
