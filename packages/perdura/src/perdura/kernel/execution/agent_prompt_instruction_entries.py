"""The source label and verbatim text of each instruction."""

from perdura.kernel.execution.agent_prompt_sections import PromptEntry, PromptSection


def declared_instruction_entry(*, source: str, body: str) -> PromptEntry:
    return PromptEntry(name=source, text=f"# {source}\n{body}")


def skill_instruction_entry(*, name: str, content: str) -> PromptEntry:
    return declared_instruction_entry(source=f"skill: {name}", body=content)


def instruction_section(entries: tuple[PromptEntry, ...]) -> PromptSection:
    return PromptSection("Instructions", entries, separator="\n\n")
