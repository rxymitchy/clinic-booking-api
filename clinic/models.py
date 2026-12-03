"""
Data model for the clinic booking system.

- Slots are not stored: they are derived from a doctor's WorkingHours (30-minute grid).
- An Appointment lasts one or more 30-minute slots (no fixed maximum; it must fit
  inside the doctor's working hours). It starts life either as a
  15-minute HOLD (patient picked a time and is filling in their details) or as a direct
  BOOKING.
- Every 30-minute slot an appointment occupies gets one SlotClaim row. The database allows
  only one *active* claim per doctor per slot (a partial unique index), so two patients can
  never end up holding or booking the same time, even under concurrent requests. Freeing a
  slot (cancel, release, expiry, reschedule) just marks its claims inactive.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Doctor(TimeStampedModel):
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    specialty = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["last_name", "first_name"]

    def __str__(self) -> str:
        return f"Dr. {self.first_name} {self.last_name}"


class Weekday(models.IntegerChoices):
    # Matches Python's date.weekday(): Monday == 0.
    MONDAY = 0, "Monday"
    TUESDAY = 1, "Tuesday"
    WEDNESDAY = 2, "Wednesday"
    THURSDAY = 3, "Thursday"
    FRIDAY = 4, "Friday"
    SATURDAY = 5, "Saturday"
    SUNDAY = 6, "Sunday"


class WorkingHours(models.Model):
    """
    A weekly recurring block of time a doctor sees patients, in clinic local time.
    Several blocks per day are allowed (e.g. 09:00-13:00 and 14:00-17:00 for a lunch break).
    """

    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="working_hours")
    weekday = models.PositiveSmallIntegerField(choices=Weekday.choices)
    start_time = models.TimeField()
    end_time = models.TimeField()

    class Meta:
        ordering = ["doctor", "weekday", "start_time"]
        verbose_name_plural = "working hours"
        constraints = [
            models.CheckConstraint(
                condition=Q(start_time__lt=F("end_time")),
                name="working_hours_start_before_end",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.doctor} {self.get_weekday_display()} {self.start_time}-{self.end_time}"

    def clean(self) -> None:
        slot = settings.CLINIC_SLOT_MINUTES
        for label, value in (("start_time", self.start_time), ("end_time", self.end_time)):
            if value and (value.minute % slot or value.second or value.microsecond):
                raise ValidationError({label: f"Must fall on a {slot}-minute boundary."})
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError("start_time must be before end_time.")
        if self.doctor_id and self.start_time and self.end_time:
            overlapping = WorkingHours.objects.filter(
                doctor_id=self.doctor_id,
                weekday=self.weekday,
                start_time__lt=self.end_time,
                end_time__gt=self.start_time,
            ).exclude(pk=self.pk)
            if overlapping.exists():
                raise ValidationError("Overlaps another working-hours block for this doctor.")


class Patient(TimeStampedModel):
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    email = models.EmailField(unique=True)
    phone_number = models.CharField(max_length=20, blank=True)

    class Meta:
        ordering = ["last_name", "first_name"]

    def __str__(self) -> str:
        return f"{self.first_name} {self.last_name}"


class AppointmentStatus(models.TextChoices):
    HELD = "held", "Held"  # time reserved for 15 min while the patient registers
    BOOKED = "booked", "Booked"
    CANCELLED = "cancelled", "Cancelled"  # a booking the patient cancelled
    RELEASED = "released", "Released"  # a hold the patient gave up
    EXPIRED = "expired", "Expired"  # a hold that was not confirmed in time


class Appointment(TimeStampedModel):
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="appointments")
    # Empty while the appointment is only a hold: the patient may not have registered yet.
    patient = models.ForeignKey(
        Patient, on_delete=models.PROTECT, related_name="appointments", null=True, blank=True
    )
    start_at = models.DateTimeField(help_text="Stored in UTC.")
    end_at = models.DateTimeField(help_text="Stored in UTC.")
    status = models.CharField(
        max_length=16, choices=AppointmentStatus.choices, default=AppointmentStatus.BOOKED
    )
    # Secret handed to whoever created the hold; needed to confirm or release it.
    hold_token = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True, help_text="Reason for the visit.")
    cancellation_reason = models.CharField(max_length=500, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["start_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(start_at__lt=F("end_at")), name="appointment_start_before_end"
            ),
            models.CheckConstraint(
                condition=Q(patient__isnull=False)
                | Q(
                    status__in=[
                        AppointmentStatus.HELD,
                        AppointmentStatus.RELEASED,
                        AppointmentStatus.EXPIRED,
                    ]
                ),
                name="appointment_booking_has_patient",
            ),
            models.CheckConstraint(
                condition=~Q(status=AppointmentStatus.HELD)
                | Q(hold_token__isnull=False, hold_expires_at__isnull=False),
                name="appointment_hold_has_token_and_expiry",
            ),
        ]
        indexes = [
            models.Index(
                fields=["patient", "status", "start_at"], name="appt_patient_upcoming_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"#{self.pk} {self.doctor} {self.start_at:%Y-%m-%d %H:%M} ({self.status})"

    @property
    def duration_minutes(self) -> int:
        return int((self.end_at - self.start_at).total_seconds() // 60)


class SlotClaim(models.Model):
    """
    One row per 30-minute slot an appointment occupies. A 2-hour appointment at 10:00
    has four claims: 10:00, 10:30, 11:00, 11:30. The partial unique indexes below are the
    real guarantee against double booking -- for the doctor, and for the patient.
    """

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name="claims")
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="slot_claims")
    patient = models.ForeignKey(
        Patient, on_delete=models.CASCADE, related_name="slot_claims", null=True, blank=True
    )
    start_at = models.DateTimeField()
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["start_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["doctor", "start_at"],
                condition=Q(is_active=True),
                name="uniq_active_claim_per_doctor_slot",
            ),
            models.UniqueConstraint(
                fields=["patient", "start_at"],
                condition=Q(is_active=True, patient__isnull=False),
                name="uniq_active_claim_per_patient_slot",
            ),
        ]
        indexes = [models.Index(fields=["doctor", "start_at"], name="claim_doctor_start_idx")]

    def __str__(self) -> str:
        state = "active" if self.is_active else "inactive"
        return f"{self.doctor} {self.start_at:%Y-%m-%d %H:%M} ({state})"


class AppointmentEventType(models.TextChoices):
    HELD = "held", "Held"
    BOOKED = "booked", "Booked"
    RESCHEDULED = "rescheduled", "Rescheduled"
    CANCELLED = "cancelled", "Cancelled"
    RELEASED = "released", "Released"
    EXPIRED = "expired", "Expired"


class AppointmentEvent(models.Model):
    """Append-only audit trail: who moved what, from when to when, and why."""

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name="events")
    event_type = models.CharField(max_length=16, choices=AppointmentEventType.choices)
    previous_start_at = models.DateTimeField(null=True, blank=True)
    new_start_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self) -> str:
        return f"{self.event_type} #{self.appointment_id} @ {self.created_at:%Y-%m-%d %H:%M}"
