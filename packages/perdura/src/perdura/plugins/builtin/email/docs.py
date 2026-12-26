"""Prose documentation for the email gateway module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.plugin.email import (
    EmailAddress,
    EmailAttachmentFile,
    EmailAttachmentMeta,
    EmailMessageDetail,
    EmailOutboundQueuedReceipt,
)
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    shape_doc_from_model,
)
from perdura.plugins.builtin.email.after_state import (
    EMAIL_ACCOUNT_BINDING_SHAPE,
    EMAIL_MESSAGE_MOVED_SHAPE,
)


def get_module_docs() -> ModuleDocs:
    """Return module-owned email prose."""
    prompt_summary = "Read, send and organize email through configured mailboxes."
    info_doc = (
        "Start with await comms.email.setup.begin(name='inbox', "
        "email_address='you@example.test'). Use a short profile name and the mailbox address. "
        "For common password-based providers, the address supplies the server settings. "
        "A Microsoft mailbox signs in with a browser code and may ask for a second code to confirm sending. "
        "A Microsoft mailbox sends through Microsoft's mail interface. "
        "Other mailboxes use a password or app password. "
        "For an unrecognized provider, supply its server settings and username.\n\n"
        "Once setup reports status='completed', call connect_handle = comms.email.connect(name=state['name']) "
        "with the profile name from the completed setup state. "
        "Await the returned connection handle. "
        "Use account.attach() for incoming mail, account.list() to find messages, and account.send() to send a new message."
    )
    return ModuleDocs(prompt_summary=prompt_summary, info_doc=info_doc)


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public email shapes."""
    email_address = shape_doc_from_model(
        EmailAddress,
        name="EmailAddressDict",
        summary="One named email-address object, as returned in message fields.",
        descriptions={
            "address": "Non-empty email address.",
            "name": "Optional display name paired with the address.",
        },
        type_text={"address": "str", "name": "str"},
    )
    email_message_detail = shape_doc_from_model(
        EmailMessageDetail,
        name="EmailMessageDetailDict",
        summary="Headers, bodies and attachment metadata returned by await message.",
        descriptions={
            "imap_uid": "IMAP uid locator for this message.",
            "rfc_message_id": "RFC Message-ID when present.",
            "folder": "Mailbox folder containing the message.",
            "subject": "Message subject line.",
            "sender": "Primary sender normalized to an address object; None when it cannot be read.",
            "to": "Primary recipient list.",
            "cc": "Carbon-copy recipient list.",
            "bcc": "Blind-carbon-copy recipient list.",
            "text": "Decoded plain-text body.",
            "html": "Decoded HTML body.",
            "attachments": "Attachment metadata; save one with message.download_attachment(index).",
            "received_at": "Provider timestamp string for message receipt.",
            "unread": "Whether the message remains unread; None when the server did not say.",
            "in_reply_to": "RFC in-reply-to message id when present.",
            "references": "RFC references chain when present.",
            "raw_headers": "Rendered header map for diagnostic inspection.",
            "unreadable": "What of this message cannot be read; empty for a message read in full.",
        },
        type_text={
            "imap_uid": "str",
            "rfc_message_id": "str",
            "folder": "str",
            "subject": "str",
            "sender": "EmailAddressDict | None",
            "to": "list[EmailAddressDict]",
            "cc": "list[EmailAddressDict]",
            "bcc": "list[EmailAddressDict]",
            "text": "str",
            "html": "str",
            "attachments": "list[EmailAttachmentMetaDict]",
            "received_at": "str",
            "unread": "bool | None",
            "in_reply_to": "str",
            "references": "list[str]",
            "raw_headers": "dict[str, str]",
            "unreadable": "list[str]",
        },
    )
    email_outbound_queued_receipt = shape_doc_from_model(
        EmailOutboundQueuedReceipt,
        name="EmailOutboundQueuedReceiptDict",
        summary="Frozen receipt for one durably queued email envelope.",
        descriptions={
            "status": "Always queued after the durable facts commit.",
            "message_id": "Canonical posted Communication Message identity; the later delivery outcome names it.",
            "delivery_id": "Canonical durable delivery obligation identity.",
        },
        type_text={"status": "str", "message_id": "str", "delivery_id": "str"},
    )
    return (
        email_address,
        email_message_detail,
        email_outbound_queued_receipt,
        EMAIL_MESSAGE_MOVED_SHAPE,
        EMAIL_ACCOUNT_BINDING_SHAPE,
        shape_doc_from_model(
            EmailAttachmentMeta,
            name="EmailAttachmentMetaDict",
            summary="One attachment listed by await message; its bytes stay on the server.",
            descriptions={
                "index": "Zero-based position; pass it to message.download_attachment(index).",
                "name": "Attachment filename; empty when the part names none.",
                "content_type": "Attachment MIME type.",
                "encoded_size_bytes": "Size on the server before transfer decoding; base64 decodes to about three quarters of it.",
            },
            type_text={
                "index": "int",
                "name": "str",
                "content_type": "str",
                "encoded_size_bytes": "int",
            },
        ),
        shape_doc_from_model(
            EmailAttachmentFile,
            name="EmailAttachmentFileDict",
            summary="One attachment saved by await message.download_attachment(index).",
            descriptions={
                "path": "Absolute path of the saved file under me.agentdir/downloads/.",
                "name": "The attachment's own filename; empty when the part names none.",
                "content_type": "Attachment MIME type.",
                "size_bytes": "Decoded bytes written to path.",
                "index": "The attachment index that was saved.",
            },
            type_text={
                "path": "str",
                "name": "str",
                "content_type": "str",
                "size_bytes": "int",
                "index": "int",
            },
        ),
    )
