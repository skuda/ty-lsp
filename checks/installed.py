"""Start both installed commands, and ask ty-lsp-mcp for the callers of a function in a new project.

    uv build --clear
    uv run --isolated --no-project --with dist/*.whl --with ty checks/installed.py

It needs the two commands and `ty` on PATH, and it does not import the code in this tree."""

import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

TIMEOUT = 120
REQUESTS = [
    {'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-11-25', 'capabilities': {}}},
    {'method': 'notifications/initialized'},
    {'id': 2, 'method': 'tools/call', 'params': {'name': 'callers', 'arguments': {'symbol': 'greet'}}},
]


def main() -> int:
    subprocess.run(['ty-lsp-server'], stdin=subprocess.DEVNULL, timeout=TIMEOUT, check=True)
    with tempfile.TemporaryDirectory() as root:
        Path(root, 'ty.toml').touch()
        Path(root, 'app.py').write_text('def greet(): ...\n\n\ndef run():\n    greet()\n')
        with subprocess.Popen(['ty-lsp-mcp', '--root', root], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as server:
            assert server.stdin is not None and server.stdout is not None
            watchdog = threading.Timer(TIMEOUT, server.kill)
            watchdog.daemon = True  # It must not keep the program alive after an error.
            watchdog.start()
            for request in REQUESTS:
                server.stdin.write(json.dumps({'jsonrpc': '2.0', **request}).encode() + b'\n')
            server.stdin.flush()
            answers = [json.loads(server.stdout.readline()) for request in REQUESTS if 'id' in request]
            server.stdin.close()
    result = answers[-1]['result']
    answer = result['content'][0]['text']
    print(answer)
    good = not result.get('isError') and 'app.py:5:5: in run: greet()' in answer
    return 0 if good and server.returncode == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
