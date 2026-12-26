"""Reading an IMAP ``UID FETCH`` reply, and writing the UID sets that ask for one.

``imaplib`` hands a FETCH reply back as a list of ``(head, literal)`` tuples and
bare byte strings, with no boundary between one message's reply and the next and
no reader for BODYSTRUCTURE. This module is the only code that turns that list
into one record per message, attributed by the UID the reply itself carries --
never by its position, because a server may answer in any order, order the items
of a reply as it likes and interleave unsolicited FLAGS updates.

It is also the one reader of BODYSTRUCTURE: the parts of a message in the order
``email.message.Message.walk`` visits them, each with the section number that
fetches it, its transfer encoding and whether it is an attachment. A listing, a
watched arrival, a read and a download all name parts through it. It is pure: no socket, no
adapter state.
"""

import email
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.policy import default
from email.utils import collapse_rfc2231_value, decode_params

__all__ = [
    "FetchRecord",
    "FetchReplyError",
    "MessagePart",
    "decoded_part_bytes",
    "decoded_part_text",
    "fetch_records",
    "fetched_sections",
    "readable_text",
    "uid_sets",
]

_LITERAL_TAIL = re.compile(rb"\{(\d+)\}$")
_REPLY_HEAD = re.compile(rb"\d+ \(")
_UID_IN_TEXT = re.compile(rb"\bUID (\d+)")
_TOKEN = re.compile(
    rb"\s*(?:(?P<open>\()|(?P<close>\))"
    rb'|"(?P<quoted>(?:[^"\\]|\\.)*)"'
    rb"|\x00(?P<literal>\d+)\x00"
    rb'|(?P<atom>[^\s()"\x00\[]+(?:\[[^\]]*\])?[^\s()"\x00]*))'
)
_IDENTITY_ENCODINGS = frozenset({"", "7bit", "8bit", "binary"})

type _Value = str | bytes | None | list[_Value]


class FetchReplyError(RuntimeError):
    """A reply carried a message this module can attribute but cannot read."""

    def __init__(self, uid: str) -> None:
        super().__init__(f"unreadable FETCH reply for uid={uid}")
        self.uid = uid


