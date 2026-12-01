"""Public metadata edits for one exact durable Context."""

from perdura.contracts.context_metadata import (
    ContextMetadataPatch,
    ContextMetadataResult,
)


class ContextMetadataPatchRequest(ContextMetadataPatch):
    pass


class ContextMetadataView(ContextMetadataResult):
    pass
