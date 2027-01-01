"""A verified route for tests that exercise a held view without an admission.

The held view's accessors take the capability a call admission grants. These
tests drive the view itself, below any permission decision, so they mint the
capability from the target's own verification.
"""

from types import MethodType

from perdura.abi.execution.context import FilesystemSourcePort
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    VerifiedRoute,
    mint_verified_route,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.filesystem_grant import filesystem_requirement


def route_for(
    target: FilesystemSourcePort,
    *,
    access: FileAccess = FileAccess.READ_ONLY,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
) -> VerifiedRoute:
    """Verify `target` once and wrap what was observed, with no permission decision."""
    return mint_verified_route(
        target,
        target.observe_route(),
        filesystem_requirement(target, access, extent),
        object(),
        AdmissionLease(),
    )


def bind_filesystem_admission(context) -> None:
    """Give a stand-in Step context the real admission and grant entry points."""
    context.permission_revision = lambda: object()
    for name in (
        "grant_filesystem_held",
        "grant_filesystem",
        "admit_filesystem",
        "admit_filesystem_route",
        "resume_filesystem_route",
    ):
        setattr(
            context,
            name,
            MethodType(getattr(LiveStepKernelContext, name), context),
        )
