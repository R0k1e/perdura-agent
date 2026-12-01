"""One Host-like process admitting a declaration key against a shared user cache."""

from __future__ import annotations

import uuid
from multiprocessing.synchronize import Barrier
from pathlib import Path
from queue import Queue

from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    ValidationTarget,
)
from perdura.infra.plugin.declaration_store import PluginDeclarationStore
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.primitive.identities import PluginContentDigest

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


def admit_declaration(
    user_cache_root: str,
    instance_root: str,
    digest: str,
    validation_marks: str,
    start: Barrier,
    results: Queue[tuple[str, str]],
    source_digest: str | None = None,
) -> None:
    """Start with the other workers, admit `digest`, and report source and document."""

    def validate(
        target: ValidationTarget, *, content_digest: PluginContentDigest
    ) -> PluginValidationResult:
        del target
        (Path(validation_marks) / uuid.uuid4().hex).touch()
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    start.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    with InstanceCache.open(Path(instance_root)) as cache:
        store = PluginDeclarationStore(
            cache,
            validator=validate,
            user_cache_root=Path(user_cache_root),
            source_digest=source_digest,
        )
        content_digest = PluginContentDigest(digest)
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=Path(instance_root)),
            content_digest=content_digest,
        )
        assert result.declarations is not None
        source = store.report([content_digest]).sources[content_digest]
        results.put((source.value, result.declarations.model_dump_json()))
