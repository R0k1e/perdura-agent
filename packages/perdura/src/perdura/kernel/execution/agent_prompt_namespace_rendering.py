"""How the live namespace's own three sections are rendered.

The boundary `agent_prompt_rendering.py` draws is this one: the
Data Plane's Job-derived half is assembled there, while `[Functions]`,
`[Handles]` and `[Variables]` are rendered from the sandbox's one
`AgentDataPlaneNamespaceObservation` here. `python_literal` comes with
them because these sections are its primary readers, and the assembling
module imports it back -- one direction, no cycle.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.agent_context import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneCheckpointOmission,
    AgentDataPlaneFilesystem,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneHandleOperation,
    AgentDataPlaneNamespaceObservation,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.observation_render import to_single_line
from perdura.kernel.execution.variable_memory import is_oversized_resident_variable
from perdura.kernel.execution.work_item_public_name import WORK_ITEM_HANDLE_TYPE
from perdura.primitive.text import keep_rows, omission_comment, whole_at
from pydantic import BaseModel, ConfigDict, JsonValue

_VARIABLES_SECTION_CHAR_LIMIT = 8_000

# A trailing comment for one name, from its public path and the identity of
# the execution that last wrote it.
type NameAnnotation = Callable[[str, str | None], str]


class AgentDataPlaneNamespaceRenderedSections(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    functions: str
    handles: str
    variables: str


def agent_namespace_paths(
    namespace: AgentDataPlaneNamespaceObservation, filesystem: AgentDataPlaneFilesystem
) -> AgentDataPlaneNamespaceObservation:
    """Render ordinary values with the same roots that Me names."""
    roots = (
        (filesystem.workdir, "<workspace directory>"),
        (filesystem.shared, "<Agent scratch directory>"),
        (filesystem.user_root, "<Personal user directory>"),
    )
    variables = []
    for variable in namespace.variables:
        excerpt = variable.bounded_value_excerpt
        if variable.value_type == "module":
            module = excerpt.split("'", 2)
            excerpt = f"module {module[1] if len(module) > 1 else variable.public_path}"
        else:
            for path, symbolic in sorted(
                roots, key=lambda entry: len(entry[0]), reverse=True
            ):
                if path:
                    excerpt = excerpt.replace(path, symbolic)
        variables.append(variable.model_copy(update={"bounded_value_excerpt": excerpt}))
    return namespace.model_copy(update={"variables": tuple(variables)})


def render_variables_section(
    namespace: AgentDataPlaneNamespaceObservation,
    *,
    annotate: NameAnnotation | None = None,
) -> str:
    """Render bounded ordinary namespace variables with memory guidance.

    Each variable's ``bounded_value_excerpt`` is built at the ordinary
    ``max_var_value_len`` by ``TaskExecutionNamespace.observe_data_plane``.
    """
    rows = [
        (
            f"{variable.public_path}: {variable.bounded_value_excerpt}"
            if variable.value_type == "module"
            else f"{variable.public_path}: {variable.value_type} = {variable.bounded_value_excerpt}"
        )
        + (
            _OVER_SOFT_LIMIT_MARKER
            if is_oversized_resident_variable(variable.estimated_bytes)
            else ""
        )
        + (
            ""
            if variable.checkpoint_omission is None
            else _checkpoint_omission_comment(variable.checkpoint_omission)
        )
        + (
            ""
            if annotate is None
            else annotate(
                variable.public_path,
                None
                if variable.last_changed_step_id is None
                else str(variable.last_changed_step_id),
            )
        )
        for variable in namespace.variables
    ]
    selected, omitted = keep_rows(
        rows,
        char_limit=_VARIABLES_SECTION_CHAR_LIMIT,
    )
    lines = list(selected)
    if omitted:
        lines.append(omission_comment(omitted, "variables", whole_at("their names")))
    return "\n".join(lines)


# What a reader does about an over-limit value is the same on every Step, so
# it is a rule and lives in the static instruction; the marker states only
# which value is over.
_OVER_SOFT_LIMIT_MARKER = "  # over soft limit"


def _checkpoint_omission_comment(omission: AgentDataPlaneCheckpointOmission) -> str:
    """State that the last checkpoint could not hold this value, and why."""

    if isinstance(omission, AgentDataPlaneBufferOverLimitOmission):
        reason = (
            f"holds a {omission.buffer_bytes}-byte buffer over the checkpoint "
            f"object limit of {omission.limit_bytes} bytes"
        )
    else:
        reason = f"cannot be pickled ({to_single_line(omission.error)})"
    return f"  # not saved: {reason}; later executions cannot restore it"


def python_literal(value: JsonValue) -> str:
    """Render one JSON value as Python source, with double-quoted strings.

    The sole authority for turning a projected value into a rendered right
    side. JSON's own notation is a fourth notation the Agent has to switch
    into and, worse, the one whose contents most invite retyping; a Python
    literal is read by the same reader that reads every other rendered line.
    Keys are emitted in sorted order, the same determinism `_canonical_json`
    already guarantees.
    """

    if value is None or isinstance(value, bool):
        return repr(value)
    if isinstance(value, str):
        return _double_quoted(value)
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(python_literal(item) for item in value) + "]"
    if isinstance(value, dict):
        entries = ", ".join(
            f"{_double_quoted(str(key))}: {python_literal(item)}"
            for key, item in sorted(value.items())
        )
        return "{" + entries + "}"
    raise TypeError(
        "agent_prompt_rendering.python_literal: unsupported JSON value; "
        f"actual_type={type(value).__qualname__!r}"
    )


def _double_quoted(value: str) -> str:
    """Render one string as a double-quoted Python literal.

    ``repr`` picks its own quote character from the content, so a value
    holding an apostrophe would come back single-quoted and the rendering
    would use two quote conventions for one kind of value. This picks the
    quote first and escapes for it.
    """

    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = to_single_line(escaped)
    return f'"{escaped}"'


def render_agent_data_plane_namespace_sections(
    namespace: AgentDataPlaneNamespaceObservation,
) -> AgentDataPlaneNamespaceRenderedSections:
    """Render namespace categories through the Data Plane's sole formatters."""

    return AgentDataPlaneNamespaceRenderedSections(
        functions=(
            render_functions_section(namespace.functions) if namespace.functions else ""
        ),
        handles=(
            render_handles_section(
                namespace.handles,
                flat_handle_container_public_paths=(
                    namespace.flat_handle_container_public_paths
                ),
                container_tallies=handle_container_tallies(
                    namespace.handles,
                    namespace.flat_handle_container_public_paths,
                ),
            )
            if namespace.handles
            else ""
        ),
        variables=render_variables_section(namespace),
    )


