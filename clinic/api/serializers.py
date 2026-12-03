"""
Serializers only shape and validate *input format*. Business rules (working hours,
double booking, lead time, holds...) live in clinic.services.

Datetimes: send ISO-8601 with an offset (2030-01-07T09:00:00+03:00 or ...Z). A naive
datetime is read as clinic local time (Africa/Nairobi). Responses use clinic local time.
"""

from django.conf import settings
from rest_framework import serializers

from clinic.models import Appointment, Doctor, Patient, WorkingHours

DURATION_HELP = (
    "Length in minutes, in steps of 30 (30, 60, 90, 120, 150 ...). Default 30. "
    "Must fit inside the doctor's working hours."
)


def duration_field(**kwargs):
    return serializers.IntegerField(required=False, min_value=1, help_text=DURATION_HELP, **kwargs)


class WorkingHoursSerializer(serializers.ModelSerializer):
    weekday_name = serializers.CharField(source="get_weekday_display", read_only=True)

    class Meta:
        model = WorkingHours
        fields = ["weekday", "weekday_name", "start_time", "end_time"]


class DoctorSerializer(serializers.ModelSerializer):
    working_hours = WorkingHoursSerializer(many=True, read_only=True)

    class Meta:
        model = Doctor
        fields = ["id", "first_name", "last_name", "specialty", "is_active", "working_hours"]


class PatientSerializer(serializers.ModelSerializer):
    class Meta:
        model = Patient
        fields = ["id", "first_name", "last_name", "email", "phone_number"]


class AppointmentSerializer(serializers.ModelSerializer):
    doctor_id = serializers.IntegerField(read_only=True)
    patient_id = serializers.IntegerField(read_only=True, allow_null=True)
    doctor_name = serializers.CharField(source="doctor.__str__", read_only=True)
    duration_minutes = serializers.IntegerField(read_only=True)

    class Meta:
        model = Appointment
        fields = [
            "id",
            "doctor_id",
            "doctor_name",
            "patient_id",
            "start_at",
            "end_at",
            "duration_minutes",
            "status",
            "reason",
            "cancellation_reason",
            "cancelled_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class HoldSerializer(serializers.ModelSerializer):
    """Returned once, to whoever created the hold: the token is what confirms it."""

    doctor_id = serializers.IntegerField(read_only=True)
    duration_minutes = serializers.IntegerField(read_only=True)
    expires_at = serializers.DateTimeField(source="hold_expires_at", read_only=True)

    class Meta:
        model = Appointment
        fields = [
            "hold_token",
            "doctor_id",
            "start_at",
            "end_at",
            "duration_minutes",
            "status",
            "expires_at",
        ]
        read_only_fields = fields


class CreateHoldSerializer(serializers.Serializer):
    doctor_id = serializers.IntegerField(min_value=1)
    start_at = serializers.DateTimeField()
    duration_minutes = duration_field()


class BookAppointmentSerializer(serializers.Serializer):
    """
    Two ways to book:
      * confirm a hold:   {"hold_token", "patient_id", "reason"?}
      * book directly:    {"doctor_id", "start_at", "patient_id", "duration_minutes"?, "reason"?}
    """

    patient_id = serializers.IntegerField(min_value=1)
    hold_token = serializers.UUIDField(required=False)
    doctor_id = serializers.IntegerField(min_value=1, required=False)
    start_at = serializers.DateTimeField(required=False)
    duration_minutes = duration_field()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if "hold_token" in attrs:
            extra = {"doctor_id", "start_at", "duration_minutes"} & attrs.keys()
            if extra:
                raise serializers.ValidationError(
                    {f: "Not allowed together with hold_token." for f in sorted(extra)}
                )
            return attrs
        missing = {"doctor_id", "start_at"} - attrs.keys()
        if missing:
            raise serializers.ValidationError(
                {f: "Required unless hold_token is given." for f in sorted(missing)}
            )
        return attrs


class CancelAppointmentSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=500, trim_whitespace=True)


class RescheduleAppointmentSerializer(serializers.Serializer):
    start_at = serializers.DateTimeField()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class AvailabilityQuerySerializer(serializers.Serializer):
    date = serializers.DateField(help_text="Day to check, YYYY-MM-DD (clinic local date).")
    duration_minutes = serializers.IntegerField(
        required=False,
        min_value=settings.CLINIC_SLOT_MINUTES,
        help_text=DURATION_HELP,
    )

    def validate_duration_minutes(self, value):
        if value % settings.CLINIC_SLOT_MINUTES:
            raise serializers.ValidationError(
                f"Must be a multiple of {settings.CLINIC_SLOT_MINUTES} minutes."
            )
        return value


class SlotSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()


class AvailabilitySerializer(serializers.Serializer):
    doctor_id = serializers.IntegerField()
    date = serializers.DateField()
    timezone = serializers.CharField()
    slot_minutes = serializers.IntegerField()
    duration_minutes = serializers.IntegerField()
    slots = SlotSerializer(many=True)
