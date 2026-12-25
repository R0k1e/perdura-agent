"""One ``web.request``: its arguments, the exchange, and the response snapshot.

The Tool, the Handle and the driver live in ``driver.py``. This module owns
what happens between them: the argument forms ``requests`` takes, the secret
references the Host substitutes when it sends, the streamed response body
that is either held in the value or written to the Task's download
directory, and the mask over everything the origin can send back.
"""

import asyncio
import base64
import binascii
import json
import re
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

import httpx
from perdura.abi.execution.network import NetworkEgressPort
from perdura.abi.execution.web_transfer_admission import WebTransferOperationPort
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionRequiredError,
    PermissionUnavailableError,
)
from perdura.abi.plugin.security import (
    SecretInjectionError,
    SecretMask,
    contains_secret_reference,
    secret_mask,
)
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.temporal import admit_duration_seconds
from perdura.abi.tool.results import KernelError
from perdura.plugins.network_httpx import EgressAsyncTransport
from perdura.plugins.tool.download_files import (
    DownloadDirectory,
    DownloadFile,
    DownloadStage,
)

INLINE_BODY_BYTES = 1024 * 1024
"""The largest text or JSON body a snapshot holds; a larger one is a file."""

MARKDOWN_INPUT_BYTES = 8 * 1024 * 1024
"""The largest HTML body whose main content is extracted; a larger one is not cut, it is not extracted."""

DEFAULT_WEB_REQUEST_TIMEOUT_S = 30.0
DIGEST_AUTH = "digest"
DATA_BASE64_KEY = "data_base64"
FILE_CONTENT_BASE64_KEY = "content_base64"

_BINARY_UNIT = 1024
_QueryPair = tuple[str, str | int | float | None]
_PDF_MAGIC = b"%PDF"
_JSON_MEDIA_TYPES = frozenset({"application/json"})
_TEXTUAL_MEDIA_TYPES = frozenset(
    {"application/json", "application/xml", "application/xhtml+xml"}
)
_UTF_8 = "utf-8"
_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})


@runtime_checkable
class PageMarkdownExtraction(Protocol):
    def page_markdown(
        self, html: str, *, url: str
    ) -> tuple[str, str | None] | None: ...


PAGE_MARKDOWN = PluginImplementationReference(
    plugin=plugin_name("tool-web"),
    module="perdura.plugins.builtin.web.page_markdown",
    interface=PageMarkdownExtraction,
)


def stated_byte_size(size: int) -> str:
    """A byte count as the Agent reads it: ``1 MiB``, ``512 KiB``, ``300 bytes``."""

    for unit, label in ((_BINARY_UNIT**2, "MiB"), (_BINARY_UNIT, "KiB")):
        if size >= unit and size % unit == 0:
            return f"{size // unit} {label}"
    return f"{size} bytes"


INLINE_BODY_LIMIT_TEXT = stated_byte_size(INLINE_BODY_BYTES)


class WebResponseKind(StrEnum):
    """Body classification of one HTTP snapshot."""

    JSON = "json"
    TEXT = "text"
    BINARY = "binary"


class WebBodyPlace(StrEnum):
    """Where the body of one HTTP snapshot is."""

    INLINE = "inline"
    FILE = "file"
    NOT_KEPT = "not_kept"


class WebRequestFailed(KernelError):
    """The exchange produced no response; the text is already masked."""


@dataclass(frozen=True)
class WebTimeout:
    """The one deadline of a request and the two phase bounds inside it."""

    total_seconds: float
    connect_seconds: float
    read_seconds: float

    def stated(self) -> str:
        return (
            f"{self.total_seconds:g} seconds in all, {self.connect_seconds:g} to "
            f"connect and {self.read_seconds:g} to wait for data"
        )

    def client_timeout(self, remaining_seconds: float) -> httpx.Timeout:
        connect = min(self.connect_seconds, remaining_seconds)
        read = min(self.read_seconds, remaining_seconds)
        return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


@dataclass(frozen=True)
class PreparedWebRequest:
    """One request as the Agent wrote it: validated, references unresolved."""

    method: str
    url: str
    timeout: WebTimeout
    allow_redirects: bool
    markdown: bool
    arguments: JsonObject = field(repr=False)


