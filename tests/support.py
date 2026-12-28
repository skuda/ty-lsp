"""What the test files share."""

import contextlib
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock

PLUGIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'plugins', 'ty-lsp')
BIN = os.path.join(PLUGIN, 'bin')
sys.path.insert(0, PLUGIN)

from ty_lsp import relay, scan
from ty_lsp.relay import Relay
from ty_lsp.uris import to_path, to_uri
from ty_lsp.watch import fsevents

SCRIPT = os.path.join(BIN, 'ty-lsp-server')
TY_TABLE = '[project]\nname = "x"\n\n[tool.ty.rules]\n'

# The start of a stand-in for `ty server`. It has its own LSP framing, so the tests also check the relay's.
FAKE_IO = textwrap.dedent("""\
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
""")

# A stand-in for `ty server`: it appends every frame it receives to $FAKE_LOG, answers initialize
# and shutdown, and exits on the exit notification.
FAKE_TY = FAKE_IO + textwrap.dedent("""\
    if os.environ.get('FAKE_ARGV0'):
        open(os.environ['FAKE_ARGV0'], 'w').write(sys.argv[0])
    def record_memory_max():
        # The relay moves this process into its scope in parallel; wait up to 5 s for the move.
        for _ in range(100):
            group = open('/proc/self/cgroup').read().strip().split(':', 2)[2]
            if '/ty-lsp-' in group:
                break
            time.sleep(0.05)
        open(os.environ['FAKE_MEMORY_MAX'], 'w').write(
            group + ' ' + open('/sys/fs/cgroup' + group + '/memory.max').read().strip())
    log = open(os.environ['FAKE_LOG'], 'a')
    while True:
        msg = read()
        method = msg.get('method')
        log.write(json.dumps(msg) + '\\n'); log.flush()
        if method == 'shutdown' and os.environ.get('FAKE_MEMORY_MAX'):
            record_memory_max()
        if method == 'initialize':
            send({'id': msg['id'], 'result': {'capabilities': {'textDocumentSync': {'openClose': True, 'change': 2}}}})
        if method == 'shutdown':
            send({'id': msg['id'], 'result': None})
        if method == 'initialized' and os.environ.get('FAKE_ITEMS'):
            send({'id': 'c1', 'method': 'workspace/configuration', 'params': {
                'items': [{'section': 'ty'}] * int(os.environ['FAKE_ITEMS'])}})
        if method == 'exit':
            sys.exit(0)
""")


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


@contextlib.contextmanager
def max_watched(limit):
    with (
        unittest.mock.patch.object(scan, 'MAX_WATCHED', limit),
        unittest.mock.patch.object(relay, 'MAX_WATCHED', limit),
    ):
        yield


class ChangedFiles(Tree):
    """A relay on a small project with one open document. On macOS, a busy machine does not make a marker late."""

    marker_secs = 5

    def setUp(self):
        super().setUp()
        for name, value in (('MIN_PATHS', 0), ('MARKER_SECS', self.marker_secs)):
            self.enterContext(unittest.mock.patch.object(fsevents, name, value))
        write(self.p('pyproject.toml'), TY_TABLE)
        for name in ('keep.py', 'edit.py', 'gone.py', 'open.py'):
            write(self.p('pkg', name), 'a = 1\n')
        self.relay = Relay(None, [self.root])
        self.relay.before_forward(self.did_open(self.p('pkg', 'open.py')))

    def did_open(self, path):
        return {
            'jsonrpc': '2.0',
            'method': 'textDocument/didOpen',
            'params': {'textDocument': {'uri': to_uri(path), 'languageId': 'python', 'version': 1, 'text': 'a = 1\n'}},
        }

    def did_close(self, path):
        return {'jsonrpc': '2.0', 'method': 'textDocument/didClose', 'params': {'textDocument': {'uri': to_uri(path)}}}

    def bodies(self, msg):
        return [json.loads(f.split(b'\r\n\r\n', 1)[1]) for f in self.relay.before_forward(msg)]

    def request(self):
        return self.bodies({'jsonrpc': '2.0', 'id': 7, 'method': 'textDocument/references', 'params': {}})

    def watched(self, bodies):
        """(file name, change type) pairs of the didChangeWatchedFiles notifications in bodies."""
        return [
            (os.path.relpath(to_path(c['uri']), self.root), c['type'])
            for b in bodies
            if b['method'] == 'workspace/didChangeWatchedFiles'
            for c in b['params']['changes']
        ]

    def scans(self, report):
        """The number of folders that the next request compares, after a check that it reports report."""
        with unittest.mock.patch.object(relay, 'disk_state', wraps=relay.disk_state) as scan:
            self.assertEqual(self.watched(self.request()), report)
        return scan.call_count
