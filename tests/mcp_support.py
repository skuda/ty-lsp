import json
import os
import subprocess
import sys
import threading
from typing import NotRequired, TypedDict, cast

from support import BIN, Tree
from ty_lsp.mcp.schema import Tool
from ty_lsp.mcp.server import Server
from ty_lsp.mcp.tools import Tools
from ty_lsp.messages import RequestId

SCRIPT = os.path.join(BIN, 'ty-lsp-mcp')
MODERN_META = {
    'io.modelcontextprotocol/protocolVersion': '2026-07-28',
    'io.modelcontextprotocol/clientCapabilities': {},
}


class Result(TypedDict, total=False):
    protocolVersion: str
    capabilities: dict[str, object]
    resultType: str
    supportedVersions: list[str]
    cacheScope: str
    ttlMs: int
    tools: list[Tool]
    isError: bool
    content: list[dict[str, str]]


class Error(TypedDict):
    code: int
    message: str
    data: NotRequired[object]


class Answer(TypedDict):
    id: RequestId
    result: NotRequired[Result]
    error: NotRequired[Error]


class Client:
    """The agent's side of a server: one in this process, or the script in a process of its own."""

    def __init__(self, test: Tree, tools: Tools | None = None) -> None:
        if tools is None:
            self.process = subprocess.Popen(
                [sys.executable, SCRIPT, '--root', test.root],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert (
                self.process.stdin is not None and self.process.stdout is not None and self.process.stderr is not None
            )
            self.to, self.back = self.process.stdin, self.process.stdout
            test.addCleanup(self.process.stderr.close)
            test.addCleanup(self.process.wait)
            test.addCleanup(self.process.kill)
            test.addCleanup(self.back.close)
            test.addCleanup(self.to.close)
        else:
            (inp, to), (back, out) = os.pipe(), os.pipe()

            def serve() -> None:
                # Closing the pipes when the server ends lets a waiting answer() fail instead of waiting on.
                with open(inp, 'rb') as reader, open(out, 'wb') as writer:
                    Server(tools, reader, writer).serve()

            thread = threading.Thread(target=serve)
            thread.start()
            test.addCleanup(thread.join)
            self.to = test.enterContext(os.fdopen(to, 'wb'))
            self.back = test.enterContext(os.fdopen(back, 'rb'))

    def send(self, method: str, params: object = None, **more: object) -> None:
        """Send a request with id=, or else a notification."""
        self.raw(
            json.dumps(
                {'jsonrpc': '2.0', 'method': method, **({} if params is None else {'params': params}), **more}
            ).encode()
        )

    def raw(self, line: bytes) -> None:
        self.to.write(line + b'\n')
        self.to.flush()

    def answer(self) -> Answer:
        return cast(Answer, json.loads(self.back.readline()))

    def ask(self, method: str, params: object = None) -> Answer:
        self.send(method, params, id=1)
        return self.answer()

    def initialize(self, version: str = '2025-06-18') -> Result:
        return self.ask('initialize', {'protocolVersion': version, 'capabilities': {}})['result']
