"""Canonical names for the externally served HTTP planes."""

from enum import StrEnum, unique


@unique
class HttpPlane(StrEnum):
    PUBLIC = "public"
    DASHBOARD = "dashboard"
    INGRESS = "ingress"
    BRIDGE = "bridge"
    HOST = "host"


__all__ = ["HttpPlane"]
