"""Reading an IMAP FETCH reply, and writing the UID sets that ask for one.

The parser is pure, so its contract is stated over the shapes ``imaplib`` hands
back -- ``(head, literal)`` tuples and bare byte strings -- without a server. What
a reply says of a message is attributed by the UID the reply carries, in whatever
order the replies and the items inside them arrive.

Scenarios:
- PARSE-001: the attribution, update and literal tests
- REFUSAL-001: ``test_a_body_structure_that_cannot_be_read_raises_naming_the_uid``
- CHUNK-001: the ``uid_sets`` properties
- ROW-001: ``test_the_structure_reader_agrees_with_the_message_over_the_corpus``
"""

from __future__ import annotations

import email
import re
from dataclasses import dataclass
from email.policy import default

import pytest
from helpers.email_corpus import CORPUS
from helpers.scripted_mail_servers import bodystructure_of
from hypothesis import given
from hypothesis import strategies as st
from perdura.plugins.builtin.email.imap_fetch import (
    FetchRecord,
    fetch_records,
    uid_sets,
)

_PLAIN = b'("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL "7BIT" 12 1 NIL NIL NIL NIL)'
_ATTACHED = (
    b'(("TEXT" "PLAIN" NIL NIL NIL "7BIT" 12 1 NIL NIL NIL NIL)'
    b'("APPLICATION" "PDF" NIL NIL NIL "BASE64" 99 NIL '
    b'("ATTACHMENT" ("FILENAME" "a.pdf")) NIL NIL) "MIXED" NIL NIL NIL NIL)'
)
_SECTION = b"BODY[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)]"


def _as_imaplib(wire: bytes) -> list[object]:
    """Split one reply the way imaplib does: a piece ends at each literal it reads."""

    text = wire.rstrip(b"\r\n")
    pieces: list[object] = []
    start = 0
    while True:
        marker = re.compile(rb"\{(\d+)\}\r\n").search(text, start)
        if marker is None:
            break
        size = int(marker.group(1))
        pieces.append((text[start : marker.end() - 2], text[marker.end() :][:size]))
        start = marker.end() + size
    pieces.append(text[start:])
    return pieces


@dataclass(frozen=True)
class _Message:
    uid: int
    flags: tuple[str, ...]
    header: bytes
    attached: bool

    def items(self) -> list[bytes]:
        return [
            b"UID %d" % self.uid,
            b"FLAGS (%s)" % " ".join(self.flags).encode(),
            b"BODYSTRUCTURE " + (_ATTACHED if self.attached else _PLAIN),
            _SECTION + b" {%d}\r\n%s" % (len(self.header), self.header),
        ]

    def record(self) -> tuple[str, tuple[str, ...], bytes, bool]:
        return (
            str(self.uid),
            self.flags,
            self.header,
            self.attached,
        )


def _seen(
    records: dict[str, FetchRecord],
) -> dict[str, tuple[str, tuple[str, ...], bytes, bool]]:
    """What a listing row reads from each record."""

    return {
        uid: (record.uid, record.flags, record.header, record.has_attachments)
        for uid, record in records.items()
    }


def _reply(sequence: int, items: list[bytes]) -> list[object]:
    return _as_imaplib(b"%d (%s)" % (sequence, b" ".join(items)))


messages = st.lists(
    st.builds(
        _Message,
        uid=st.integers(min_value=1, max_value=10**9),
        flags=st.sampled_from([(), ("\\Seen",), ("\\Seen", "\\Flagged")]),
        header=st.binary(max_size=80),
        attached=st.booleans(),
    ),
    min_size=1,
    max_size=12,
    unique_by=lambda message: message.uid,
)


@given(data=st.data(), listed=messages, updates=st.booleans())
def test_a_reply_is_attributed_by_the_uid_it_carries(
    data: st.DataObject, listed: list[_Message], updates: bool
) -> None:
    """Order of replies, order of items and unsolicited updates change nothing."""

    pieces: list[object] = []
    for sequence, message in enumerate(data.draw(st.permutations(listed)), start=1):
        if updates:
            # A FLAGS update that names no UID cannot be attributed to a message.
            pieces.extend(_reply(sequence, [b"FLAGS (\\Seen)"]))
        pieces.extend(
            _reply(sequence, list(data.draw(st.permutations(message.items()))))
        )
        if updates:
            # One that repeats the UID restates what the reply already said.
            pieces.extend(_reply(sequence, message.items()[:2]))

    assert _seen(fetch_records(pieces)) == {
        str(message.uid): message.record() for message in listed
    }


def test_a_later_flags_for_a_uid_replaces_an_earlier_one() -> None:
    message = _Message(
        uid=7, flags=(), header=b"From: a@example.test\r\n\r\n", attached=False
    )
    pieces = [
        *_reply(1, message.items()),
        *_reply(1, [b"UID 7", b"FLAGS (\\Seen)"]),
    ]

    assert fetch_records(pieces)["7"].flags == ("\\Seen",)


def test_a_reply_with_no_uid_and_a_uid_with_no_answer_have_no_record() -> None:
    answered = _Message(uid=5, flags=(), header=b"H: 1\r\n\r\n", attached=False)
    pieces = [
        *_reply(1, [b"FLAGS (\\Seen)"]),
        *_reply(2, [b"UID 9", b"FLAGS (\\Seen)"]),
        *_reply(3, answered.items()),
        None,
    ]

    assert _seen(fetch_records(pieces)) == {"5": answered.record()}


