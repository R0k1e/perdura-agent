"""Execution evidence as the Dashboard reads it from a running Host."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
)
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.raster_fixtures import TINY_PNG
from perdura.infra.diagnostics import redaction
from perdura.kernel.context import code_run_commands
from perdura.kernel.context.namespace_rows import NAMESPACE_INTERVAL

pytestmark = pytest.mark.anyio


async def test_code_run_failure_text_uses_the_current_instance_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the raised error contains the value, never the submitted source.
    value = "synthetic-current-value"
    code = f"raise RuntimeError('failed: ' + bytes({list(value.encode())}).decode())"
    reads = 0

    def registered(_directory: Path) -> tuple[str, ...]:
        nonlocal reads
        reads += 1
        return (value,)

    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Fail", code), "Done.")
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Try once")
            monkeypatch.setattr(redaction, "stored_secret_values", registered)
            path = f"/ui-api/v1/contexts/{context}/code-runs"
            listed = await host.http.get(path)
            assert listed.status_code == 200
            (run,) = listed.json()["items"]
            assert run["error"].endswith("failed: <secret:backend>")
            assert reads == 1
            detail = await host.http.get(f"{path}/{run['code_run_id']}")
            assert detail.status_code == 200
            assert reads == 2
            assert value not in detail.text
            assert detail.json()["code_run"]["error"] == run["error"]
            assert detail.json()["error"]["summary"] == run["error"]
            assert "failed: <secret:backend>" in detail.json()["error"]["traceback"]
            assert detail.json()["code"] == code

            def unavailable(_directory: Path) -> tuple[str, ...]:
                raise redaction.SecretsUnreadable("Store unavailable.")

            monkeypatch.setattr(redaction, "stored_secret_values", unavailable)
            withheld = await host.http.get(f"{path}/{run['code_run_id']}")
            assert withheld.status_code == 200
            assert "withheld" in withheld.json()["error"]["summary"]
            assert value not in withheld.text


async def test_repeated_calls_locate_their_own_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = """first = await work.create("First", done_when="Done")
second = await work.create("Second", done_when="Done")
await first.cancel()
await second.cancel()"""
    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Work", code), "Done.")
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Do both")

            def unexpected_read(_directory: Path) -> tuple[str, ...]:
                pytest.fail("A successful page should not read the secret store.")

            monkeypatch.setattr(redaction, "stored_secret_values", unexpected_read)
            response = await host.http.get(f"/ui-api/v1/contexts/{context}/code-runs")
            assert response.status_code == 200
            operations = response.json()["items"][0]["operations"]
            calls = [item for item in operations if item["name"] == "work.create"]
            assert {item["source_line"] for item in calls} == {1, 2}
            for line in (1, 2):
                (parent,) = (item for item in calls if item["source_line"] == line)
                assert parent["parent_operation_id"] is None
                assert parent["tool_call"]
                assert "WorkItemHandle" in parent["result_excerpt"]
                (effect,) = parent["effects"]
                assert effect["parent_operation_id"] == parent["operation_id"]
                assert effect["source_line"] == line
                assert effect["name"] == parent["name"]
                assert effect["operation_id"] != parent["operation_id"]
                assert not effect["tool_call"]
            assert len({call["effects"][0]["operation_id"] for call in calls}) == 2


async def test_changes_show_both_sides_of_namespace_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Bind", 'x = 1\ny = 9\nitem = await work.create("First", done_when="Done")'
        ),
        "Bound.",
        code_tool_turn("Edit", "x = 2\ndel y\nz = 3\nawait item.cancel()"),
        "Edited.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Bind")
            await converse(host, context, "Edit")
            base = f"/ui-api/v1/contexts/{context}/code-runs"
            run = (await host.http.get(base)).json()["items"][1]
            detail = await host.http.get(f"{base}/{run['code_run_id']}")
            assert detail.status_code == 200
            changes = detail.json()["namespace_changes"]
            variables = {row["name"]: row for row in changes["variables"]}
            assert variables["x"]["kind"] == "changed"
            assert variables["x"]["type_label"] == "int"
            assert variables["x"]["previous"] == "1"
            assert variables["x"]["current"] == "2"
            assert variables["y"]["kind"] == "removed"
            assert variables["y"]["previous"] == "9"
            assert variables["z"]["kind"] == "added"
            assert variables["z"]["current"] == "3"
            handle = next(row for row in changes["handles"] if row["name"] == "item")
            assert (
                handle["current"]["identity"]["work_item_id"]
                == run["work_item_transitions"][0]["work_item_id"]
            )
            assert handle["current"]["details"]["phase"] == "cancelled"


async def test_namespace_is_the_selected_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn("Bind", "x = 1\ny = 9"),
        "Bound.",
        code_tool_turn("Edit", "x = 2\ndel y"),
        "Edited.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Bind")
            await converse(host, context, "Edit")
            base = f"/ui-api/v1/contexts/{context}"
            runs = (await host.http.get(f"{base}/code-runs")).json()["items"]
            first, second = (run["code_run_id"] for run in runs)
            past = (
                await host.http.get(f"{base}/namespace", params={"code_run_id": first})
            ).json()
            assert past["left_by"]["code_run_id"] == first
            x = next(row for row in past["variables"] if row["name"] == "x")
            assert x["excerpt"] == "1"
            assert x["written_by"]["code_run_id"] == first
            live = (await host.http.get(f"{base}/namespace")).json()
            x = next(row for row in live["variables"] if row["name"] == "x")
            assert x["excerpt"] == "2"
            assert x["created_by"] == first
            assert x["written_by"]["code_run_id"] == second
            assert x["writes"] == 2
            removed = next(row for row in live["removed"] if row["name"] == "y")
            assert removed["removed_by"] == second
            assert removed["created_by"] == first
            assert removed["writes"] == 1
            missing = await host.http.get(
                f"{base}/namespace", params={"code_run_id": "absent"}
            )
            assert missing.status_code == 404


async def test_uncovered_namespace_leaves_code_and_output_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Put the first whole just outside the reader's window.
    count = NAMESPACE_INTERVAL + 2
    monkeypatch.setattr(code_run_commands, "NAMESPACE_INTERVAL", count)
    script = [code_tool_turn("Count", f"x = {i}\nprint(x)") for i in range(count)]
    async with scripted_inference(tmp_path, monkeypatch, (*script, "Done.")):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Count")
            base = f"/ui-api/v1/contexts/{context}"
            runs = (await host.http.get(f"{base}/code-runs")).json()["items"]
            assert len(runs) == count
            last = runs[-1]["code_run_id"]
            detail = await host.http.get(f"{base}/code-runs/{last}")
            namespace = await host.http.get(
                f"{base}/namespace", params={"code_run_id": last}
            )
            assert namespace.status_code == 404
            assert detail.status_code == 200, detail.text
            assert detail.json()["namespace_changes"] is None
            assert detail.json()["code"] == f"x = {count - 1}\nprint(x)"
            assert detail.json()["stdout"]["text"].strip() == str(count - 1)


async def test_turn_explains_what_the_model_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (code_tool_turn("Count", "total = 12"), "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Count the crates")
            base = f"/ui-api/v1/contexts/{context}"
            run = (await host.http.get(f"{base}/code-runs")).json()["items"][0]
            requests = f"{base}/inferences/{run['inference_id']}/requests"
            ref = (await host.http.get(requests)).json()["items"][-1]
            response = await host.http.get(f"{requests}/{ref['request_id']}")
            assert response.status_code == 200
            request = response.json()
            assert "Count the crates" in str(request["inputs"])
            sections = request["sections"]
            assert sections["system"] > 0
            assert sections["standing"] > 0
            assert sections["history"] > 0
            assert sections["current"] > 0
            assert sum(sections.values()) == sum(
                len(item["content"]) for item in request["messages"]
            )


async def test_a_request_shows_the_memory_and_image_the_model_received(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Remember",
            'await wiki.write("notes/quorum.md", type="insight", title="Quorum size", '
            'content="Quorum size is three nodes.", description="Use when sizing a quorum")',
        ),
        "Saved.",
        code_tool_turn("Show", f'await show({TINY_PNG!r}, mime="image/png")'),
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "Remember the quorum size")
            await converse(host, context, "quorum size")
            base = f"/ui-api/v1/contexts/{context}"
            run = (await host.http.get(f"{base}/code-runs")).json()["items"][-1]
            requests = f"{base}/inferences/{run['inference_id']}/requests"
            refs = (await host.http.get(requests)).json()["items"]
            ref = next(item for item in refs if item["turn"] == 1)
            request = (await host.http.get(f"{requests}/{ref['request_id']}")).json()
            (image,) = (
                block
                for message in request["messages"]
                if message["role"] == "tool"
                for block in message["content"]
                if block.get("media_type") == "image/png"
            )
            assert request["media"] == [image]
            assert "notes/quorum.md" in str(request["memory_hits"])


async def test_turn_diagnostics_show_section_growth_and_cache_shares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (code_tool_turn("Count", "total = 12"), "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Count the crates")
            base = f"/ui-api/v1/contexts/{context}"
            run = (await host.http.get(f"{base}/code-runs")).json()["items"][0]
            url = f"{base}/inferences/{run['inference_id']}/observability"
            first = (await host.http.get(url, params={"limit": 1})).json()["turns"][0]
            second = (await host.http.get(url, params={"after": 0, "limit": 1})).json()[
                "turns"
            ][0]
            assert first["section_changes"] is None
            assert second["section_changes"]["system"] == 0
            assert second["section_changes"]["replay"] > 0
            assert second["section_changes"]["replay"] == second["sections"]["replay"]
            usage = (
                await host.http.get(
                    "/ui-api/v1/diagnostics/usage", params={"context_id": context}
                )
            ).json()
            assert (
                usage["ordinary"]["input_tokens"]
                == usage["summary"]["total_input_tokens"]
            )
            assert usage["maintenance"]["input_tokens"] == 0
            assert usage["unstable_prefixes"] == []
