"""Independent tagged frames for the UTF-8 JSON in MessageLog rows."""

import zlib

# Allow four UTF-8 bytes for each character under the writer's 64 Mi limit.
_MAX_DECODED_BYTES = 256 * 1024 * 1024
_RAW = b"\x00"
_ZLIB = b"\x01"
_RAW_ADMISSION_WAIT = b"\x02"
_ZLIB_ADMISSION_WAIT = b"\x03"
ADMISSION_WAIT_FRAME_TAGS = (_RAW_ADMISSION_WAIT, _ZLIB_ADMISSION_WAIT)


def encode_payload_bytes(payload: str, *, admission_waits: bool = False) -> bytes:
    raw = payload.encode("utf-8")
    if len(raw) > _MAX_DECODED_BYTES:
        raise ValueError("Message payload exceeds the decoded byte limit")
    if len(raw) > 16:
        compressed = zlib.compress(raw)
        if len(compressed) < len(raw):
            return (_ZLIB_ADMISSION_WAIT if admission_waits else _ZLIB) + compressed
    return (_RAW_ADMISSION_WAIT if admission_waits else _RAW) + raw


def decode_payload_bytes(frame: object) -> str:
    if not isinstance(frame, bytes) or not frame:
        raise ValueError("Message payload requires a tagged BLOB")
    tag = frame[:1]
    if tag in (_RAW, _RAW_ADMISSION_WAIT):
        if len(frame) - 1 > _MAX_DECODED_BYTES:
            raise ValueError("Message payload exceeds the decoded byte limit")
        return frame[1:].decode("utf-8")
    if tag not in (_ZLIB, _ZLIB_ADMISSION_WAIT):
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
