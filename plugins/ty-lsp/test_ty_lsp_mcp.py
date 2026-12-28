#!/usr/bin/env python3
"""Tests for bin/ty-lsp-mcp. Run directly: python3 test_ty_lsp_mcp.py

The TestWithTy tests need a real ty (TY_LSP_TEST_BIN, else `ty` on PATH) and skip without one.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import unittest
import unittest.mock

from support import BIN, FAKE_IO, Tree, load, write

SCRIPT = os.path.join(BIN, 'ty-lsp-mcp')
mcp = load('ty-lsp-mcp')

TY = os.environ.get('TY_LSP_TEST_BIN') or shutil.which('ty')
MODERN_META = {'io.modelcontextprotocol/protocolVersion': '2026-07-28',
               'io.modelcontextprotocol/clientCapabilities': {}}

# A stand-in for `ty server`. FAKE_MODE: `die` exits at the first request after initialize, with a line on
# stderr; `kill` gets a SIGKILL there; `silent` logs workspace/symbol and a cancellation, and does not answer them;
# `edit` first asks the client to change a file; `deaf` stops reading after initialize, logs its pid and ignores a
# SIGTERM; `utf-16` counts columns in that encoding; `uncompared` sends the notification of a relay that does not
# compare its folder; `complains` shows an error twice, and a warning; `slow-start` does not answer initialize.
FAKE_TY = FAKE_IO + textwrap.dedent('''\
    mode = os.environ['FAKE_MODE']
    if mode == 'deaf':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open(os.environ['FAKE_LOG'], 'w') as log:
            log.write(str(os.getpid()))
    while True:
        msg = read()
        method = msg.get('method')
        if method == 'initialize' and mode != 'slow-start':
            encoding = 'utf-16' if mode == 'utf-16' else 'utf-32'
            send({'id': msg['id'], 'result': {'capabilities': {'positionEncoding': encoding}}})
            if mode == 'deaf':
                time.sleep(60)
                sys.exit(4)
        elif method == 'exit':
            sys.exit(0)
        elif method in ('$/cancelRequest', 'workspace/symbol') and mode == 'silent':
            with open(os.environ['FAKE_LOG'], 'a') as log:
                log.write(json.dumps(msg) + '\\n')
        elif method == 'textDocument/diagnostic':
            send({'id': msg['id'], 'result': {'items': []}})
        elif method == 'workspace/symbol':
            if mode == 'die':
                sys.stderr.write('out of coffee\\n'); sys.exit(7)
            if mode == 'kill':
                os.kill(os.getpid(), 9)
            if mode == 'uncompared':
                send({'method': 'telemetry/event', 'params': {'tyLspNotCompared': os.getcwd()}})
            for kind, text in ((1, 'broken'), (2, 'odd'), (1, 'broken')) if mode == 'complains' else ():
                send({'method': 'window/showMessage', 'params': {'type': kind, 'message': text}})
            if mode == 'edit':
                send({'id': 'e1', 'method': 'workspace/applyEdit', 'params': {'edit': {}}})
                open(os.environ['FAKE_LOG'], 'w').write(json.dumps(read()))
            send({'id': msg['id'], 'result': []})
''')


class Client:
    """The agent's side of a server: one in this process, or the script in a process of its own."""

    def __init__(self, test, tools=None, **script):
        if tools is None:
            self.process = subprocess.Popen([sys.executable, SCRIPT, '--root', test.root], stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **script)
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
                    mcp.Server(tools, inp, out).serve()
            thread = threading.Thread(target=serve)
            thread.start()
            test.addCleanup(thread.join)
        test.addCleanup(self.back.close)
        test.addCleanup(self.to.close)

    def send(self, method, params=None, **more):
        """Send a request with id=, or else a notification."""
        self.raw(json.dumps({'jsonrpc': '2.0', 'method': method, **({} if params is None else {'params': params}),
                             **more}).encode())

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


