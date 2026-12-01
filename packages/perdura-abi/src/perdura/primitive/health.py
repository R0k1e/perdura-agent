"""Cross-boundary health vocabulary shared by Instance and Dashboard."""

from enum import StrEnum


class HealthStatus(StrEnum):
    OK = "ok"
    WARNING = "warning"
    FAILED = "failed"
    UNKNOWN = "unknown"


class HealthProfile(StrEnum):
    QUICK = "quick"
    STARTUP = "startup"
    RUNTIME = "runtime"
    MODEL = "model"
    PLUGINS = "plugins"
    GATEWAYS = "gateways"
    FULL = "full"


__all__ = ["HealthProfile", "HealthStatus"]
