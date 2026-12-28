import json
from collections.abc import Mapping
from typing import IO, cast

from ty_lsp.messages import Json


def read_raw(stream: IO[bytes]) -> tuple[bytes, bytes] | tuple[None, None]:
    """Read one LSP frame. Return its header and body, or (None, None) at EOF."""
    header, length = b'', None
    while True:
        line = stream.readline()
        if not line:
            return None, None
        header += line
        if line in (b'\r\n', b'\n'):
            break
        name, _, value = line.decode('ascii', 'replace').partition(':')
        if name.strip().lower() == 'content-length':
            length = int(value.strip())
    return header, stream.read(0 if length is None else length)


def decoded(body: bytes) -> Json:
    """The message in the body of a frame, or None when it is not JSON."""
    try:
        return cast(Json, json.loads(body))
    except ValueError:
        return None


def read_frame(stream: IO[bytes]) -> tuple[bytes | None, Json]:
    """Read one LSP frame. Return (raw bytes, decoded message or None), or (None, None) at EOF."""
    header, body = read_raw(stream)
    if header is None or body is None:
        return None, None
    return header + body, decoded(body)


def frame(msg: Mapping[str, object]) -> bytes:
    body = json.dumps(msg, separators=(',', ':')).encode()
    return b'Content-Length: %d\r\n\r\n' % len(body) + body