class TestProtocol(Tree):
    """None of these messages starts ty."""

    def setUp(self):
        super().setUp()
        self.tools = mcp.Tools(self.root)
        self.client = Client(self, self.tools)

    def test_initialize_gives_a_known_revision_back_and_else_the_newest_legacy_one(self):
        for asked, expected in (('2024-11-05', '2024-11-05'), ('2025-06-18', '2025-06-18'),
                                ('1999-01-01', '2025-11-25')):
            with self.subTest(asked=asked):
                result = self.client.initialize(asked)
                self.assertEqual((result['protocolVersion'], result['capabilities']), (expected, {'tools': {}}))

    def test_discover_and_list_of_the_modern_revision(self):
        result = self.client.ask('server/discover', {'_meta': MODERN_META})['result']
        self.assertEqual((result['resultType'], result['supportedVersions']), ('complete', ['2026-07-28']))
        result = self.client.ask('tools/list', {'_meta': MODERN_META})['result']
        self.assertEqual((result['resultType'], result['cacheScope']), ('complete', 'public'))
        self.assertGreater(result['ttlMs'], 0)

    def test_unknown_revision_and_incomplete_meta_are_refused(self):
        version, capabilities = MODERN_META
        error = self.client.ask('tools/list', {'_meta': {**MODERN_META, version: '2030-01-01'}})['error']
        self.assertEqual(error['code'], -32022)
        self.assertEqual(error['data'], {'supported': ['2026-07-28'], 'requested': '2030-01-01'})
        self.client.initialize()
        for method, meta in (('tools/list', {version: '2026-07-28'}), ('tools/list', {capabilities: {}}),
                             ('tools/list', {capabilities: None}), ('tools/list', {version: None}),
                             ('tools/list', {**MODERN_META, version: [1]}),
                             ('tools/list', {**MODERN_META, capabilities: 'all'}), ('server/discover', {})):
            with self.subTest(method=method, meta=meta):
                self.assertEqual(self.client.ask(method, {'_meta': meta})['error']['code'], -32602)

    def test_a_request_without_a_revision_needs_an_initialize_before_it(self):
        self.assertEqual(self.client.ask('ping')['result'], {})
        self.assertEqual(self.client.ask('tools/list')['error']['code'], -32602)
        self.client.initialize()
        self.assertEqual(len(self.client.ask('tools/list')['result']['tools']), 5)
        self.assertEqual(self.client.ask('resources/list')['error']['code'], -32601)

    def test_the_version_is_that_of_the_plugin(self):
        with open(os.path.join(os.path.dirname(BIN), '.claude-plugin', 'plugin.json')) as f:
            self.assertEqual(json.load(f)['version'], mcp.VERSION)

    def test_every_tool_is_marked_read_only(self):
        tools = self.client.ask('tools/list', {'_meta': MODERN_META})['result']['tools']
        self.assertEqual([t['name'] for t in tools], ['callers', 'definition', 'diagnostics', 'hover', 'references'])
        for t in tools:
            self.assertTrue(t['annotations']['readOnlyHint'])
            self.assertTrue(callable(getattr(self.tools, t['name'])))

    def test_an_unexpected_failure_is_an_answer_and_not_the_end_of_the_server(self):
        self.client.initialize()
        with unittest.mock.patch.object(self.tools, 'call', side_effect=KeyError('range')), \
                unittest.mock.patch.object(mcp.sys, 'stderr', new_callable=io.StringIO) as err:
            error = self.client.ask('tools/call', {'name': 'hover', 'arguments': {'symbol': 'x'}})['error']
        self.assertEqual(error['code'], -32603)
        self.assertIn("KeyError: 'range'", error['message'])
        self.assertIn('Traceback', err.getvalue())
        self.assertEqual(self.client.ask('tools/call', {'name': 'hover'})['result']['isError'], True)

    def test_an_unexpected_failure_is_an_answer_also_when_nobody_reads_our_stderr(self):
        self.client.initialize()
        closed = unittest.mock.Mock(**{'write.side_effect': BrokenPipeError})
        for stderr in (closed, None):
            with self.subTest(stderr=stderr), unittest.mock.patch.object(mcp.sys, 'stderr', stderr), \
                    unittest.mock.patch.object(self.tools, 'call', side_effect=KeyError('range')):
                answer = self.client.ask('tools/call', {'name': 'hover', 'arguments': {'symbol': 'x'}})
                self.assertEqual(answer['error']['code'], -32603)
        self.assertEqual(self.client.ask('tools/call', {'name': 'hover'})['result']['isError'], True)

    def test_a_cancellation_with_a_value_that_is_no_id_ends_no_call(self):
        server = mcp.Server(self.tools, None, None)
        server.running = {'id': 1}
        server.calls.append(({'id': 1}, 0))
        for value in (True, 1.0, None, [1]):
            server.cancel(value)
        self.assertEqual((self.tools.ty.cancelled.is_set(), len(server.calls)), (False, 1))

    def test_a_malformed_message_gets_an_error_and_the_next_one_an_answer(self):
        self.client.initialize()
        for line, code, request_id in (
                ('{oops', -32700, None), ('[' * 100000, -32700, None), ('5', -32600, None), ('[]', -32600, None),
                ('{"id": 1}', -32600, None), ('{"id": null, "method": "ping"}', -32600, None),
                ('{"id": [1], "method": "ping"}', -32600, None), ('{"id": true, "method": "ping"}', -32600, None),
                ('{"id": 7, "method": "tools/list", "params": [1]}', -32602, 7),
                ('{"id": 7, "method": "tools/list", "params": {"_meta": [1]}}', -32602, 7),
                ('{"id": 7, "method": "tools/call", "params": {"name": []}}', -32602, 7)):
            with self.subTest(line=line[:60]):
                self.client.raw(line.encode())
                answer = self.client.answer()
                self.assertEqual((answer['error']['code'], answer['id']), (code, request_id))
                self.assertEqual(self.client.ask('ping')['result'], {})

    def test_a_notification_gets_no_answer(self):
        for method, params in (('notifications/initialized', None), ('notifications/cancelled', {'requestId': 9}),
                               ('notifications/cancelled', None), ('notifications/cancelled', [2])):
            self.client.send(method, params)
        self.assertEqual(self.client.ask('ping')['result'], {})

    def test_wrong_calls(self):
        self.client.initialize()
        self.assertEqual(self.client.ask('tools/call', {'name': 'edit', 'arguments': {}})['error']['code'], -32602)
        for arguments, message in ((None, 'symbol is missing'), ({}, 'symbol is missing'),
                                   ([], 'arguments must be an object'), ({'symbol': 1}, 'symbol must be a string'),
                                   ({'symbol': 'x', 'line': '3'}, 'line must be a whole number from 1'),
                                   ({'symbol': 'x', 'line': True}, 'line must be a whole number from 1'),
                                   ({'symbol': 'x', 'row': 3}, 'there is no argument row')):
            with self.subTest(arguments=arguments):
                result = self.client.ask('tools/call', {'name': 'hover', 'arguments': arguments})['result']
                self.assertEqual((result['isError'], result['content'][0]['text']), (True, message))
        self.assertIsNone(self.tools.ty.server)

    def test_messages_during_a_call(self):
        """The first call runs until it is cancelled. A ping is answered then, and no cancelled call is."""
        self.client.initialize()
        began, made = threading.Event(), []

        def call(name, arguments, received):
            made.append(arguments['symbol'])
            began.set()
            if arguments['symbol'] == 'slow':
                self.assertTrue(self.tools.ty.cancelled.wait(20))
                raise mcp.Cancelled
            return 'done'
        with unittest.mock.patch.object(self.tools, 'call', side_effect=call):
            for request_id, symbol in ((2, 'slow'), (3, 'dropped'), (4, 'last')):
                self.client.send('tools/call', {'name': 'hover', 'arguments': {'symbol': symbol}}, id=request_id)
            self.assertTrue(began.wait(20))
            self.assertEqual(self.client.ask('ping')['id'], 1)
            for request_id in (3, 2):
                self.client.send('notifications/cancelled', {'requestId': request_id})
            answer = self.client.answer()
        self.assertEqual((answer['id'], answer['result']['content'][0]['text']), (4, 'done'))
        self.assertEqual(made, ['slow', 'last'])


