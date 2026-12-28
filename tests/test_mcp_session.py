import json
import os
import sys
import textwrap
import time
import unittest.mock
from collections import deque
from typing import cast

from mcp_support import Client
from support import FAKE_IO, Tree, write
from ty_lsp.mcp import session
from ty_lsp.mcp.session import ToolError, Ty
from ty_lsp.mcp.tools import Tools
from ty_lsp.messages import Message

# A stand-in for `ty server`. FAKE_MODE: `die` exits at the first request after initialize, with a line on
# stderr; `kill` gets a SIGKILL there; `silent` logs workspace/symbol and a cancellation, and does not answer them;
# `edit` first asks the client to change a file; `deaf` stops reading after initialize, logs its pid and ignores a
# SIGTERM; `utf-16` counts columns in that encoding; `uncompared` sends the notification of a relay that does not
# compare its folder; `complains` shows an error twice, and a warning; `slow-start` does not answer initialize.
FAKE_TY = FAKE_IO + textwrap.dedent("""\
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
""")


class TestWithAFakeTy(Tree):
    def tools(self, mode: str) -> Tools:
        env = unittest.mock.patch.dict(
            os.environ,
            TY_LSP_BIN=self.fake_ty(FAKE_TY),
            FAKE_MODE=mode,
            FAKE_LOG=self.p('log'),
            TY_LSP_MEMORY_MAX='off',
        )
        env.start()
        self.addCleanup(env.stop)
        tools = Tools(self.root)
        self.addCleanup(tools.ty.stop)
        return tools

    def logged(self, count: int) -> list[Message]:
        """The messages in the log of a `silent` ty, once there are count of them."""
        for _ in range(2000):
            if os.path.exists(self.p('log')):
                with open(self.p('log')) as f:
                    lines = f.read().split('\n')[:-1]
                if len(lines) >= count:
                    return [cast(Message, json.loads(line)) for line in lines]
            time.sleep(0.01)
        raise AssertionError(f'ty did not get {count} messages')

    def test_a_ty_that_stops_is_reported_and_started_again(self) -> None:
        tools = self.tools('die')
        for _ in range(2):
            with self.assertRaisesRegex(ToolError, r'exit code 7\) during workspace/symbol[\s\S]*out of coffee'):
                tools.call('references', {'symbol': 'x'})
            self.assertIsNone(tools.ty.server)

    def test_a_ty_that_a_signal_stopped_is_reported_with_the_memory_limit(self) -> None:
        with self.assertRaisesRegex(ToolError, 'signal 9 stopped ty. A memory limit can do that'):
            self.tools('kill').call('references', {'symbol': 'x'})

    def test_a_missing_ty_is_reported(self) -> None:
        tools = self.tools('die')
        with (
            unittest.mock.patch.dict(os.environ, TY_LSP_BIN='', PATH=self.root),
            self.assertRaisesRegex(ToolError, 'no ty binary'),
        ):
            tools.call('references', {'symbol': 'x'})

    def test_a_ty_that_does_not_answer_is_kept_for_the_next_call(self) -> None:
        tools = self.tools('silent')
        tools.ty.deadline = time.monotonic() + 20
        tools.ty.start()
        server = tools.ty.server
        with unittest.mock.patch.object(session, 'CALL_SECS', 0.3), self.assertRaisesRegex(ToolError, 'did not answer'):
            tools.call('references', {'symbol': 'x'})
        self.assertIs(tools.ty.server, server)
        assert server is not None
        self.assertIsNone(server.poll())

    def test_a_cancelled_call_ends_and_ty_is_told(self) -> None:
        tools = self.tools('silent')
        client = Client(self, tools)
        client.initialize()
        client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'x'}}, id=2)
        asked = self.logged(1)[0]
        client.send('notifications/cancelled', {'requestId': 2})
        client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'not a name'}}, id=3)
        self.assertEqual(client.answer()['id'], 3)
        self.assertEqual(self.logged(2)[1]['params'], {'id': asked['id']})

    def test_the_end_of_stdin_ends_a_call_that_runs(self) -> None:
        self.tools('silent')
        client = Client(self)
        client.initialize()
        client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'x'}}, id=2)
        self.logged(1)
        client.to.close()
        self.assertEqual(client.process.wait(timeout=session.CALL_SECS / 2), 0)
        self.assertEqual(client.back.read(), b'')

    def test_a_ty_that_does_not_read_blocks_no_call_and_no_stop(self) -> None:
        write(self.p('big.py'), '# filler\n' * 100000)  # more than the pipes to the relay and to ty hold
        tools = self.tools('deaf')
        began = time.monotonic()
        with unittest.mock.patch.object(session, 'CALL_SECS', 2), unittest.mock.patch.object(session, 'STOP_SECS', 1):
            for _ in range(2):
                with self.assertRaisesRegex(ToolError, 'did not answer'):
                    tools.call('diagnostics', {'file': 'big.py'})
            server = tools.ty.server
            tools.ty.stop()
        assert server is not None
        self.assertIsNotNone(server.poll())
        self.assertLess(time.monotonic() - began, 20)
        with open(self.p('log')) as f:
            self.assert_ends(int(f.read()))

    def test_a_call_that_waits_for_another_one_uses_its_own_time(self) -> None:
        tools = self.tools('silent')
        with self.assertRaisesRegex(ToolError, 'the calls before this one took more than 50 s'):
            tools.call('references', {'symbol': 'x'}, time.monotonic() - session.CALL_SECS)
        self.assertIsNone(tools.ty.server)
        client = Client(self, tools)
        client.initialize()
        client.ask('tools/call', {'name': 'references', 'arguments': {'symbol': 'not a name'}})  # starts ty
        with unittest.mock.patch.object(session, 'CALL_SECS', 2):
            began = time.monotonic()
            for i in (2, 3):
                client.send('tools/call', {'name': 'references', 'arguments': {'symbol': 'x'}}, id=i)
            self.assertEqual([client.answer()['id'] for _ in range(2)], [2, 3])
        self.assertLess(time.monotonic() - began, 3.5)

    def miss(self, tools: Tools, message: str) -> None:
        with unittest.mock.patch.object(session, 'CALL_SECS', 0.3), self.assertRaisesRegex(ToolError, message):
            tools.call('references', {'symbol': 'x'})

    def test_a_ty_that_misses_three_calls_in_a_row_is_started_again(self) -> None:
        write(self.p('a.py'))
        tools = self.tools('silent')
        servers = []
        for _ in range(2):
            self.assertEqual(tools.call('diagnostics', {'file': 'a.py'}), 'ty reports nothing for a.py')
            assert tools.ty.server is not None
            servers.append(tools.ty.server)
            for _ in range(2):
                self.miss(tools, 'call the tool again')
        self.assertIs(*servers)
        self.miss(tools, '3 calls in a row and was stopped')
        self.assertIsNotNone(servers[0].poll())
        self.assertEqual(tools.call('diagnostics', {'file': 'a.py'}), 'ty reports nothing for a.py')

    def test_a_ty_that_does_not_read_is_stopped_before_codex_gives_up(self) -> None:
        tools = self.tools('deaf')
        with self.assertRaisesRegex(ToolError, 'is not a Python name'):
            tools.call('references', {'symbol': 'not a name'})
        for _ in range(2):
            self.miss(tools, 'call the tool again')
        began = time.monotonic()
        self.miss(tools, '3 calls in a row and was stopped')
        self.assertLess(time.monotonic() - began, 9)  # Codex waits 10 s longer than CALL_SECS

    def test_an_error_that_ty_shows_is_named_once_and_a_warning_is_not(self) -> None:
        with self.assertRaises(ToolError) as caught:
            self.tools('complains').call('references', {'symbol': 'x'})
        self.assertEqual(str(caught.exception).split('\n')[1:], ['Note: ty reported an error since it started: broken'])

    def test_a_start_that_takes_too_long_says_that_it_begins_again(self) -> None:
        tools = self.tools('slow-start')
        began = time.monotonic()
        with (
            unittest.mock.patch.object(session, 'CALL_SECS', 0.5),
            self.assertRaisesRegex(ToolError, 'did not start within 0.5 s and was stopped'),
        ):
            tools.call('references', {'symbol': 'x'})
        self.assertIsNone(tools.ty.server)
        self.assertLess(time.monotonic() - began, 9)  # Codex waits 10 s longer than CALL_SECS

    def test_the_relay_is_read_also_when_nobody_reads_our_stderr(self) -> None:
        errors, closed = deque[str](), unittest.mock.Mock(**{'write.side_effect': BrokenPipeError})
        with unittest.mock.patch.object(sys, 'stderr', closed):
            Ty.read_errors(unittest.mock.Mock(stderr=[b'one\n', b'two\n']), errors)
        self.assertEqual(list(errors), ['one', 'two'])

    def test_a_ty_with_other_columns_is_refused(self) -> None:
        with self.assertRaisesRegex(ToolError, 'counts columns in utf-16'):
            self.tools('utf-16').call('references', {'symbol': 'x'})

    def test_an_answer_and_a_refusal_say_that_a_folder_is_not_compared(self) -> None:
        tools = self.tools('uncompared')
        note = rf'\nNote: {self.root} is too large to compare with the disk[^\n]*$'
        with self.assertRaisesRegex(ToolError, r'knows no symbol x[\s\S]*' + note):
            tools.call('references', {'symbol': 'x'})
        with unittest.mock.patch.object(tools, 'hover', return_value='int'):
            self.assertRegex(tools.call('hover', {}), '^int' + note)

    def test_a_file_change_that_ty_asks_for_is_refused(self) -> None:
        with self.assertRaisesRegex(ToolError, 'knows no symbol x'):
            self.tools('edit').call('references', {'symbol': 'x'})
        with open(self.p('log')) as f:
            self.assertEqual(json.load(f)['error']['code'], -32601)
