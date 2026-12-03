"""
One error envelope for the whole API:

    {"error": {"code": "SLOT_TAKEN", "message": "This slot has already been booked.",
               "details": {...}}}

Domain errors from the service layer and DRF's own errors (bad JSON, field validation,
404s) are all rendered in this shape, so clients only ever parse one format.
"""

from django.http import Http404
from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler

from clinic.errors import DomainError


def error_response(code: str, message: str, http_status: int, details=None) -> Response:
    body = {"error": {"code": code, "message": message}}
    if details:
        body["error"]["details"] = details
    return Response(body, status=http_status)


def api_exception_handler(exc, context):
    if isinstance(exc, DomainError):
        return error_response(exc.code, exc.message, exc.status_code, exc.details)

    if isinstance(exc, exceptions.ValidationError):
        return error_response(
            "VALIDATION_ERROR",
            "One or more fields are invalid.",
            status.HTTP_400_BAD_REQUEST,
            exc.detail,
        )

    if isinstance(exc, Http404):
        exc = exceptions.NotFound()

    response = exception_handler(exc, context)
    if response is None:
        return None  # unexpected error: let Django log it and return a 500
    detail = response.data.get("detail", "Request failed.")
    code = str(getattr(exc, "default_code", "error")).upper()
    return error_response(code, str(detail), response.status_code)
