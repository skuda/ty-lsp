import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from support import FAKE_IO

sys.path.insert(0, str(ROOT := Path(__file__).resolve().parents[1]))

from benchmarks import session


class TestBenchmarks(unittest.TestCase):
    def test_table_in_readme(self) -> None:
        files = sorted((ROOT / 'benchmarks/results').glob('*.json'))
        table = subprocess.check_output([sys.executable, ROOT / 'benchmarks/report.py', *files], text=True)
        self.assertIn(table, (ROOT / 'README.md').read_text())

    def test_search_before_the_light_stage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            server = root / 'pyr/node_modules/.bin/pyright-langserver'
            server.parent.mkdir(parents=True)
            server.write_text(
                FAKE_IO
                + """
while True:
    msg = read()
    if msg['method'] == 'exit':
        sys.exit(0)
    if 'id' not in msg:
        continue
    result = None
    if msg['method'] == 'textDocument/references':
        params = msg['params']
        assert params['context']['includeDeclaration']
        result = [{'uri': params['textDocument']['uri'], 'range': {'start': params['position']}}]
    send({'id': msg['id'], 'result': result})
"""
            )
            server.chmod(0o755)
            source = root / 'ha/homeassistant/helpers/storage.py'
            source.parent.mkdir(parents=True)
            source.write_text('\nclass Store: pass\n')
            with (
                patch.dict(session.STAGES, medium=session.STAGES['medium'][:1]),
                patch.object(session.time, 'sleep'),
                patch.object(session, 'memory_mb', return_value=64),
                redirect_stdout(io.StringIO()),
            ):
                result = session.run(root, 'pyright', ['medium'])
            self.assertEqual(result['idle_mb'], 64)
            calls = result['calls']
            assert isinstance(calls, list)
            self.assertEqual(calls[0]['symbol'], 'Store')
            self.assertEqual(calls[0]['places'], [('homeassistant/helpers/storage.py', 1, 6)])
