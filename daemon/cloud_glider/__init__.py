"""Cloud Glider propagation daemon with backend-specific lazy exports."""
from .errors import SafetyViolation, TransientFailure

__all__ = ["Daemon", "DaemonConfig", "SafetyViolation", "TransientFailure"]


def __getattr__(name):
    if name in ("Daemon", "DaemonConfig"):
        from . import daemon
        return getattr(daemon, name)
    raise AttributeError(name)
