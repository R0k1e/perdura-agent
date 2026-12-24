"""A Context Command commits its rows and its fact together, once, or not at all."""

import pytest
from helpers.context_store import CONTEXT, SOURCE, open_context_store
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import SandboxMode
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.kernel.context import declaration_commands
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.rows import (
    CONTEXT as CONTEXT_KIND,
)
from perdura.kernel.context.rows import (
    SECRET_BINDING,
    SECRET_DISABLED,
    SETTINGS,
    VALUE,
    ContextTransaction,
)
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_SECRET,
    ChangeContextSecret,
)
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.context.value_index import StoredValue, ValueKind
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.messaging.message_log import CommandIdReuseDetected
from perdura.kernel.messaging.row_commands import row_command
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    SecretName,
    SecretRevision,
)


def _settings(
    revision: int, *, message: str, sandbox: SandboxMode
) -> ChangeContextSettings:
    return ChangeContextSettings(
        context_id=CONTEXT,
        expected_revision=revision,
        settings=ExecutionSettings(sandbox=sandbox),
        fields=("sandbox",),
        message_id=MessageId(message),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


def _secret(
    revision: int, decision: SecretLocalDecision, binding: InstanceSecretBinding | None
) -> ChangeContextSecret:
    return ChangeContextSecret(
        context_id=CONTEXT,
        expected_revision=revision,
        name=SecretName("credential"),
        decision=decision,
        binding=binding,
        message_id=MessageId(f"secret-{revision}"),
        occurred_at=OccurredAt(3.0),
        source=SOURCE,
    )


def _binding(owner: str) -> InstanceSecretBinding:
    return InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId(owner), SecretName("credential")
        ),
        name=SecretName("credential"),
        revision=SecretRevision("revision"),
    )


async def test_a_command_answers_a_retry_as_before_and_acts_once(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    data = _settings(0, message="changed", sandbox=SandboxMode.READ_ONLY)

    first = await store.run(
        DECLARATION_COMMANDS, CHANGE_CONTEXT_SETTINGS, data, command_id="change"
    )
    again = await store.run(
        DECLARATION_COMMANDS, CHANGE_CONTEXT_SETTINGS, data, command_id="change"
    )

    assert again.receipt == first.receipt
    assert again.transaction is None
    context = await store.read(lambda rows: rows.get(CONTEXT_KIND, "singleton"))
    settings = await store.read(lambda rows: rows.get(SETTINGS, "singleton"))
    assert context is not None and context.revision == 1
    assert settings is not None and settings.sandbox is SandboxMode.READ_ONLY

    with pytest.raises(CommandIdReuseDetected):
        await store.run(
            DECLARATION_COMMANDS,
            CHANGE_CONTEXT_SETTINGS,
            _settings(1, message="other", sandbox=SandboxMode.FULL_ACCESS),
            command_id="change",
        )
    await store.log.close()


async def test_a_refused_command_leaves_nothing(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    before = await store.everything()

    with pytest.raises(ContextCommandRefused, match="stale"):
        await store.run(
            DECLARATION_COMMANDS,
            CHANGE_CONTEXT_SETTINGS,
            _settings(7, message="stale", sandbox=SandboxMode.READ_ONLY),
            command_id="stale",
        )

    assert await store.everything() == before
    await store.log.close()


async def test_a_command_that_dies_midway_leaves_nothing_and_can_run_again(
    tmp_path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    before = await store.everything()
    data = _settings(0, message="changed", sandbox=SandboxMode.READ_ONLY)

    class Died(BaseException):
        pass

    def dies(tx: ContextTransaction, change: ChangeContextSettings) -> None:
        declaration_commands.change_settings(tx, change)
        raise Died

    with pytest.raises(Died):
        await store.run(
            {CHANGE_CONTEXT_SETTINGS: row_command(ChangeContextSettings, dies)},
            CHANGE_CONTEXT_SETTINGS,
            data,
            command_id="change",
        )
    assert await store.everything() == before

    done = await store.run(
        DECLARATION_COMMANDS, CHANGE_CONTEXT_SETTINGS, data, command_id="change"
    )
    assert done.transaction is not None
    await store.log.close()


async def test_a_secret_is_bound_disabled_or_inherited_but_never_two(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    async def decide(
        revision: int,
        decision: SecretLocalDecision,
        binding: InstanceSecretBinding | None = None,
    ) -> tuple[bool, bool]:
        await store.run(
            DECLARATION_COMMANDS,
            CHANGE_CONTEXT_SECRET,
            _secret(revision, decision, binding),
            command_id=f"secret-{revision}-{decision.value}",
        )
        return await store.read(
            lambda rows: (
                bool(rows.all(SECRET_BINDING)),
                bool(rows.all(SECRET_DISABLED)),
            )
        )

    assert await decide(0, SecretLocalDecision.BIND, _binding("a")) == (True, False)
    with pytest.raises(ContextCommandRefused, match="binding lifetime"):
        await decide(1, SecretLocalDecision.BIND, _binding("b"))
    assert await decide(1, SecretLocalDecision.DISABLE) == (False, True)
    assert await decide(2, SecretLocalDecision.BIND, _binding("b")) == (True, False)
    assert await decide(3, SecretLocalDecision.INHERIT) == (False, False)
    await store.log.close()


async def test_a_body_named_again_stays_what_it_was_first(tmp_path) -> None:
    held = StoredValue(
        kind=ValueKind.LONG_TEXT, python_value_id="b" * 64, digest="a" * 64
    )
    store = await open_context_store(tmp_path / "domain.db", held)

    def names_it(tx: ContextTransaction) -> None:
        tx.fact(
            MessageId("settled"),
            CODE_RUN_SETTLED,
            CodeRunSettlement(
                claim=CodeRunClaim(
                    code_run_id=CodeRunId("code"),
                    context_id=CONTEXT,
                    claim_id=MessageId("claim"),
                ),
                outcome=CodeRunOutcome.SUCCEEDED,
                result=held.ref,
            ),
            at=OccurredAt(2.0),
            source=SOURCE,
        )

    await store.step(names_it)

    # Cleanup deletes Python values, never a long text.
    assert await store.read(lambda rows: rows.all(VALUE)) == (held,)
    await store.log.close()
