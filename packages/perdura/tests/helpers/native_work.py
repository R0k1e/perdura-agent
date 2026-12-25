"""An in-memory Context at work: an Inference answers it and its code runs.

Every change is one of the Context's own Commands, decided and folded as its
owner does, so a test states what happens and not which fields that leaves.
"""

from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    RuntimeComponentId,
)

CONTEXT_ID = ContextId("research")
INFERENCE = OperationId("inference")
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:native-work"),
)