@dataclass(frozen=True)
class WebFilePart:
    field_name: str
    filename: str | None
    content: str | bytes = field(repr=False)
    content_type: str | None
    headers: dict[str, str] | None = field(repr=False)


@dataclass(frozen=True)
class SendableWebRequest:
    """One request with every reference resolved. It holds plaintext."""

    method: str
    url: str = field(repr=False)
    display_url: str
    timeout: WebTimeout
    allow_redirects: bool
    markdown: bool
    headers: dict[str, str] = field(repr=False)
    json_body: JsonValue = field(repr=False)
    has_json_body: bool
    form: dict[str, list[str]] | None = field(repr=False)
    content: str | bytes | None = field(repr=False)
    cookies: dict[str, str] | None = field(repr=False)
    files: tuple[WebFilePart, ...] = field(repr=False)
    basic_auth: tuple[str, str] | None = field(repr=False)
    digest_auth: tuple[str, str] | None = field(repr=False)
    mask: SecretMask = field(repr=False)


def admit_web_timeout(value: object) -> WebTimeout:
    """A number is the whole deadline; a pair bounds connect and read, and sums."""

    if value is None:
        raise ValueError(
            "web.request: timeout must be seconds or (connect, read); "
            "a request is never unbounded"
        )
    if isinstance(value, list | tuple):
        if len(value) != 2:
            raise ValueError(
                "web.request: a timeout pair is (connect, read); "
                f"got {len(value)} values"
            )
        connect = admit_duration_seconds(value[0], parameter="timeout connect")
        read = admit_duration_seconds(value[1], parameter="timeout read")
        return WebTimeout(
            total_seconds=connect + read,
            connect_seconds=connect,
            read_seconds=read,
        )
    total = admit_duration_seconds(value, parameter="timeout")
    return WebTimeout(total_seconds=total, connect_seconds=total, read_seconds=total)


def prepare_web_request(arguments: Mapping[str, JsonValue]) -> PreparedWebRequest:
    """Validate the positions a reference may not write and the plain shapes."""

    method = str(arguments.get("method") or "GET")
    if contains_secret_reference(method):
        raise SecretInjectionError(
            "SecretInjectionError: a secret reference cannot be the method of "
            "web.request."
        )
    url = str(arguments.get("url") or "").strip()
    validate_request_url(url, tool="web.request")
    allow_redirects = arguments.get("allow_redirects", True)
    if not isinstance(allow_redirects, bool):
        raise ValueError("web.request: allow_redirects must be a bool")
    markdown = arguments.get("markdown", False)
    if not isinstance(markdown, bool):
        raise ValueError("web.request: markdown must be a bool")
    carried: JsonObject = {
        key: value
        for key, value in arguments.items()
        if key
        in {
            "headers",
            "params",
            "json",
            "data",
            DATA_BASE64_KEY,
            "cookies",
            "files",
            "auth",
        }
        and value is not None
    }
    return PreparedWebRequest(
        method=method.upper(),
        url=url,
        timeout=admit_web_timeout(
            arguments.get("timeout", DEFAULT_WEB_REQUEST_TIMEOUT_S)
        ),
        allow_redirects=allow_redirects,
        markdown=markdown,
        arguments=carried,
    )


def validate_request_url(url: str, *, tool: str) -> None:
    """An http(s) URL whose scheme, host and port no reference writes."""

    if not url.startswith(("http://", "https://")):
        raise ValueError(f"{tool}: url must start with http(s), got {url!r}")
    parts = urllib.parse.urlsplit(url)
    _userinfo, _at, host_and_port = parts.netloc.rpartition("@")
    if contains_secret_reference(parts.scheme) or contains_secret_reference(
        host_and_port
    ):
        raise SecretInjectionError(
            "SecretInjectionError: a secret reference cannot be the scheme, "
            f"host or port of a {tool} url; the destination is what the "
            "Network permission judges and what the record shows."
        )


def userinfo_basic_credential(original_url: str, filled_url: str) -> tuple[str, ...]:
    """The Basic credential a URL's userinfo becomes when it carried a reference."""

    original = urllib.parse.urlsplit(original_url).netloc.rpartition("@")[0]
    if not original or not contains_secret_reference(original):
        return ()
    filled = urllib.parse.urlsplit(filled_url).netloc.rpartition("@")[0]
    if not filled:
        return ()
    user, _colon, password = filled.partition(":")
    return (
        _basic_credential(urllib.parse.unquote(user), urllib.parse.unquote(password)),
    )


