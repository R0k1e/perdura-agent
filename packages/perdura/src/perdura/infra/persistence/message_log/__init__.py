"""SQLite-backed canonical MessageLog adapter."""

from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_ID,
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.retired_waits_and_actions_upgrade import (
    retire_waits_and_event_actions,
)
from perdura.infra.persistence.message_log.settled_input_upgrade import (
    release_settled_input_and_prompt_copies,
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
    "release_settled_input_and_prompt_copies",
    "retire_waits_and_event_actions",
]
