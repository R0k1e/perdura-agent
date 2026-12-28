"""Whether one Task's Steps carry a namespace from one to the next.

`CommittedStepExecutor` binds one live runtime to one committed Task attempt.
Publishing a namespace generation after each Step, and restoring one before the
first, is a separable concern of that binding -- it is the whole of what makes
a Task's Steps share state -- so it is one named collaborator here with two
implementations rather than a condition the executor evaluates.

The complete runtime holds `PUBLISHED`. A run that holds no persistent
namespace holds `WITHDRAWN`: nothing is dumped, nothing is written, nothing is
read back, and the Step's terminal fact carries no manifest checksum, because
there is no generation for one to name (NAMESPACE-001).

The runtime port here is narrower than `LiveStepExecution` on purpose. This
collaborator needs exactly the two namespace methods of that Protocol and
nothing else, and stating that keeps the dependency one-directional:
`committed_step_executor` imports this module, never the reverse.
"""

from __future__ import annotations

from enum import StrEnum, unique
from functools import partial
from hashlib import sha256
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    StepExecutionReport,
)
from perdura.kernel.execution.execution_identity import (
    derive_step_exit_command_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepExitKind,
    StepFailedExit,
    sorted_handle_types,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    HeldNamespaceBuffer,
    NamespaceGenerationAvailability,
    NamespaceGenerationBaseUnavailable,
    NamespaceGenerationFailure,
    NamespaceGenerationFailureObserver,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGenerationRef,
    NamespaceGenerationStore,
    NamespaceLineageEntry,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.namespace_transport import decode_generation
from perdura.kernel.execution.observation_deltas import step_namespace_change_counts
from perdura.kernel.execution.sandbox_errors import is_dead_residency_error
from perdura.kernel.execution.step_interruption import StepInterruptedByHostStop
from perdura.kernel.run.commands import RunContinue
from perdura.primitive.identities import ContextId, MessageId, RunId, StepId


@unique
class StepNamespaceResidency(StrEnum):
    """How one Task's Steps share a Python execution residency."""

    PERSISTENT = "persistent"
    FRESH_PER_STEP = "fresh_per_step"


class NamespaceCarryingRuntime(Protocol):
    """The methods of a live runtime that carry a namespace across Steps."""

    def shown_namespace(self) -> AgentDataPlaneNamespaceObservation | None:
        """The observation the current Step was shown, once it has been taken."""
        ...

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum]
    ) -> bytes:
        """Dump the namespace; a buffer of a held digest crosses as its digest."""
        ...

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        """Load one generation; a refusal is stated to the first Step, then raised."""
        ...

    def start_without_namespace(
        self,
        *,
        expected_step_terminal_message_id: MessageId | None,
        environment_replaced: bool,
    ) -> None:
        """Start empty, telling the first Step when a namespace was expected.

        Also called when nothing was expected, so the runtime can state an
        interrupted Step that saved no generation.
        """
        ...


class StepNamespaceGenerations(Protocol):
    """One Task attempt's namespace-generation lifecycle."""

    async def restore(
        self,
        runtime: NamespaceCarryingRuntime,
        *,
        step_id: StepId,
    ) -> None:
        """Recover the newest usable generation before this attempt's first Step."""
        ...

    async def publish(
        self,
        runtime: NamespaceCarryingRuntime,
        *,
        directive: ExecuteCommittedStep,
        report: StepExecutionReport,
    ) -> StepExecutionReport:
        """Record what this Step's namespace became, and say so on its report."""
        ...


