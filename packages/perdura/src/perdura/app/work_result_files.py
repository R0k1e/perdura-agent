"""Authorized immutable file input for WorkItem completion."""

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceLocation


@dataclass(frozen=True)
class SubmissionFile:
    name: str
    content: bytes
    media_type: MediaType
    location: ResourceLocation | None = None
    canonical_path: str = ""


class AgentSubmissionFiles(Protocol):
    async def read_held(self, caller: ContextCaller, path: str) -> SubmissionFile: ...
