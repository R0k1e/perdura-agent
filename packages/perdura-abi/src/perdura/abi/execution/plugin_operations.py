"""Closed requests for Host-prepared Plugin catalog and package operations."""

from enum import StrEnum

from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.json import JsonObject
from perdura.abi.plugin.catalog import PluginInstallFacts
from perdura.abi.plugin.external import PluginExternalCandidateId, PluginExternalSource
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict, Field


class PluginEmptyRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PluginExactPackageRequest(PluginEmptyRequest):
    name: PluginName
    version: PluginVersion


class PluginAppTemplate(StrEnum):
    LIST = "list"
    OWN_PAGE = "own-page"
    GLANCE = "glance"
    MANAGE = "manage"
    TOOL = "tool"


class PluginNewRequest(PluginExactPackageRequest):
    template: PluginAppTemplate | None = None


class PluginPathRequest(PluginEmptyRequest):
    path: str = Field(min_length=1)


class PluginInstallRequest(PluginPathRequest):
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    context_id: ContextId
    facts: PluginInstallFacts


class PluginExternalSearchRequest(PluginEmptyRequest):
    query: str | None = Field(default=None, max_length=80)
    source: PluginExternalSource | None = None


class PluginExternalCandidateRequest(PluginEmptyRequest):
    candidate_id: PluginExternalCandidateId


class PluginRemoteInstallRequest(PluginExternalCandidateRequest):
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest


PluginRequest = (
    PluginEmptyRequest
    | PluginExactPackageRequest
    | PluginPathRequest
    | PluginInstallRequest
    | PluginExternalSearchRequest
    | PluginExternalCandidateRequest
    | PluginRemoteInstallRequest
)

_PLUGIN_REQUESTS: dict[PluginOperation, type[PluginRequest]] = {
    PluginOperation.LIST: PluginEmptyRequest,
    PluginOperation.SEARCH: PluginExternalSearchRequest,
    PluginOperation.NEW: PluginNewRequest,
    PluginOperation.CHECKOUT: PluginExactPackageRequest,
    PluginOperation.PACK: PluginPathRequest,
    PluginOperation.PREPARE_INSTALL: PluginPathRequest,
    PluginOperation.INSTALL: PluginInstallRequest,
    PluginOperation.PREPARE_REMOTE_INSTALL: PluginExternalCandidateRequest,
    PluginOperation.INSTALL_REMOTE: PluginRemoteInstallRequest,
    PluginOperation.REMOVE: PluginExactPackageRequest,
}


def validate_plugin_request(
    operation: PluginOperation, arguments: JsonObject
) -> PluginRequest:
    return _PLUGIN_REQUESTS[operation].model_validate(arguments)


def require_plugin_request_pair(
    operation: PluginOperation, request: PluginRequest
) -> None:
    if type(request) is not _PLUGIN_REQUESTS[operation]:
        raise TypeError("Plugin operation and typed request do not match")