def settle_web_request(
    prepared: PreparedWebRequest,
    *,
    filled: PreparedWebRequest | None,
    credentials: tuple[str, ...],
) -> SendableWebRequest:
    """Settle each argument into what is sent.

    ``prepared`` is the call as recorded, with its references; it names what the
    record and the Agent see. ``filled`` is the same call after the boundary
    filled its declared secrets, or None when it carried none. ``credentials``
    are the values the boundary filled, which the mask covers with the forms
    derived from them here.
    """

    source = prepared if filled is None else filled
    arguments = source.arguments
    basic_auth, digest_auth = _request_auth(arguments.get("auth"))
    derived = list(userinfo_basic_credential(prepared.url, source.url))
    if (
        basic_auth is not None
        and credentials
        and contains_secret_reference(prepared.arguments.get("auth"))
    ):
        derived.append(_basic_credential(*basic_auth))
    form, content = _request_body(arguments.get("data"), arguments.get(DATA_BASE64_KEY))
    has_data = bool(form) or bool(content)
    json_body = arguments.get("json")
    return SendableWebRequest(
        method=prepared.method,
        url=_with_params(source.url, _request_params(arguments.get("params"))),
        display_url=prepared.url,
        timeout=prepared.timeout,
        allow_redirects=prepared.allow_redirects,
        markdown=prepared.markdown,
        headers=_string_mapping(arguments.get("headers"), name="headers") or {},
        json_body=json_body,
        has_json_body="json" in arguments and not has_data,
        form=form,
        content=content,
        cookies=_string_mapping(arguments.get("cookies"), name="cookies"),
        files=_request_files(arguments.get("files")),
        basic_auth=basic_auth,
        digest_auth=digest_auth,
        mask=secret_mask(credentials, derived=derived),
    )


def _with_params(url: str, params: list[_QueryPair] | str | None) -> str:
    """Add ``params`` to the query the URL already has, as ``requests`` does."""

    if params is None:
        return url
    added = params if isinstance(params, str) else urllib.parse.urlencode(params)
    if not added:
        return url
    parts = urllib.parse.urlsplit(url)
    query = f"{parts.query}&{added}" if parts.query else added
    return urllib.parse.urlunsplit(parts._replace(query=query))


def _basic_credential(user: str, password: str) -> str:
    return base64.b64encode(f"{user}:{password}".encode()).decode()


def _scalar_text(value: JsonValue, *, name: str, key: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str | int | float):
        return str(value)
    raise ValueError(
        f"web.request: {name} values must be str, int, float or bool; "
        f"key={key!r}, got {type(value).__name__}"
    )


def _pairs(value: JsonValue, *, name: str) -> list[_QueryPair]:
    """A dict or a pair list as ordered pairs; a list value repeats its key."""

    if isinstance(value, dict):
        entries: list[tuple[str, JsonValue]] = list(value.items())
    elif isinstance(value, list):
        entries = []
        for entry in value:
            if not isinstance(entry, list) or len(entry) != 2:
                raise ValueError(
                    f"web.request: {name} as a list must hold (key, value) pairs"
                )
            entries.append((str(entry[0]), entry[1]))
    else:
        raise ValueError(
            f"web.request: {name} must be a dict, a list of pairs or a str; "
            f"got {type(value).__name__}"
        )
    pairs: list[_QueryPair] = []
    for key, item in entries:
        if item is None:
            continue
        if isinstance(item, list):
            pairs.extend(
                (key, _scalar_text(element, name=name, key=key))
                for element in item
                if element is not None
            )
            continue
        pairs.append((key, _scalar_text(item, name=name, key=key)))
    return pairs


def _request_params(value: JsonValue) -> list[_QueryPair] | str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return _pairs(value, name="params")


def _decoded(encoded: JsonValue, *, name: str) -> bytes:
    if not isinstance(encoded, str):
        raise ValueError(f"web.request: {name} must be base64 text")
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError(f"web.request: {name} is not base64: {error}") from error


def _request_body(
    data: JsonValue, data_base64: JsonValue
) -> tuple[dict[str, list[str]] | None, str | bytes | None]:
    if data_base64 is not None:
        return None, _decoded(data_base64, name="data")
    if data is None:
        return None, None
    if isinstance(data, str):
        return None, data
    form: dict[str, list[str]] = {}
    for key, item in _pairs(data, name="data"):
        form.setdefault(key, []).append(str(item))
    return form, None


