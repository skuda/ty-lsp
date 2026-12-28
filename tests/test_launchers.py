import io
import json
import os
import subprocess
import sys

from support import BIN, FAKE_TY, PLUGIN, Tree, read_message
from ty_lsp import __version__
from ty_lsp.frames import frame


class TestLaunchers(Tree):
    def paths(self, name: str) -> tuple[str, str]:
        script = os.path.join(BIN, name)
        link = self.p(name)
        os.symlink(script, link)
        return script, link

    def start(self, command: list[str], data: bytes, **env: str) -> bytes:
        run = subprocess.run(
            command,
            check=False,
            input=data,
            capture_output=True,
            timeout=30,
            cwd=self.root,
            env={**os.environ, 'PYTHONPATH': '', **env},
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def check_relay(self, command: list[str], **env: str) -> None:
        data = frame({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
        data += frame({'jsonrpc': '2.0', 'method': 'exit'})
        out = self.start(
            command, data, TY_LSP_BIN=self.fake_ty(FAKE_TY), FAKE_LOG=self.p('log'), TY_LSP_MEMORY_MAX='off', **env
        )
        self.assertEqual(read_message(io.BytesIO(out))['id'], 1)

    def test_relay_launcher(self) -> None:
        for path in self.paths('ty-lsp-server'):
            with self.subTest(path=path):
                self.check_relay([path])

    def test_mcp_launcher(self) -> None:
        for path in self.paths('ty-lsp-mcp'):
            with self.subTest(path=path):
                out = self.start([path], b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')
                self.assertEqual(json.loads(out)['result']['serverInfo']['version'], __version__)

    def test_module(self) -> None:
        self.check_relay([sys.executable, '-m', 'ty_lsp'], PYTHONPATH=PLUGIN)

    def test_package_directory(self) -> None:
        package = os.path.join(PLUGIN, 'ty_lsp')
        for options in ([], ['-P']):
            with self.subTest(options=options):
                self.check_relay([sys.executable, *options, package])
