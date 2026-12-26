"""Generated Public SDK operation inventory. Do not edit by hand."""

from dataclasses import dataclass
from enum import StrEnum


class HttpMethod(StrEnum):
    DELETE = "DELETE"
    GET = "GET"
    PATCH = "PATCH"
    POST = "POST"
    PUT = "PUT"


@dataclass(frozen=True)
class PublicOperation:
    operation_id: str
    method: HttpMethod
    path: str


AUTHENTICATION_ROTATE = PublicOperation(
    operation_id="authentication.rotate",
    method=HttpMethod.POST,
    path="/api/v1/auth/token:rotate",
)

BACKEND_DIRECTORIES_API_V1_FILESYSTEM_DIRECTORIES_GET = PublicOperation(
    operation_id="backend_directories_api_v1_filesystem_directories_get",
    method=HttpMethod.GET,
    path="/api/v1/filesystem/directories",
)

CANCEL_EVENT_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_EVENT_ID_CANCEL_POST = PublicOperation(
    operation_id="cancel_event_api_v1_contexts__context_id__events__event_id__cancel_post",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/events/{event_id}/cancel",
)

CHANNELS_EVENTS = PublicOperation(
    operation_id="channels.events",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/channels/{channel_id}/events",
)

CHANNELS_LIST = PublicOperation(
    operation_id="channels.list",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/channels",
)

CHANNELS_MESSAGES = PublicOperation(
    operation_id="channels.messages",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/channels/{channel_id}/messages",
)

CHANNELS_RENAME = PublicOperation(
    operation_id="channels.rename",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/channels/{channel_id}/rename",
)

CHANNELS_REPLY_THREAD = PublicOperation(
    operation_id="channels.reply_thread",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/channels/{channel_id}/reply-thread",
)

CHANNELS_SEEN = PublicOperation(
    operation_id="channels.seen",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/channels/{channel_id}/seen",
)

CHANNELS_SEND = PublicOperation(
    operation_id="channels.send",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/channels/{channel_id}/messages",
)

CONTEXT_CONTENT_API_V1_CONTEXTS_CONTEXT_ID_FILES_CONTENT_GET = PublicOperation(
    operation_id="context_content_api_v1_contexts__context_id__files_content_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/files/content",
)

CONTEXT_ROOTS_API_V1_CONTEXTS_CONTEXT_ID_FILES_ROOTS_GET = PublicOperation(
    operation_id="context_roots_api_v1_contexts__context_id__files_roots_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/files/roots",
)

CONTEXT_TREE_API_V1_CONTEXTS_CONTEXT_ID_FILES_TREE_GET = PublicOperation(
    operation_id="context_tree_api_v1_contexts__context_id__files_tree_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/files/tree",
)

CONTEXTS_CANCEL = PublicOperation(
    operation_id="contexts.cancel",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}:cancel",
)

CONTEXTS_COMPLETION = PublicOperation(
    operation_id="contexts.completion",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/completion",
)

CONTEXTS_CREATE = PublicOperation(
    operation_id="contexts.create",
    method=HttpMethod.POST,
    path="/api/v1/contexts",
)

CONTEXTS_LIST = PublicOperation(
    operation_id="contexts.list",
    method=HttpMethod.GET,
    path="/api/v1/contexts",
)

CONTEXTS_PATCH_METADATA = PublicOperation(
    operation_id="contexts.patch_metadata",
    method=HttpMethod.PATCH,
    path="/api/v1/contexts/{context_id}",
)

CONTEXTS_PAUSE = PublicOperation(
    operation_id="contexts.pause",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}:pause",
)

CONTEXTS_RESUME = PublicOperation(
    operation_id="contexts.resume",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}:resume",
)

CONTEXTS_STATE = PublicOperation(
    operation_id="contexts.state",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/state",
)

EVENT_ACTIVITY_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_ACTIVITY_GET = PublicOperation(
    operation_id="event_activity_api_v1_contexts__context_id__events_activity_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/events/activity",
)

EVENT_SCHEDULE_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_SCHEDULE_GET = PublicOperation(
    operation_id="event_schedule_api_v1_contexts__context_id__events_schedule_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/events/schedule",
)

FILES_UPLOAD = PublicOperation(
    operation_id="files.upload",
    method=HttpMethod.POST,
    path="/api/v1/files/upload",
)

INTERACTIONS_RESPOND = PublicOperation(
    operation_id="interactions.respond",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/channels/messages/respond",
)

INTERACTIONS_REVIEW_BLOCK = PublicOperation(
    operation_id="interactions.review_block",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/channels/messages/review-block",
)

LIST_EVENTS_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_GET = PublicOperation(
    operation_id="list_events_api_v1_contexts__context_id__events_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/events",
)

PERMISSIONS_LIST_TASK_PERMISSIONS = PublicOperation(
    operation_id="permissions.list_task_permissions",
    method=HttpMethod.GET,
    path="/api/v1/task-permissions",
)

PERMISSIONS_REVOKE_TASK_PERMISSION = PublicOperation(
    operation_id="permissions.revoke_task_permission",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/task-permissions/revoke",
)

RESOURCE_API_V1_CONTEXTS_CONTEXT_ID_RESOURCES_RESOURCE_ID_GET = PublicOperation(
    operation_id="resource_api_v1_contexts__context_id__resources__resource_id__get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/resources/{resource_id}",
)

UNREADABLE_EVENTS_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_UNREADABLE_GET = PublicOperation(
    operation_id="unreadable_events_api_v1_contexts__context_id__events_unreadable_get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/events/unreadable",
)

UPLOAD_API_V1_CONTEXTS_CONTEXT_ID_UPLOAD_POST = PublicOperation(
    operation_id="upload_api_v1_contexts__context_id__upload_post",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/upload",
)

WORK_ITEMS_DELEGATE = PublicOperation(
    operation_id="work_items.delegate",
    method=HttpMethod.POST,
    path="/api/v1/contexts/{context_id}/work-items",
)

WORK_ITEMS_GET = PublicOperation(
    operation_id="work_items.get",
    method=HttpMethod.GET,
    path="/api/v1/contexts/{context_id}/work-items/{work_item_id}",
)

WORKSPACES_ARCHIVE = PublicOperation(
    operation_id="workspaces.archive",
    method=HttpMethod.POST,
    path="/api/v1/workspaces/{workspace_id}:archive",
)

WORKSPACES_DELETE = PublicOperation(
    operation_id="workspaces.delete",
    method=HttpMethod.POST,
    path="/api/v1/workspaces/{workspace_id}:delete",
)

WORKSPACES_DELETE_DAMAGED = PublicOperation(
    operation_id="workspaces.delete_damaged",
    method=HttpMethod.POST,
    path="/api/v1/workspaces/{workspace_id}:delete-damaged",
)

WORKSPACES_LIFECYCLE = PublicOperation(
    operation_id="workspaces.lifecycle",
    method=HttpMethod.GET,
    path="/api/v1/workspaces/{workspace_id}/lifecycle",
)

WORKSPACES_LIST = PublicOperation(
    operation_id="workspaces.list",
    method=HttpMethod.GET,
    path="/api/v1/workspaces",
)

WORKSPACES_RESTORE = PublicOperation(
    operation_id="workspaces.restore",
    method=HttpMethod.POST,
    path="/api/v1/workspaces/{workspace_id}:restore",
)

PUBLIC_OPERATION_COUNT = 40
