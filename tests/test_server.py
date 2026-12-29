import contextlib
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import termios
import textwrap
import threading
import time
import unittest
import unittest.mock
from typing import TextIO, cast

from support import BIN, FAKE_IO, FAKE_TY, SCRIPT, TY, TY_TABLE, Tree, did_open, initialize, read_message, write
from ty_lsp.executable import sha256_of
from ty_lsp.frames import frame
from ty_lsp.mcp.lsp import DOCUMENT_SYMBOL, Symbol
from ty_lsp.messages import Json, Message, Object
from ty_lsp.relay import Relay
from ty_lsp.server import copy_out
from ty_lsp.uris import to_uri


class TestCopyOut(unittest.TestCase):
    def end(self, code: int, stderr: TextIO) -> int:
        """Run copy_out for a ty that ended with this code; return the exit code of the relay."""
        ty = unittest.mock.Mock(stdout=io.BytesIO(), **{'wait.return_value': code})
        with (
            unittest.mock.patch.object(sys, 'stderr', stderr),
            unittest.mock.patch.object(os, '_exit') as leave,
            contextlib.suppress(BrokenPipeError),
        ):
            copy_out(ty, io.BytesIO(), Relay(io.BytesIO(), []), None)
        return cast(int, leave.call_args.args[0])

    def test_a_signal_is_named_and_only_a_sigkill_with_the_memory_limit(self) -> None:
        hint = ' A memory limit can do that; see TY_LSP_MEMORY_MAX.'
        for code, expected in (
            (-9, f'ty-lsp: signal 9 stopped ty.{hint}\n'),
            (-15, 'ty-lsp: signal 15 stopped ty.\n'),
            (0, ''),
            (7, ''),
        ):
            with self.subTest(code=code):
                stderr = io.StringIO()
                self.assertEqual(self.end(code, stderr), max(code, 0) if code >= 0 else 1)
                self.assertEqual(stderr.getvalue(), expected)

    def test_the_relay_ends_also_when_nobody_reads_its_stderr(self) -> None:
        self.assertEqual(self.end(-9, unittest.mock.Mock(**{'write.side_effect': BrokenPipeError})), 1)


