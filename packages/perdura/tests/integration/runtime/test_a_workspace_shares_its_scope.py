"""Workspace capabilities traverse real Agent execution and HTTP read models."""

import json
from pathlib import Path

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
    wait_for_store_outcome,
)
from helpers.context_view import view_context
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
    context_workspace_root,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success


@pytest.mark.anyio
async def test_descendants_share_workspace_bytes_memory_and_results_but_not_other_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    turns = (
        execute_python_turn(
            "Keep Personal evidence separate.",
            "assert me.workspace == me.userdir\n"
            '(me.agentdir / "private.txt").write_text("personal bytes")\n'
            'await wiki.write("private.md", type="insight", title="Personal note", content="isolation-marker personal", description="Personal only")\n'
            'result_item = await work.create("Publish result", refs=[], done_when="The result is published.")\n(me.agentdir / "personal.md").write_text("Personal only")\nawait result_item.complete(title="Personal result", files=[str(me.agentdir / "personal.md")])\nNone  # perdura-test: report returned',
        ),
        execute_python_turn(
            "Keep a sibling workspace separate.",
            '(me.workspace / "private.txt").write_text("sibling bytes")\n'
            'await wiki.write("private.md", type="insight", title="Sibling note", content="isolation-marker sibling", description="Sibling only")\n'
            'result_item = await work.create("Publish result", refs=[], done_when="The result is published.")\n(me.agentdir / "sibling.md").write_text("Sibling only")\nawait result_item.complete(title="Sibling result", files=[str(me.agentdir / "sibling.md")])\nTrue  # perdura-test: report returned',
        ),
        execute_python_turn(
            "Start shared workspace work.",
            'x = "root namespace"\n'
            '(me.workspace / "brief.txt").write_text("shared brief")\n'
            'await wiki.write("shared.md", type="insight", title="Workspace note", content="isolation-marker workspace", description="Workspace shared evidence")\n'
            'result_item = await work.create("Publish result", refs=[], done_when="The result is published.")\n(me.agentdir / "workspace.md").write_text("Root deliverable")\nawait result_item.complete(title="Workspace result", files=[str(me.agentdir / "workspace.md")])\n'
            'child = await agents.create(me.instructions)\n{"child_id": str(child.context_id)}  # perdura-test: report returned',
        ),
        execute_python_turn(
            "Delegate one level deeper.",
            'grandchild = await agents.create(me.instructions)\n{"grandchild_id": str(grandchild.context_id)}  # perdura-test: report returned',
        ),
        execute_python_turn(
            "Read shared evidence and refuse unrelated scopes.",
            "import json\n"
            "from pathlib import Path\n"
            'brief = (me.workspace / "brief.txt").read_text()\n'
            '(me.workspace / "answer.txt").write_text("descendant answer")\n'
            'note = await wiki.read((me.workspace / "memory") / "shared.md")\n'
            'hits = await wiki.search("isolation-marker")\n'
            'memory_file = (me.workspace / "memory") / "shared.md"\n'
            "before = memory_file.read_text()\n"
            "await show(path=memory_file)",
        ),
        execute_python_turn(
            "Update the shown workspace memory and refuse unrelated scopes.",
            'memory_file.write_text(before.replace("isolation-marker workspace", "isolation-marker updated"))\n'
            "denied = []\n"
            'for path in json.loads(me.instructions)["unrelated"]:\n'
            "    try:\n"
            "        Path(path).read_text()\n"
            "    except PermissionError as refusal:\n"
            "        assert refusal.errno == 13\n"
            "        denied.append(path)\n"
            'result_item = await work.create("Publish result", refs=[], done_when="The result is published.")\n(me.agentdir / "descendant.md").write_text(brief)\nawait result_item.complete(title="Descendant result", files=[str(me.agentdir / "descendant.md")])\n'
            'report = {"context_id": me.context_id, "brief": brief, "memory": note["content"], "hits": [hit["context_id"] for hit in hits], "denied": denied, "fresh_namespace": "x" not in globals(), "own_directory": me.agentdir != me.workspace}\n(me.agentdir / "report.json").write_text(json.dumps(report))\nNone  # perdura-test: report returned',
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            personal_id = await permitted_personal_context(host)
            await converse(host, personal_id, "Keep Personal evidence separate")

            async def create(key: str, instructions: str):
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=instructions,
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                        ),
                    ),
                    idempotency_key=IdempotencyKey(key),
                )
                assert isinstance(created, Success), created
                context_id = SdkContextId(created.unwrap().context_id)
                result = await wait_for_store_completion(host.store_root, context_id)
                if not isinstance(result, Success):
                    snapshot = await view_context(
                        host_server_state(host.app).services.runtime,
                        ContextId(context_id.root),
                    )
                    raise AssertionError(
                        (
                            result,
                            [
                                (fact.phase.value, repr(fact.error))
                                for fact in snapshot.inference_facts
                            ],
                            [
                                (
                                    str(item.request.name),
                                    item.phase.value,
                                    repr(item.error),
                                )
                                for item in snapshot.operations
                            ],
                            [repr(item) for item in snapshot.code_run_ends],
                        )
                    )
                return context_id.root, result.unwrap()

            sibling_id, sibling = await create("workspace-sibling", "workspace-sibling")
            assert sibling.output is True, sibling
            unrelated = [
                str(
                    context_shared_root(store_root, ContextId(personal_id))
                    / "private.txt"
                ),
                str(
                    context_workspace_root(store_root, ContextId(sibling_id))
                    / "private.txt"
                ),
                str(
                    context_workspace_root(store_root, ContextId(sibling_id))
                    / "memory/private.md"
                ),
            ]
            workspace_id, outcome = await create(
                "workspace-sharing", json.dumps({"unrelated": unrelated})
            )
            assert isinstance(outcome.output, dict), outcome
            child_id = outcome.output["child_id"]
            assert isinstance(child_id, str), outcome
            child = await wait_for_store_outcome(store_root, ContextId(child_id))
            assert isinstance(child.output, dict), child
            grandchild_id = child.output["grandchild_id"]
            assert isinstance(grandchild_id, str), child
            descendant = await wait_for_store_outcome(
                store_root, ContextId(grandchild_id)
            )
            # The report is longer than a CodeRun's value excerpt: it is a file.
            report = json.loads(
                (
                    context_shared_root(store_root, ContextId(grandchild_id))
                    / "report.json"
                ).read_text()
            )
            assert isinstance(report, dict), descendant
            assert report["brief"] == "shared brief"
            assert report["memory"] == "isolation-marker workspace"
            shared_memory = (
                context_workspace_root(store_root, ContextId(workspace_id))
                / "memory"
                / "shared.md"
            )
            assert "isolation-marker updated" in shared_memory.read_text()
            assert set(report["hits"]) == {workspace_id, personal_id}
            assert report["denied"] == unrelated
            assert report["fresh_namespace"] is True
            assert report["own_directory"] is True
            descendant_id = report["context_id"]
            response = await host.http.get(
                f"/ui-api/v1/contexts/{descendant_id}/workspace-results"
            )
            assert response.status_code == 200, response.text
            rolled_up = response.json()
            assert rolled_up["workspace_context_id"] == workspace_id
            assert {item["context_id"] for item in rolled_up["sources"]} == {
                workspace_id,
                child_id,
                descendant_id,
            }
            assert {
                (item["context_id"], item["title"]) for item in rolled_up["items"]
            } == {
                (workspace_id, "Workspace result"),
                (descendant_id, "Descendant result"),
            }
            for member in (workspace_id, child_id):
                workspace_results = await host.http.get(
                    f"/ui-api/v1/contexts/{member}/workspace-results"
                )
                assert workspace_results.status_code == 200, workspace_results.text
                member_view = workspace_results.json()
                assert member_view["workspace_context_id"] == workspace_id
                assert member_view["items"] == rolled_up["items"]
                assert {source["context_id"] for source in member_view["sources"]} == {
                    source["context_id"] for source in rolled_up["sources"]
                }
            for item in rolled_up["items"]:
                detail = await host.http.get(
                    f"/ui-api/v1/contexts/{item['context_id']}/results/{item['result_id']}"
                )
                assert detail.status_code == 200, detail.text
                assert detail.json()["submission"] == item
            files = await host.http.get(
                f"/api/v1/contexts/{workspace_id}/files/content",
                params={"root": "workspace", "path": "answer.txt"},
            )
            assert files.status_code == 200, files.text
            assert files.content == b"descendant answer"
            escape = await host.http.get(
                f"/api/v1/contexts/{workspace_id}/files/content",
                params={"root": "workspace", "path": "../domain.db"},
            )
            assert escape.status_code == 404, escape.text
            personal = await host.http.get(
                f"/ui-api/v1/contexts/{personal_id}/workspace-results"
            )
            assert personal.status_code == 400, personal.text

        # One damaged Agent leaves the results of the others, also when asked for
        # through its own identity.
        context_store_path(store_root, ContextId(descendant_id)).write_bytes(b"")
        async with open_lane_host(store_root) as host:
            response = await host.http.get(
                f"/ui-api/v1/contexts/{descendant_id}/workspace-results"
            )
            assert response.status_code == 200, response.text
            rolled_up = response.json()
            assert [item["title"] for item in rolled_up["items"]] == [
                "Workspace result"
            ]
            assert {item["context_id"] for item in rolled_up["sources"]} == {
                workspace_id,
                child_id,
            }
            (named,) = rolled_up["unavailable"]
            assert (named["context_id"], named["parent_context_id"]) == (
                descendant_id,
                child_id,
            )
            assert (named["cause"], named["failure"]) == (
                "owner_failed",
                "store_failed",
            )