class TestWithAFakeTy(Tree):
    def tools(self, mode):
        env = unittest.mock.patch.dict(os.environ, TY_LSP_BIN=self.fake_ty(FAKE_TY), FAKE_MODE=mode,
                                       FAKE_LOG=self.p('log'), TY_LSP_MEMORY_MAX='off')
        env.start()
        self.addCleanup(env.stop)
        tools = mcp.Tools(self.root)
        self.addCleanup(tools.ty.stop)
        return tools

    def logged(self, count):
        """The messages in the log of a `silent` ty, once there are count of them."""
        for _ in range(2000):
            if os.path.exists(self.p('log')):
                with open(self.p('log')) as f:
                    lines = f.read().split('\n')[:-1]
                if len(lines) >= count:
                    return [json.loads(line) for line in lines]
            time.sleep(0.01)
        self.fail(f'ty did not get {count} messages')

    def test_a_ty_that_stops_is_reported_and_started_again(self):
        tools = self.tools('die')
        for _ in range(2):
            with self.assertRaisesRegex(mcp.ToolError, r'exit code 7\) during workspace/symbol[\s\S]*out of coffee'):
                tools.call('references', {'symbol': 'x'})
            self.assertIsNone(tools.ty.server)

    def test_a_ty_that_a_signal_stopped_is_reported_with_the_memory_limit(self):
        with self.assertRaisesRegex(mcp.ToolError, 'signal 9 stopped ty. A memory limit can do that'):
            self.tools('kill').call('references', {'symbol': 'x'})

    def test_a_missing_ty_is_reported(self):
        tools = self.tools('die')
        with unittest.mock.patch.dict(os.environ, TY_LSP_BIN='', PATH=self.root):
            with self.assertRaisesRegex(mcp.ToolError, 'no ty binary'):
                tools.call('references', {'symbol': 'x'})

    def test_a_ty_that_does_not_answer_is_kept_for_the_next_call(self):
        tools = self.tools('silent')
        tools.ty.deadline = time.monotonic() + 20
        tools.ty.start()
        server = tools.ty.server
        with unittest.mock.patch.object(mcp, 'CALL_SECS', 0.3), self.assertRaisesRegex(mcp.ToolError, 'did not answer'):
            tools.call('references', {'symbol': 'x'})
        self.assertIs(tools.ty.server, server)
        self.assertIsNone(server.poll())

    def test_a_cancelled_call_ends_and_ty_is_told(self):
        tools = self.tools('silent')
        client = Client(self, tools)
        client.initialize()
        client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'x'}}, id=2)
        asked = self.logged(1)[0]
        client.send('notifications/cancelled', {'requestId': 2})
        client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'not a name'}}, id=3)
        self.assertEqual(client.answer()['id'], 3)
        self.assertEqual(self.logged(2)[1]['params'], {'id': asked['id']})

    def test_the_end_of_stdin_ends_a_call_that_runs(self):
        self.tools('silent')
        client = Client(self)
        client.initialize()
        client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'x'}}, id=2)
        self.logged(1)
        client.to.close()
        self.assertEqual(client.process.wait(timeout=mcp.CALL_SECS / 2), 0)
        self.assertEqual(client.back.read(), b'')

    def test_a_ty_that_does_not_read_blocks_no_call_and_no_stop(self):
        write(self.p('big.py'), '# filler\n' * 100000)  # more than the pipes to the relay and to ty hold
        tools = self.tools('deaf')
        began = time.monotonic()
        with unittest.mock.patch.object(mcp, 'CALL_SECS', 2), unittest.mock.patch.object(mcp, 'STOP_SECS', 1):
            for _ in range(2):
                with self.assertRaisesRegex(mcp.ToolError, 'did not answer'):
                    tools.call('diagnostics', {'file': 'big.py'})
            server = tools.ty.server
            tools.ty.stop()
        self.assertIsNotNone(server.poll())
        self.assertLess(time.monotonic() - began, 20)
        with open(self.p('log')) as f:
            self.assert_ends(int(f.read()))

    def test_a_call_that_waits_for_another_one_uses_its_own_time(self):
        tools = self.tools('silent')
        with self.assertRaisesRegex(mcp.ToolError, 'the calls before this one took more than 50 s'):
            tools.call('references', {'symbol': 'x'}, time.monotonic() - mcp.CALL_SECS)
        self.assertIsNone(tools.ty.server)
        client = Client(self, tools)
        client.initialize()
        client.ask('tools/call', {'name': 'references', 'arguments': {'symbol': 'not a name'}})  # starts ty
        with unittest.mock.patch.object(mcp, 'CALL_SECS', 2):
            began = time.monotonic()
            for i in (2, 3):
                client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'x'}}, id=i)
            self.assertEqual([client.answer()['id'] for _ in range(2)], [2, 3])
        self.assertLess(time.monotonic() - began, 3.5)

    def miss(self, tools, message):
        with unittest.mock.patch.object(mcp, 'CALL_SECS', 0.3), self.assertRaisesRegex(mcp.ToolError, message):
            tools.call('references', {'symbol': 'x'})

    def test_a_ty_that_misses_three_calls_in_a_row_is_started_again(self):
        write(self.p('a.py'))
        tools = self.tools('silent')
        servers = []
        for _ in range(2):
            self.assertEqual(tools.call('diagnostics', {'file': 'a.py'}), 'ty reports nothing for a.py')
            servers.append(tools.ty.server)
            for _ in range(2):
                self.miss(tools, 'call the tool again')
        self.assertIs(*servers)
        self.miss(tools, '3 calls in a row and was stopped')
        self.assertIsNotNone(servers[0].poll())
        self.assertEqual(tools.call('diagnostics', {'file': 'a.py'}), 'ty reports nothing for a.py')

    def test_a_ty_that_does_not_read_is_stopped_before_codex_gives_up(self):
        tools = self.tools('deaf')
        with self.assertRaisesRegex(mcp.ToolError, 'is not a Python name'):
            tools.call('references', {'symbol': 'not a name'})
        for _ in range(2):
            self.miss(tools, 'call the tool again')
        began = time.monotonic()
        self.miss(tools, '3 calls in a row and was stopped')
        self.assertLess(time.monotonic() - began, 9)  # Codex waits 10 s longer than CALL_SECS

    def test_an_error_that_ty_shows_is_named_once_and_a_warning_is_not(self):
        with self.assertRaises(mcp.ToolError) as caught:
            self.tools('complains').call('references', {'symbol': 'x'})
        self.assertEqual(str(caught.exception).split('\n')[1:], ['Note: ty reported an error since it started: broken'])

    def test_a_start_that_takes_too_long_says_that_it_begins_again(self):
        tools = self.tools('slow-start')
        began = time.monotonic()
        with unittest.mock.patch.object(mcp, 'CALL_SECS', 0.5), \
                self.assertRaisesRegex(mcp.ToolError, 'did not start within 0.5 s and was stopped'):
            tools.call('references', {'symbol': 'x'})
        self.assertIsNone(tools.ty.server)
        self.assertLess(time.monotonic() - began, 9)  # Codex waits 10 s longer than CALL_SECS

    def test_the_relay_is_read_also_when_nobody_reads_our_stderr(self):
        errors, closed = [], unittest.mock.Mock(**{'write.side_effect': BrokenPipeError})
        with unittest.mock.patch.object(mcp.sys, 'stderr', closed):
            mcp.Ty.read_errors(unittest.mock.Mock(stderr=[b'one\n', b'two\n']), errors)
        self.assertEqual(errors, ['one', 'two'])

    def test_a_ty_with_other_columns_is_refused(self):
        with self.assertRaisesRegex(mcp.ToolError, 'counts columns in utf-16'):
            self.tools('utf-16').call('references', {'symbol': 'x'})

    def test_an_answer_and_a_refusal_say_that_a_folder_is_not_compared(self):
        tools = self.tools('uncompared')
        note = rf'\nNote: {self.root} is too large to compare with the disk[^\n]*$'
        with self.assertRaisesRegex(mcp.ToolError, r'knows no symbol x[\s\S]*' + note):
            tools.call('references', {'symbol': 'x'})
        with unittest.mock.patch.object(tools, 'hover', return_value='int'):
            self.assertRegex(tools.call('hover', {}), '^int' + note)

    def test_a_file_change_that_ty_asks_for_is_refused(self):
        with self.assertRaisesRegex(mcp.ToolError, 'knows no symbol x'):
            self.tools('edit').call('references', {'symbol': 'x'})
        with open(self.p('log')) as f:
            self.assertEqual(json.load(f)['error']['code'], -32601)


