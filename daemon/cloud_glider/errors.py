"""Shared fail-closed lifecycle errors."""

QUOTA_LIMITED = "QUOTA_LIMITED"

class SafetyViolation(RuntimeError):
    """A terminal identity, ownership, or invariant failure."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class TransientFailure(RuntimeError):
    """An ambiguous or retryable condition for which predecessors are preserved."""


