import contextlib
import io
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from typing import override
from unittest.mock import patch

from support import FAKE_IO, Tree, write

sys.path.insert(0, str(BENCHMARKS := Path(__file__).resolve().parents[1] / 'benchmarks'))

import session
from ty_lsp.mcp.lsp import REFERENCES

STORE = (REFERENCES, 'helpers/storage.py', r'^class (Store)\b')

# It answers a search with the place that the request names. The answer for a line 0 comes only after the client
# has cancelled the request.
SERVER = FAKE_IO + textwrap.dedent("""\
    while True:
        msg = read()
        if msg['method'] == '$/cancelRequest':
            send({'id': msg['params']['id'], 'result': None})
        elif msg['method'] == 'initialize':
            send({'id': msg['id'], 'result': {}})
        elif msg['method'] == 'textDocument/references':
            params = msg['params']
            assert params['context']['includeDeclaration']
            if params['position']['line']:
                place = {'uri': params['textDocument']['uri'], 'range': {'start': params['position']}}
                send({'id': msg['id'], 'result': [place]})
""")


class TestResults(unittest.TestCase):
    def test_table_in_the_pages(self) -> None:
        files = sorted((BENCHMARKS / 'results').glob('*.json'))
        table = subprocess.check_output([sys.executable, BENCHMARKS / 'report.py', *files], text=True)
        for page in ('README.md', 'docs/comparison.md'):
            with self.subTest(page):
                self.assertIn(table, (BENCHMARKS.parent / page).read_text())


class TestSession(Tree):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.server = self.fake_ty(SERVER, self.p('pyright/node_modules/.bin/pyright-langserver'))
        write(self.p('ha/homeassistant/helpers/storage.py'), 'first = 1\nclass Store: pass\n')
        self.enterContext(patch.dict(session.STAGES, medium=[STORE]))
        self.enterContext(patch.object(session.time, 'sleep'))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.memory = self.enterContext(patch.object(session, 'memory_mb', return_value=64))

    def run_session(self) -> session.Session:
        return session.run(Path(self.root), 'pyright', ['medium'])

    def test_a_session_without_the_light_stage(self) -> None:
        result = self.run_session()
        self.assertEqual((result['peak_mb'], result['idle_mb']), ({'medium': 64}, 64))
        self.assertEqual([call['symbol'] for call in result['calls']], ['Store'])
        self.assertEqual(result['calls'][0].get('places'), [('homeassistant/helpers/storage.py', 1, 6)])

    def test_a_late_answer_does_not_go_to_the_next_request(self) -> None:
        with subprocess.Popen([self.server], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            self.addCleanup(process.kill)
            client = session.Client(process, Path(self.p('ha')))
            with patch.object(session, 'REQUEST_SECS', 0):
                late = client.operation('medium', REFERENCES, 'helpers/storage.py', '^(first)')
            call = client.operation('medium', *STORE)
            process.kill()
        self.assertEqual((late['error'], late['n']), ('no answer in 0 s', 0))
        self.assertEqual((call['error'], call['n']), (None, 1))

    def test_a_failed_read_of_the_memory_ends_the_session(self) -> None:
        self.memory.side_effect = [PermissionError, 64]  # for the peak and for the idle time
        with self.assertRaises(PermissionError):
            self.run_session()

    def test_a_server_that_ends_is_reported(self) -> None:
        self.fake_ty(FAKE_IO + "send({'id': read()['id'], 'result': {}})\n", self.server)
        with self.assertRaisesRegex(SystemExit, 'Server ended'):
            self.run_session()

    def test_a_server_that_ends_in_the_idle_time_is_reported(self) -> None:
        self.enterContext(patch.object(subprocess.Popen, 'poll', return_value=1))
        with self.assertRaisesRegex(SystemExit, 'Server ended'):
            self.run_session()


@unittest.skipUnless(Path('/proc/self/smaps_rollup').exists(), 'no memory file in /proc')
class TestMemory(unittest.TestCase):
    def test_a_running_process(self) -> None:
        self.assertGreater(session.memory_mb(os.getpid()), 1)

    def test_a_process_that_ended_is_reported(self) -> None:
        with subprocess.Popen([sys.executable, '-c', '']) as process:
            pass
        with self.assertRaisesRegex(SystemExit, 'server ended'):
            session.memory_mb(process.pid)
