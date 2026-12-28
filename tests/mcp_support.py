import json
import os
import subprocess
import sys
import threading

from support import BIN
from ty_lsp.mcp.server import Server

SCRIPT = os.path.join(BIN, 'ty-lsp-mcp')
MODERN_META = {
    'io.modelcontextprotocol/protocolVersion': '2026-07-28',
    'io.modelcontextprotocol/clientCapabilities': {},
}


class Client:
    """The agent's side of a server: one in this process, or the script in a process of its own."""

    def __init__(self, test, tools=None, **script):
        if tools is None:
            self.process = subprocess.Popen(
                [sys.executable, SCRIPT, '--root', test.root],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **script,
            )
            self.to, self.back = self.process.stdin, self.process.stdout
            test.addCleanup(self.process.stderr.close)
            test.addCleanup(self.process.wait)
            test.addCleanup(self.process.kill)
        else:
            (inp, to), (back, out) = os.pipe(), os.pipe()
            self.to, self.back = open(to, 'wb'), open(back, 'rb')
            inp, out = open(inp, 'rb'), open(out, 'wb')

            def serve():
                with inp, out:  # at the end of the server, a waiting answer() fails and does not wait on
                    Server(tools, inp, out).serve()

            thread = threading.Thread(target=serve)
            thread.start()
            test.addCleanup(thread.join)
        test.addCleanup(self.back.close)
        test.addCleanup(self.to.close)

    def send(self, method, params=None, **more):
        """Send a request with id=, or else a notification."""
        self.raw(
            json.dumps(
                {'jsonrpc': '2.0', 'method': method, **({} if params is None else {'params': params}), **more}
            ).encode()
        )

    def raw(self, line):
        self.to.write(line + b'\n')
        self.to.flush()

    def answer(self):
        return json.loads(self.back.readline())

    def ask(self, method, params=None):
        self.send(method, params, id=1)
        return self.answer()

    def initialize(self, version='2025-06-18'):
        return self.ask('initialize', {'protocolVersion': version, 'capabilities': {}})['result']
