"""
The Swagger "Try it out" request examples must match what each endpoint really accepts:
only real fields, all required fields present, and valid for the request serializer.
"""

import pytest

from clinic.api import serializers as s

pytestmark = pytest.mark.django_db

EXPECTED = {
    ("/appointments", "post"): (s.BookAppointmentSerializer, 2),
    ("/holds", "post"): (s.CreateHoldSerializer, 1),
    ("/appointments/{appointment_id}/cancel", "patch"): (s.CancelAppointmentSerializer, 1),
    ("/appointments/{appointment_id}/reschedule", "patch"): (
        s.RescheduleAppointmentSerializer,
        1,
    ),
}


@pytest.fixture
def schema(api):
    res = api.get("/schema", {"format": "json"})
    assert res.status_code == 200
    return res.json()


@pytest.mark.parametrize(("path", "method"), list(EXPECTED))
def test_request_examples_match_the_serializer(schema, path, method):
    serializer_class, count = EXPECTED[(path, method)]
    operation = schema["paths"][path][method]
    examples = operation["requestBody"]["content"]["application/json"]["examples"]
    assert len(examples) == count

    accepted = set(serializer_class().fields)
    for example in examples.values():
        value = example["value"]
        assert set(value) <= accepted, f"invented fields: {set(value) - accepted}"
        serializer = serializer_class(data=value)
        assert serializer.is_valid(), serializer.errors
        assert value.get("duration_minutes", 30) == 30
        if "start_at" in value:
            assert value["start_at"].endswith("+03:00")
        # Request examples must not leak into the documented responses.
        for response in operation["responses"].values():
            for media in response.get("content", {}).values():
                assert "examples" not in media


def test_hold_creation_example_has_no_hold_token(schema):
    examples = schema["paths"]["/holds"]["post"]["requestBody"]["content"]["application/json"][
        "examples"
    ]
    for example in examples.values():
        assert "hold_token" not in example["value"]


def test_hold_confirmation_example_sends_only_hold_fields(schema):
    examples = schema["paths"]["/appointments"]["post"]["requestBody"]["content"][
        "application/json"
    ]["examples"]
    with_token = [e["value"] for e in examples.values() if "hold_token" in e["value"]]
    assert len(with_token) == 1
    assert set(with_token[0]) == {"patient_id", "hold_token", "reason"}
