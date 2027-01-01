"""Independent tagged frames for the UTF-8 JSON in MessageLog rows."""

import zlib

# Allow four UTF-8 bytes for each character under the writer's 64 Mi limit.
_MAX_DECODED_BYTES = 256 * 1024 * 1024
_RAW = b"\x00"
_ZLIB = b"\x01"
# Rows of a Step that settled a WorkItem wait carried their own two tags. No
# writer uses them now, but the log keeps its bytes, so both stay readable.
_RETIRED_RAW = b"\x02"
_RETIRED_ZLIB = b"\x03"


def encode_payload_bytes(payload: str) -> bytes:
    raw = payload.encode("utf-8")
    if len(raw) > _MAX_DECODED_BYTES:
        raise ValueError("Message payload exceeds the decoded byte limit")
    if len(raw) > 16:
        compressed = zlib.compress(raw)
        if len(compressed) < len(raw):
            return _ZLIB + compressed
    return _RAW + raw


def decode_payload_bytes(frame: object) -> str:
    if not isinstance(frame, bytes) or not frame:
        raise ValueError("Message payload requires a tagged BLOB")
    tag = frame[:1]
    if tag in (_RAW, _RETIRED_RAW):
        if len(frame) - 1 > _MAX_DECODED_BYTES:
            raise ValueError("Message payload exceeds the decoded byte limit")
        return frame[1:].decode("utf-8")
    if tag not in (_ZLIB, _RETIRED_ZLIB):
        raise ValueError("Unknown Message payload codec")
    decoder = zlib.decompressobj()
    try:
        decoded = decoder.decompress(memoryview(frame)[1:], _MAX_DECODED_BYTES + 1)
    except zlib.error as error:
        raise ValueError("Invalid compressed Message payload") from error
    if len(decoded) > _MAX_DECODED_BYTES:
        raise ValueError("Message payload exceeds the decoded byte limit")
    if not decoder.eof or decoder.unused_data:
        raise ValueError("Incomplete or trailing data in compressed Message payload")
    return decoded.decode("utf-8")