def render_functions_section(
    functions: tuple[AgentDataPlaneFunction, ...],
    *,
    annotate: NameAnnotation | None = None,
) -> str:
    # Bare Agent-defined names; Functions is the only doc-commented section.
    lines: list[str] = []
    for function in functions:
        call_form = f"{function.public_path}{function.signature}"
        # An Agent-defined coroutine carries the same await cue every other
        # rendered callable carries, so it is distinguishable in [Functions]
        # from an Agent-defined `def` (RENDERED-CALL-003).
        if function.is_coroutine:
            call_form = f"await {call_form}"
        summary = to_single_line(function.documentation_summary.strip())
        line = f"{call_form}  # {summary}" if summary else call_form
        if annotate is not None:
            line += annotate(function.public_path, str(function.last_modified_step_id))
        lines.append(line)
    return "\n".join(lines)


def _render_handle_state_value(value: JsonValue) -> str:
    if (
        isinstance(value, str)
        and value
        and all(character.isalnum() or character in {"_", "-"} for character in value)
    ):
        return value
    return python_literal(value)


_RUNNING_STATUS = "running"


def _operation_status(operation: AgentDataPlaneHandleOperation) -> str:
    """The word a row states an Operation with: running, or how it ended.

    The ending is the ``OperationOutcome`` value, which is the word the
    Operation's ``handle.ready`` states as ``status``.
    """

    return _RUNNING_STATUS if operation.outcome is None else operation.outcome.value


def _handle_row_pairs(handle: AgentDataPlaneHandleObservation) -> list[str]:
    """The declared fields keep their order before and after settlement."""

    pairs: list[str] = []
    operation = handle.operation
    if operation is not None:
        pairs.extend(
            (
                f"status={_operation_status(operation)}",
                f"elapsed={operation.elapsed_seconds}s",
            )
        )
        if operation.deadline_seconds is not None:
            pairs.append(f"deadline={operation.deadline_seconds}s")
        pairs.append(f"read={str(operation.read).lower()}")
    details = handle.state.details
    phase = details.get("phase")
    if handle.handle_type == WORK_ITEM_HANDLE_TYPE and phase in (
        WorkPhase.COMPLETED,
        WorkPhase.CANCELLED,
    ):
        details = {"phase": phase}
    pairs.extend(
        f"{key}={_render_handle_state_value(value)}"
        for key, value in details.items()
        if key != "paused" or value is True
    )
    states = handle.state.states()
    pairs.append(f"reference={states.reference.value}")
    if states.session is not None:
        pairs.append(f"session={states.session.value}")
    return pairs


# The public path the runtime binds the Agent's own Context Handle at.
_SELF_CONTEXT_PATH = "me.context"


def _handle_container_public_path(public_path: str) -> str | None:
    """The owning container's public name, when *public_path* names one of
    its elements (``container[key]``, as the sandbox's container walk
    renders it). ``None`` for a bare top-level binding, which names no
    container and is therefore never a candidate for the flat-container skip
    below.
    """

    prefix, bracket, _ = public_path.partition("[")
    return prefix if bracket else None


