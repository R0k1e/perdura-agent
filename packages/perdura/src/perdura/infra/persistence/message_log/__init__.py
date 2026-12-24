"""SQLite-backed canonical MessageLog adapter."""

from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_ID,
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.released_upgrade import (
    upgrade_to_native_runtime,
)
from perdura.infra.persistence.message_log.sqlite import (
    CURRENT_MESSAGE_LOG_GENERATION,
    MessageLogStoreAlreadyExists,
    SQLiteMessageLog,
)

__all__ = [
    "CURRENT_MESSAGE_LOG_GENERATION",
    "PERSISTENCE_FORMAT_ID",
    "PERSISTENCE_FORMAT_REVISION",
    "MessageLogStoreAlreadyExists",
    "SQLiteMessageLog",
    "upgrade_to_native_runtime",
]