class PublishedStepNamespaceGenerations:
    """Every Step publishes its namespace, and the first restores one."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        generation_store: NamespaceGenerationStore,
        generation_observer: NamespaceGenerationFailureObserver,
        recovery_generations: tuple[NamespaceLineageEntry, ...] = (),
        environment_replaced: bool = False,
    ) -> None:
        self._context_id = context_id
        self._run_id = run_id
        self._generation_store = generation_store
        self._generation_observer = generation_observer
        self._recovery_generations = recovery_generations
        self._environment_replaced = environment_replaced
        # The generation the next one continues and the digests of its
        # buffers: the last one this attempt read or published.
        self._continued: (
            tuple[NamespaceGenerationRef, frozenset[NamespacePayloadChecksum]] | None
        ) = None

    async def restore(
        self,
        runtime: NamespaceCarryingRuntime,
        *,
        step_id: StepId,
    ) -> None:
        """Restore the Context's newest readable generation, head first.

        The head may belong to an earlier Run of this Context; every Run
        restores through this one path before its first Step.
        """

        expected = (
            self._recovery_generations[0].generation.step_terminal_message_id
            if self._recovery_generations
            else None
        )
        generation = None
        for entry in self._recovery_generations:
            generation = await to_thread.run_sync(
                self._generation_store.read,
                self._context_id,
                entry.run_id,
                (entry.generation,),
            )
            if generation is not None:
                break
        if generation is not None:
            self._continued = (
                generation.reference,
                frozenset(generation.buffer_digests),
            )
        if generation is None or expected is None:
            # Always ask the runtime. A fresh Step with no head records
            # nothing; an interrupted Step that saved no generation does.
            runtime.start_without_namespace(
                expected_step_terminal_message_id=expected,
                environment_replaced=self._environment_replaced,
            )
            return
        try:
            await runtime.restore_namespace(
                generation.payload,
                generation.reference.step_terminal_message_id,
                expected_step_terminal_message_id=expected,
                environment_replaced=self._environment_replaced,
            )
        except StepInterruptedByHostStop:
            raise
        except Exception as error:
            self._generation_observer.publish(
                NamespaceGenerationFailure(
                    context_id=self._context_id,
                    run_id=self._run_id,
                    step_id=step_id,
                    step_terminal_message_id=(
                        generation.reference.step_terminal_message_id
                    ),
                    error_type=type(error).__name__,
                    reason=str(error),
                )
            )

    async def publish(
        self,
        runtime: NamespaceCarryingRuntime,
        *,
        directive: ExecuteCommittedStep,
        report: StepExecutionReport,
    ) -> StepExecutionReport:
        if report.execution is None or _residency_is_dead(report):
            return report
        base, held_buffers = self._continued or (None, frozenset())
        manifest = _build_generation_manifest(
            directive, await runtime.dump_namespace(held_buffers=held_buffers)
        )
        try:
            generation_ref = await self._write(manifest, base)
        except NamespaceGenerationBaseUnavailable:
            # The generation it continues no longer holds a buffer it names:
            # dump again and write every buffer.
            manifest = _build_generation_manifest(
                directive, await runtime.dump_namespace(held_buffers=frozenset())
            )
            try:
                generation_ref = await self._write(manifest, None)
            except Exception as error:
                return self._publication_failed(directive, report, manifest, error)
        except Exception as error:
            return self._publication_failed(directive, report, manifest, error)
        self._continued = (generation_ref, _buffer_digests(manifest))
        # Computed while both observations are in hand: what this Step published
        # against what it was shown, the two the Step's listed changes compare.
        # Recorded only alongside the checksum above -- a failed publish returns
        # before this.
        change_counts = step_namespace_change_counts(
            manifest.observation, runtime.shown_namespace()
        )
        return report.model_copy(
            update={
                "namespace_manifest_sha256": generation_ref.manifest_sha256,
                # `manifest.handle_bindings` already names a Handle type at
                # any depth, so this is the complete set --
                # `first_reachable_handle_types` unions it with
                # the one-level `namespace_observation.handles` below.
                "namespace_handle_types": sorted_handle_types(
                    binding.handle_type for binding in manifest.handle_bindings
                ),
                "execution": report.execution.model_copy(
                    update={
                        "namespace_change_counts": change_counts,
                        "namespace_observation": (
                            StepNamespaceObservation.from_agent_observation(
                                manifest.observation
                            )
                        ),
                    }
                ),
            }
        )

    async def _write(
        self,
        manifest: NamespaceGenerationManifest,
        base: NamespaceGenerationRef | None,
    ) -> NamespaceGenerationRef:
        return await to_thread.run_sync(
            partial(
                self._generation_store.write_generation,
                self._context_id,
                self._run_id,
                manifest,
                base=base,
            )
        )

    def _publication_failed(
        self,
        directive: ExecuteCommittedStep,
        report: StepExecutionReport,
        manifest: NamespaceGenerationManifest,
        error: Exception,
    ) -> StepExecutionReport:
        self._generation_observer.publish(
            NamespaceGenerationFailure(
                context_id=self._context_id,
                run_id=self._run_id,
                step_id=directive.step_id,
                step_terminal_message_id=manifest.step_terminal_message_id,
                error_type=type(error).__name__,
                reason=str(error),
            )
        )
        return report.model_copy(
            update={
                "exit": StepFailedExit(
                    kind=StepExitKind.FAILED,
                    error=StepError(
                        category=ErrorCategory.EXECUTION_FAILED,
                        developer=DeveloperDiagnostic(
                            summary=(
                                "Namespace generation publication failed after "
                                f"Step execution: {error}"
                            )
                        ),
                        location="CommittedStepExecutor.execute.namespace_generation",
                        agent_sentence=NAMESPACE_NOT_SAVED_SENTENCE,
                        expected=True,
                    ),
                ),
                "transition": RunContinue(),
            }
        )


NAMESPACE_NOT_SAVED_SENTENCE = (
    "This Step's code ran and its effects happened; only the variables it set "
    "were not saved, so later Steps do not have them. Rebuild those values "
    "from what the effects left, such as files and messages; do not run the "
    "effects again."
)


class WithdrawnStepNamespaceGenerations:
    """No Step publishes a namespace, and none is restored.

    Both methods do nothing at all rather than doing the work and discarding
    the result: a Step of a run holding no persistent namespace has no
    interpreter contents to dump, and a `namespace_manifest_sha256` on its
    terminal fact would name a generation that was never written.
    """

    async def restore(
        self,
        runtime: NamespaceCarryingRuntime,
        *,
        step_id: StepId,
    ) -> None:
        del runtime, step_id

    async def publish(
        self,
        runtime: NamespaceCarryingRuntime,
        *,
        directive: ExecuteCommittedStep,
        report: StepExecutionReport,
    ) -> StepExecutionReport:
        del runtime, directive
        return report


def _load_generation_payload(encoded_payload: bytes) -> NamespaceGenerationPayload:
    return decode_generation(encoded_payload)


def _build_generation_manifest(
    directive: ExecuteCommittedStep,
    encoded_payload: bytes,
) -> NamespaceGenerationManifest:
    generation = _load_generation_payload(encoded_payload)
    if generation.availability is NamespaceGenerationAvailability.AVAILABLE:
        if generation.value_graph is None:
            raise ValueError(
                "step_namespace_generations._build_generation_manifest: available "
                "payload has no value graph"
            )
        value_graph = AvailableNamespaceValueGraph(
            payload_size=len(generation.value_graph),
            checksum=NamespacePayloadChecksum(
                sha256(generation.value_graph).hexdigest()
            ),
            payload=generation.value_graph,
            buffers=generation.value_graph_buffers,
        )
    else:
        if generation.unavailable is None:
            raise ValueError(
                "step_namespace_generations._build_generation_manifest: unavailable "
                "payload has no reason"
            )
        value_graph = generation.unavailable
    return NamespaceGenerationManifest(
        step_terminal_message_id=derive_step_terminal_message_id(
            directive.step_started_message_id
        ),
        committed_command_id=derive_step_exit_command_id(
            directive.step_started_message_id
        ),
        value_graph=value_graph,
        handle_bindings=generation.handle_bindings,
        observation=generation.observation,
    )


def _buffer_digests(
    manifest: NamespaceGenerationManifest,
) -> frozenset[NamespacePayloadChecksum]:
    """The digest of every buffer a published generation holds."""

    value_graph = manifest.value_graph
    if not isinstance(value_graph, AvailableNamespaceValueGraph):
        return frozenset()
    return frozenset(
        buffer.sha256
        if isinstance(buffer, HeldNamespaceBuffer)
        else NamespacePayloadChecksum(sha256(buffer).hexdigest())
        for buffer in value_graph.buffers
    )


def _residency_is_dead(report: StepExecutionReport) -> bool:
    """Whether the process that ran this Step is gone, leaving nothing to dump.

    Such a Step still records what its code printed, so it carries an
    execution record with no namespace generation behind it.
    """

    exit_ = report.exit
    return isinstance(exit_, StepFailedExit) and is_dead_residency_error(exit_.error)


__all__ = [
    "NamespaceCarryingRuntime",
    "PublishedStepNamespaceGenerations",
    "StepNamespaceGenerations",
    "StepNamespaceResidency",
    "WithdrawnStepNamespaceGenerations",
]
