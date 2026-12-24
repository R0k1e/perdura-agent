"""SQLite-backed canonical MessageLog adapter."""

from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_ID,
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.grounded_write_upgrade import (
    materialize_grounded_write_versions,
)
from perdura.infra.persistence.message_log.packed_history_upgrade import (
    pack_history_and_current_steps,
)
from perdura.infra.persistence.message_log.released_upgrade import (
    upgrade_to_native_runtime,
)
from perdura.infra.persistence.message_log.released_upgrade.inference_admissions import (
    materialize_inference_admissions,
)
from perdura.infra.persistence.message_log.released_upgrade.pending_event_firings import (
    materialize_pending_event_firings,
)
from perdura.infra.persistence.message_log.released_upgrade.work_terminal_index import (
    materialize_work_terminal_index,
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
    "materialize_grounded_write_versions",
    "materialize_inference_admissions",
    "materialize_pending_event_firings",
    "materialize_work_terminal_index",
    "pack_history_and_current_steps",
    "release_settled_input_and_prompt_copies",
    "retire_waits_and_event_actions",
    "upgrade_to_native_runtime",
]
