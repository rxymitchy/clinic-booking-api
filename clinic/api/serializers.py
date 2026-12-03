"""
Serializers only shape and validate *input format*. Business rules (working hours,
double booking, lead time...) live in clinic.services so they are enforced the same way
no matter which entry point calls them.

Datetimes: clients should send ISO-8601 with an offset (2030-01-07T09:00:00+03:00 or ...Z).
A naive datetime is interpreted in clinic local time (Africa/Nairobi). Responses are
rendered in clinic local time with the offset included.
"""

from rest_framework import serializers

from clinic.models import Appointment, Doctor, Patient, WorkingHours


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
    patient_id = serializers.IntegerField(read_only=True)
    doctor_name = serializers.CharField(source="doctor.__str__", read_only=True)

    class Meta:
        model = Appointment
        fields = [
            "id",
            "doctor_id",
            "doctor_name",
            "patient_id",
            "start_at",
            "end_at",
            "status",
            "reason",
            "cancellation_reason",
            "cancelled_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class BookAppointmentSerializer(serializers.Serializer):
    doctor_id = serializers.IntegerField(min_value=1)
    patient_id = serializers.IntegerField(min_value=1)
    start_at = serializers.DateTimeField()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class CancelAppointmentSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=500, trim_whitespace=True)


class RescheduleAppointmentSerializer(serializers.Serializer):
    start_at = serializers.DateTimeField()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class AvailabilityQuerySerializer(serializers.Serializer):
    date = serializers.DateField(help_text="Day to check, YYYY-MM-DD (clinic local date).")


class SlotSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()


class AvailabilitySerializer(serializers.Serializer):
    doctor_id = serializers.IntegerField()
    date = serializers.DateField()
    timezone = serializers.CharField()
    slot_minutes = serializers.IntegerField()
    slots = SlotSerializer(many=True)
