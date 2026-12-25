"""One caller-visible failure for an IM confirmation delivery."""

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.gateway import IMActivationNextAction, IMActivationResult


def unconfirmed_greeting_sentence(
    detail: str, *, possibly_delivered: bool, conversation_known: bool = True
) -> str:
    """What the Agent reads of a greeting no provider acknowledged.

    One that may have arrived is no failure, and a new activation reuses it.
    What the person writes shows that the conversation works. A greeting to the
    person who set the account up has no conversation yet: their message opens
    one, which is then activated by its own id.
    """

    if possibly_delivered:
        return (
            "The IM greeting may or may not have arrived: the service did not "
            "confirm it. Activating again does not send it again. "
            + (
                "Ask the person to write in that chat: their message arrives here."
                if conversation_known
                else "Ask the person to write to the bot, then activate the "
                "conversation that sessions() lists by its chat_id."
            )
        )
    return stated_text_sentence(
        None,
        detail,
        FailureClause.DID_NOT_COMPLETE,
        subject="The IM confirmation send",
    )


def unconfirmed_greeting_action(possibly_delivered: bool) -> IMActivationNextAction:
    """What helps after a greeting no provider acknowledged."""

    return (
        IMActivationNextAction.ASK_PERSON_TO_WRITE
        if possibly_delivered
        else IMActivationNextAction.RETRY_VERIFICATION
    )


def im_activation_delivery_error(result: IMActivationResult) -> SyscallError:
    """Preserve the real transport evidence without guessing user-first support."""
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("im_confirmation_delivery_failed"),
        developer=DeveloperDiagnostic(summary=result.verification_error),
        agent_sentence=unconfirmed_greeting_sentence(
            result.verification_error,
            possibly_delivered=result.verification_possibly_delivered,
        ),
        details=result.model_dump(mode="json"),
    )
