import collections
import os
import queue
import subprocess
import sys
import threading
import time

from ty_lsp.frames import frame, read_frame
from ty_lsp.relay import NOT_COMPARED
from ty_lsp.uris import to_path, to_uri

CALL_SECS = 50  # from the receipt of a tool call to its answer; Codex stops waiting after 60 s by default
STOP_SECS = 5  # for the relay to end by itself, and again after a SIGTERM
HURRY_SECS = 1  # the same after a call that used its time, so that the answer comes before those 60 s
MAX_MISSED = 3  # calls in a row without an answer, before ty is started again
RELAY = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def log(text):
    try:
        if sys.stderr is not None:  # it is None when the client started this process without one
            sys.stderr.write(text)
    except OSError:  # nobody reads our stderr; the thread must go on
        pass


class ToolError(Exception):
    """A tool call that has no answer; the message goes to the model."""


class Cancelled(Exception):
    """The client cancelled the call or closed stdin, so nobody waits for an answer."""


class Ty:
    """An LSP client of one relay process."""

    def __init__(self, root):
        self.root = root
        self.server = None
        self.cancelled = threading.Event()  # ends the call that runs
        self.inbox = queue.Queue()  # the answers of ty, None at the end, and an empty message from cancel()
        self.stale = []  # the folders that the relay does not compare with the disk
        self.folders = set()  # the workspace folders of ty
        self.problems = collections.deque(maxlen=3)  # the errors that ty wants to show to a person
        self.missed = 0
        self.next_id = 0
        self.deadline = 0.0
        self.opened = set()  # uris

    def start(self):
        self.inbox, self.outbox, self.errors = queue.Queue(), queue.Queue(), collections.deque(maxlen=5)
        self.stale, self.folders, self.missed = [], set(), 0
        self.problems.clear()
        self.server = subprocess.Popen(
            [sys.executable, RELAY],
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        threading.Thread(target=self.write_messages, args=(self.server.stdin, self.outbox), daemon=True).start()
        self.readers = [
            threading.Thread(target=self.read_answers, args=(self.server, self.inbox, self.outbox), daemon=True),
            threading.Thread(target=self.read_errors, args=(self.server, self.errors), daemon=True),
        ]
        for reader in self.readers:
            reader.start()
        result = self.request(
            'initialize',
            {
                'processId': os.getpid(),
                'rootUri': to_uri(self.root),
                'rootPath': self.root,
                'workspaceFolders': [{'uri': to_uri(self.root), 'name': os.path.basename(self.root)}],
                'capabilities': {
                    'general': {'positionEncodings': ['utf-32']},
                    'workspace': {'configuration': True, 'workspaceFolders': True},
                    'textDocument': {
                        'definition': {'linkSupport': True},
                        'diagnostic': {},
                        'documentSymbol': {'hierarchicalDocumentSymbolSupport': True},
                        'hover': {'contentFormat': ['markdown', 'plaintext']},
                    },
                },
            },
        )
        # A column of the MCP server is an index into a str. LSP lets a server answer with utf-16 columns instead.
        encoding = ((result or {}).get('capabilities') or {}).get('positionEncoding') or 'utf-16'
        if encoding != 'utf-32':
            raise ToolError(f'this ty counts columns in {encoding}, and ty-lsp-mcp needs utf-32. Use a newer ty.')
        self.send({'method': 'initialized', 'params': {}})

    @staticmethod
    def write_messages(pipe, outbox):
        """Write until None. Only this thread waits when the relay does not read, so a call keeps its deadline."""
        try:
            with pipe:
                while (msg := outbox.get()) is not None:
                    pipe.write(frame({'jsonrpc': '2.0', **msg}))
                    pipe.flush()
        except BrokenPipeError:  # the relay stopped; read_answers reports it
            pass

    def read_answers(self, server, inbox, outbox):
        while True:
            raw, msg = read_frame(server.stdout)
            if raw is None:
                inbox.put(None)
                return
            if not isinstance(msg, dict):
                continue
            if 'method' not in msg:
                inbox.put(msg)
            elif 'id' in msg:
                if msg['method'] == 'workspace/configuration':  # for each folder, also a later one
                    self.folders.update(to_path(i['scopeUri']) for i in msg['params']['items'] if i.get('scopeUri'))
                outbox.put({'id': msg['id'], **self.answer(msg)})
            elif msg['method'] == 'window/showMessage' and msg['params'].get('type') == 1:
                if msg['params']['message'] not in self.problems:
                    self.problems.append(msg['params']['message'])
            elif msg['method'] == 'telemetry/event' and NOT_COMPARED in (msg.get('params') or {}):
                self.stale.append(msg['params'][NOT_COMPARED])

    @staticmethod
    def answer(msg):
        """The answer to a request from ty. No request may change a file, so workspace/applyEdit gets an error."""
        method = msg['method']
        if method == 'workspace/configuration':
            return {'result': [None] * len(msg['params']['items'])}
        if method in (
            'client/registerCapability',
            'client/unregisterCapability',
            'window/workDoneProgress/create',
        ) or method.endswith('/refresh'):
            return {'result': None}
        return {'error': {'code': -32601, 'message': f'{method} is not supported'}}

    @staticmethod
    def read_errors(server, errors):
        for line in server.stderr:
            text = line.decode(errors='replace')
            errors.append(text.rstrip())
            log(text)

    def send(self, msg):
        self.outbox.put(msg)

    def cancel(self):
        """End the call that runs. Another thread calls this."""
        self.cancelled.set()
        self.inbox.put({})  # wait_for reads the event before it waits, so it sees one of the two

    def request(self, method, params):
        for _ in range(3):
            self.next_id += 1
            self.send({'id': self.next_id, 'method': method, 'params': params})
            msg = self.wait_for(self.next_id, method)
            error = msg.get('error')
            if error is None:
                return msg.get('result')
            if error.get('code') not in (-32801, -32802):  # content modified, server cancelled
                break
        raise ToolError(f'ty refused {method}: {error.get("message")}')

    def wait_for(self, wanted, method):
        while True:
            left = self.deadline - time.monotonic()
            if self.cancelled.is_set() or left <= 0:
                self.send({'method': '$/cancelRequest', 'params': {'id': wanted}})
                if self.cancelled.is_set():
                    raise Cancelled
                self.missed += 1
                if method == 'initialize':  # begin() stops it
                    raise ToolError(
                        f'ty did not start within {CALL_SECS} s and was stopped. The next call starts it '
                        'from the beginning.'
                    )
                if self.missed == MAX_MISSED:
                    self.stop(HURRY_SECS)
                    raise ToolError(
                        f'ty did not answer {MAX_MISSED} calls in a row and was stopped. The next call starts it again.'
                    )
                raise ToolError(
                    f'ty did not answer {method} within {CALL_SECS} s. It can still be reading the '
                    'project; call the tool again.'
                )
            try:
                msg = self.inbox.get(timeout=left)
            except queue.Empty:
                continue
            if msg is None:
                code = self.stop()
                raise ToolError(
                    '\n'.join(
                        [
                            f'ty stopped (exit code {code}) during {method}. The next call starts it '
                            'again. Its last messages:',
                            *(self.errors or ['(none)']),
                        ]
                    )
                )
            if msg.get('id') == wanted:  # else a late answer to a request that timed out, or cancel()
                self.missed = 0
                return msg

    def stop(self, secs=None):
        """End the relay, if it runs. Return its exit code."""
        if self.server is None:
            return None
        self.next_id += 1
        self.send({'id': self.next_id, 'method': 'shutdown'})
        self.send({'method': 'exit'})
        self.outbox.put(None)
        server, self.server, self.opened = self.server, None, set()
        code = None
        for force in (None, server.terminate, server.kill):
            if force is not None:
                force()
            try:
                code = server.wait(timeout=STOP_SECS if secs is None else secs)
                break
            except subprocess.TimeoutExpired:
                pass
        for reader, pipe in zip(self.readers, (server.stdout, server.stderr), strict=True):
            reader.join(timeout=1)
            if not reader.is_alive():
                pipe.close()
        return code

    def begin(self, received):
        """Start ty, if it does not run, for a call that came at this time."""
        self.deadline = received + CALL_SECS
        if self.deadline <= time.monotonic():
            raise ToolError(f'the calls before this one took more than {CALL_SECS} s. Call the tool again.')
        if self.server is not None and self.server.poll() is not None:
            self.stop()
        if self.server is None:
            try:
                self.start()
            except (ToolError, Cancelled):
                self.stop(HURRY_SECS)
                raise

    def end(self):
        """Close the documents of this call, so that ty does not keep them as open files."""
        for uri in self.opened:
            self.send({'method': 'textDocument/didClose', 'params': {'textDocument': {'uri': uri}}})
        self.opened = set()

    def open(self, path, text):
        """Open the document and return its uri."""
        uri = to_uri(path)
        if uri not in self.opened:
            self.opened.add(uri)
            self.send(
                {
                    'method': 'textDocument/didOpen',
                    'params': {'textDocument': {'uri': uri, 'languageId': 'python', 'version': 1, 'text': text}},
                }
            )
        return uri
