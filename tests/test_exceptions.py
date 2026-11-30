"""Exception shape: structured fields and normalized punctuation."""

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError


def test_action_forbidden_keeps_structured_fields():
    exc = AuditTrailActionForbidden("Doing X", reason="it is unsafe.", alternative="Do Y.")
    assert exc.action == "Doing X"
    assert exc.reason == "it is unsafe."
    assert exc.alternative == "Do Y."
    assert str(exc) == "Doing X is forbidden: it is unsafe. Do Y."


def test_action_forbidden_accepts_a_plain_message():
    exc = AuditTrailActionForbidden("plain message")
    assert str(exc) == "plain message"
    assert exc.reason is None


def test_action_forbidden_is_an_audit_trail_error():
    assert issubclass(AuditTrailActionForbidden, AuditTrailError)
