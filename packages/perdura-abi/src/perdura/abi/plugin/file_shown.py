"""Canonical fact carried by one `file.show` media detection.

`file.show`'s kernel op (`perdura.plugins.builtin.file.driver.FileResource.
handle_show`) reads bytes for model-visible presentation and detects the
media type, sha256, and page count -- but the Agent's own return value
(`ShowFileResult`) never carries a `path`/`sha256`, so nothing downstream
could build the neutral `media_ref` block the Provider needs. This
payload is the single shared contract between the Job-actor Command that
commits the fact (`perdura.kernel.job.file_shown_messages`) and the file
plugin's own presentation of it to the Agent's mailbox
(`perdura.plugins.builtin.file`). It lives here, at the ABI boundary, because
`StepKernelCtx.publish_file_shown`'s signature
(`perdura.abi.execution.context`) needs it visible there -- the same reason
`EmailOutboundIntent` (`perdura.abi.plugin.email`) lives here rather than in
the kernel or plugin layer.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.primitive.identities import OperationId, ResourceId
from pydantic import BaseModel, ConfigDict, Field

FILE_SHOWN: MessageName = parse_message_name("plugin.tool-file.shown")


class FileShowDetection(BaseModel):
    """One `file.show` detection, copied verbatim from `FileResource.
    handle_show`'s own already-detected values -- no field is re-derived,
    re-detected, or guessed anywhere downstream of that one detection.

    `sha256` is populated for both a media fact and a text fact -- for text,
    it is the sha256 of the *full* decoded file content at show time, not
    the windowed `text` field, which may cover only part of the file
    (`SHOW-TEXT-AUTH-003`). For text, `text` and the character-page fields are
    populated; they describe one contiguous page while `sha256` still covers
    the full decoded file. Line-oriented metadata is not part of this contract.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    filename: str
    media_type: str
    sha256: str
    page: int
    page_count: int
    text: str | None = None
    offset: int | None = None
    limit: int | None = None
    total: int | None = None
    next_offset: int | None = None
    truncated: bool = False


class FileShownFact(FileShowDetection):
    """One committed showing backed by registered immutable bytes."""

    source_path: str = Field(min_length=1)
    resource_id: ResourceId = Field(min_length=1)
    resource_path: str = Field(min_length=1)
    operation_id: OperationId | None = None


def media_ref_for_file_shown(fact: FileShownFact) -> MediaRefBlock | None:
    """The neutral media block one media ``file.show`` fact already recorded.

    A text fact (``fact.text is not None``) has no media block; an un-shown
    file is not a ``FileShownFact`` at all.
    """

    if fact.text is not None:
        return None
    return MediaRefBlock(
        path=fact.resource_path,
        filename=fact.filename,
        media_type=fact.media_type,
        sha256=fact.sha256,
        source_path=fact.source_path,
        resource_id=str(fact.resource_id),
        page=fact.page,
        page_count=fact.page_count,
    )


__all__ = [
    "FILE_SHOWN",
    "FileShowDetection",
    "FileShownFact",
    "media_ref_for_file_shown",
]
