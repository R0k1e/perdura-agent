"""What a Job's recorded operations add up to, carried through each change.

A Step boundary asks two questions whose answer is a fold over every
operation the Job ever recorded: the running characters-per-token ratio of a
model, and the latest input-token count the conversation's provider measured. Each is
answered here from one index held beside the state value (`DerivedIndex`) and
carried to the value a command installs from the one span of operations the
command changed (`identity_span`), so the answer costs what the change added,
not what the history holds. Nothing here is persisted.

The folds are the same arithmetic over the same values in the same order as
the whole-history walk in `perdura.kernel.execution.usage`, which stays the oracle:
with the incremental cross-check on, every carried index is compared with one
built from the whole history, and every answer with the walk's own.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
)
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import StepId
from perdura.primitive.identity_span import identity_span
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import ValidationError

# Newest-weighted: each new recorded pair moves the running ratio toward
# itself by this fraction, so a (provider, model)'s ratio tracks its recent
# prompt shape rather than its whole history equally (TOKEN-RATIO-001).
CHARACTERS_PER_TOKEN_EMA_ALPHA: float = 0.3

# What reading a recorded operation back can refuse with. A history holding
# such a record is answered by the whole-history walk, which refuses the same
# way it always did.
_UNREADABLE = (ValueError, LookupError, TypeError)


class InferenceSources(Protocol):
    """The Job state slices an inference fold reads."""

    @property
    def operations(self) -> OperationState: ...

    @property
    def step_prompts(self) -> StepPromptState: ...

    def find_step(self, step_id: StepId) -> StepProjection | None: ...


def fold_characters_per_token(previous: float | None, pair: float) -> float:
    """One step of the running ratio; the first pair starts it."""

    if previous is None:
        return pair
    return (
        CHARACTERS_PER_TOKEN_EMA_ALPHA * pair
        + (1 - CHARACTERS_PER_TOKEN_EMA_ALPHA) * previous
    )


def recorded_model_id(operation: OperationRecord) -> str | None:
    """The model a recorded inference request named, when it names one."""

    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    driver = arguments.get("driver")
    if not isinstance(driver, dict):
        return None
    model_id = driver.get("model_id")
    return model_id if isinstance(model_id, str) else None


def characters_per_token_pair(
    attempt_usage: UsageMetrics | None,
    prompt_characters: int | None,
) -> float | None:
    """One recorded (rendered characters, measured tokens) pair, if recorded.

    The characters come from the Step's own prompt record and the tokens from
    the call that settled the request, which measured that prompt.
    """

    if attempt_usage is None:
        return None
    input_tokens = attempt_usage.input_tokens
    if input_tokens is None or input_tokens <= 0:
        return None
    if prompt_characters is None or prompt_characters <= 0:
        return None
    return prompt_characters / input_tokens


@dataclass(frozen=True, slots=True)
class _ModelFold:
    """One model's recorded pairs in request order, and the ratio after each."""

    positions: tuple[int, ...] = ()
    pairs: tuple[float, ...] = ()
    ratios: tuple[float, ...] = ()


@dataclass(frozen=True, slots=True)
class _MeasuredSteps:
    """The conversation's Steps whose decision measured its input, by number.

    Each carries the model that measured it, so a reader can tell a
    measurement of the model it asks about from another model's.
    """

    step_indexes: tuple[int, ...] = ()
    input_tokens: tuple[int, ...] = ()
    model_ids: tuple[str | None, ...] = ()


@dataclass(frozen=True, slots=True)
class InferenceHistory:
    """The inference folds of one Job state value."""

    folds: Mapping[str, _ModelFold]
    measured: _MeasuredSteps
    # Positions of settled inferences whose record does not read back.
    unreadable: tuple[int, ...]

    def ratio(self, model_id: str) -> float | None:
        """The running ratio of `model_id`, None when it recorded no pair."""

        fold = self.folds.get(model_id)
        return fold.ratios[-1] if fold is not None and fold.ratios else None

    def measured_input_tokens(self, model_id: str) -> int | None:
        """The conversation's latest measured input, if `model_id` measured it."""

        measured = self.measured
        if not measured.input_tokens or measured.model_ids[-1] != model_id:
            return None
        return measured.input_tokens[-1]

    @property
    def readable(self) -> bool:
        return not self.unreadable