@unittest.skipUnless(TY, 'no ty binary')
class TestWithTy(Tree):
    """A root without ty configuration above two ty projects, so ty gets two workspace folders."""

    def setUp(self):
        super().setUp()
        env = unittest.mock.patch.dict(os.environ, TY_LSP_BIN=TY, TY_LSP_MEMORY_MAX='off')
        env.start()
        self.addCleanup(env.stop)
        write(self.p('api', 'pyproject.toml'), '[tool.ty.src]\nexclude = ["skipped"]\n')
        write(self.p('client', 'ty.toml'))
        write(self.p('client', 'main.py'), 'def start() -> str:\n    return 1\n')
        write(self.p('api', 'pkg', '__init__.py'))
        write(self.p('api', 'pkg', 'defs.py'), 'def target(x: int) -> int:\n    return x\n')
        write(self.p('api', 'pkg', 'hints.py'), 'def quiet(unused):\n    return 1\n    print()\n')
        write(self.p('api', 'pkg', 'store.py'), textwrap.dedent('''\
            from pkg.defs import target


            class Store:
                def load(self, key: int) -> int:
                    """Load one."""
                    return target(key)


            class Other:
                def load(self) -> int:
                    return 0


            def run(thing) -> int:
                store = Store()
                thing.load(0)
                name = "😀"; store.load(1)
                return Other().load()
            '''))
        self.tools = mcp.Tools(self.root)
        self.addCleanup(self.tools.ty.stop)

    def call(self, name, **arguments):
        return self.tools.call(name, arguments).split('\n')

    def assertRefused(self, pattern, name, **arguments):
        with self.assertRaisesRegex(mcp.ToolError, pattern):
            self.call(name, **arguments)

    def test_references_by_name(self):
        self.assertEqual(self.call('references', symbol='target'), [
            'target: 3 places in 2 files. ' + mcp.UNTYPED,
            'api/pkg/defs.py:1:5: def target(x: int) -> int:',
            'api/pkg/store.py:1:22: from pkg.defs import target',
            'api/pkg/store.py:7:16: return target(key)',
            'Note: ty looks in one project only, here api. Others: client. To look in another one, find a use there '
            'with callers or a text search, and pass its file and line.'])

    def test_a_limit_says_what_it_left_out(self):
        got = self.call('references', symbol='target', limit=1)
        self.assertEqual((len(got), got[2]), (4, '... 2 more; pass a higher limit to see them'))

    def test_a_common_name_needs_a_longer_name_and_methods_are_not_mixed(self):
        for where in ({}, {'file': 'api/pkg/store.py'}):
            self.assertRefused(r'ambiguous in api/pkg/store.py[\s\S]*Store.load \(line 5\)\nOther.load \(line 11\)',
                               'references', symbol='load', **where)
        write(self.p('client', 'more.py'), 'def load() -> None: ...\n')
        self.assertRefused(r'3 definitions match load[\s\S]*client/more.py:1', 'references', symbol='load')
        for symbol in ('Store.load', 'pkg.store.Store.load'):
            with self.subTest(symbol=symbol):
                self.assertEqual(self.call('callers', symbol=symbol), [
                    f'{symbol}: 1 call. {mcp.UNTYPED}', 'api/pkg/store.py:18:23: in run: name = "😀"; store.load(1)',
                    'Note: ty has only these folders of the workspace: api, client. Files outside them can be '
                    'missing.'])
        self.assertRefused('No load is defined in Missing', 'callers', symbol='Missing.load')

    def test_a_symbol_without_a_call_says_what_is_not_listed(self):
        self.assertRegex(self.call('callers', symbol='run')[0], f'finds no call of run .*{mcp.UNTYPED}$')

    def test_an_unknown_symbol_says_which_folders_ty_reads(self):
        self.assertRefused(r'knows no symbol nothing[^\n]*\nNote: ty has only these folders of the workspace: api, '
                           r'client\. [^\n]*$', 'references', symbol='nothing')

    def test_another_ty_project_is_searched_from_a_use_in_it(self):
        write(self.p('client', 'ty.toml'), '[environment]\nextra-paths = ["../api"]\n')
        write(self.p('client', 'use.py'), 'from pkg.defs import target\ntarget(1)\n')
        self.assertNotIn('client/use.py:2:1: target(1)', self.call('references', symbol='target'))
        got = self.call('references', symbol='target', file='client/use.py', line=2)
        self.assertIn('client/use.py:2:1: target(1)', got)
        self.assertIn('one project only, here client. Others: api.', got[-1])

    def test_the_note_is_true_for_a_project_in_another_one_and_for_a_file_outside(self):
        for name in ('ws/ty.toml', 'ws/sub/ty.toml', 'ws/sub/a.py', 'out/b.py'):
            write(self.p(name), 'def f(): ...\nf()\n' if name.endswith('.py') else '')
        write(self.p('ws', 'use.py'), 'from sub.a import f\nf()\n')
        tools = mcp.Tools(self.p('ws'))
        self.addCleanup(tools.ty.stop)
        note = f'project only, here that of {self.p("out", "b.py")}. Others: {self.p("ws")}.'
        self.assertIn(note, tools.call('references', {'symbol': 'f', 'file': self.p('out', 'b.py'), 'line': 1}))
        got = tools.call('references', {'symbol': 'f', 'file': 'sub/a.py'})
        self.assertIn(f'here sub. Others: {self.p("ws")}.', got)
        got = tools.call('references', {'symbol': 'f', 'file': 'use.py', 'line': 2})
        self.assertIn('\nsub/a.py:2:1: f()\n', got)
        self.assertIn(f'here {self.p("ws")}. Others: sub.', got)

    def test_a_workspace_that_is_one_project_needs_no_note(self):
        tools = mcp.Tools(self.p('api'))
        self.addCleanup(tools.ty.stop)
        self.assertNotIn('Note', tools.call('references', {'symbol': 'target'}))
        self.assertNotIn('Note', tools.call('callers', {'symbol': 'target'}))

    def test_a_broken_configuration_is_named_in_each_answer(self):
        write(self.p('client', 'ty.toml'), '[environment]\npython-version = "nonsense"\n')
        problem = 'Note: ty reported an error since it started: Failed to load project for workspace .*client'
        self.assertRegex(self.call('diagnostics', file='client/main.py')[-1], problem)
        self.assertRefused('knows no symbol nothing[\\s\\S]*' + problem, 'references', symbol='nothing')

    def test_a_cut_line_is_marked(self):
        write(self.p('api', 'pkg', 'long.py'), f'def wide({", ".join(f"arg{i}: int" for i in range(30))}): ...\n')
        self.assertRegex(self.call('definition', symbol='wide')[1], r'^1\| def wide.{192} \[cut\]$')
        self.assertRegex(self.call('references', symbol='wide')[1], r'def wide.* \[cut\]$')

    def test_a_place_that_two_projects_have_is_listed_once(self):
        write(self.p('ty.toml'))
        for name in ('one', 'two'):
            write(self.p('api', 'pkg', f'{name}.py'), 'def twice() -> int: return 1\n')
        self.call('diagnostics', file='api/pkg/one.py')
        self.assertRefused('^2 definitions match twice', 'references', symbol='twice')

    def test_a_module_is_not_taken_for_the_first_name_in_it(self):
        write(self.p('api', 'pkg', 'first.py'), 'first = 1\n')
        write(self.p('api', 'pkg', 'mods.py'), 'from pkg import first\n')
        self.assertEqual(self.call('definition', symbol='pkg.first', file='api/pkg/mods.py', line=1)[0],
                         'api/pkg/first.py:1-1')

    def test_a_use_is_found_by_file_and_line(self):
        self.assertEqual(self.call('definition', symbol='load', file='api/pkg/store.py', line=18)[:2],
                         ['api/pkg/store.py:5-7', '5|     def load(self, key: int) -> int:'])
        self.assertRefused('has no load', 'definition', symbol='load', file='api/pkg/store.py', line=1)
        self.assertRefused('has 20 lines', 'definition', symbol='load', file='api/pkg/store.py', line=99)

    def test_a_line_with_the_name_more_than_once(self):
        write(self.p('api', 'pkg', 'uses.py'), textwrap.dedent('''\
            from pkg.store import Other, Store


            def two(other: Other, store: Store):
                other.load(); store.load(1)
                print("load", store.load(2))  # load
                return dict(load=1)
            '''))
        use = {'file': 'api/pkg/uses.py', 'line': 5}
        self.assertRefused(r'more than one symbol. Pass column:\ncolumn 11: Other.load in api/pkg/store.py:11\n'
                           r'column 25: Store.load in api/pkg/store.py:5$', 'definition', symbol='load', **use)
        for symbol, column in (('Store.load', None), ('store.load', None), ('load', 25), ('load', 28)):
            with self.subTest(symbol=symbol, column=column):
                place = use if column is None else {**use, 'column': column}
                self.assertEqual(self.call('definition', symbol=symbol, **place)[0], 'api/pkg/store.py:5-7')
        self.assertRefused('has no load at column 24', 'definition', symbol='load', column=24, **use)
        self.assertRefused('column needs line', 'definition', symbol='load', column=24)
        got = self.call('definition', symbol='load', file='api/pkg/uses.py', line=6)
        self.assertEqual((got[0], got[-1]), (
            'api/pkg/store.py:5-7', 'Note: line 6 of api/pkg/uses.py has load 3 times; this answer is for column 25: '
                                    'Store.load in api/pkg/store.py:5.'))

    def test_a_use_of_another_symbol_is_not_given_for_a_qualified_name(self):
        use = {'file': 'api/pkg/store.py', 'line': 19}
        self.assertRefused(r'load on line 19 of api/pkg/store.py is not Store.load[\s\S]*Other.load in', 'callers',
                           symbol='Store.load', **use)
        self.assertIn('1 call', self.call('callers', symbol='Other.load', **use)[0])
        self.assertRefused('ty does not resolve load on line 17', 'callers', symbol='Store.load',
                           file='api/pkg/store.py', line=17)

    def test_a_qualified_name_in_a_comment_or_a_string_does_not_hide_the_use(self):
        write(self.p('api', 'pkg', 'said.py'), textwrap.dedent('''\
            from pkg.store import Other, Store


            def two(other: Other, store: Store):
                store.load(1)  # Store.load
                print("Store.load", other.load(), store.load(2))
                other.load()  # Store.load
            '''))
        for line in (5, 6):
            self.assertEqual(self.call('definition', symbol='Store.load', file='api/pkg/said.py', line=line)[0],
                             'api/pkg/store.py:5-7')
        self.assertRefused('is not Store.load', 'definition', symbol='Store.load', file='api/pkg/said.py', line=7)

    def test_a_call_reads_a_file_once(self):
        with unittest.mock.patch.object(mcp.lsp, 'read_text', wraps=mcp.lsp.read_text) as read:
            self.call('references', symbol='target', file='api/pkg/store.py', line=7)
        paths = [c.args[0] for c in read.call_args_list]
        self.assertEqual(sorted(paths), [self.p('api', 'pkg', 'defs.py'), self.p('api', 'pkg', 'store.py')])

    def test_a_class_between_two_names_is_not_skipped(self):
        write(self.p('api', 'pkg', 'outer.py'), 'class Store:\n    class Inner:\n        def load(self): ...\n')
        self.assertEqual(self.call('definition', symbol='Store.load')[0], 'api/pkg/store.py:5-7')
        self.assertEqual(self.call('definition', symbol='Store.Inner.load')[0], 'api/pkg/outer.py:3-3')
        with unittest.mock.patch.object(mcp, 'MAX_CHECKED', 1):
            self.assertRefused('3 definitions can match Store.load', 'definition', symbol='Store.load')

    def test_hover_has_the_signature_and_the_docstring(self):
        text = '\n'.join(self.call('hover', symbol='Store.load'))
        self.assertIn('key: int', text)
        self.assertIn('Load one.', text)

    def test_a_form_feed_does_not_shift_lines(self):
        write(self.p('api', 'pkg', 'feed.py'), 'A = 1\n\x0c\ndef late():\n    return A\n')
        self.assertEqual(self.call('references', symbol='late')[1], 'api/pkg/feed.py:3:5: def late():')

    def test_diagnostics_of_a_file_that_no_call_opened_before(self):
        got = self.call('diagnostics', file='client/main.py')
        self.assertEqual(got[0], 'client/main.py: 1 diagnostic')
        self.assertRegex(got[1], r'^2:12: error\[[a-z-]+\] ')
        self.assertEqual(self.call('diagnostics', file=self.p('api', 'pkg', 'defs.py')),
                         ['ty reports nothing for api/pkg/defs.py'])

    def test_hints_for_an_editor_are_left_out(self):
        self.assertEqual(self.call('diagnostics', file='api/pkg/hints.py'), ['ty reports nothing for api/pkg/hints.py'])

    def test_files_changed_between_calls_are_seen(self):
        self.assertIn('1 call.', self.call('callers', symbol='target')[0])
        write(self.p('api', 'pkg', 'new.py'), 'from pkg.defs import target\n\ntarget("x")\n')
        self.assertEqual(self.call('callers', symbol='target')[1],
                         'api/pkg/new.py:3:1: in the module body: target("x")')
        self.assertEqual(self.call('diagnostics', file='api/pkg/new.py')[0], 'api/pkg/new.py: 1 diagnostic')
        write(self.p('api', 'pkg', 'new.py'), 'from pkg.defs import target\n\ntarget(12)\n')
        self.assertEqual(self.call('callers', symbol='target')[1],
                         'api/pkg/new.py:3:1: in the module body: target(12)')
        write(self.p('api', 'pkg', 'new.py'), 'x = 1\n')
        self.assertEqual(self.call('diagnostics', file='api/pkg/new.py'), ['ty reports nothing for api/pkg/new.py'])
        self.assertIn('1 call.', self.call('callers', symbol='target')[0])

    def test_a_call_closes_what_it_opened(self):
        with unittest.mock.patch.object(self.tools.ty, 'send', wraps=self.tools.ty.send) as send:
            self.call('references', symbol='target')
            self.assertRefused('has no load', 'definition', symbol='load', file='api/pkg/store.py', line=1)
        methods = [c.args[0].get('method') for c in send.call_args_list]
        self.assertEqual([methods.count('textDocument/didOpen'), methods.count('textDocument/didClose')], [2, 2])

    def test_files_that_cannot_be_asked_about(self):
        write(self.p('notes.txt'), 'x')
        self.assertRefused('not a Python file', 'diagnostics', file='notes.txt')
        self.assertRefused('does not exist', 'diagnostics', file='api/none.py')

    def test_over_stdio_and_everything_ends_with_stdin(self):
        client = Client(self)
        client.initialize()
        client.send('notifications/initialized')
        call = {'name': 'references', 'arguments': {'symbol': 'target'}}
        legacy = client.ask('tools/call', call)['result']
        modern = client.ask('tools/call', {**call, '_meta': MODERN_META})['result']
        client.to.close()
        self.assertEqual(client.process.wait(timeout=40), 0)
        self.assertEqual(client.back.read(), b'')
        self.assertNotIn(b'without proper shutdown', client.process.stderr.read())
        self.assertIn('target: 3 places in 2 files', legacy['content'][0]['text'])
        self.assertEqual((modern['content'], modern['resultType']), (legacy['content'], 'complete'))

    def test_ty_survives_a_client_that_answers_one_configuration_item(self):
        with unittest.mock.patch.object(mcp.Ty, 'answer', staticmethod(lambda msg: {'result': [{}]})):
            self.assertIn('3 places', self.call('references', symbol='target')[0])


if __name__ == '__main__':
    unittest.main()
