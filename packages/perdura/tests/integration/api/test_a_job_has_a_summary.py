"""A Context's job is summarised from its recorded facts through the real Host."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_ASK_TURN = execute_python_turn(
    "Ask the person to confirm.",
    'item = await work.create("Confirm the answer", done_when="The answer is confirmed.")\n'
    "await item.start()\n"
    'pending_request = me.dashboard.request_confirmation("Confirm", "Go ahead?")\n'
    "await suspend()",
)
_READ_TURN = execute_python_turn(
    "Read the answer.",
    "from pathlib import Path\n"
    "answer = await pending_request\nconfirmed = answer['confirmed']\n"
    "path = Path(me.workspace) / 'confirmation.txt'\n"
    "path.write_text('Confirmed')",
)
_FINISH_TURN = execute_python_turn(
    "Return the answer.",
    "await item.complete(files=[str(path)])\n"
    "draft = path.with_name('draft.txt')\n"
    "draft.write_text('An unsubmitted draft.')\n"
    "await me.dashboard.send('Here is a draft.', files=[str(draft)])\n"
    "await me.dashboard.send('The confirmation has been recorded.')\n"
    "return confirmed",
)


async def _create(host: LaneHost, name: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Summarise the job",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(name),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _summary(host: LaneHost, context_id: str) -> dict[str, object]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/summary")
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _usage_summary(host: LaneHost, context_id: str) -> dict[str, object]:
    response = await host.http.get(
        "/ui-api/v1/diagnostics/usage", params={"context_id": context_id}
    )
    assert response.status_code == 200, response.text
    return response.json()["summary"]


async def _configure_prices(
    host: LaneHost,
    *,
    auth_file: Path,
    port: int,
    priced_model_id: str,
    input_price: float,
    output_price: float,
    revision: str,
    model_name: str = "unlisted-model",
) -> None:
    models = [
        {
            "model_id": model_id,
            "model_name": model_name,
            "protocol": "openai-codex",
            "api_base": f"http://127.0.0.1:{port}/v1",
            "args": {"auth_file": str(auth_file)},
            "input_price_per_1m": input_price if model_id == priced_model_id else 0.0,
            "output_price_per_1m": output_price if model_id == priced_model_id else 0.0,
        }
        for model_id in dict.fromkeys(("fake-model", priced_model_id))
    ]
    response = await host.http.patch(
        "/ui-api/v1/settings/instance",
        headers=headers(revision, revision),
        json={"models": {"default_model_id": priced_model_id, "models": models}},
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("initial_price", "priced_model_id", "basis_before", "basis_after", "model_name"),
    [
        (0.0, "fake-model", "unknown", "subscription", "unlisted-model"),
        (0.0, "another-model", "unknown", "unknown", "unlisted-model"),
        (1.0, "fake-model", "subscription", "subscription", "unlisted-model"),
        (0.0, "fake-model", "subscription", "subscription", "gpt-6.2-sol"),
    ],
    ids=[
        "price-added",
        "still-unpriced",
        "price-already-recorded",
        "listed-subscription-price",
    ],
)
async def test_job_and_usage_costs_follow_current_prices_for_unpriced_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_price: float,
    priced_model_id: str,
    basis_before: str,
    basis_after: str,
    model_name: str,
) -> None:
    instance = tmp_path / "instance"
    auth_file = tmp_path / "codex-auth.json"
    auth_file.write_text(
        '{"tokens":{"access_token":"test-token","account_id":"test-account"}}',
        encoding="utf-8",
    )
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    async with scripted_inference(instance, monkeypatch, (_ASK_TURN,)) as inference:
        async with open_lane_host(instance) as host:
            await _configure_prices(
                host,
                auth_file=auth_file,
                port=inference.port,
                priced_model_id="fake-model",
                input_price=initial_price,
                output_price=initial_price,
                revision="initial-job-prices",
                model_name=model_name,
            )
            context_id = await _create(host, "job-pricing")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.WAITING,
                what="the job waiting on the person",
            )
            before = await _summary(host, context_id)
            assert before["cost_basis"] == basis_before
            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert listed.status_code == 200, listed.text
            (item,) = listed.json()["items"]
            assert item["summary"]["cost_basis"] == before["cost_basis"]
            assert item["summary"]["cost"] == before["cost"]
            if model_name == "gpt-6.2-sol":
                inputs, outputs = before["input_tokens"], before["output_tokens"]
                assert isinstance(inputs, int) and inputs > 0
                assert isinstance(outputs, int) and outputs > 0
                assert before["cost"] == pytest.approx(
                    (inputs * 2.0 + outputs * 10.0) / 1_000_000
                )
            initial_requests = inference.request_count

            await _configure_prices(
                host,
                auth_file=auth_file,
                port=inference.port,
                priced_model_id=priced_model_id,
                input_price=2.0,
                output_price=10.0,
                revision="updated-job-prices",
                model_name=model_name,
            )

            after = await _summary(host, context_id)
            usage = await _usage_summary(host, context_id)
            assert after["cursor"] == before["cursor"]
            assert inference.request_count == initial_requests
            assert after["cost_basis"] == basis_after
            if initial_price:
                assert isinstance(before["cost"], float) and before["cost"] > 0
                assert after["cost"] == before["cost"]
            elif basis_after == "subscription":
                input_tokens = after["input_tokens"]
                output_tokens = after["output_tokens"]
                assert isinstance(input_tokens, int) and input_tokens > 0
                assert isinstance(output_tokens, int) and output_tokens > 0
                assert after["cost"] == pytest.approx(
                    (input_tokens * 2.0 + output_tokens * 10.0) / 1_000_000
                )
            else:
                assert after["cost"] is None
            assert usage["cost_basis"] == (
                "none" if basis_after == "unknown" else "estimated"
            )
            assert usage["total_cost"] == (after["cost"] or 0.0)
            assert usage["includes_subscription"] is (basis_after == "subscription")

            receipt = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/receipts/{item['work_item_id']}"
            )
            assert receipt.status_code == 200, receipt.text
            item_summary = receipt.json()["item"]["summary"]
            assert item_summary["cursor"] == before["cursor"]
            assert item_summary["cost_basis"] == after["cost_basis"]
            assert item_summary["cost"] == after["cost"]


async def test_a_running_job_reports_totals_so_far_and_a_finished_one_its_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path / "instance", monkeypatch, (_ASK_TURN,)
    ) as inference:
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await _create(host, "job-summary-ask")
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.WAITING,
                what="the job waiting on the person",
            )
            running = await _summary(host, context_id)

            assert running["originating_requests"] == []
            assert running["outcome_at"] is None
            assert running["request_count"] == 1
            assert running["open_request_count"] == 1
            assert running["code_run_count"] >= 1
            assert running["input_tokens"] > 0
            assert running["output_tokens"] > 0
            assert running["elapsed_seconds"] > 0
            assert running["waiting_on_person_seconds"] > 0
            assert 0 < running["active_seconds"] < running["elapsed_seconds"]
            # The scripted model has no price, so the cost is unknown.
            assert running["cost_basis"] == "unknown"
            assert running["cost"] is None

            receipts_path = f"/ui-api/v1/contexts/{context_id}/receipts"
            (waiting_receipt,) = (await host.http.get(receipts_path)).json()["items"]
            assert waiting_receipt["unseen"]
            now = waiting_receipt["summary"]["observed_at"]
            empty_window = {"since": now + 3600, "until": now + 7200}
            assert (await host.http.get(receipts_path, params=empty_window)).json()[
                "items"
            ] == []
            open_read = await host.http.get(
                receipts_path, params={**empty_window, "include_open": True}
            )
            assert [row["work_item_id"] for row in open_read.json()["items"]] == [
                waiting_receipt["work_item_id"]
            ]
            seen_path = f"/ui-api/v1/contexts/{context_id}/seen"
            viewed = {
                "kind": "receipt",
                "subject": waiting_receipt["work_item_id"],
                "version": waiting_receipt["version"],
            }
            acknowledgement = await host.http.post(
                seen_path, headers=headers("view-waiting", "view-waiting"), json=viewed
            )
            assert acknowledgement.status_code == 200, acknowledgement.text
            (read_receipt,) = (await host.http.get(receipts_path)).json()["items"]
            assert not read_receipt["unseen"]

            progress = (
                await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
            ).json()
            (request,) = progress["pending_requests"]
            inference.enqueue_response(_READ_TURN)
            inference.enqueue_response(_FINISH_TURN)
            answered = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/channels/messages/respond",
                headers=headers("job-summary-respond", "job-summary-respond"),
                json={
                    "channel_id": request["channel_id"],
                    "reply_to_message_id": request["message_id"],
                    "response": {"intent": "confirmation", "confirmed": True},
                },
            )
            assert answered.status_code == 200, answered.text
            completion = await wait_for_store_completion(
                host.store_root, SdkContextId(context_id)
            )
            assert isinstance(completion, Success), completion

            finished = await _summary(host, context_id)
            assert finished["request_count"] == 1
            assert finished["open_request_count"] == 0
            assert finished["code_run_count"] > running["code_run_count"]
            assert finished["input_tokens"] > running["input_tokens"]
            assert finished["waiting_on_person_seconds"] > 0
            assert finished["active_seconds"] > running["active_seconds"]
            assert 0 < finished["active_seconds"] < finished["elapsed_seconds"]

            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert listed.status_code == 200, listed.text
            (item,) = listed.json()["items"]
            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/receipts/{item['work_item_id']}"
            )
            assert detail.status_code == 200, detail.text
            receipt = detail.json()
            assert receipt["compatibility"]
            assert receipt["item"]["goal"] == item["goal"]
            assert receipt["item"]["outcome"] == "delivered"
            assert item["unseen"]
            assert item["version"] > waiting_receipt["version"]
            period_path = "/ui-api/v1/receipts/period"
            from_time = item["summary"]["created_at"]
            observed_at = finished["observed_at"]
            assert isinstance(observed_at, (int, float))
            # The final execution can settle after the WorkItem's outcome.
            # The period must include the executions counted by the summary.
            through = observed_at + 1
            period = await host.http.get(
                period_path,
                params=[
                    ("since", from_time),
                    ("until", through),
                    ("day_starts", from_time),
                    ("day_starts", through),
                ],
            )
            assert period.status_code == 200, period.text
            figures = period.json()
            assert figures["code_run_count"] >= finished["code_run_count"]
            assert figures["active_seconds"] > 0
            assert figures["answered_count"] == 1
            assert figures["recorded_days"] == [from_time]
            empty = (await host.http.get(period_path, params=empty_window)).json()
            # Nothing measured in the window: its cost is unknown, not zero.
            assert (
                empty["active_seconds"],
                empty["code_run_count"],
                empty["cost"],
                empty["cost_basis"],
                empty["answered_count"],
            ) == (0, 0, None, "unknown", 0)
            assert (await host.http.get(receipts_path, params=empty_window)).json()[
                "items"
            ] == []
            dated = await host.http.get(
                receipts_path, params={"since": from_time, "until": through}
            )
            assert [row["work_item_id"] for row in dated.json()["items"]] == [
                item["work_item_id"]
            ]
            assert figures["received_count"] == 2
            assert item["unread_message_count"] == 2
            assert (
                item["latest_unread_excerpt"] == "The confirmation has been recorded."
            )
            assert all(result["unseen"] for result in item["results"])
            delivered_view = {**viewed, "version": item["version"]}
            acknowledgement = await host.http.post(
                seen_path,
                headers=headers("view-delivered", "view-delivered"),
                json=delivered_view,
            )
            assert acknowledgement.status_code == 200, acknowledgement.text
            stale = await host.http.post(
                seen_path, headers=headers("view-old", "view-old"), json=viewed
            )
            assert stale.json()["seen_version"] == item["version"]
            (viewed_item,) = (await host.http.get(receipts_path)).json()["items"]
            assert not viewed_item["unseen"]
            assert not any(result["unseen"] for result in viewed_item["results"])
            assert viewed_item["unread_message_count"] == 2
            workspaces = (await host.http.get("/ui-api/v1/workspaces")).json()["items"]
            workspace = next(
                row for row in workspaces if row["context_id"] == context_id
            )
            assert workspace["unread_count"] == 2
            assert workspace["latest_unread_excerpt"] == item["latest_unread_excerpt"]
            channel = (
                f"/ui-api/v1/contexts/{context_id}/channels/{request['channel_id']}"
            )
            messages = (await host.http.get(f"{channel}/messages")).json()["messages"]
            (draft,) = (
                entry
                for entry in messages
                if entry["data"].get("text") == "Here is a draft."
            )
            assert [attachment["name"] for attachment in draft["attachments"]] == [
                "draft.txt"
            ]
            message = next(
                entry
                for entry in messages
                if entry["data"].get("text") == item["latest_unread_excerpt"]
            )
            acknowledged = await host.http.post(
                f"{channel}/seen",
                headers=headers("read-confirmation", "read-confirmation"),
                json={"through_message_id": message["message_id"]},
            )
            assert acknowledged.status_code == 200, acknowledged.text
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: snapshot.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the single-purpose workspace to archive",
            )
            (read_item,) = (await host.http.get(receipts_path)).json()["items"]
            assert read_item["unread_message_count"] == 0
            assert not any(result["unseen"] for result in read_item["results"])

            new_summary = receipt["item"]["summary"]
            assert new_summary["active_seconds"] == pytest.approx(
                finished["active_seconds"], abs=1e-6
            )
            # The Work has an end of its own; the Context it belongs to has none.
            changing = {"observed_at", "active_seconds", "outcome_at"}
            assert {
                key: value for key, value in new_summary.items() if key not in changing
            } == {key: value for key, value in finished.items() if key not in changing}
            old_results = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/results"
            )
            assert old_results.status_code == 200, old_results.text
            assert receipt["item"]["results"] == old_results.json()["items"]
            (delivered,) = receipt["item"]["results"]
            assert delivered["resources"][0]["name"] == "confirmation.txt"
            assert {fact["kind"] for fact in receipt["activity"]} >= {
                "interaction_request",
                "interaction_response",
                "creation",
            }

            later = await _summary(host, context_id)
            assert later["elapsed_seconds"] == finished["elapsed_seconds"]
            assert (
                later["waiting_on_person_seconds"]
                == (finished["waiting_on_person_seconds"])
            )


async def test_a_workspace_summary_quotes_the_message_that_led_to_its_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = "Could you compare the two exports for me?"
    turns = (
        execute_python_turn("Consider the request.", "comparison = 'exports'"),
        execute_python_turn(
            "Hand off the comparison.",
            'await workspace.open("Reconcile the export rows")\nreturn',
        ),
        execute_python_turn("Finish the comparison.", "return True"),
    )
    async with scripted_inference(tmp_path / "instance", monkeypatch, turns):
        async with open_lane_host(tmp_path / "instance") as host:
            personal = await personal_context_id(host)
            await converse(host, personal, request)
            workspaces = await host.http.get("/ui-api/v1/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            (workspace,) = workspaces.json()["items"]
            summary = await _summary(host, workspace["context_id"])
            (origin,) = summary["originating_requests"]
            assert origin["text"] == request
            assert 0 < origin["sent_at"] < summary["created_at"]


async def test_work_items_each_have_a_receipt_and_reconcile_workspace_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn("Set up the workspace.", "return True"),
        execute_python_turn(
            "Compare the columns.",
            'request = next(item for item in me.mailbox[me.step] if item.meta["authority"] == "user")\n'
            'item = await work.create("Compare the columns", refs=[request], done_when="Column differences are known.")\n'
            "await item.start()\nawait item.complete()\nreturn True",
        ),
        execute_python_turn(
            "Count the pages.",
            'item = await work.create("Count the pages", done_when="The page count is known.")\n'
            "await item.start()\nawait item.complete()\nreturn True",
        ),
    )
    requests = ("Which columns are different?", "How many pages are there?")
    auth_file = tmp_path / "receipt-codex-auth.json"
    auth_file.write_text(
        '{"tokens":{"access_token":"test-token","account_id":"test-account"}}',
        encoding="utf-8",
    )
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    async with scripted_inference(
        tmp_path / "instance", monkeypatch, turns
    ) as inference:
        async with open_lane_host(tmp_path / "instance") as host:
            await _configure_prices(
                host,
                auth_file=auth_file,
                port=inference.port,
                priced_model_id="fake-model",
                input_price=0.0,
                output_price=0.0,
                revision="initial-receipt-prices",
            )
            context_id = await _create(host, "receipt-two-requests")
            opening = await wait_for_store_completion(
                host.store_root, SdkContextId(context_id)
            )
            assert isinstance(opening, Success), opening
            for request in requests:
                await converse(host, context_id, request)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: snapshot.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the last delivered workspace turn to archive",
            )
            response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert response.status_code == 200, response.text
            unpriced = response.json()
            assert unpriced["totals"]["cost_basis"] == "unknown"
            assert unpriced["totals"]["cost"] is None

            await _configure_prices(
                host,
                auth_file=auth_file,
                port=inference.port,
                priced_model_id="fake-model",
                input_price=2.0,
                output_price=10.0,
                revision="receipt-prices",
            )

            response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert response.status_code == 200, response.text
            directory = response.json()
            assert directory["totals"]["cursor"] == unpriced["totals"]["cursor"]
            assert directory["totals"]["cost_basis"] == "subscription"
            first, second = directory["items"]
            assert {first["goal"], second["goal"]} == {
                "Compare the columns",
                "Count the pages",
            }
            assert [row["outcome"] for row in (first, second)] == [
                "delivered",
                "delivered",
            ]
            assert directory["unattributed"]["code_run_count"] >= 1
            for field in (
                "code_run_count",
                "input_tokens",
                "output_tokens",
                "elapsed_seconds",
                "active_seconds",
                "cost",
            ):
                assert sum(
                    row[field]
                    for row in (
                        first["summary"],
                        second["summary"],
                        directory["unattributed"],
                    )
                ) == pytest.approx(directory["totals"][field])
            summary = await _summary(host, context_id)
            assert directory["totals"]["code_run_count"] == summary["code_run_count"]
            assert directory["totals"]["cost"] == pytest.approx(summary["cost"])
            assert directory["totals"]["cost_basis"] == summary["cost_basis"]
            for row in (first, second):
                receipt = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/receipts/{row['work_item_id']}"
                )
                assert receipt.status_code == 200, receipt.text
                assert receipt.json()["item"] == row
