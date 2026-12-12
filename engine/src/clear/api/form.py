"""The capture form, read from the request body as it arrives.

The body is never held whole in memory: small fields are kept (with a cap), and the file part is
handed on as a stream that pulls more of the body as it is read. The file must be the last part,
because where its bytes go depends on the fields (`locked`) that come before it.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header

from clear.artifacts import TooLarge
from clear.capture import InvalidCapture

FIELDS = ("text", "locked", "captured_at", "client_capture_id")
SMALL_FIELD_CAP = 256
PART_HEADERS_CAP = 8 * 1024  # all header names and values of one part, together

Pull = Callable[[], bytes]  # the next piece of the body; b"" at the end


def _cap(name: str, text_cap: int) -> int:
    return text_cap if name == "text" else SMALL_FIELD_CAP


def _over_cap(name: str) -> Exception:
    if name == "text":
        return TooLarge("the text is too large")
    return InvalidCapture(f"The field {name!r} is too long.")


def _decode(name: str, raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidCapture(f"The field {name!r} is not UTF-8 text.") from None


def _accept(fields: dict[str, str], name: str, value: str) -> None:
    if name not in FIELDS:
        raise InvalidCapture(f"Unknown field {name!r}. Clear takes {', '.join(FIELDS)} and file.")
    if name in fields:
        raise InvalidCapture(f"The field {name!r} was sent twice.")
    fields[name] = value


@dataclass
class CaptureForm:
    fields: dict[str, str] = field(default_factory=dict)
    file: MultipartBody | None = None
    file_media_type: str | None = None


class MultipartBody:
    """Parses multipart/form-data as it is pulled; also the file part's readable stream."""

    def __init__(self, pull: Pull, boundary: bytes, *, text_cap: int) -> None:
        self._pull = pull
        self._text_cap = text_cap
        self.fields: dict[str, str] = {}
        self.file_started = False
        self.file_media_type: str | None = None
        self._file_ended = False
        self._in_file = False
        self._buf = bytearray()
        self._part_name: str | None = None
        self._part_value = bytearray()
        self._headers: dict[str, str] = {}
        self._header_bytes = 0
        self._header_field = bytearray()
        self._header_value = bytearray()
        self._ended = False
        self._body_done = False
        self._parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self._part_begin,
                "on_part_data": self._part_data,
                "on_part_end": self._part_end,
                "on_header_field": self._on_header_field,
                "on_header_value": self._on_header_value,
                "on_header_end": self._header_end,
                "on_headers_finished": self._headers_finished,
                "on_end": self._end,
            },
        )

    # -- parser callbacks --
    def _part_begin(self) -> None:
        if self.file_started:
            raise InvalidCapture("Send the fields before the file: the file must come last.")
        self._headers = {}
        self._header_bytes = 0
        self._part_name = None
        self._part_value = bytearray()

    def _count_header(self, n: int) -> None:
        self._header_bytes += n
        if self._header_bytes > PART_HEADERS_CAP:
            raise InvalidCapture("A form part's headers are too long.")

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._header_field += data[start:end]

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._header_value += data[start:end]

    def _header_end(self) -> None:
        name = self._header_field.decode("latin-1").strip().lower()
        self._headers[name] = self._header_value.decode("latin-1").strip()
        self._header_field = bytearray()
        self._header_value = bytearray()

    def _headers_finished(self) -> None:
        _, params = parse_options_header(self._headers.get("content-disposition"))
        raw_name = params.get(b"name")
        if raw_name is None:
            raise InvalidCapture("A form part has no name.")
        name = raw_name.decode("utf-8", "replace")
        if name == "file":
            self.file_started = True
            self._in_file = True
            self.file_media_type = self._headers.get("content-type")
        else:
            self._part_name = name

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        if self._in_file:
            self._buf += data[start:end]
            return
        assert self._part_name is not None  # noqa: S101 - set when the headers finished
        self._part_value += data[start:end]
        if len(self._part_value) > _cap(self._part_name, self._text_cap):
            raise _over_cap(self._part_name)

    def _part_end(self) -> None:
        if self._in_file:
            self._in_file = False
            self._file_ended = True
            return
        assert self._part_name is not None  # noqa: S101 - set when the headers finished
        _accept(self.fields, self._part_name, _decode(self._part_name, bytes(self._part_value)))

    def _end(self) -> None:
        self._ended = True

    # -- pulling --
    def _feed(self) -> None:
        chunk = self._pull()
        if not chunk:
            self._body_done = True
            if not self._ended:
                raise InvalidCapture("The form ended early; send it again.")
            return
        try:
            self._parser.write(chunk)
        except MultipartParseError as e:
            raise InvalidCapture(f"The form could not be read: {e}") from None

    def read_fields(self) -> None:
        """Read up to the start of the file part, or to the end if there is none."""
        while not self.file_started and not self._body_done:
            self._feed()

    def read(self, size: int = -1) -> bytes:
        """The file's bytes. b"" only once the whole body is read and nothing followed the file."""
        while not self._buf and not self._body_done:
            self._feed()
        if size < 0 or size >= len(self._buf):
            out = bytes(self._buf)
            self._buf.clear()
        else:
            out = bytes(self._buf[:size])
            del self._buf[:size]
        return out


def _read_urlencoded(pull: Pull, *, text_cap: int) -> dict[str, str]:
    # Percent-encoding can triple the text's size on the wire.
    wire_cap = 3 * text_cap + 4096
    body = bytearray()
    while chunk := pull():
        body += chunk
        if len(body) > wire_cap:
            raise TooLarge("the form is too large")
    try:
        pairs = parse_qsl(
            body.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=False,
            encoding="utf-8",
            errors="strict",
            max_num_fields=len(FIELDS) + 1,
        )
    except (UnicodeDecodeError, ValueError) as e:
        raise InvalidCapture(f"The form could not be read: {e}") from None
    fields: dict[str, str] = {}
    for name, value in pairs:
        if name == "file":
            raise InvalidCapture("A file must be sent as multipart/form-data.")
        if len(value.encode("utf-8")) > _cap(name, text_cap):
            raise _over_cap(name)
        _accept(fields, name, value)
    return fields


def read_capture_form(content_type: str | None, pull: Pull, *, text_cap: int) -> CaptureForm:
    """Read the fields; a file part is left in the body, to be read from `form.file`."""
    kind, params = parse_options_header(content_type)
    if kind == b"application/x-www-form-urlencoded":
        return CaptureForm(fields=_read_urlencoded(pull, text_cap=text_cap))
    if kind == b"multipart/form-data":
        boundary = params.get(b"boundary")
        if not boundary:
            raise InvalidCapture("The multipart form has no boundary.")
        body = MultipartBody(pull, boundary, text_cap=text_cap)
        body.read_fields()
        if body.file_started:
            return CaptureForm(body.fields, body, body.file_media_type)
        return CaptureForm(body.fields)
    raise InvalidCapture(
        "Send the capture as multipart/form-data (or url-encoded, for text alone)."
    )
