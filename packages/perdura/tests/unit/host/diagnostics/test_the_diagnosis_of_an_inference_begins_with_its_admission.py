"""The diagnosis of one Inference tells its whole course and nothing of another."""

import json
from functools import partial
from pathlib import Path
from zipfile import ZipFile

import pytest
from anyio import to_thread
from helpers.context_store import CONTEXT
from helpers.lived_context import open_lived_context
from perdura.infra.diagnostics.bundle import (
    build_diagnostic_bundle,
    write_diagnostic_bundle,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.code_run_state import inference_public_id

pytestmark = pytest.mark.anyio


async def test_the_diagnosis_of_an_inference_begins_with_its_admission(
    tmp_path: Path,
) -> None:
    path = context_store_path(tmp_path / "instance", CONTEXT)
    path.parent.mkdir(parents=True)
    context = await open_lived_context(path)
    asked = await context.answers(await context.hears("Check the invoices"))
    code = await context.runs("invoices", asked)
    await context.ends(code)
    await context.concludes(asked, "Checked.", turn=1)
    other = await context.answers(await context.hears("And the receipts"))
    await context.concludes(other, "Checked too.", turn=0)
    await context.close()

    output = tmp_path / "diagnosis.zip"
    # The command that diagnoses runs in a process of its own, outside any loop.
    bundle = await to_thread.run_sync(
        partial(
            build_diagnostic_bundle,
            store_root=tmp_path / "instance",
            context_id=str(CONTEXT),
            run_id=str(inference_public_id(asked.origin)),
        )
    )
    await to_thread.run_sync(write_diagnostic_bundle, bundle, output)
    with ZipFile(output) as archive:
        told = [
            json.loads(line)["message"]
            for line in archive.read("messages.jsonl").decode().splitlines()
        ]

    assert told[0]["message_name"] == "inference.admitted"
    assert told[0]["message_id"] == str(asked.admission_message_id)
    assert {"code_run.submitted", "code_run.settled"} <= {
        message["message_name"] for message in told
    }
    assert str(other.admission_message_id) not in {
        message["message_id"] for message in told
    }