@dataclass(frozen=True, slots=True)
class _Contribution:
    """What one recorded operation adds to the inference folds."""

    readable: bool = True
    model_id: str | None = None
    pair: float | None = None
    # The model, Step number and input tokens a decision measured.
    measured: tuple[str | None, int, int] | None = None


_NOTHING = _Contribution()


def _inference_contribution(
    sources: InferenceSources,
    operation: OperationRecord,
) -> _Contribution:
    try:
        return _read_contribution(sources, operation)
    except _UNREADABLE:
        return _Contribution(readable=False)


def _read_contribution(
    sources: InferenceSources,
    operation: OperationRecord,
) -> _Contribution:
    if operation.outcome is None:
        return _NOTHING
    model_id: str | None = None
    pair: float | None = None
    if operation.request.name == MODEL_INFER_SYSCALL:
        step_id = sources.operations.origin_step_id(operation)
        if step_id is None:
            return _Contribution(readable=False)
        attempt_usage = _settled_attempt_usage(operation)
        if operation.terminal_at is None:
            raise ValueError("settled inference has no terminal clock")
        prompt = sources.step_prompts.get(step_id)
        model_id = recorded_model_id(operation)
        pair = characters_per_token_pair(
            attempt_usage,
            None if prompt is None else prompt.sizes.provider_messages.characters,
        )
    return _Contribution(
        model_id=model_id,
        pair=pair,
        measured=_measured_decision(sources, operation),
    )


def _settled_attempt_usage(operation: OperationRecord) -> UsageMetrics | None:
    if operation.outcome is OperationOutcome.SUCCEEDED:
        return _completion(operation).usage
    error = operation.error
    if error is None:
        raise ValueError("settled inference failure has no error")
    return error.usage


def _completion(operation: OperationRecord) -> ModelCompletion:
    try:
        return ModelCompletion.model_validate(operation.succeeded_result.value)
    except ValidationError as error:
        raise ValueError(str(error)) from error


def _measured_decision(
    sources: InferenceSources,
    operation: OperationRecord,
) -> tuple[str | None, int, int] | None:
    """The model, Step number and tokens this operation measured as a decision."""

    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    origin = operation.origin
    if not isinstance(origin, StepOperationOrigin):
        return None
    if operation.operation_id != _decision_id(origin.step_id):
        return None
    step = sources.find_step(origin.step_id)
    if step is None:
        return None
    tokens = _completion(operation).usage.input_tokens
    if tokens is None:
        return None
    return recorded_model_id(operation), int(step.seq), tokens


def _decision_id(step_id: StepId) -> str:
    return derive_operation_id(
        step_id=str(step_id),
        operation_ordinal=DECISION_OPERATION_ORDINAL,
    )


