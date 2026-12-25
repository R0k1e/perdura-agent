"""A namespace the disk refused is in the diagnosis of the Inference it befell.

The code of one turn ends and its values cannot be saved, once. The exported
diagnosis of that Inference names the failure and the CodeRun, and the Context
still answers the next message.
"""

import errno
import json
from functools import partial
from pathlib import Path

import pytest
from anyio import to_thread
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.infra.diagnostics.bundle import build_diagnostic_bundle
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.kernel.context.code_run_state import inference_public_id
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationManifest,
    NamespaceGenerationOwner,
    NamespaceGenerationRef,
)
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_the_diagnosis_of_an_inference_names_its_unsaved_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    write = FilesystemNamespaceGenerationStore.write_generation
    refused: list[ContextId] = []

    def refuse_once(
        self: FilesystemNamespaceGenerationStore,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        manifest: NamespaceGenerationManifest,
        *,
        base: NamespaceGenerationRef | None = None,
    ) -> NamespaceGenerationRef:
        if not refused:
            refused.append(context_id)
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(self, context_id, owner, manifest, base=base)

    monkeypatch.setattr(
        FilesystemNamespaceGenerationStore, "write_generation", refuse_once
    )
    turns = [code_tool_turn("Count.", "total = 41\n'counted'"), *(["Noted."] * 4)]
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            context_id = await permitted_personal_context(host)
            await post_directed_message(host, context_id, "Count them.")

            def settled(view: ContextView) -> bool:
                return bool(view.code_runs) and view.active_inference is None

            view = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=settled,
                what="the Inference whose namespace was not saved to end",
            )
            assert refused == [ContextId(context_id)]
            inference = inference_public_id(view.inferences[0].origin)
            await converse(host, context_id, "Are you there?")
    bundle = await to_thread.run_sync(
        partial(
            build_diagnostic_bundle,
            store_root=root,
            context_id=context_id,
            run_id=str(inference),
        )
    )
    (file,) = (
        file
        for file in bundle.files
        if file.relative_path.endswith("diagnostics.jsonl")
    )
    named = [
        record
        for record in map(json.loads, file.content.splitlines())
        if record["code"]
        == RuntimeDiagnosticCode.NAMESPACE_GENERATION_WRITE_FAILED.value
    ]
    assert [record["inference_id"] for record in named] == [str(inference)]
    assert named[0]["code_run_id"]
    assert "No space left on device" in named[0]["summary"]