@dataclass(frozen=True)
class MessagePart:
    """One part of a message as its BODYSTRUCTURE describes it.

    ``section`` is what ``BODY.PEEK[<section>]`` fetches; ``encoded_size`` is the
    size the server reports, before transfer decoding.
    """

    section: str
    content_type: str
    charset: str
    encoding: str
    encoded_size: int
    attachment: bool
    filename: str

    @property
    def is_container(self) -> bool:
        return self.content_type.startswith(("multipart/", "message/"))

    def decoded_size_floor(self) -> int:
        """The fewest bytes this part can decode to, read from its encoded size."""

        if self.is_container or self.encoding in _IDENTITY_ENCODINGS:
            return self.encoded_size
        if self.encoding == "base64":
            # A base64 line holds at most 76 characters and its CRLF.
            return max(0, self.encoded_size * 76 // 78 * 3 // 4 - 2)
        if self.encoding == "quoted-printable":
            return max(0, self.encoded_size // 3 - 1)
        return 0


@dataclass(frozen=True)
class FetchRecord:
    """Everything a FETCH asked the server about one UID, and the server said.

    A field is ``None`` when what the server said of it cannot be read.
    """

    uid: str
    flags: tuple[str, ...] | None
    header: bytes | None
    parts: tuple[MessagePart, ...] | None
    size: int | None = None
    """The whole message's ``RFC822.SIZE``; ``None`` when the FETCH did not ask."""

    @property
    def attachments(self) -> tuple[MessagePart, ...]:
        """The attachment parts, in the order their zero-based index names them."""

        return tuple(part for part in self.parts or () if part.attachment)

    @property
    def has_attachments(self) -> bool | None:
        return None if self.parts is None else bool(self.attachments)

    @property
    def unread(self) -> bool | None:
        return None if self.flags is None else "\\Seen" not in self.flags

    def body_parts(self) -> tuple[MessagePart | None, MessagePart | None]:
        """The first readable text and HTML part, neither an attachment."""

        text: MessagePart | None = None
        html: MessagePart | None = None
        for part in self.parts or ():
            if part.attachment:
                continue
            if part.content_type == "text/plain" and text is None:
                text = part
            elif part.content_type == "text/html" and html is None:
                html = part
        return text, html


@dataclass(frozen=True)
class _Reply:
    """What one reply said about a UID; a field is ``None`` until some reply says it."""

    uid: str
    flags: tuple[str, ...] | None = None
    header: bytes | None = None
    parts: tuple[MessagePart, ...] | None = None
    size: int | None = None

    def over(self, earlier: "_Reply") -> "_Reply":
        """This reply's own facts, and the earlier reply's where this has none."""

        return _Reply(
            uid=self.uid,
            flags=earlier.flags if self.flags is None else self.flags,
            header=earlier.header if self.header is None else self.header,
            parts=earlier.parts if self.parts is None else self.parts,
            size=earlier.size if self.size is None else self.size,
        )


def fetch_records(data: Sequence[object]) -> dict[str, FetchRecord]:
    """The UIDs the replies answered, each with what the server said of it.

    A later FLAGS for a UID replaces an earlier one. A UID the server mentioned
    without giving flags and header fields -- an unsolicited update -- is not
    answered and has no record. One whose reply cannot be read keeps no other
    from being read: its record holds nothing but the UID.
    """

    replies: dict[str, _Reply] = {}
    unreadable: set[str] = set()
    for text, literals in _replies(data):
        try:
            read = _read_reply(text, literals)
        except FetchReplyError as error:
            unreadable.add(error.uid)
            continue
        if read is None:
            continue
        uid, pairs = read
        reply = _reply(uid, pairs)
        earlier = replies.get(uid)
        replies[uid] = reply if earlier is None else reply.over(earlier)
    return {
        uid: FetchRecord(uid=uid, flags=None, header=None, parts=None)
        for uid in unreadable
    } | {
        uid: FetchRecord(
            uid=uid,
            flags=reply.flags,
            header=reply.header,
            parts=reply.parts,
            size=reply.size,
        )
        for uid, reply in replies.items()
        if reply.flags is not None and reply.header is not None
    }


def fetched_sections(data: Sequence[object], uid: str) -> dict[str, bytes]:
    """The ``BODY[<section>]`` octets the replies carried for one UID."""

    sections: dict[str, bytes] = {}
    for replied, pairs in _attributed(data):
        if replied != uid:
            continue
        for key, value in pairs.items():
            if key.startswith("BODY[") and key.endswith("]"):
                sections[key[5:-1]] = _octets(value)
    return sections


def decoded_part_bytes(part: MessagePart, payload: bytes) -> bytes:
    """A part's octets with its transfer encoding undone; containers stay as sent."""

    if part.is_container or part.encoding in _IDENTITY_ENCODINGS:
        return payload
    decoded = _standalone(part, payload).get_payload(decode=True)
    return decoded if isinstance(decoded, bytes) else b""


def decoded_part_text(part: MessagePart, payload: bytes) -> str:
    """A text part's content, decoded the way the whole parsed message decodes it."""

    message = _standalone(part, payload)
    content = message.get_content() if isinstance(message, EmailMessage) else ""
    return content if isinstance(content, str) else ""


def _standalone(part: MessagePart, payload: bytes) -> Message:
    """The part as its own message: the headers its structure names, then its octets."""

    charset = f'; charset="{part.charset}"' if part.charset else ""
    head = (
        f"Content-Type: {part.content_type}{charset}\r\n"
        f"Content-Transfer-Encoding: {part.encoding or '7bit'}\r\n\r\n"
    ).encode("ascii", errors="replace")
    return email.message_from_bytes(head + payload, policy=default)


def uid_sets(uids: Iterable[int], *, max_length: int) -> list[str]:
    """Write UIDs as ascending sets of ranges, none longer than ``max_length``.

    Consecutive UIDs share one ``low:high`` range; a set is filled until the
    next range would not fit, so a page costs one command per set and never one
    per message.
    """

    ranges: list[str] = []
    start: int | None = None
    end = 0
    for uid in sorted(set(uids)):
        if start is not None and uid == end + 1:
            end = uid
            continue
        if start is not None:
            ranges.append(_range(start, end))
        start = end = uid
    if start is not None:
        ranges.append(_range(start, end))
    sets: list[str] = []
    current = ""
    for token in ranges:
        if len(token) > max_length:
            raise ValueError(f"uid range {token!r} exceeds max_length={max_length}")
        joined = token if not current else f"{current},{token}"
        if len(joined) <= max_length:
            current = joined
            continue
        sets.append(current)
        current = token
    if current:
        sets.append(current)
    return sets


def _range(start: int, end: int) -> str:
    return str(start) if end == start else f"{start}:{end}"


def _replies(data: Sequence[object]) -> list[tuple[bytes, list[bytes]]]:
    """Reassemble imaplib's pieces into one ``(text, literals)`` per reply.

    A literal is replaced in the text by a placeholder naming its index, so the
    reader never has to tell literal bytes from protocol text. A new reply starts
    where a piece begins ``<n> (``: what follows a literal always starts with a
    space or a closing parenthesis.
    """

    replies: list[tuple[bytes, list[bytes]]] = []
    text = b""
    literals: list[bytes] = []
    for item in data:
        literal: bytes | None = None
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            piece = item[0]
            literal = item[1]
        elif isinstance(item, bytes):
            piece = item
        else:
            continue
        if not isinstance(piece, bytes):
            continue
        if _REPLY_HEAD.match(piece):
            if text:
                replies.append((text, literals))
            text, literals = b"", []
        if literal is not None:
            placeholder = b"\x00%d\x00" % len(literals)
            piece = _LITERAL_TAIL.sub(placeholder, piece)
            literals.append(literal)
        text += piece
    if text:
        replies.append((text, literals))
    return replies


def _attributed(data: Sequence[object]) -> list[tuple[str, dict[str, _Value]]]:
    """Each reply that names its UID, as that UID and the items the reply carried."""

    attributed: list[tuple[str, dict[str, _Value]]] = []
    for text, literals in _replies(data):
        read = _read_reply(text, literals)
        if read is not None:
            attributed.append(read)
    return attributed


def _read_reply(
    text: bytes, literals: list[bytes]
) -> tuple[str, dict[str, _Value]] | None:
    """One reply's items, or ``None`` when no UID says which message it is."""

    named = _UID_IN_TEXT.search(text)
    try:
        items = _sexp(text.split(b" ", 1)[1], literals)
    except (IndexError, ValueError) as error:
        if named is None:
            return None
        raise FetchReplyError(str(int(named.group(1)))) from error
    if not isinstance(items, list) or len(items) % 2:
        return None
    pairs = {
        _item_key(key): value
        for key, value in zip(items[0::2], items[1::2], strict=True)
        if isinstance(key, str)
    }
    uid = pairs.get("UID")
    if not isinstance(uid, str) or not uid.isdigit():
        return None
    return str(int(uid)), pairs


def _item_key(key: str) -> str:
    """An item name in upper case, a section's ``PEEK`` and partial range dropped."""

    upper = key.upper().replace("BODY.PEEK[", "BODY[")
    return re.sub(r"\]<\d+>$", "]", upper)


def _reply(uid: str, pairs: dict[str, _Value]) -> _Reply:
    flags = pairs.get("FLAGS")
    header_key = next((key for key in pairs if key.startswith("BODY[HEADER")), None)
    structure = pairs.get("BODYSTRUCTURE")
    size = pairs.get("RFC822.SIZE")
    try:
        parts = None if structure is None else _message_parts(structure)
    except (ValueError, RecursionError):
        # A sender chooses the parts of a mail and how deep they are nested.
        parts = None
    return _Reply(
        uid=uid,
        flags=(
            tuple(flag for flag in flags if isinstance(flag, str))
            if isinstance(flags, list)
            else None
        ),
        header=None if header_key is None else _octets(pairs[header_key]),
        parts=parts,
        size=int(size) if isinstance(size, str) and size.isdigit() else None,
    )


def _octets(value: _Value) -> bytes:
    """A section as bytes; ``NIL`` is a section with nothing in it."""

    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    return b""


def _sexp(text: bytes, literals: list[bytes]) -> _Value:
    """Read one parenthesised list; ``NIL`` is ``None``, a literal is ``bytes``."""

    stack: list[list[_Value]] = []
    position = 0
    result: _Value = None
    done = False
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None or match.end() == position:
            if text[position:].strip():
                raise ValueError("unreadable token")
            break
        position = match.end()
        if done:
            raise ValueError("data after the end of the reply")
        value: _Value
        if match.group("open") is not None:
            stack.append([])
            continue
        if match.group("close") is not None:
            if not stack:
                raise ValueError("unbalanced parenthesis")
            value = stack.pop()
        elif match.group("quoted") is not None:
            value = re.sub(rb"\\(.)", rb"\1", match.group("quoted")).decode(
                "utf-8", errors="replace"
            )
        elif match.group("literal") is not None:
            value = literals[int(match.group("literal"))]
        else:
            atom = match.group("atom").decode("utf-8", errors="replace")
            value = None if atom.upper() == "NIL" else atom
        if not stack:
            result = value
            done = True
            continue
        stack[-1].append(value)
    if stack:
        raise ValueError("unbalanced parenthesis")
    return result


def _message_parts(structure: _Value) -> tuple[MessagePart, ...]:
    """Every part of a message, nested ones included, in ``walk()`` order.

    A single-part message's body is section ``1``; a multipart's children are
    numbered from 1 under their parent's section; an embedded message's body
    continues its own section.
    """

    parts: list[MessagePart] = []
    if _is_multipart(structure):
        _walk(structure, "", parts)
    else:
        _walk(structure, "1", parts)
    return tuple(parts)


def _is_multipart(part: _Value) -> bool:
    if not isinstance(part, list) or not part:
        raise ValueError("a body structure is a non-empty list")
    return isinstance(part[0], list)


def _walk(part: _Value, section: str, out: list[MessagePart]) -> None:
    if not isinstance(part, list) or not part:
        raise ValueError("a body structure is a non-empty list")
    if _is_multipart(part):
        count = _leading_lists(part)
        disposition = _slot(part, count + 2, required=False)
        out.append(
            MessagePart(
                section=section or "TEXT",
                content_type=f"multipart/{_text(_slot(part, count, required=False)).lower()}",
                charset="",
                encoding="",
                encoded_size=0,
                attachment=_is_attachment(disposition),
                filename=_filename(disposition, None),
            )
        )
        prefix = f"{section}." if section else ""
        for index, child in enumerate(part[:count], start=1):
            _walk(child, f"{prefix}{index}", out)
        return
    kind = _text(part[0]).lower()
    subtype = _text(_slot(part, 1, required=True)).lower()
    params = _slot(part, 2, required=True)
    embedded = kind == "message" and subtype == "rfc822"
    disposition = _slot(
        part, 11 if embedded else 9 if kind == "text" else 8, required=True
    )
    out.append(
        MessagePart(
            section=section,
            content_type=f"{kind}/{subtype}",
            charset=_param(params, "charset"),
            encoding=_text(_slot(part, 5, required=True)).lower(),
            encoded_size=_size(_slot(part, 6, required=True)),
            attachment=_is_attachment(disposition),
            filename=_filename(disposition, params),
        )
    )
    if embedded:
        inner = _slot(part, 8, required=True)
        _walk(inner, section if _is_multipart(inner) else f"{section}.1", out)


def _leading_lists(part: list[_Value]) -> int:
    count = 0
    while count < len(part) and isinstance(part[count], list):
        count += 1
    return count


def _slot(part: list[_Value], index: int, *, required: bool) -> _Value:
    if index < len(part):
        return part[index]
    if required:
        raise ValueError("body structure has no extension data")
    return None


def _is_attachment(disposition: _Value) -> bool:
    return (
        isinstance(disposition, list)
        and bool(disposition)
        and _text(disposition[0]).lower() == "attachment"
    )


def _pairs(params: _Value) -> list[tuple[str, str]]:
    if not isinstance(params, list):
        return []
    return [
        (_text(key).lower(), _text(value))
        for key, value in zip(params[0::2], params[1::2], strict=False)
    ]


def _param(params: _Value, name: str) -> str:
    for key, value in _pairs(params):
        if key == name:
            return value
    return ""


def _filename(disposition: _Value, params: _Value) -> str:
    """The part's filename as ``Message.get_filename`` reads it from its headers."""

    named = (
        _decoded_param(disposition[1], "filename")
        if isinstance(disposition, list) and len(disposition) > 1
        else ""
    )
    return readable_text(named or _decoded_param(params, "name"))


def _decoded_param(params: _Value, name: str) -> str:
    pairs = _pairs(params)
    if not any(key == name or key.startswith(f"{name}*") for key, _ in pairs):
        return ""
    # decode_params joins RFC 2231 continuations and charsets the way a parsed
    # header does; its first pair is the header's own value and is ignored.
    for key, value in decode_params([("", ""), *pairs])[1:]:
        if key != name:
            continue
        text = collapse_rfc2231_value(value).strip().strip('"')
        if "=?" in text:
            try:
                return str(make_header(decode_header(text)))
            except (LookupError, ValueError, HeaderParseError):
                return text
        return text
    return ""


def readable_text(text: str) -> str:
    """The text without lone surrogates, which no store and no JSON takes."""

    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _size(value: _Value) -> int:
    text = _text(value)
    if not text.isdigit():
        raise ValueError("a body part size is a number")
    return int(text)


def _text(value: _Value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return ""