class HandleContainerTally(BaseModel):
    """What one flat container of Handles states of its elements' Operations.

    ``counts`` holds a status word and how many elements are in it, for every
    status at least one element is in, in a fixed order. Elapsed times are not
    part of it, so a tally is equal in two Steps unless an element was added,
    removed or settled.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    elements: int
    counts: tuple[tuple[str, int], ...]


_TALLY_STATUS_ORDER = (
    _RUNNING_STATUS,
    *(outcome.value for outcome in OperationOutcome),
)


def handle_container_tallies(
    handles: tuple[AgentDataPlaneHandleObservation, ...],
    flat_handle_container_public_paths: frozenset[str],
) -> tuple[HandleContainerTally, ...]:
    """One tally per flat container that holds a Handle naming an Operation."""

    elements: dict[str, int] = {}
    statuses: dict[str, dict[str, int]] = {}
    for handle in handles:
        container = _handle_container_public_path(handle.public_path)
        if container is None or container not in flat_handle_container_public_paths:
            continue
        elements[container] = elements.get(container, 0) + 1
        if handle.operation is None:
            continue
        status = _operation_status(handle.operation)
        counted = statuses.setdefault(container, {})
        counted[status] = counted.get(status, 0) + 1
    return tuple(
        HandleContainerTally(
            public_path=container,
            elements=elements[container],
            counts=tuple(
                (status, counted[status])
                for status in _TALLY_STATUS_ORDER
                if status in counted
            ),
        )
        for container, counted in statuses.items()
    )


def changed_handle_container_tallies(
    previous: AgentDataPlaneNamespaceObservation,
    current: AgentDataPlaneNamespaceObservation,
) -> tuple[HandleContainerTally, ...]:
    """The tallies of *current* that *previous* does not state.

    A flat container is restated when the count of its elements per status
    moved, not when a running element's elapsed time did.
    """

    stated = handle_container_tallies(
        previous.handles, previous.flat_handle_container_public_paths
    )
    return tuple(
        tally
        for tally in handle_container_tallies(
            current.handles, current.flat_handle_container_public_paths
        )
        if tally not in stated
    )


def render_handles_section(
    handles: tuple[AgentDataPlaneHandleObservation, ...],
    *,
    flat_handle_container_public_paths: frozenset[str] = frozenset(),
    container_tallies: tuple[HandleContainerTally, ...] = (),
) -> str:
    """One PEP 526 declaration per Handle, its state in a comment.

    Every Handle renders, on exactly one line, and no character budget applies
    here. A Variable this rendering omits is still reachable by its public
    name; a Handle it omits is reachable by nothing, because the public path
    is how the Agent calls it. Each field is bounded by its own declared
    ``clip`` instead.

    A Handle that names a recorded Operation states that Operation beside its
    id and its declared projection. A completed or cancelled WorkItem keeps
    its public name, phase and reference state here. Its other details remain
    available through the Handle state read.

    The one exception: an entry whose ``public_path`` names an element of a
    container listed in ``flat_handle_container_public_paths`` -- a list,
    tuple, or dict whose every direct element is itself a Handle
    (``TaskExecutionNamespace.observe_data_plane`` stamps the set) -- is not
    rendered here. ``[Variables]``'s own ``len=N handles types={...}``
    aggregate already states that container's type and count once, and each
    of ``container_tallies`` states one such container's elements by the
    status of their Operations, on one line. This is display-only: the entry is never removed from ``handles`` itself, so
    disclosure (``handle_bindings()``/``namespace_handle_types``)
    and recovery keep
    reading the exact same complete data. A mixed container -- at least one
    direct element is not itself a Handle -- is absent from that set, so it
    keeps rendering its Handle elements individually here, because this
    remains the only place their live state is visible.
    """

    lines: list[str] = []
    for handle in handles:
        container_public_path = _handle_container_public_path(handle.public_path)
        if (
            container_public_path is not None
            and container_public_path in flat_handle_container_public_paths
        ):
            continue
        line = f"{handle.public_path}: {handle.handle_type}"
        if handle.public_path == _SELF_CONTEXT_PATH:
            # The Agent's own Context: its goal and status are already in
            # [Me] and [Invocation], and its control state is the runtime's.
            # await me.context.state() still reads every field.
            continue
        rendered_state = to_single_line(" ".join(_handle_row_pairs(handle)))
        lines.append(f"{line}  # {rendered_state}" if rendered_state else line)
    for tally in container_tallies:
        counts = " ".join(f"{status}={count}" for status, count in tally.counts)
        lines.append(f"{tally.public_path}  # handles={tally.elements} {counts}")
    return "\n".join(lines)


__all__ = [
    "AgentDataPlaneNamespaceRenderedSections",
    "HandleContainerTally",
    "changed_handle_container_tallies",
    "handle_container_tallies",
    "python_literal",
    "render_agent_data_plane_namespace_sections",
    "render_functions_section",
    "render_handles_section",
    "render_variables_section",
]
