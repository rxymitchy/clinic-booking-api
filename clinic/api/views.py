"""
Thin HTTP layer: parse input -> call a service -> serialize output.
No business rule lives in this file.
"""

import os

from django.conf import settings
from django.db import connection
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from clinic.errors import AppointmentNotFound
from clinic.models import Appointment, Doctor, Patient
from clinic.services import booking
from clinic.services.availability import available_slots

from . import serializers as s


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

    @extend_schema(request=s.CreateHoldSerializer, responses={201: s.HoldSerializer})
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
    @extend_schema(request=s.BookAppointmentSerializer, responses={201: s.AppointmentSerializer})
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
    @extend_schema(request=s.CancelAppointmentSerializer, responses={200: s.AppointmentSerializer})
    def patch(self, request: Request, appointment_id: int) -> Response:
        data = s.CancelAppointmentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        appointment = booking.cancel_appointment(
            appointment_id=appointment_id, reason=data.validated_data["reason"]
        )
        return Response(s.AppointmentSerializer(appointment).data)


class AppointmentRescheduleView(APIView):
    @extend_schema(
        request=s.RescheduleAppointmentSerializer, responses={200: s.AppointmentSerializer}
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
