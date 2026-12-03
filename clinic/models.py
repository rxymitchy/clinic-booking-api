"""
Data model for the clinic booking system.

Key idea: a *slot* is not a table. Slots are derived on the fly from a doctor's
WorkingHours, and an Appointment "occupies" a slot while its status is BOOKED.
The database itself guarantees that a doctor can have at most one BOOKED appointment
per start time (a partial unique constraint), so double booking is impossible even
under concurrent requests -- cancelling simply flips the status and the slot frees up.
"""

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

    A doctor may have several blocks on the same day (e.g. 09:00-13:00 and 14:00-17:00
    to model a lunch break). Blocks must start and end on a slot boundary.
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
        from django.conf import settings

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
    BOOKED = "booked", "Booked"
    CANCELLED = "cancelled", "Cancelled"


class Appointment(TimeStampedModel):
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="appointments")
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT, related_name="appointments")
    start_at = models.DateTimeField(help_text="Stored in UTC.")
    end_at = models.DateTimeField(help_text="Stored in UTC.")
    status = models.CharField(
        max_length=16, choices=AppointmentStatus.choices, default=AppointmentStatus.BOOKED
    )
    reason = models.CharField(max_length=500, blank=True, help_text="Reason for the visit.")
    cancellation_reason = models.CharField(max_length=500, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["start_at"]
        constraints = [
            # The core invariant: one active booking per doctor per slot. Being a *partial*
            # index (only status=booked rows), a cancelled appointment no longer blocks the slot.
            models.UniqueConstraint(
                fields=["doctor", "start_at"],
                condition=Q(status=AppointmentStatus.BOOKED),
                name="uniq_active_booking_per_doctor_slot",
            ),
            # A patient cannot be in two places at once.
            models.UniqueConstraint(
                fields=["patient", "start_at"],
                condition=Q(status=AppointmentStatus.BOOKED),
                name="uniq_active_booking_per_patient_slot",
            ),
            models.CheckConstraint(
                condition=Q(start_at__lt=F("end_at")), name="appointment_start_before_end"
            ),
        ]
        indexes = [
            models.Index(fields=["doctor", "start_at"], name="appt_doctor_start_idx"),
            models.Index(fields=["patient", "start_at"], name="appt_patient_start_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.patient} with {self.doctor} at {self.start_at:%Y-%m-%d %H:%M}"

    @property
    def is_cancelled(self) -> bool:
        return self.status == AppointmentStatus.CANCELLED


class AppointmentEventType(models.TextChoices):
    BOOKED = "booked", "Booked"
    RESCHEDULED = "rescheduled", "Rescheduled"
    CANCELLED = "cancelled", "Cancelled"


class AppointmentEvent(models.Model):
    """
    Append-only audit trail. In a healthcare setting we want to answer
    "who moved this appointment, from when to when, and why?" long after the fact.
    """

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
