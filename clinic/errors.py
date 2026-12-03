"""
Domain errors raised by the service layer.

Each error carries a stable machine-readable ``code`` (clients branch on it, it never
changes) and a human-readable ``message`` (may be reworded freely). The HTTP status
lives here too so the API layer stays a thin translator, but nothing in the services
depends on DRF -- the same rules port to a Go service one-to-one.

Status code policy:
  400  the request itself is invalid (bad slot time, outside working hours, in the past)
  404  a referenced resource does not exist
  409  the request is valid but conflicts with current state (slot taken, already cancelled)
"""

from typing import Any


class DomainError(Exception):
    status_code = 400
    code = "BAD_REQUEST"
    default_message = "The request could not be processed."

    def __init__(self, message: str | None = None, **details: Any) -> None:
        self.message = message or self.default_message
        self.details = details
        super().__init__(self.message)


# --- 404 -------------------------------------------------------------------------------
class NotFoundError(DomainError):
    status_code = 404
    code = "NOT_FOUND"


class DoctorNotFound(NotFoundError):
    code = "DOCTOR_NOT_FOUND"
    default_message = "Doctor not found."


class PatientNotFound(NotFoundError):
    code = "PATIENT_NOT_FOUND"
    default_message = "Patient not found."


class AppointmentNotFound(NotFoundError):
    code = "APPOINTMENT_NOT_FOUND"
    default_message = "Appointment not found."


class HoldNotFound(NotFoundError):
    code = "HOLD_NOT_FOUND"
    default_message = "No hold exists for this token."


# --- 400: invalid slot ---------------------------------------------------------------
class InvalidSlot(DomainError):
    code = "INVALID_SLOT"


class SlotNotAligned(InvalidSlot):
    code = "SLOT_NOT_ALIGNED"


class SlotInPast(InvalidSlot):
    code = "SLOT_IN_PAST"
    default_message = "Cannot book a slot in the past."


class SlotTooSoon(InvalidSlot):
    code = "SLOT_TOO_SOON"


class SlotTooFarAhead(InvalidSlot):
    code = "SLOT_TOO_FAR_AHEAD"


class OutsideWorkingHours(InvalidSlot):
    code = "OUTSIDE_WORKING_HOURS"
    default_message = "The requested time is outside the doctor's working hours."


class DoctorInactive(InvalidSlot):
    code = "DOCTOR_INACTIVE"
    default_message = "This doctor is not currently accepting appointments."


class SameSlot(InvalidSlot):
    code = "SAME_SLOT"
    default_message = "The appointment is already at the requested time."


class InvalidDuration(InvalidSlot):
    code = "INVALID_DURATION"


# --- 409: state conflicts -----------------------------------------------------------
class ConflictError(DomainError):
    status_code = 409
    code = "CONFLICT"


class SlotTaken(ConflictError):
    code = "SLOT_TAKEN"
    default_message = "This slot has already been booked."


class PatientDoubleBooked(ConflictError):
    code = "PATIENT_DOUBLE_BOOKED"
    default_message = "The patient already has another appointment at this time."


class AppointmentAlreadyCancelled(ConflictError):
    code = "APPOINTMENT_ALREADY_CANCELLED"
    default_message = "This appointment has already been cancelled."


class AppointmentCancelled(ConflictError):
    code = "APPOINTMENT_CANCELLED"
    default_message = "A cancelled appointment cannot be rescheduled. Book a new slot instead."


class AppointmentAlreadyStarted(ConflictError):
    code = "APPOINTMENT_ALREADY_STARTED"
    default_message = "This appointment has already started or taken place and can't be changed."


class AppointmentNotBooked(ConflictError):
    code = "APPOINTMENT_NOT_BOOKED"
    default_message = "Only a confirmed booking can be changed. This appointment is not booked."


class SlotHeld(ConflictError):
    code = "SLOT_HELD"
    default_message = (
        "Another patient is completing a booking for this time. " "Please choose a different time."
    )


class HoldExpired(ConflictError):
    code = "HOLD_EXPIRED"
    default_message = (
        "Your hold expired and this time has since been taken. Please choose another time."
    )


class HoldNotActive(ConflictError):
    code = "HOLD_NOT_ACTIVE"
    default_message = "This hold has already been released or has expired."


class HoldAlreadyConfirmed(ConflictError):
    code = "HOLD_ALREADY_CONFIRMED"
    default_message = "This hold has already been confirmed as a booking."
