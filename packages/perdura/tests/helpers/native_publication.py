"""Native publication fixture with actual filesystem authorization and resource reduction."""

from mimetypes import guess_type
from pathlib import Path

from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.resource import MediaType
from perdura.app.work_result_files import SubmissionFile


class ProjectedSubmissionFiles:
    """The files a call of code names, read through its own filesystem view."""

    def __init__(self, filesystem_projection) -> None:
        self.projection = filesystem_projection

    async def read_held(self, caller, path):
        del caller
        resolved = self.projection.resolve(
            Path(path), required_access=FileAccess.READ_ONLY
        ).source
        return SubmissionFile(
            name=resolved.name,
            content=resolved.read_bytes(),
            canonical_path=str(resolved.resolve()),
            media_type=MediaType(
                guess_type(resolved.name)[0] or "application/octet-stream"
            ),
        )