def _string_mapping(value: JsonValue, *, name: str) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(
            f"web.request: {name} must be a dict; got {type(value).__name__}"
        )
    return {
        str(key): _scalar_text(item, name=name, key=str(key))
        for key, item in value.items()
    }


def _request_files(value: JsonValue) -> tuple[WebFilePart, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("web.request: files must cross as a list of parts")
    parts: list[WebFilePart] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError("web.request: each file part must be an object")
        field_name = str(entry.get("field") or "")
        encoded = entry.get(FILE_CONTENT_BASE64_KEY)
        content: str | bytes
        if encoded is not None:
            content = _decoded(encoded, name=f"files[{field_name!r}]")
        else:
            text = entry.get("content")
            if not isinstance(text, str):
                raise ValueError(
                    "web.request: files content must be str or bytes; "
                    f"field={field_name!r}, got {type(text).__name__}"
                )
            content = text
        filename = entry.get("filename")
        content_type = entry.get("content_type")
        parts.append(
            WebFilePart(
                field_name=field_name,
                filename=None if filename is None else str(filename),
                content=content,
                content_type=None if content_type is None else str(content_type),
                headers=_string_mapping(entry.get("headers"), name="files headers"),
            )
        )
    return tuple(parts)


def _request_auth(
    value: JsonValue,
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    if value is None:
        return None, None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        items = [str(item) for item in value]
        if len(items) == 2:
            return (items[0], items[1]), None
        if len(items) == 3 and items[0] == DIGEST_AUTH:
            return None, (items[1], items[2])
    raise ValueError(
        "web.request: auth must be (user, password) or "
        f"({DIGEST_AUTH!r}, user, password)"
    )


def is_binary_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if not media_type:
        return False
    if media_type.startswith("text/"):
        return False
    if media_type in _TEXTUAL_MEDIA_TYPES:
        return False
    subtype = media_type.rsplit("/", 1)[-1]
    return not subtype.endswith(("+json", "+xml"))


def _is_json_media_type(content_type: str) -> bool:
    return content_type in _JSON_MEDIA_TYPES or content_type.endswith("+json")


def response_content_type(response: httpx.Response) -> str:
    raw = response.headers.get("content-type", "")
    return raw.split(";", 1)[0].strip().lower() or "application/octet-stream"


def _filename_from_content_disposition(value: str) -> str:
    if not value:
        return ""
    match = re.search(r"filename\*=UTF-8''([^;]+)", value, re.IGNORECASE)
    if match is not None:
        return urllib.parse.unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename="?([^";]+)"?', value, re.IGNORECASE)
    if match is not None:
        return match.group(1).strip()
    return ""


def safe_filename(value: str) -> str:
    name = Path(value).name.strip()
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name)
    name = name.strip(" .")
    return name or "download"


def filename_from_response(
    url: str,
    response: httpx.Response,
    requested_filename: str | None,
    *,
    mask: SecretMask,
) -> str:
    if requested_filename:
        return safe_filename(mask.text(requested_filename))
    disposition_name = _filename_from_content_disposition(
        response.headers.get("content-disposition", "")
    )
    if disposition_name:
        return safe_filename(mask.text(disposition_name))
    path_name = Path(urllib.parse.urlparse(mask.text(url)).path).name
    return safe_filename(path_name or "download")


def reserve_download_path(download_dir: Path, filename: str) -> Path:
    stem = Path(filename).stem or "download"
    suffix = Path(filename).suffix
    candidate = download_dir / filename
    if not candidate.exists():
        return candidate
    for index in range(2, 10_000):
        candidate = download_dir / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise FileExistsError(
        f"web: unable to reserve filename after many attempts: {filename!r}"
    )


class MaskedFileWriter:
    """Write a streamed body, masking a value even across two blocks."""

    def __init__(self, stream: BinaryIO, mask: SecretMask) -> None:
        self._stream = stream
        self._mask = mask
        self._held = b""
        self._keep = max(mask.longest_form_bytes - 1, 0)

    def write(self, block: bytes) -> None:
        if not self._mask:
            self._stream.write(block)
            return
        masked = self._mask.data(self._held + block)
        if len(masked) <= self._keep:
            self._held = masked
            return
        emitted = len(masked) - self._keep
        self._stream.write(masked[:emitted])
        self._held = masked[emitted:]

    def finish(self) -> None:
        if self._held:
            self._stream.write(self._mask.data(self._held))
            self._held = b""


