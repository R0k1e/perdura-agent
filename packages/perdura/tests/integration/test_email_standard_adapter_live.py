"""Live SMTP/IMAP integration tests for StandardEmailAdapter."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.email import EmailOutboundMessage

from .email_test_support import (
    ensure_folder_exists,
    get_message_by_subject,
    make_recipient,
    make_standard_email_adapter,
    require_email_live_config,
    unique_email_subject,
    wait_for_message_by_subject,
)

pytestmark = [
    pytest.mark.email_live,
    pytest.mark.contract_family("runtime.gateway"),
]


@pytest.fixture
def email_live_config():
    return require_email_live_config()


@pytest.fixture
async def live_adapter(email_live_config):
    ensure_folder_exists(email_live_config, email_live_config.archive_folder)
    adapter = make_standard_email_adapter(
        email_live_config,
        watch_folders=("INBOX", email_live_config.archive_folder),
    )
    await adapter.connect()
    try:
        yield adapter
    finally:
        await adapter.disconnect()


@pytest.mark.anyio
async def test_standard_email_adapter_connect_and_list_folders_live(live_adapter):
    folders = await live_adapter.list_folders()

    assert "INBOX" in folders


@pytest.mark.anyio
async def test_standard_email_adapter_send_then_list_and_get_live(
    live_adapter,
    email_live_config,
):
    root_subject = unique_email_subject("root")
    await live_adapter.send(
        EmailOutboundMessage(
            subject=root_subject,
            to=make_recipient(email_live_config),
            text="Plain root body.",
            html="<p>Plain root body.</p>",
        )
    )
    root_detail = await get_message_by_subject(
        live_adapter,
        folder="INBOX",
        subject=root_subject,
    )
    root_header_message_id = str(root_detail.raw_headers.get("Message-Id") or "")
    assert root_detail.subject == root_subject
    assert root_detail.text.strip() == "Plain root body."
    assert "<p>Plain root body.</p>" in root_detail.html
    assert root_detail.sender.address == email_live_config.email_address
    assert root_header_message_id

    reply_subject = unique_email_subject("reply")
    await live_adapter.send(
        EmailOutboundMessage(
            subject=reply_subject,
            to=make_recipient(email_live_config),
            text="Reply body.",
            html="<p>Reply body.</p>",
            in_reply_to=root_header_message_id,
            references=(root_header_message_id,),
        )
    )
    reply_detail = await get_message_by_subject(
        live_adapter,
        folder="INBOX",
        subject=reply_subject,
    )

    assert reply_detail.subject == reply_subject
    assert reply_detail.text.strip() == "Reply body."
    assert "<p>Reply body.</p>" in reply_detail.html
    assert reply_detail.in_reply_to == root_header_message_id
    assert root_header_message_id in reply_detail.references
    assert "Subject" in reply_detail.raw_headers


@pytest.mark.anyio
async def test_standard_email_adapter_mark_read_live(
    live_adapter,
    email_live_config,
):
    subject = unique_email_subject("mark-read")
    await live_adapter.send(
        EmailOutboundMessage(
            subject=subject,
            to=make_recipient(email_live_config),
            text="Mark read body.",
        )
    )
    summary = await wait_for_message_by_subject(
        live_adapter,
        folder="INBOX",
        subject=subject,
        unread_only=True,
    )

    await live_adapter.mark_read(folder="INBOX", imap_uid=summary.imap_uid)

    detail = await live_adapter.get_message(folder="INBOX", imap_uid=summary.imap_uid)
    unread_rows, _unread_not_listed = await live_adapter.list_messages(
        folder="INBOX",
        limit=50,
        unread_only=True,
    )

    assert detail.unread is False
    assert all(row.imap_uid != summary.imap_uid for row in unread_rows)


@pytest.mark.anyio
async def test_standard_email_adapter_move_live(
    live_adapter,
    email_live_config,
):
    subject = unique_email_subject("move")
    await live_adapter.send(
        EmailOutboundMessage(
            subject=subject,
            to=make_recipient(email_live_config),
            text="Move body.",
        )
    )
    summary = await wait_for_message_by_subject(
        live_adapter,
        folder="INBOX",
        subject=subject,
    )

    await live_adapter.move(
        folder="INBOX",
        imap_uid=summary.imap_uid,
        target_folder=email_live_config.archive_folder,
    )

    inbox_rows, _inbox_not_listed = await live_adapter.list_messages(
        folder="INBOX",
        limit=50,
        unread_only=False,
    )
    archive_summary = await wait_for_message_by_subject(
        live_adapter,
        folder=email_live_config.archive_folder,
        subject=subject,
        unread_only=False,
    )

    assert all(row.imap_uid != summary.imap_uid for row in inbox_rows)
    assert archive_summary.subject == subject
