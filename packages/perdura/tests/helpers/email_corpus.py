"""A mailbox of the message classes an email listing row has to survive.

Each class is a message shape that exercises one way a row's facts are read:
where the attachment sits, how the subject is encoded, whether the text follows
a large part, whether a part merely *says* it is an attachment. The corpus is the
one input several tests share, so a reader of the raw message and a reader of the
server's BODYSTRUCTURE are compared over the same messages.
"""

from __future__ import annotations

from email.message import EmailMessage
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

__all__ = ["CORPUS", "attachment_bytes", "mailbox_of"]

_DATE = "Mon, 02 Mar 2026 10:15:00 +0000"


def attachment_bytes(size: int) -> bytes:
    """Incompressible-looking filler of an exact size, standing in for a file."""

    block = bytes(range(256))
    return (block * (size // len(block) + 1))[:size]


def _envelope(
    message: EmailMessage, *, key: str, subject: str | None, cc: bool = False
) -> None:
    message["From"] = "Ann Author <ann@example.test>"
    message["To"] = "Bob Reader <bob@example.test>, carol@example.test"
    if cc:
        message["Cc"] = "Dan Copy <dan@example.test>"
    if subject is not None:
        message["Subject"] = subject
    message["Date"] = _DATE
    message["Message-Id"] = f"<corpus-{key}@example.test>"


def _short_plain() -> bytes:
    message = EmailMessage()
    _envelope(message, key="short", subject="Short note")
    message.set_content("Short plain body.")
    return message.as_bytes()


def _plain_with_pdf() -> bytes:
    message = EmailMessage()
    _envelope(message, key="pdf", subject="Report attached", cc=True)
    message.set_content("The report is attached.")
    message.add_attachment(
        attachment_bytes(20_000),
        maintype="application",
        subtype="pdf",
        filename="report.pdf",
    )
    return message.as_bytes()


def _quoted_printable_alternative_with_zip() -> bytes:
    message = EmailMessage()
    _envelope(message, key="qp", subject="Café résumé — 会议纪要", cc=True)
    message.set_content("Café résumé body.", cte="quoted-printable")
    message.add_alternative("<p>Café <b>résumé</b></p>", subtype="html")
    message.add_attachment(
        attachment_bytes(30_000),
        maintype="application",
        subtype="zip",
        filename="archive.zip",
    )
    return message.as_bytes()


def _html_only() -> bytes:
    message = EmailMessage()
    _envelope(message, key="html", subject="HTML only")
    message.set_content(
        "<html><head><style>p { color: red; }</style></head>"
        "<body><p>Only HTML here.</p></body></html>",
        subtype="html",
    )
    return message.as_bytes()


def _base64_cjk() -> bytes:
    message = EmailMessage()
    _envelope(message, key="cjk", subject="日本語の件名")
    message.set_content("日本語の本文です。" * 40, cte="base64")
    return message.as_bytes()


def _attachment_before_text() -> bytes:
    message = MIMEMultipart("mixed")
    message["From"] = "Ann Author <ann@example.test>"
    message["To"] = "bob@example.test"
    message["Subject"] = "Attachment first"
    message["Date"] = _DATE
    message["Message-Id"] = "<corpus-attachment-first@example.test>"
    part = MIMEApplication(attachment_bytes(10_000), _subtype="octet-stream")
    part.add_header("Content-Disposition", "attachment", filename="first.bin")
    message.attach(part)
    message.attach(MIMEText("The text follows the attachment.", "plain"))
    return message.as_bytes()


def _inline_image() -> bytes:
    message = EmailMessage()
    _envelope(message, key="inline", subject="Inline logo")
    message.set_content("Plain fallback.")
    message.add_alternative('<img src="cid:logo">', subtype="html")
    html_part = message.get_payload()[1]
    assert isinstance(html_part, EmailMessage)
    html_part.add_related(
        attachment_bytes(2_000),
        maintype="image",
        subtype="png",
        cid="<logo>",
        disposition="inline",
        filename="logo.png",
    )
    return message.as_bytes()


def _says_attachment_but_is_not() -> bytes:
    message = EmailMessage()
    _envelope(message, key="described", subject="Description says attachment")
    message["Content-Description"] = 'attachment; filename="not-a-file.txt"'
    message.set_content("A part that only describes itself as an attachment.")
    return message.as_bytes()


def _embedded_message_with_attachment() -> bytes:
    inner = EmailMessage()
    inner["From"] = "Eve Inner <eve@example.test>"
    inner["Subject"] = "Inner"
    inner.set_content("Inner body.")
    inner.add_attachment(
        attachment_bytes(1_000),
        maintype="application",
        subtype="pdf",
        filename="inner.pdf",
    )
    outer = EmailMessage()
    _envelope(outer, key="forward", subject="Forwarded message")
    outer.set_content("See the forwarded message.")
    outer.add_attachment(inner, disposition="inline")
    return outer.as_bytes()


def _no_subject_and_unparsable_date() -> bytes:
    return (
        b"From: sender@example.test\r\n"
        b"To: agent@example.test\r\n"
        b"Date: not a date\r\n"
        b"\r\n"
        b"No subject here.\r\n"
    )


CORPUS: tuple[tuple[str, bytes], ...] = (
    ("short plain", _short_plain()),
    ("plain with pdf", _plain_with_pdf()),
    ("quoted-printable alternative with zip", _quoted_printable_alternative_with_zip()),
    ("html only", _html_only()),
    ("base64 cjk", _base64_cjk()),
    ("attachment before text", _attachment_before_text()),
    ("inline image", _inline_image()),
    ("description says attachment", _says_attachment_but_is_not()),
    ("embedded message with attachment", _embedded_message_with_attachment()),
    ("no subject and unparsable date", _no_subject_and_unparsable_date()),
)


def mailbox_of(corpus: tuple[tuple[str, bytes], ...] = CORPUS) -> dict[int, bytes]:
    """UID (from 101, ascending) to raw message for each corpus message."""

    return {101 + index: raw for index, (_name, raw) in enumerate(corpus)}