@dataclass(frozen=True)
class _ReceivedBody:
    size_bytes: int
    inline: bytes | None
    path: Path | None
    starts_as_pdf: bool


async def _receive_body(
    blocks: AsyncIterator[bytes],
    *,
    to_file_at_once: bool,
    open_file: Callable[[], Awaitable[tuple[DownloadFile, DownloadStage]]],
    mask: SecretMask,
    job: WebTransferOperationPort,
) -> _ReceivedBody:
    """Keep small text inline and stream larger bodies through the retained sink."""
    held = bytearray()
    size = 0
    destination: DownloadFile | None = None
    stage: DownloadStage | None = None
    writer: MaskedFileWriter | None = None
    starts_as_pdf = False
    try:
        async for block in blocks:
            if not block:
                continue
            if size < len(_PDF_MAGIC):
                starts_as_pdf = (bytes(held) + block).startswith(_PDF_MAGIC)
            size += len(block)
            if writer is None and (
                to_file_at_once or starts_as_pdf or size > INLINE_BODY_BYTES
            ):
                destination, stage = await open_file()
                writer = MaskedFileWriter(stage.stream, mask)
                await stage.authorize_write()
                writer.write(bytes(held))
                held.clear()
            if writer is None:
                held.extend(block)
            else:
                if stage is None:
                    raise ValueError("A streamed response has no acquired staging file")
                await stage.authorize_write()
                writer.write(block)
        if writer is None and (to_file_at_once or starts_as_pdf) and size:
            destination, stage = await open_file()
            writer = MaskedFileWriter(stage.stream, mask)
            await stage.authorize_write()
            writer.write(bytes(held))
            held.clear()
        if writer is None or stage is None or destination is None:
            return _ReceivedBody(
                size_bytes=size,
                inline=bytes(held),
                path=None,
                starts_as_pdf=starts_as_pdf,
            )
        await stage.authorize_write()
        writer.finish()
        await stage.commit(job)
        return _ReceivedBody(
            size_bytes=size,
            inline=None,
            path=destination.path,
            starts_as_pdf=starts_as_pdf,
        )
    finally:
        if stage is not None:
            stage.close()
        if destination is not None:
            destination.close()


def _response_headers(response: httpx.Response) -> dict[str, JsonValue]:
    return {str(key).lower(): str(value) for key, value in response.headers.items()}


def _exchange_cookies(response: httpx.Response) -> dict[str, JsonValue]:
    """Every cookie the exchange set, redirect hops included, last one winning."""

    cookies: dict[str, JsonValue] = {}
    for hop in (*response.history, response):
        for name, value in hop.cookies.items():
            cookies[str(name)] = str(value)
    return cookies


def _decoded_text(body: bytes, declared: str | None) -> tuple[str, str]:
    encoding = declared or _UTF_8
    try:
        return body.decode(encoding, errors="replace"), encoding
    except LookupError:
        return body.decode(_UTF_8, errors="replace"), _UTF_8


_FilePart = (
    tuple[str | None, str | bytes, str | None]
    | tuple[str | None, str | bytes, str | None, Mapping[str, str]]
)


def _files_argument(
    files: tuple[WebFilePart, ...],
) -> list[tuple[str, _FilePart]] | None:
    if not files:
        return None
    parts: list[tuple[str, _FilePart]] = []
    for part in files:
        if part.headers is None:
            parts.append(
                (part.field_name, (part.filename, part.content, part.content_type))
            )
            continue
        parts.append(
            (
                part.field_name,
                (part.filename, part.content, part.content_type, part.headers),
            )
        )
    return parts


