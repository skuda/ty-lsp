"""A read-only MCP server that answers Python code questions with ty, for agents without an LSP client.

The agent starts this server and talks MCP over stdio. The server starts the relay
as its language server, so the project search, the disk synchronization and the memory limit are the
relay's. The relay and ty start with the first tool call, and again with the next call after they
stopped.

The tools take a symbol by name, so the model needs no column. A symbol without a file is looked up
with workspace/symbol. The position that goes to ty is the selectionRange of
textDocument/documentSymbol: ty gives workspace/symbol results the range of the whole definition, and
it found no references at the `def` keyword where that range starts (ty 1.5.0, tested 2026-12-26).

A name with a line is a place of use. When the line has the name more than once, the definitions that ty
gives for the uses tell them apart.

A call opens the file of the position, or the file of the diagnostics, and closes it at its end. ty 1.5.0
answered a diagnostics request for a file that was not open with an empty list, also when the file had an
error (tested 2026-12-26). The outlines of other files are asked for without opening them.

ty 1.5.0 looks for references only in the project of the file that it is asked about (tested 2026-12-28),
so the answer names the other projects.

MCP: revision 2026-07-28, where each request names its protocol version, and the revisions of LEGACY,
which start with an initialize request. Tool calls run one at a time in a thread of their own, so the
main thread sees a cancellation, or the end of stdin, during a call.
"""

import argparse
import collections
import json
import os
import sys
import threading
import time
import traceback

from ty_lsp import __version__
from ty_lsp.mcp.schema import INSTRUCTIONS, SCHEMAS, TOOLS, check_arguments
from ty_lsp.mcp.session import Cancelled, ToolError, log
from ty_lsp.mcp.tools import Tools

MODERN = '2026-07-28'
LEGACY = ('2025-11-25', '2025-06-18', '2024-11-05')
META = 'io.modelcontextprotocol/'
CAPABILITIES = {'tools': {}}
SERVER = {'name': 'ty-lsp', 'version': __version__}


class RpcError(Exception):
    """A request that gets an error. The arguments are those of error_reply after the id."""


def error_reply(request_id, code, message, data=None):
    error = {'code': code, 'message': message, **({} if data is None else {'data': data})}
    return {'jsonrpc': '2.0', 'id': request_id, 'error': error}