class TestRelayEndToEnd(Tree):
    def start(self, source: str, change: str = 'pass', **env: str) -> subprocess.Popen[bytes]:
        """The relay as a process that got initialize. change is code that runs before its main(), with the modules
        relay, scan and server. A timer ends the relay, so that no test waits for it without a limit."""
        code = f'import sys\nfrom ty_lsp import relay, scan, server\n{change}\nsys.exit(server.main())\n'
        relay = subprocess.Popen(
            [sys.executable, '-c', code],
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(
                os.environ,
                PYTHONPATH=os.path.dirname(BIN),
                TY_LSP_BIN=self.fake_ty(source),
                TY_LSP_MEMORY_MAX='off',
                **env,
            ),
        )
        assert relay.stdin is not None and relay.stdout is not None and relay.stderr is not None
        timer = threading.Timer(30, relay.kill)
        timer.start()
        for end in (relay.stdin.close, relay.stdout.close, relay.stderr.close, relay.wait, relay.kill, timer.cancel):
            self.addCleanup(end)
        self.ask(relay, 'initialize', rootPath=self.root)
        return relay

    @staticmethod
    def ask(relay: subprocess.Popen[bytes], method: str, **params: Json) -> None:
        assert relay.stdin is not None
        relay.stdin.write(frame({'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params}))
        relay.stdin.flush()

    def answers(self, relay: subprocess.Popen[bytes], count: int) -> list[Message]:
        assert relay.stdout is not None
        return [read_message(relay.stdout) for _ in range(count)]

    def test_a_sigterm_while_ty_starts_ends_it(self) -> None:
        relay = self.start(
            '#!/bin/sh\nexec sleep 60\n',
            textwrap.dedent("""\
            import os, time
            first = server.die_with_parent
            def slow():
                os.write(2, b'%d\\n' % os.getpid())
                time.sleep(1)
                first()
            server.die_with_parent = slow
            """),
        )
        assert relay.stderr is not None
        pid = int(relay.stderr.readline())
        relay.terminate()
        relay.wait(timeout=20)
        self.assert_ends(pid)

    def test_ty_does_not_inherit_a_blocked_sigterm(self) -> None:
        relay = self.start(
            FAKE_IO
            + textwrap.dedent("""\
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            send({'id': read()['id'], 'result': {'blocked': [int(s) for s in blocked]}})
            read()
            """)
        )
        result = self.answers(relay, 1)[0]['result']
        assert isinstance(result, dict) and isinstance(result['blocked'], list)
        self.assertNotIn(signal.SIGTERM, result['blocked'])

    def test_a_sigterm_ends_a_ty_that_ignores_it(self) -> None:
        relay = self.start(
            FAKE_IO
            + textwrap.dedent("""\
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            send({'id': read()['id'], 'result': {'pid': os.getpid()}})
            send({'method': 'pid', 'params': os.getpid()})
            time.sleep(60)
            """)
        )
        pid = self.answers(relay, 2)[1]['params']
        assert isinstance(pid, int)
        relay.terminate()
        relay.wait(timeout=20)
        self.assert_ends(pid)

    def test_a_notification_of_the_relay_does_not_land_in_an_answer_of_ty(self) -> None:
        relay = self.start(
            FAKE_IO
            + textwrap.dedent("""\
            while True:
                msg = read()
                send({'id': msg['id'], 'result': 'x' * 3000000 if msg['method'] == 'large' else None})
            """),
            'scan.MAX_WATCHED = relay.MAX_WATCHED = 1',
            PYTHONUNBUFFERED='1',
        )
        self.answers(relay, 1)
        self.ask(relay, 'large')
        assert relay.stdout is not None and relay.stderr is not None
        while relay.poll() is None and fcntl.ioctl(relay.stdout, termios.FIONREAD, bytes(4)) == bytes(4):
            time.sleep(0.01)
        # The answer is larger than the pipe, so the relay's write of it now waits for a reader.
        for name in ('a.py', 'b.py'):
            write(self.p(name))
        self.ask(relay, 'small')
        self.assertIn(b'more than 1 entries', relay.stderr.readline())
        time.sleep(0.2)  # for the notification, which comes after that line
        self.assertEqual(
            [m.get('id', m.get('method')) for m in self.answers(relay, 3)], ['large', 'telemetry/event', 'small']
        )

    def test_jemalloc_default_and_user_settings(self) -> None:
        fake = self.fake_ty(
            '#!/usr/bin/env python3\nimport os\n'
            'open(os.environ["FAKE_LOG"], "w").write(os.environ["_RJEM_MALLOC_CONF"])\n'
        )
        env = dict(os.environ, TY_LSP_BIN=fake, TY_LSP_MEMORY_MAX='off', FAKE_LOG=self.p('fake.log'))
        env.pop('_RJEM_MALLOC_CONF', None)
        for value in (None, 'background_thread:false,stats_print:true', ''):
            with self.subTest(value=value):
                if value is not None:
                    env['_RJEM_MALLOC_CONF'] = value
                run = self.run_relay({'jsonrpc': '2.0', 'method': 'exit'}, env=env)
                self.assertEqual(run.returncode, 0, run.stderr)
                with open(self.p('fake.log')) as f:
                    self.assertEqual(f.read(), 'background_thread:true' if value is None else value)

    def test_venv_binary_starts_from_its_cache_copy(self) -> None:
        api = self.p('main', 'backend', 'api')
        write(os.path.join(api, 'pyproject.toml'), TY_TABLE)
        venv_ty = os.path.join(api, '.venv', 'bin', 'ty')
        self.fake_ty(FAKE_TY, venv_ty)
        env = {k: v for k, v in os.environ.items() if k != 'TY_LSP_BIN'}
        env.update(FAKE_LOG=self.p('fake.log'), FAKE_ARGV0=self.p('argv0'), XDG_CACHE_HOME=self.p('cache'))
        run = self.run_relay(
            initialize(self.p('main')),
            {'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'},
            {'jsonrpc': '2.0', 'method': 'exit'},
            env=env,
            cwd=self.p('main'),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(self.p('argv0')) as f:
            self.assertEqual(f.read(), self.p('cache', 'ty-lsp', sha256_of(venv_ty)[:16], 'ty'))

    def test_initialize_is_rewritten_and_folder_added_before_did_open(self) -> None:
        main_api, wt_api = self.p('main', 'backend', 'api'), self.p('wt', 'backend', 'api')
        for api in (main_api, wt_api):
            write(os.path.join(api, 'pyproject.toml'), TY_TABLE)
        fake = self.fake_ty(FAKE_TY)
        log = self.p('fake.log')
        run = self.run_relay(
            initialize(self.p('main')),
            {'jsonrpc': '2.0', 'method': 'initialized', 'params': {}},
            did_open(os.path.join(wt_api, 'x.py'), ''),
            {'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'},
            {'jsonrpc': '2.0', 'method': 'exit'},
            env=dict(os.environ, TY_LSP_BIN=fake, FAKE_LOG=log),
            cwd=self.p('main'),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(log) as f:
            got = [json.loads(line) for line in f]
        self.assertEqual(
            [m.get('method') for m in got],
            [
                'initialize',
                'initialized',
                'workspace/didChangeWorkspaceFolders',
                'textDocument/didOpen',
                'shutdown',
                'exit',
            ],
        )
        self.assertEqual(got[0]['params']['rootUri'], to_uri(main_api))
        self.assertEqual(got[2]['params']['event']['added'][0]['uri'], to_uri(wt_api))
        out = io.BytesIO(run.stdout)
        answers = [read_message(out) for _ in range(2)]
        self.assertEqual(answers[0]['result'], {'capabilities': {'textDocumentSync': {'openClose': True, 'change': 1}}})
        self.assertEqual(answers[1], {'jsonrpc': '2.0', 'id': 1, 'result': None})
        self.assertIn(b'"id":0', run.stdout.replace(b' ', b''))


@unittest.skipUnless(TY, 'no ty binary')
class TestWithTy(Tree):
    def test_an_open_document_follows_the_disk_and_the_client(self) -> None:
        path = self.p('defs.py')
        write(self.p('ty.toml'))
        write(path, 'def one(): ...\n')
        env = dict(os.environ, TY_LSP_BIN=str(TY), TY_LSP_MEMORY_MAX='off')
        with subprocess.Popen(
            [sys.executable, SCRIPT], env=env, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as server:
            limit = threading.Timer(60, server.terminate)  # ends a wait for an answer that does not come
            limit.start()
            self.addCleanup(limit.cancel)

            def send(message: Message) -> None:
                assert server.stdin is not None
                server.stdin.write(frame(message))
                server.stdin.flush()

            def answer(request: Message) -> object:
                assert server.stdout is not None
                send(request)
                while (reply := read_message(server.stdout)).get('id') != request['id'] or 'method' in reply:
                    pass
                return reply['result']

            def functions() -> list[str]:
                document: Object = {'textDocument': {'uri': to_uri(path)}}
                symbols = answer({'jsonrpc': '2.0', 'id': 1, 'method': DOCUMENT_SYMBOL, 'params': document})
                return [symbol['name'] for symbol in cast(list[Symbol], symbols)]

            result = cast(dict[str, Object], answer(initialize(self.root)))
            sync = result['capabilities']['textDocumentSync']
            self.assertEqual(sync['change'] if isinstance(sync, dict) else sync, 1)
            send({'jsonrpc': '2.0', 'method': 'initialized', 'params': {}})
            send(did_open(path, 'def one(): ...\n'))
            self.assertEqual(functions(), ['one'])
            write(path, 'def two(): ...\n')
            self.assertEqual(functions(), ['two'])
            os.remove(path)  # so that only the client has the next text
            document: Object = {'uri': to_uri(path), 'version': 2}
            changes: Object = {'textDocument': document, 'contentChanges': [{'text': 'def three(): ...\n'}]}
            send({'jsonrpc': '2.0', 'method': 'textDocument/didChange', 'params': changes})
            self.assertEqual(functions(), ['three'])
            answer({'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'})
            send({'jsonrpc': '2.0', 'method': 'exit'})
