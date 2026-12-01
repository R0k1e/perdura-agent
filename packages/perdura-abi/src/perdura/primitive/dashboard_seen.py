"""The kinds of subject whose last viewed version the Instance records."""

from enum import StrEnum, unique


@unique
class DashboardSeenKind(StrEnum):
    # A result head: its subject is its Work Item, its version the submission version.
    RESULT = "result"
    # A Work receipt: its subject is the Work item, its version a Context log position.
    RECEIPT = "receipt"
    # An application: its subject is its descriptor, its version the content revision.
    APPLICATION = "application"


__all__ = ["DashboardSeenKind"]
