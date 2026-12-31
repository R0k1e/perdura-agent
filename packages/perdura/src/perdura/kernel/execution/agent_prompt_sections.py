"""The notation each rendered section declares beside its content."""

from collections import defaultdict
from dataclasses import dataclass

from perdura.abi.notice.agent_context import AgentDataPlaneSection
from perdura.kernel.context.context_sections import PromptChange
from perdura.primitive.hash import sha256_hex
from pydantic import BaseModel, ConfigDict


class PromptEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    text: str
    # A count can stand for names still in the inventory but outside the list.
    unlisted: tuple[str, ...] = ()

    @classmethod
    def remainder(cls, names: tuple[str, ...], inventory: str) -> "PromptEntry":
        return cls(
            name="more",
            text=f"{len(names)} more: await {inventory}",
            unlisted=names,
        )


@dataclass(frozen=True)
class PromptSection:
    title: str
    entries: tuple[PromptEntry, ...]
    lead: str = ""
    separator: str = "\n"

    @classmethod
    def single(
        cls, title: str, text: str, *, name: str | None = None
    ) -> "PromptSection":
        return cls(title, (PromptEntry(name=name or title, text=text),))

    def render(self) -> str:
        return f"[{self.title}]\n{self.lead}" + self.separator.join(
            entry.text for entry in self.entries
        )

    def key(self, name: str) -> str:
        return f"[{self.title}] {name}"


def named_entries(sections: tuple[PromptSection, ...]) -> dict[str, str]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for section in sections:
        for entry in section.entries:
            name = section.key(entry.name)
            grouped[name].append(f"[{section.title}]\n{entry.text}")
    return {name: "\n\n".join(texts) for name, texts in grouped.items()}


def unlisted_names(sections: tuple[PromptSection, ...]) -> frozenset[str]:
    """Names counted by a list without being shown individually."""

    return frozenset(
        section.key(name)
        for section in sections
        for entry in section.entries
        for name in entry.unlisted
    )


def changes(
    previous: dict[str, str], current: dict[str, str]
) -> tuple[PromptChange, ...]:
    """Compare the last told digests with the current text, in reading order."""

    return (
        *(
            PromptChange(name=name, text=text)
            for name, text in current.items()
            if previous.get(name) != sha256_hex(text)
        ),
        *(
            PromptChange(name=name, text=None)
            for name in previous
            if name not in current
        ),
    )


_SECTION_NOTATION = {
    "context": "Read-only me bindings; directory values use symbolic paths.",
    "instructions": "Standing instructions, each introduced by its source.",
    "subscriptions": "Active subscriptions and their next firing, when scheduled.",
    "memory_index": "Memory documents available to read through wiki.",
    "code_history": "Earlier Step code and an index of compacted Steps.",
    "compacted_transcript": "Your summary of earlier Steps.",
    "functions": "Python function declarations for names you can call.",
    "handles": "Python type annotations followed by each Handle's current state.",
    "variables": "Python names, types and bounded value excerpts.",
    "running_code": "CodeRuns running now: id, title, running time and the names each writes.",
    "namespace_recovery": "Names and changes that could not be restored.",
    "definition_change": "Changes to the earlier definition; these supersede it.",
    "model_change": "The model change for this Step.",
}


def section_notation(section: AgentDataPlaneSection) -> str:
    """Describe actual sections, including contributions declared by plugins."""
    return _SECTION_NOTATION.get(
        str(section.kind), "Content declared for this Context."
    )


_ME_BINDINGS = {
    "me.instructions": "who you are and what you are responsible for",
    "me.parent": "canonical ChannelHandle to your parent Context",
    "me.workspace": "shared workspace and cwd",
    "me.agentdir": "your own scratch directory",
    "me.userdir": "the user's Personal directory",
    "me.settings.user_timezone": "timezone used in displayed times",
}


def me_binding(name: str, value: str) -> str:
    """Describe precisely the binding whose value the renderer emits."""
    return f"{name} = {value}  # {_ME_BINDINGS[name]}"
