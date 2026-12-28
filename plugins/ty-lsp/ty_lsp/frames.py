import json
from collections.abc import Mapping
from typing import IO, cast

from ty_lsp.messages import Message


def read_raw(stream: IO[bytes]) -> tuple[bytes, bytes] | None:
    """Read one LSP frame. Return its header and body, or None at EOF."""
    header, length = b'', None
    while True:
        line = stream.readline()
        if not line:
            return None
        header += line
        if line in (b'\r\n', b'\n'):
            break
        name, _, value = line.decode('ascii', 'replace').partition(':')
        if name.strip().lower() == 'content-length':
            length = int(value.strip())
    return header, stream.read(length or 0)


def decoded(body: bytes) -> Message | None:
    """The message in the body of a frame, or None when it is not a JSON object."""
    try:
        value = json.loads(body)
    except ValueError:
        return None
    return cast(Message, value) if isinstance(value, dict) else None


def read_frame(stream: IO[bytes]) -> tuple[bytes | None, Message | None]:
    """Read one LSP frame. Return (raw bytes, decoded message or None), or (None, None) at EOF."""
    parts = read_raw(stream)
    if parts is None:
        return None, None
    header, body = parts
    return header + body, decoded(body)


def frame(msg: Mapping[str, object]) -> bytes:
    body = json.dumps(msg, separators=(',', ':')).encode()
    return b'Content-Length: %d\r\n\r\n' % len(body) + body


def notification(method: str, params: Mapping[str, object]) -> bytes:
    return frame({'jsonrpc': '2.0', 'method': method, 'params': params})
