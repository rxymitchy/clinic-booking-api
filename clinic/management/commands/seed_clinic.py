"""
Seed the clinic with 5 doctors (varied schedules) and a few demo patients.
Idempotent: safe to run on every deploy.
"""

from datetime import time

from django.core.management.base import BaseCommand
from django.db import transaction

from clinic.models import Doctor, Patient, Weekday, WorkingHours

WEEKDAYS = [Weekday.MONDAY, Weekday.TUESDAY, Weekday.WEDNESDAY, Weekday.THURSDAY, Weekday.FRIDAY]

DOCTORS = [
    # (first, last, specialty, {weekday: [(start, end), ...]})
    (
        "Amina",
        "Otieno",
        "General Practice",
        {d: [(time(9), time(13)), (time(14), time(17))] for d in WEEKDAYS},
    ),
    (
        "Brian",
        "Kamau",
        "Paediatrics",
        {d: [(time(8), time(12))] for d in WEEKDAYS} | {Weekday.SATURDAY: [(time(9), time(12))]},
    ),
    (
        "Cynthia",
        "Wanjiru",
        "Obstetrics & Gynaecology",
        {d: [(time(10), time(16))] for d in (Weekday.MONDAY, Weekday.WEDNESDAY, Weekday.FRIDAY)},
    ),
    ("David", "Mwangi", "Internal Medicine", {d: [(time(13), time(19))] for d in WEEKDAYS}),
    (
        "Esther",
        "Njeri",
        "Dermatology",
        {d: [(time(9), time(15, 30))] for d in (Weekday.TUESDAY, Weekday.THURSDAY)},
    ),
]

PATIENTS = [
    ("Wambui", "Kariuki", "wambui.kariuki@example.com", "+254700000001"),
    ("Kevin", "Odhiambo", "kevin.odhiambo@example.com", "+254700000002"),
    ("Faith", "Chebet", "faith.chebet@example.com", "+254700000003"),
]


class Command(BaseCommand):
    help = "Create demo doctors, working hours and patients (idempotent)."

    @transaction.atomic
    def handle(self, *args, **options):
        for first, last, specialty, schedule in DOCTORS:
            doctor, created = Doctor.objects.get_or_create(
                first_name=first, last_name=last, defaults={"specialty": specialty}
            )
            if created:
                for weekday, blocks in schedule.items():
                    for start, end in blocks:
                        WorkingHours.objects.create(
                            doctor=doctor, weekday=weekday, start_time=start, end_time=end
                        )
        for first, last, email, phone in PATIENTS:
            Patient.objects.get_or_create(
                email=email,
                defaults={"first_name": first, "last_name": last, "phone_number": phone},
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded: {Doctor.objects.count()} doctors, {Patient.objects.count()} patients."
            )
        )
