"""Ask the installed ty-lsp-mcp for the callers of a function in a new project.

    uv build
    uv run --isolated --no-project --with dist/*.whl --with ty checks/installed.py

It needs `ty-lsp-mcp` and `ty` on PATH, and it does not import the code in this tree."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REQUESTS = [
    {'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-11-25', 'capabilities': {}}},
    {'method': 'notifications/initialized'},
    {'id': 2, 'method': 'tools/call', 'params': {'name': 'callers', 'arguments': {'symbol': 'greet'}}},
]


def main() -> int:
    with tempfile.TemporaryDirectory() as root:
        Path(root, 'ty.toml').touch()
        Path(root, 'app.py').write_text('def greet(): ...\n\n\ndef run():\n    greet()\n')
        with subprocess.Popen(['ty-lsp-mcp', '--root', root], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as server:
            assert server.stdin is not None and server.stdout is not None
            for request in REQUESTS:
                server.stdin.write(json.dumps({'jsonrpc': '2.0', **request}).encode() + b'\n')
            server.stdin.flush()
            answers = [json.loads(server.stdout.readline()) for request in REQUESTS if 'id' in request]
            server.stdin.close()
    answer = answers[-1]['result']['content'][0]['text']
    print(answer)
    return 0 if 'app.py:5:5: in run: greet()' in answer else 1


if __name__ == '__main__':
    sys.exit(main())