class Server:
    """The MCP side. The thread that calls serve() reads the messages; a second thread makes the tool calls."""

    def __init__(self, tools, inp, out):
        self.tools, self.inp, self.out = tools, inp, out
        self.legacy = False  # after an initialize request
        self.turn = threading.Condition()  # guards the attributes below, and out
        self.calls = collections.deque()  # (request, time of its receipt)
        self.running = None  # the call that the worker makes
        self.received = None  # the time of its receipt
        self.closed = False

    def serve(self):
        worker = threading.Thread(target=self.work, daemon=True)
        worker.start()
        try:
            for line in self.inp:
                if line.strip():
                    self.receive(line)
        finally:
            with self.turn:
                self.closed = True
                self.tools.ty.cancel()
                self.turn.notify()
            worker.join()
            self.tools.ty.stop()

    def work(self):
        while True:
            with self.turn:
                while not self.calls and not self.closed:
                    self.turn.wait()
                if self.closed:
                    return
                self.running, self.received = self.calls.popleft()
                self.tools.ty.cancelled.clear()
            reply = self.reply(self.running)
            with self.turn:
                self.running = None
                if not self.tools.ty.cancelled.is_set():
                    self.write(reply)

    def write(self, reply):
        with self.turn:
            try:
                self.out.write(json.dumps(reply).encode() + b'\n')
                self.out.flush()
            except BrokenPipeError:  # the client is gone; the end of stdin follows
                pass

    def receive(self, line):
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return self.write(error_reply(None, -32700, 'not JSON'))
        error = envelope_error(msg)
        if error is not None:
            self.write(error)
        elif 'id' not in msg:
            if msg['method'] == 'notifications/cancelled':
                self.cancel(msg['params'].get('requestId'))
        elif msg['method'] == 'tools/call':
            with self.turn:
                self.calls.append((msg, time.monotonic()))
                self.turn.notify()
        else:
            self.write(self.reply(msg))

    def cancel(self, request_id):
        """End a call without an answer. A request that has its answer already, or never came, is ignored."""
        if not is_id(request_id):
            return
        with self.turn:
            if self.running is not None and self.running['id'] == request_id:
                self.tools.ty.cancel()
            else:
                self.calls = collections.deque(c for c in self.calls if c[0]['id'] != request_id)

    def reply(self, msg):
        try:
            return {'jsonrpc': '2.0', 'id': msg['id'], 'result': self.answer(msg['method'], msg['params'])}
        except RpcError as e:
            return error_reply(msg['id'], *e.args)
        except Exception as e:  # an answer of ty that the MCP server does not expect must not end the thread
            log(traceback.format_exc())
            return error_reply(msg['id'], -32603, f'ty-lsp-mcp failed on this request: {type(e).__name__}: {e}')

    def answer(self, method, params):
        """The result of a request."""
        meta = params.get('_meta', {})
        if not isinstance(meta, dict):
            raise RpcError(-32602, '_meta must be an object')
        modern = META + 'protocolVersion' in meta or META + 'clientCapabilities' in meta
        if not modern and method != 'server/discover':
            return self.legacy_answer(method, params)
        version, capabilities = meta.get(META + 'protocolVersion'), meta.get(META + 'clientCapabilities')
        if not isinstance(version, str):
            raise RpcError(-32602, f'_meta needs {META}protocolVersion, a string')
        if version != MODERN:
            raise RpcError(-32022, 'Unsupported protocol version', {'supported': [MODERN], 'requested': version})
        if not isinstance(capabilities, dict):
            raise RpcError(-32602, f'_meta needs {META}clientCapabilities, an object')
        cached = {'ttlMs': 3600000, 'cacheScope': 'public'}
        if method == 'server/discover':
            result = {
                'supportedVersions': [MODERN],
                'capabilities': CAPABILITIES,
                'instructions': INSTRUCTIONS,
                **cached,
            }
        elif method == 'tools/list':
            result = {'tools': TOOLS, **cached}
        else:
            result = self.call(method, params)
        return {'resultType': 'complete', '_meta': {META + 'serverInfo': SERVER}, **result}

    def legacy_answer(self, method, params):
        if method == 'ping':
            return {}
        if method == 'initialize':
            self.legacy = True
            asked = params.get('protocolVersion')
            return {
                'protocolVersion': asked if asked in LEGACY else LEGACY[0],
                'capabilities': CAPABILITIES,
                'serverInfo': SERVER,
                'instructions': INSTRUCTIONS,
            }
        if not self.legacy:
            raise RpcError(-32602, f'_meta has no {META}protocolVersion, and no initialize request came before')
        if method == 'tools/list':
            return {'tools': TOOLS}
        return self.call(method, params)

    def call(self, method, params):
        if method != 'tools/call':
            raise RpcError(-32601, f'{method} is not supported')
        name, arguments = params.get('name'), params.get('arguments')
        arguments = {} if arguments is None else arguments
        if not isinstance(name, str) or name not in SCHEMAS:
            raise RpcError(-32602, f'Unknown tool: {name}')
        problem = check_arguments(SCHEMAS[name], arguments)
        if problem is None:
            try:
                return {
                    'content': [{'type': 'text', 'text': self.tools.call(name, arguments, self.received)}],
                    'isError': False,
                }
            except ToolError as e:
                problem = str(e)
            except Cancelled:
                problem = 'cancelled'  # work() does not send it
        return {'content': [{'type': 'text', 'text': problem}], 'isError': True}


def is_id(value):
    return type(value) in (str, int)  # True is an int, and equals 1


def envelope_error(msg):
    """The answer to a message that is no JSON-RPC request or notification, or None. Params that are left out become
    an empty object."""
    if not isinstance(msg, dict) or not isinstance(msg.get('method'), str):
        return error_reply(None, -32600, 'not a request')
    if 'id' in msg and not is_id(msg['id']):
        return error_reply(None, -32600, 'id must be a string or a whole number')
    if msg.get('params') is None or 'id' not in msg and not isinstance(msg['params'], dict):
        msg['params'] = {}  # a notification gets no answer, so its wrong params count as none
    if not isinstance(msg['params'], dict):
        return error_reply(msg['id'], -32602, 'params must be an object')
    return None


def main():
    parser = argparse.ArgumentParser(description='Read-only MCP server for Python code navigation with ty.')
    parser.add_argument(
        '--root',
        default=os.environ.get('TY_LSP_ROOT') or os.getcwd(),
        help='workspace root (default: $TY_LSP_ROOT, else the working directory)',
    )
    root = parser.parse_args().root
    if not os.path.isdir(root):
        parser.error(f'{root} is not a directory')
    Server(Tools(root), sys.stdin.buffer, sys.stdout.buffer).serve()
    return 0
