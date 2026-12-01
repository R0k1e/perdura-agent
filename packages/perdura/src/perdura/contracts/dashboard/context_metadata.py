"""Dashboard metadata edits for one exact durable Context."""

from perdura.contracts.context_metadata import (
    ContextMetadataPatch,
    ContextMetadataResult,
)


class DashboardContextMetadataPatchRequest(ContextMetadataPatch):
    pass


class DashboardContextMetadataView(ContextMetadataResult):
    pass
