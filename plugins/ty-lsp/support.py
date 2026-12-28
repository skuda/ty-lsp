"""What the test files share."""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import textwrap
import time
import unittest

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bin')

# The start of a stand-in for `ty server`. It has its own LSP framing, so the tests also check the relay's.
FAKE_IO = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, signal, sys, time
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    def send(m):
        body = json.dumps({'jsonrpc': '2.0', **m}).encode()
        out.write(b'Content-Length: %d\\r\\n\\r\\n' % len(body) + body); out.flush()
    def read():
        length = 0
        while (line := inp.readline()) not in (b'\\r\\n', b''):
            if line.lower().startswith(b'content-length:'):
                length = int(line.split(b':')[1])
        return json.loads(inp.read(length)) if length else sys.exit(3)
''')


def load(name):
    """The script bin/<name> as a module."""
    sys.dont_write_bytecode = True
    module_name = name.replace('-', '_')
    loader = importlib.machinery.SourceFileLoader(module_name, os.path.join(BIN, name))
    spec = importlib.util.spec_from_loader(module_name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def write(path, text=''):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    before = os.stat(path).st_mtime_ns if os.path.exists(path) else None
    while True:
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        # Before Linux 6.13, two writes in one clock tick (up to 10 ms) get the same time.
        if os.stat(path).st_mtime_ns != before:
            break


class Tree(unittest.TestCase):
    """A test with an empty directory at self.root."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def assert_ends(self, pid):
        """The process is gone, or goes within 5 s."""
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f'process {pid} still runs')

    def fake_ty(self, source, path=None):
        """An executable script with this source, for TY_LSP_BIN."""
        path = path or self.p('fake-ty')
        write(path, source)
        os.chmod(path, 0o755)
        return path