class _InferenceBuilder:
    """Applies leaving and arriving contributions to one history's folds.

    A model's or Task's sequence is copied into a list the first time a
    contribution touches it and frozen again once, so a change costs what it
    touched and a whole build costs one pass.
    """

    def __init__(self, history: InferenceHistory) -> None:
        self._history = history
        self._positions: dict[str, list[int]] = {}
        self._pairs: dict[str, list[float]] = {}
        self._refold_from: dict[str, int] = {}
        self._step_indexes: list[int] | None = None
        self._input_tokens: list[int] = []
        self._model_ids: list[str | None] = []
        self._unreadable = list(history.unreadable)

    def remove(self, position: int, contribution: _Contribution) -> None:
        if not contribution.readable:
            self._unreadable.remove(position)
            return
        if contribution.model_id is not None and contribution.pair is not None:
            positions, pairs = self._fold(contribution.model_id)
            at = bisect_left(positions, position)
            del positions[at]
            del pairs[at]
            self._refold(contribution.model_id, at)
        if contribution.measured is not None:
            _model_id, step_index, _tokens = contribution.measured
            step_indexes = self._measured()
            at = bisect_left(step_indexes, step_index)
            del step_indexes[at]
            del self._input_tokens[at]
            del self._model_ids[at]

    def add(self, position: int, contribution: _Contribution) -> None:
        if not contribution.readable:
            self._unreadable.insert(bisect_left(self._unreadable, position), position)
            return
        if contribution.model_id is not None and contribution.pair is not None:
            positions, pairs = self._fold(contribution.model_id)
            at = bisect_left(positions, position)
            positions.insert(at, position)
            pairs.insert(at, contribution.pair)
            self._refold(contribution.model_id, at)
        if contribution.measured is not None:
            model_id, step_index, tokens = contribution.measured
            step_indexes = self._measured()
            at = bisect_left(step_indexes, step_index)
            step_indexes.insert(at, step_index)
            self._input_tokens.insert(at, tokens)
            self._model_ids.insert(at, model_id)

    def _fold(self, model_id: str) -> tuple[list[int], list[float]]:
        if model_id not in self._positions:
            held = self._history.folds.get(model_id, _ModelFold())
            self._positions[model_id] = list(held.positions)
            self._pairs[model_id] = list(held.pairs)
        return self._positions[model_id], self._pairs[model_id]

    def _measured(self) -> list[int]:
        if self._step_indexes is None:
            held = self._history.measured
            self._step_indexes = list(held.step_indexes)
            self._input_tokens = list(held.input_tokens)
            self._model_ids = list(held.model_ids)
        return self._step_indexes

    def _refold(self, model_id: str, at: int) -> None:
        held = self._refold_from.get(model_id)
        self._refold_from[model_id] = at if held is None else min(held, at)

    def built(self) -> InferenceHistory:
        folds = dict(self._history.folds)
        for model_id, positions in self._positions.items():
            pairs = self._pairs[model_id]
            if not pairs:
                folds.pop(model_id, None)
                continue
            # Every ratio before the first touched pair is still the one its
            # unchanged prefix folded to; the rest are folded again, in order.
            held = self._history.folds.get(model_id, _ModelFold()).ratios
            ratios = list(held[: self._refold_from.get(model_id, len(held))])
            running = ratios[-1] if ratios else None
            for pair in pairs[len(ratios) :]:
                running = fold_characters_per_token(running, pair)
                ratios.append(running)
            folds[model_id] = _ModelFold(
                positions=tuple(positions),
                pairs=tuple(pairs),
                ratios=tuple(ratios),
            )
        measured = (
            self._history.measured
            if self._step_indexes is None
            else _MeasuredSteps(
                step_indexes=tuple(self._step_indexes),
                input_tokens=tuple(self._input_tokens),
                model_ids=tuple(self._model_ids),
            )
        )
        return InferenceHistory(
            folds=folds,
            measured=measured,
            unreadable=tuple(self._unreadable),
        )


_EMPTY_INFERENCE = InferenceHistory(folds={}, measured=_MeasuredSteps(), unreadable=())


def _built_inference(sources: InferenceSources) -> InferenceHistory:
    builder = _InferenceBuilder(_EMPTY_INFERENCE)
    for position, operation in enumerate(sources.operations.operations):
        builder.add(position, _inference_contribution(sources, operation))
    return builder.built()


def inference_history(sources: InferenceSources) -> InferenceHistory:
    """This state's inference folds, built once and then carried."""

    return _INFERENCE.of(sources, lambda: _built_inference(sources))


def carry_inference_history(
    previous: InferenceSources,
    admitted: InferenceSources,
) -> None:
    """Hold for `admitted` the folds of `previous` moved over what changed.

    A Step's prompt record and the Step itself exist before any operation of
    that Step does, so what an operation contributes is fixed by the
    operation alone once it is recorded: only the operations inside the
    changed span are read.
    """

    history = inference_history(previous)
    span = identity_span(previous.operations.operations, admitted.operations.operations)
    if span is not None:
        builder = _InferenceBuilder(history)
        before = previous.operations.operations
        for position in range(span.start, span.previous_stop):
            builder.remove(
                position, _inference_contribution(previous, before[position])
            )
        after = admitted.operations.operations
        for position in range(span.start, span.resulting_stop):
            builder.add(position, _inference_contribution(admitted, after[position]))
        history = builder.built()
    remember_carried(
        _INFERENCE,
        admitted,
        history,
        rebuilt=lambda: _built_inference(admitted),
        name="InferenceHistory",
    )


_INFERENCE: DerivedIndex[InferenceSources, InferenceHistory] = DerivedIndex()


__all__ = [
    "CHARACTERS_PER_TOKEN_EMA_ALPHA",
    "InferenceHistory",
    "InferenceSources",
    "carry_inference_history",
    "characters_per_token_pair",
    "fold_characters_per_token",
    "inference_history",
    "recorded_model_id",
]
