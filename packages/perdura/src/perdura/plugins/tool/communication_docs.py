"""Shared communication module prose, independent of transport plugins."""

from perdura.abi.tool.module_documentation import ModuleDocs


def get_communication_module_docs() -> ModuleDocs:
    return ModuleDocs(
        prompt_summary=(
            "Communicate through the channel and reply handles you hold. "
            "A person's answer is both a Handle result and a new message even if the Handle was dropped; awaiting the Handle waits for the answer. "
            "comms.list_configured() lists the accounts that are set up: an empty list means none is set up yet, and the setup.begin of a service listed below sets one up."
        ),
        info_doc=(
            "Communicate through the Channel and reply Handles you hold; use a message's reply Handle for its current conversation.\nConnecting another destination:\n1. Call comms.list_configured() and choose the intended profile.\n2. If none exists, read the available provider's man page, call its setup.begin(name, **fields), then await setup_handle. Show its QR/link or requested user action. settle() returns a Handle for the final state.\n3. Inspect profile.sessions() and choose the discovered destination matching the person's request.\n4. Call activation = await profile.activate_for_context(greeting=short_greeting) to greet the verified setup person when one is recorded, or pass chat_id=chosen_session.session_id for the discovered destination; then await activation for attachment and verification. attach() alone binds delivery without sending the verification greeting.\n5. If runtime_status is failed, tell the person in one sentence what failed and what action the guide gives them. Keep last_error in Agent records.\nMissing caller-supplied credentials can be requested with request_secret on a supported reply Handle, me.dashboard or a concrete IM session. Never request a provider-generated QR token as plaintext. Email uses its own connect workflow: read the available email module's page."
        ),
    )
