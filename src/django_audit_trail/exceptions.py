"""Exception hierarchy for django_audit_trail.

All library errors derive from ``AuditTrailError``; ``AuditTrailActionForbidden``
carries the structured refusal details.
"""


class AuditTrailError(RuntimeError):
    """Base exception for all django_audit_trail errors."""


class AuditTrailActionForbidden(AuditTrailError):
    """A write or read that would bypass the audit trail was refused.

    The structured fields are kept on the instance so callers can branch on
    them instead of matching the rendered English message.
    """

    def __init__(self, action, reason=None, alternative=None):
        self.action = action
        self.reason = reason
        self.alternative = alternative
        if reason is None:
            message = action
        else:
            message = f"{action} is forbidden: {reason.rstrip('.')}."
            if alternative:
                message += f" {alternative}"
        super().__init__(message)