def test_an_empty_answer_has_no_record() -> None:
    assert fetch_records([None]) == {}


def _wire_with_structure(structure: bytes) -> bytes:
    header = b"Subject: x\r\n\r\n"
    return (
        b"3 (UID 3 FLAGS () BODYSTRUCTURE "
        + structure
        + b" "
        + _SECTION
        + b" {%d}\r\n%s)" % (len(header), header)
    )


def test_a_literal_filename_that_looks_like_protocol_text_hides_no_token() -> None:
    """The literal ``x ") y`` splits imaplib's reply and must stay one string."""

    structure = (
        b'(("TEXT" "PLAIN" NIL NIL NIL "7BIT" 1 1 NIL NIL NIL NIL)'
        b'("APPLICATION" "PDF" ("NAME" {6}\r\nx ") y) NIL NIL "BASE64" 9 NIL '
        b'("ATTACHMENT" ("FILENAME" {6}\r\nx ") y)) NIL NIL) "MIXED" NIL NIL NIL NIL)'
    )

    record = fetch_records(_as_imaplib(_wire_with_structure(structure)))["3"]

    assert record.header == b"Subject: x\r\n\r\n"
    assert record.has_attachments is True


def test_a_description_that_says_attachment_is_not_a_disposition() -> None:
    structure = (
        b'("TEXT" "PLAIN" NIL NIL {10}\r\nATTACHMENT "7BIT" 1 1 NIL NIL NIL NIL)'
    )

    record = fetch_records(_as_imaplib(_wire_with_structure(structure)))["3"]

    assert record.has_attachments is False


_DEEP = b"(" * 3000 + _PLAIN + b' "MIXED" NIL NIL NIL)' * 3000


@pytest.mark.parametrize("structure", [b'("TEXT" "PLAIN")', _DEEP], ids=["cut", "deep"])
def test_a_body_structure_that_cannot_be_read_leaves_the_header_and_the_others(
    structure: bytes,
) -> None:
    good = _Message(uid=5, flags=(), header=b"H: 1\r\n\r\n", attached=False)
    records = fetch_records(
        [*_as_imaplib(_wire_with_structure(structure)), *_reply(4, good.items())]
    )

    assert _seen({"5": records["5"]}) == {"5": good.record()}
    assert (records["3"].header, records["3"].parts) == (b"Subject: x\r\n\r\n", None)
    assert records["3"].has_attachments is None


def test_a_reply_that_cannot_be_read_leaves_the_others() -> None:
    good = _Message(uid=5, flags=(), header=b"H: 1\r\n\r\n", attached=False)
    records = fetch_records([b"3 (UID 3 FLAGS (", *_reply(4, good.items())])

    assert _seen({"5": records["5"]}) == {"5": good.record()}
    assert records["3"] == FetchRecord(uid="3", flags=None, header=None, parts=None)


@pytest.mark.parametrize("name", [b"=?utf-8?b?a?=", b"=?utf-7?q?+2AA-?="])
def test_a_filename_no_store_would_take_is_still_text(name: bytes) -> None:
    structure = (
        b'("TEXT" "PLAIN" ("NAME" "' + name + b'") NIL NIL "7BIT" 1 1 NIL '
        b'("ATTACHMENT" NIL) NIL NIL)'
    )
    record = fetch_records(_as_imaplib(_wire_with_structure(structure)))["3"]

    (attachment,) = record.attachments
    assert attachment.filename.encode()


@pytest.mark.parametrize("literals", (False, True), ids=("quoted", "literal"))
@pytest.mark.parametrize(("name", "raw"), CORPUS, ids=[name for name, _ in CORPUS])
def test_the_structure_reader_agrees_with_the_message_over_the_corpus(
    name: str, raw: bytes, literals: bool
) -> None:
    """One attachment rule, two readers: they cannot drift over the same messages."""

    del name
    header = b"Subject: s\r\n\r\n"
    wire = (
        b"1 (UID 1 FLAGS () BODYSTRUCTURE "
        + bodystructure_of(raw, literals=literals)
        + b" "
        + _SECTION
        + b" {%d}\r\n%s)" % (len(header), header)
    )

    record = fetch_records(_as_imaplib(wire))["1"]

    parsed = email.message_from_bytes(raw, policy=default)
    walked = [
        (str(part.get_filename() or ""), part.get_content_type())
        for part in parsed.walk()
        if part.get_content_disposition() == "attachment"
    ]
    assert [(part.filename, part.content_type) for part in record.attachments] == walked
    assert record.has_attachments is bool(walked)


_LIMIT = 200


@given(
    uids=st.sets(st.integers(min_value=1, max_value=10**7), max_size=400),
)
def test_uid_sets_name_exactly_the_uids_in_bounded_ascending_sets(
    uids: set[int],
) -> None:
    sets = uid_sets(uids, max_length=_LIMIT)

    named: list[int] = []
    for uid_set in sets:
        assert len(uid_set) <= _LIMIT
        for token in uid_set.split(","):
            low, _, high = token.partition(":")
            named.extend(range(int(low), int(high or low) + 1))
    assert named == sorted(uids)


@given(first=st.integers(min_value=1, max_value=10**6), count=st.integers(1, 5000))
def test_consecutive_uids_share_one_range(first: int, count: int) -> None:
    assert uid_sets(range(first, first + count), max_length=_LIMIT) == [
        str(first) if count == 1 else f"{first}:{first + count - 1}"
    ]
