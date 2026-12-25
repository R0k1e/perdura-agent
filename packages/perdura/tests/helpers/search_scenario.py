"""One workspace, its child, Personal and their files, as Dashboard search reads them."""

from perdura.primitive.identities import (
    ContextId,
    MessageId,
)

PERSONAL = ContextId("search-personal")
WORKSPACE = ContextId("search-workspace")
CHILD = ContextId("search-child")
QUERY = "hacker news"
DELIVERED = MessageId("delivered-app")
