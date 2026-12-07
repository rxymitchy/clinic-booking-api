"""
Thin HTTP layer: parse input -> call a service -> serialize output.
No business rule lives in this file.
"""

import os

from django.conf import settings
from django.db import connection
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from clinic.errors import AppointmentNotFound
from clinic.models import Appointment, Doctor, Patient
from clinic.services import booking
from clinic.services.availability import available_slots

from . import serializers as s

# Swagger "Try it out" request examples (documentation only; they do not affect validation).
# They use the seeded demo data: doctor 1 (Dr. Amina Otieno, Mon-Fri 09:00-13:00 and
# 14:00-17:00 Nairobi time) and patient 3 (Faith Chebet).
SLOT_CAVEAT = (
    "The example time is static: if it is already booked/held, in the past, less than "
    "60 minutes away or outside the doctor's working hours, pick a free slot from "
    "GET /doctors/{doctor_id}/availability and adjust start_at."
)

BOOK_DIRECT_EXAMPLE = OpenApiExample(
    "Book directly",
    summary="Book directly (doctor + time)",
    description=SLOT_CAVEAT,
    value={
        "patient_id": 3,
        "doctor_id": 1,
        "start_at": "2027-01-12T10:00:00+03:00",
        "duration_minutes": 30,
        "reason": "General consultation",
    },
    request_only=True,
)

BOOK_FROM_HOLD_EXAMPLE = OpenApiExample(
    "Confirm a hold",
    summary="Confirm a hold (hold_token from POST /holds)",
    description=(
        "Replace hold_token with the token returned by POST /holds. Do not send doctor_id, "
        "start_at or duration_minutes with a hold_token: the hold already fixes them."
    ),
    value={
        "patient_id": 3,
        "hold_token": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
        "reason": "General consultation",
    },
    request_only=True,
)

CREATE_HOLD_EXAMPLE = OpenApiExample(
    "Hold a time",
    summary="Hold a 30-minute slot for 15 minutes",
    description=SLOT_CAVEAT,
    value={"doctor_id": 1, "start_at": "2027-01-12T11:00:00+03:00", "duration_minutes": 30},
    request_only=True,
)

CANCEL_EXAMPLE = OpenApiExample(
    "Cancel",
    summary="Cancel a booked appointment (reason is required)",
    value={"reason": "Patient requested cancellation"},
    request_only=True,
)

RESCHEDULE_EXAMPLE = OpenApiExample(
    "Reschedule",
    summary="Move a booked appointment (start_at is required)",
    description=(
        "The appointment keeps its original duration, so duration_minutes is not accepted "
        "here. " + SLOT_CAVEAT
    ),
    value={"start_at": "2027-01-12T12:00:00+03:00", "reason": "Rescheduled follow-up consultation"},
    request_only=True,
)


class HealthView(APIView):
    """Liveness + DB check. Also reports the deployed commit so CI can verify a deploy."""

    @extend_schema(responses={200: dict})
    def get(self, request: Request) -> Response:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return Response({"status": "ok", "commit": os.environ.get("RENDER_GIT_COMMIT", "local")})


class DoctorListView(generics.ListAPIView):
    queryset = Doctor.objects.filter(is_active=True).prefetch_related("working_hours")
    serializer_class = s.DoctorSerializer


class DoctorAvailabilityView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("date", str, required=True, description="YYYY-MM-DD"),
            OpenApiParameter("duration_minutes", int, description=s.DURATION_HELP),
        ],
        responses={200: s.AvailabilitySerializer},
    )
    def get(self, request: Request, doctor_id: int) -> Response:
        query = s.AvailabilityQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        day = query.validated_data["date"]
        duration = query.validated_data.get("duration_minutes", settings.CLINIC_SLOT_MINUTES)

        doctor = booking.get_doctor(doctor_id)
        slots = available_slots(doctor, day, duration)
        payload = {
            "doctor_id": doctor.pk,
            "date": day,
            "timezone": settings.TIME_ZONE,
            "slot_minutes": settings.CLINIC_SLOT_MINUTES,
            "duration_minutes": duration,
            "slots": [{"start": slot.start, "end": slot.end} for slot in slots],
        }
        return Response(s.AvailabilitySerializer(payload).data)


class HoldCreateView(APIView):
    """Patient picked a time: keep it for them for 15 minutes while they register."""

    @extend_schema(
        request=s.CreateHoldSerializer,
        responses={201: s.HoldSerializer},
        examples=[CREATE_HOLD_EXAMPLE],
    )
    def post(self, request: Request) -> Response:
        data = s.CreateHoldSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        hold = booking.hold_slot(**data.validated_data)
        return Response(s.HoldSerializer(hold).data, status=status.HTTP_201_CREATED)


class HoldReleaseView(APIView):
    """Patient backed out: give the time back straight away."""

    @extend_schema(responses={204: None})
    def delete(self, request: Request, hold_token) -> Response:
        booking.release_hold(hold_token=hold_token)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PatientListCreateView(generics.ListCreateAPIView):
    """Convenience endpoint so reviewers can create a patient to book with."""

    queryset = Patient.objects.all()
    serializer_class = s.PatientSerializer


class PatientAppointmentsView(APIView):
    @extend_schema(responses={200: s.AppointmentSerializer(many=True)})
    def get(self, request: Request, patient_id: int) -> Response:
        appointments = booking.upcoming_appointments_for_patient(patient_id)
        return Response(s.AppointmentSerializer(appointments, many=True).data)


class AppointmentCreateView(APIView):
    @extend_schema(
        request=s.BookAppointmentSerializer,
        responses={201: s.AppointmentSerializer},
        examples=[BOOK_DIRECT_EXAMPLE, BOOK_FROM_HOLD_EXAMPLE],
    )
    def post(self, request: Request) -> Response:
        data = s.BookAppointmentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        appointment = booking.book_appointment(**data.validated_data)
        return Response(s.AppointmentSerializer(appointment).data, status=status.HTTP_201_CREATED)


class AppointmentDetailView(APIView):
    @extend_schema(responses={200: s.AppointmentSerializer})
    def get(self, request: Request, appointment_id: int) -> Response:
        appointment = Appointment.objects.select_related("doctor").filter(pk=appointment_id).first()
        if appointment is None:
            raise AppointmentNotFound(appointment_id=appointment_id)
        return Response(s.AppointmentSerializer(appointment).data)


class AppointmentCancelView(APIView):
    @extend_schema(
        request=s.CancelAppointmentSerializer,
        responses={200: s.AppointmentSerializer},
        examples=[CANCEL_EXAMPLE],
    )
    def patch(self, request: Request, appointment_id: int) -> Response:
        data = s.CancelAppointmentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        appointment = booking.cancel_appointment(
            appointment_id=appointment_id, reason=data.validated_data["reason"]
        )
        return Response(s.AppointmentSerializer(appointment).data)


class AppointmentRescheduleView(APIView):
    @extend_schema(
        request=s.RescheduleAppointmentSerializer,
        responses={200: s.AppointmentSerializer},
        examples=[RESCHEDULE_EXAMPLE],
    )
    def patch(self, request: Request, appointment_id: int) -> Response:
        data = s.RescheduleAppointmentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        appointment = booking.reschedule_appointment(
            appointment_id=appointment_id,
            new_start_at=data.validated_data["start_at"],
            reason=data.validated_data["reason"],
        )
        return Response(s.AppointmentSerializer(appointment).data)
