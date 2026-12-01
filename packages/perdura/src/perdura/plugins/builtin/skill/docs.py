"""Documentation for the Skill Agent module."""

from __future__ import annotations

from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc, ShapeFieldDoc

_PROMPT_SUMMARY = "skill.list() lists the reusable instructions available here; skill.activate(name) adds a Skill's instructions; it grants no permission."


def get_module_docs() -> ModuleDocs:
    return ModuleDocs(
        prompt_summary=_PROMPT_SUMMARY,
        info_doc="Match skill.list() descriptions and when_to_use to the request, activate the exact matching name, then read its SKILL.md text in [Instructions]. Activation never installs a Plugin; installation belongs to the Agent managing workspace.plugins.",
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public skill shapes.

    None of skill.list/activate/deactivate has a backing result model -- each
    sandbox tool validates the kernel reply through a bare
    ``JsonObject``/``list[JsonObject]`` TypeAdapter -- so these three are
    hand-written rather than derived (CAP-007).
    """

    return (
        ShapeDoc(
            name="SkillRowDict",
            summary="One effective Skill returned by skill.list().",
            fields=(
                ShapeFieldDoc(
                    name="name", type_text="str", description="Exact Skill name."
                ),
                ShapeFieldDoc(
                    name="description",
                    type_text="str",
                    description="What this Skill is for.",
                ),
                ShapeFieldDoc(
                    name="when_to_use",
                    type_text="str",
                    description="When to activate this Skill.",
                ),
                ShapeFieldDoc(
                    name="state",
                    type_text="str",
                    description="'active' or 'inactive' in this Context.",
                ),
            ),
        ),
        ShapeDoc(
            name="SkillActivationResultDict",
            summary="Commit receipt returned by skill.activate().",
            fields=(
                ShapeFieldDoc(
                    name="name", type_text="str", description="Activated Skill name."
                ),
                ShapeFieldDoc(
                    name="state",
                    type_text="str",
                    description="Committed activation state.",
                ),
                ShapeFieldDoc(
                    name="changed",
                    type_text="bool",
                    description="False when the Skill was already in this state; the call is then a no-op.",
                ),
            ),
        ),
        ShapeDoc(
            name="SkillDeactivationResultDict",
            summary="Commit receipt returned by skill.deactivate().",
            fields=(
                ShapeFieldDoc(
                    name="name", type_text="str", description="Deactivated Skill name."
                ),
                ShapeFieldDoc(
                    name="state",
                    type_text="str",
                    description="Committed activation state.",
                ),
                ShapeFieldDoc(
                    name="changed",
                    type_text="bool",
                    description="False when the Skill was already in this state; the call is then a no-op.",
                ),
            ),
        ),
    )


__all__ = ["get_module_docs", "get_module_shape_docs"]
