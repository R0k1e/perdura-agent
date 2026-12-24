"""A Context creation that names a Skill twice is refused before it writes."""

from pathlib import Path

import pytest
from helpers.native_external_runs import native_external_runs
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    # This Actor/API composition never launches the product Host.
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
async def test_a_repeated_skill_is_refused_and_the_corrected_request_accepted(
    tmp_path: Path,
) -> None:
    skill = tmp_path / "declared-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review the result.\n---\nReview the result.\n"
    )

    def body(*names: str) -> dict[str, object]:
        return {
            "instructions": "Deliver a review",
            "spec": {
                "model_id": "model",
                "mcp_servers": [],
                "plugins": [str(skill)],
                "skill_eager_activation": list(names),
            },
        }

    headers = {"Idempotency-Key": "one-creation"}
    async with native_external_runs(tmp_path) as opened:
        before = opened.instance.state
        refused = await opened.client.post(
            "/api/v1/contexts", headers=headers, json=body("review", "review")
        )
        assert refused.status_code == 400, refused.text
        problem = refused.json()["detail"]
        assert problem["code"] == "validation"
        assert "more than once: review. Name each Skill once." in problem["message"]
        assert opened.instance.state == before

        accepted = await opened.client.post(
            "/api/v1/contexts", headers=headers, json=body("review")
        )
        assert accepted.status_code == 200, accepted.text
        created = await opened.contexts.snapshot(
            ContextId(accepted.json()["context_id"])
        )
    assert [item.name for item in created.record.creation_skills] == ["review"]
