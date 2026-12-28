import json


def read_raw(stream):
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
    return header, stream.read(length or 0)


def decoded(body):
    """The message in the body of a frame, or None when it is not JSON."""
    try:
        return json.loads(body)
    except ValueError:
        return None


def read_frame(stream):
    """Read one LSP frame. Return (raw bytes, decoded message or None), or (None, None) at EOF."""
    header, body = read_raw(stream)
    if header is None:
        return None, None
    return header + body, decoded(body)


def frame(msg):
    body = json.dumps(msg, separators=(',', ':')).encode()
    return b'Content-Length: %d\r\n\r\n' % len(body) + body
