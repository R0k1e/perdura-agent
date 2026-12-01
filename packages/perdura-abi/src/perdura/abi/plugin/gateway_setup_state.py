"""The Agent-visible value projection of an IM setup session."""

from perdura.abi.json import JsonObject
from perdura.abi.plugin.gateway import IMSetupSessionState, IMSetupSessionStatus


def im_setup_state_output(status: IMSetupSessionStatus) -> JsonObject:
    """The one Agent-visible projection of a setup session's state.

    Each setup Handle round completes with this projection.
    """

    output: JsonObject = {
        "session_id": status.session_id,
        "platform": status.platform,
        "name": status.name,
        "status": status.state.value,
        "message": status.message,
        "recovery_code": status.recovery_code,
    }
    if status.missing_fields:
        output["missing_fields"] = list(status.missing_fields)
    artifacts: JsonObject = {}
    if status.qr_artifact:
        artifacts["qr_artifact"] = status.qr_artifact
    if status.qr_content:
        artifacts["qr_content"] = status.qr_content
    if status.browser_challenge is not None:
        artifacts["verification_uri"] = status.browser_challenge.verification_uri
        artifacts["user_code"] = status.browser_challenge.user_code
        output["user_visible_instruction"] = status.message
    if artifacts:
        output["artifacts"] = artifacts
    if status.expire_at is not None:
        # The provider states milliseconds and the gateway and Dashboard
        # statuses keep them; the Agent reads epoch seconds, the unit
        # `events.source.timer.at` admits an absolute instant in.
        output["expire_at"] = status.expire_at / 1000
    if status.guide:
        output["guide"] = status.guide
    if status.state is not IMSetupSessionState.WAITING_FOR_SCAN:
        return output
    if not artifacts:
        raise ValueError(
            "im_setup_state_output: waiting_for_scan requires QR "
            f"content or artifact; session_id={status.session_id!r} "
            f"platform={status.platform!r} name={status.name!r}"
        )
    if "qr_artifact" in artifacts:
        return output
    output["user_visible_instruction"] = (
        "Open this link on the account you are connecting and complete the scan "
        f"there: {status.qr_content}"
    )
    return output