async def send_web_request(
    request: SendableWebRequest,
    *,
    egress: NetworkEgressPort,
    download_dir: DownloadDirectory,
    job: WebTransferOperationPort,
    request_id: str,
    remaining_seconds: float,
    implementations: PluginImplementationResolver,
) -> dict[str, JsonValue]:
    """Send one request and return its masked snapshot.

    A failure with no response is raised with its text already masked, so
    nothing above this function can state a substituted value.
    """

    try:
        return await _exchange(
            request,
            egress=egress,
            download_dir=download_dir,
            job=job,
            request_id=request_id,
            remaining_seconds=remaining_seconds,
            implementations=implementations,
        )
    except (PermissionDeniedError, PermissionUnavailableError, PermissionRequiredError):
        raise
    except httpx.TimeoutException as expiry:
        raise TimeoutError(_masked_failure(expiry, request.mask)) from None
    except TimeoutError:
        raise
    except NetworkEgressDenied as denied:
        raise NetworkEgressDenied(
            request.mask.text(str(denied)),
            refusal=denied.refusal,
            destination=denied.destination,
        ) from None
    except Exception as failure:
        raise WebRequestFailed(
            f"web.request failed: {_masked_failure(failure, request.mask)}"
        ) from None


def credential_redirect_guard(
    *, url: str, headers: Mapping[str, str], mask: SecretMask
) -> Callable[[httpx.Request], Awaitable[None]]:
    """Keep raw HTTP credential stripping identical for requests and downloads."""
    credential_headers = {"authorization", "proxy-authorization", "cookie"} | {
        name.lower() for name, value in headers.items() if mask.text(value) != value
    }
    initial = httpx.URL(url)
    initial_origin = (initial.scheme, initial.host, initial.port)
    crossed_origin = False

    async def confine(outgoing: httpx.Request) -> None:
        nonlocal crossed_origin
        origin = (outgoing.url.scheme, outgoing.url.host, outgoing.url.port)
        crossed_origin = crossed_origin or origin != initial_origin
        if crossed_origin:
            for name in credential_headers:
                outgoing.headers.pop(name, None)

    return confine


def _masked_failure(failure: BaseException, mask: SecretMask) -> str:
    error_type = type(failure).__name__
    stated = upstream_error_text(
        body=None,
        text=str(failure),
        error_type=error_type,
        credentials=mask.forms,
    )
    if stated.message == error_type:
        return error_type
    return f"{error_type}: {stated.message}"


async def _exchange(
    request: SendableWebRequest,
    *,
    egress: NetworkEgressPort,
    download_dir: DownloadDirectory,
    job: WebTransferOperationPort,
    request_id: str,
    remaining_seconds: float,
    implementations: PluginImplementationResolver,
) -> dict[str, JsonValue]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    auth: httpx.Auth | tuple[str, str] | None = request.basic_auth
    if request.digest_auth is not None:
        auth = httpx.DigestAuth(*request.digest_auth)
    confine_credentials = credential_redirect_guard(
        url=request.url, headers=request.headers, mask=request.mask
    )

    async with (
        httpx.AsyncClient(
            transport=EgressAsyncTransport(egress),
            timeout=request.timeout.client_timeout(remaining_seconds),
            follow_redirects=request.allow_redirects,
            cookies=request.cookies,
            event_hooks={"request": [confine_credentials]},
        ) as client,
        client.stream(
            request.method,
            request.url,
            headers=request.headers,
            json=request.json_body if request.has_json_body else None,
            data=request.form,
            content=request.content,
            files=_files_argument(request.files),
            auth=auth,
        ) as response,
    ):
        content_type = response_content_type(response)
        final_url = request.mask.text(str(response.url))

        async def open_file() -> tuple[DownloadFile, DownloadStage]:
            destination = await download_dir.reserve(
                filename_from_response(final_url, response, None, mask=request.mask),
                job,
            )
            try:
                stage = await destination.stage(request_id, job)
                return destination, stage
            except BaseException:
                destination.close()
                raise

        received = await _receive_body(
            response.aiter_bytes(),
            to_file_at_once=is_binary_content_type(content_type),
            open_file=open_file,
            mask=request.mask,
            job=job,
        )
        declared_encoding = response.charset_encoding
    elapsed = round(loop.time() - started, 3)
    binary = received.starts_as_pdf or is_binary_content_type(content_type)
    snapshot: dict[str, JsonValue] = {
        "status_code": response.status_code,
        "reason": response.reason_phrase,
        "ok": response.status_code < HTTPStatus.BAD_REQUEST,
        "url": final_url,
        "headers": _response_headers(response),
        "cookies": _exchange_cookies(response),
        "history": [
            {
                "status_code": hop.status_code,
                "reason": hop.reason_phrase,
                "url": str(hop.url),
                "headers": _response_headers(hop),
            }
            for hop in response.history
        ],
        "encoding": None,
        "elapsed": elapsed,
        "content_type": content_type,
        "kind": WebResponseKind.BINARY.value,
        "size_bytes": received.size_bytes,
        "body": WebBodyPlace.FILE.value,
        "json": None,
        "text": None,
        "content_path": None,
        "markdown": None,
        "title": None,
    }
    if received.path is not None:
        snapshot["content_path"] = str(received.path)
        if not binary:
            snapshot["encoding"] = declared_encoding or _UTF_8
            snapshot["kind"] = (
                WebResponseKind.JSON.value
                if _is_json_media_type(content_type)
                else WebResponseKind.TEXT.value
            )
    else:
        text, encoding = _decoded_text(received.inline or b"", declared_encoding)
        snapshot["encoding"] = encoding
        snapshot["body"] = WebBodyPlace.INLINE.value
        parsed = _parsed_json(text)
        if parsed is None:
            snapshot["kind"] = WebResponseKind.TEXT.value
            snapshot["text"] = text
        else:
            snapshot["kind"] = WebResponseKind.JSON.value
            snapshot["json"] = parsed
    if request.markdown and not binary and content_type in _HTML_MEDIA_TYPES:
        html = await _html_body(received, declared_encoding)
        if html is not None:
            extraction = implementations.resolve(PAGE_MARKDOWN)
            extracted = await asyncio.to_thread(
                extraction.page_markdown, html, url=final_url
            )
            if extracted is not None:
                snapshot["markdown"], snapshot["title"] = extracted
    masked = request.mask.json(snapshot)
    if not isinstance(masked, dict):
        raise TypeError("web.request: a masked snapshot must stay an object")
    return masked


