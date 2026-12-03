from django.contrib import admin

from .models import Appointment, AppointmentEvent, Doctor, Patient, SlotClaim, WorkingHours


class SlotClaimInline(admin.TabularInline):
    model = SlotClaim
    extra = 0
    readonly_fields = ("doctor", "patient", "start_at", "is_active")
    can_delete = False


class WorkingHoursInline(admin.TabularInline):
    model = WorkingHours
    extra = 0


@admin.register(Doctor)
class DoctorAdmin(admin.ModelAdmin):
    list_display = ("__str__", "specialty", "is_active")
    inlines = [WorkingHoursInline]


@admin.register(Patient)
class PatientAdmin(admin.ModelAdmin):
    list_display = ("__str__", "email", "phone_number")
    search_fields = ("first_name", "last_name", "email")


class AppointmentEventInline(admin.TabularInline):
    model = AppointmentEvent
    extra = 0
    readonly_fields = ("event_type", "previous_start_at", "new_start_at", "note", "created_at")
    can_delete = False


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = ("id", "doctor", "patient", "start_at", "status")
    list_filter = ("status", "doctor")
    inlines = [SlotClaimInline, AppointmentEventInline]