async def _html_body(received: _ReceivedBody, declared: str | None) -> str | None:
    """The decoded HTML body, or ``None`` when it is past the extraction bound."""

    if received.size_bytes > MARKDOWN_INPUT_BYTES:
        return None
    body = (
        received.inline
        if received.path is None
        else await asyncio.to_thread(received.path.read_bytes)
    )
    return _decoded_text(body or b"", declared)[0]


def _parsed_json(text: str) -> JsonValue:
    try:
        parsed: JsonValue = json.loads(text)
    except ValueError:
        return None
    return parsed


def earlier_snapshot(committed: Mapping[str, object]) -> dict[str, object]:
    """A snapshot committed before the body rule, in today's keys.

    It never recorded a reason, cookies, a history, an encoding, a duration
    or a size, and the body of a binary response was not kept.
    """

    status_code = committed.get("status_code")
    try:
        reason = HTTPStatus(status_code).phrase if isinstance(status_code, int) else ""
    except ValueError:
        reason = ""
    binary = committed.get("kind") == WebResponseKind.BINARY.value
    return {
        **committed,
        "reason": reason,
        "cookies": {},
        "history": [],
        "encoding": None,
        "elapsed": None,
        "size_bytes": None,
        "body": (WebBodyPlace.NOT_KEPT.value if binary else WebBodyPlace.INLINE.value),
        "content_path": None,
    }


__all__ = [
    "DATA_BASE64_KEY",
    "DEFAULT_WEB_REQUEST_TIMEOUT_S",
    "DIGEST_AUTH",
    "FILE_CONTENT_BASE64_KEY",
    "INLINE_BODY_BYTES",
    "INLINE_BODY_LIMIT_TEXT",
    "MARKDOWN_INPUT_BYTES",
    "PAGE_MARKDOWN",
    "MaskedFileWriter",
    "PageMarkdownExtraction",
    "PreparedWebRequest",
    "SendableWebRequest",
    "WebBodyPlace",
    "WebFilePart",
    "WebRequestFailed",
    "WebResponseKind",
    "WebTimeout",
    "admit_web_timeout",
    "credential_redirect_guard",
    "earlier_snapshot",
    "filename_from_response",
    "is_binary_content_type",
    "prepare_web_request",
    "reserve_download_path",
    "response_content_type",
    "safe_filename",
    "send_web_request",
    "settle_web_request",
    "stated_byte_size",
    "userinfo_basic_credential",
    "validate_request_url",
]
