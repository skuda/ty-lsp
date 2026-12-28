"""Run one session on the Home Assistant checkout made by setup.sh (Linux).

python3 benchmarks/session.py DIR {ty,pyright} OUTPUT [--stages light medium heavy]
"""

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TypedDict, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/ty-lsp'))

from ty_lsp.frames import frame, notification, read_frame
from ty_lsp.messages import Json, Message, Object, Range
from ty_lsp.uris import to_uri

CAPABILITIES: Object = {
    'textDocument': {
        'references': {},
        'hover': {'contentFormat': ['markdown', 'plaintext']},
        'definition': {'linkSupport': True},
        'callHierarchy': {},
        'documentSymbol': {'hierarchicalDocumentSymbolSupport': True},
        'synchronization': {'didSave': True},
        'publishDiagnostics': {},
    },
    'workspace': {'configuration': True, 'workspaceFolders': True, 'symbol': {}},
}

# Method, file under homeassistant/ (or query), pattern with the symbol in group 1.
REFERENCES = 'textDocument/references'
CALLERS = 'callHierarchy/incomingCalls'
SEARCH = 'workspace/symbol'
type Operation = tuple[str, str, str]
LIGHT: list[Operation] = []
for file, patterns in {
    'components/hue/light.py': (r'^async def (async_setup_entry)', r'config_entry: (\w+)'),
    'components/light/entity.py': (r'^class (LightEntity)\b', r'^class \w+\((\w+)'),
    'helpers/storage.py': (r'^class (Store)\b', r'^    async def (async_load)\b'),
    'config_entries.py': (r'^class (ConfigEntry)\b', r'^class (ConfigFlow)\b'),
    'components/mqtt/sensor.py': (r'^class (MqttSensor)\b', r'^class \w+\(\w+, (\w+)'),
}.items():
    LIGHT.append(('textDocument/documentSymbol', file, ''))
    for pattern in patterns:
        LIGHT.append(('textDocument/hover', file, pattern))
        LIGHT.append(('textDocument/definition', file, pattern))

STAGES: dict[str, list[Operation]] = {
    'light': LIGHT,
    'medium': [
        (REFERENCES, 'helpers/storage.py', r'^class (Store)\b'),
        (REFERENCES, 'helpers/event.py', r'^def (async_track_time_interval)\b'),
        (REFERENCES, 'helpers/update_coordinator.py', r'^class (DataUpdateCoordinator)\b'),
        (REFERENCES, 'helpers/device_registry.py', r'^class (DeviceInfo)\b'),
        (REFERENCES, 'config_entries.py', r'^class (ConfigEntry)\b'),
        (REFERENCES, 'core.py', r'^class (HomeAssistant)\b'),
        (CALLERS, 'helpers/aiohttp_client.py', r'^def (async_get_clientsession)\b'),
        (CALLERS, 'helpers/event.py', r'^def (async_track_time_interval)\b'),
        (SEARCH, 'DataUpdateCoordinator', ''),
        (SEARCH, 'HueLight', ''),
    ],
    'heavy': [
        (REFERENCES, 'core.py', r'^    def (async_create_task)\b'),
        (REFERENCES, 'core.py', r'^    def (async_add_executor_job)\b'),
        (REFERENCES, 'config_entries.py', r'^    (runtime_data): '),
        (REFERENCES, 'config_entries.py', r'^    (data): '),
        (REFERENCES, 'helpers/entity.py', r'^    def (name)\(self\)'),
        (REFERENCES, 'helpers/entity.py', r'^    def (state)\(self\)'),
        (REFERENCES, 'helpers/entity.py', r'^    def (available)\(self\)'),
        (REFERENCES, 'helpers/entity.py', r'^    def (is_on)\(self\)'),
        (REFERENCES, 'helpers/entity.py', r'^    async def (async_turn_on)\b'),
        (REFERENCES, 'helpers/storage.py', r'^    async def (async_load)\b'),
        (REFERENCES, 'components/sensor/entity.py', r'^    def (native_value)\(self\)'),
        (REFERENCES, 'components/hue/light.py', r'^async def (async_setup_entry)\b'),
    ],
}


def memory_mb(pid: int) -> float:
    """Pss plus SwapPss in MiB for the server and its descendants."""
    children: dict[int, list[int]] = {}
    for name in os.listdir('/proc'):
        if name.isdigit():
            try:
                stat = Path('/proc', name, 'stat').read_bytes()
                parent = int(stat.rsplit(b')', 1)[1].split()[1])
                children.setdefault(parent, []).append(int(name))
            except OSError:
                continue  # A process can end between the directory listing and the read.
    todo = [pid]
    kb = 0
    while todo:
        process = todo.pop()
        todo.extend(children.get(process, []))
        try:
            with Path('/proc', str(process), 'smaps_rollup').open() as rollup:
                for line in rollup:
                    if line.startswith(('Pss:', 'SwapPss:')):
                        kb += int(line.split()[1])
        except (ProcessLookupError, FileNotFoundError):
            continue
    return kb / 1024


class Location(TypedDict):
    uri: str
    range: Range


class Client:
    def __init__(self, process: subprocess.Popen[bytes], root: Path) -> None:
        self.process = process
        self.root = root
        self.opened: set[str] = set()
        self.lock = threading.Lock()
        self.listed = threading.Event()
        self.replies = queue.Queue[Message | None]()
        self.number = 0
        threading.Thread(target=self.read, daemon=True).start()
        uri = to_uri(str(root))
        params: Object = {
            'processId': os.getpid(),
            'rootUri': uri,
            'rootPath': str(root),
            'capabilities': CAPABILITIES,
            'workspaceFolders': [{'uri': uri, 'name': 'core'}],
        }
        reply, _ = self.request('initialize', params)
        if 'error' in reply:
            sys.exit(f'initialize failed: {reply["error"]}')
        self.send(notification('initialized', {}))

    def send(self, data: bytes) -> None:
        with self.lock:
            assert self.process.stdin is not None
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def read(self) -> None:
        assert self.process.stdout is not None
        try:
            while True:
                _, msg = read_frame(self.process.stdout)
                if msg is None:
                    return
                params = msg.get('params') or {}
                if 'method' in msg and 'id' in msg:
                    result: Json = None
                    if msg['method'] == 'workspace/configuration':
                        result = [None] * len(cast(list[Json], params['items']))
                    self.send(frame({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}))
                elif msg.get('method') == 'window/logMessage':
                    if re.match(r'Found \d+ source file|No source', str(params['message'])):
                        self.listed.set()
                elif 'id' in msg:
                    self.replies.put(msg)
        finally:
            self.replies.put(None)

    def request(self, method: str, params: Object | None) -> tuple[Message, float]:
        self.number += 1
        start = time.monotonic()
        self.send(frame({'jsonrpc': '2.0', 'id': self.number, 'method': method, 'params': params}))
        while True:
            try:
                reply = self.replies.get(timeout=max(0, start + 60 - time.monotonic()))
            except queue.Empty:
                self.send(notification('$/cancelRequest', {'id': self.number}))
                reply = Message(error={'message': 'no answer in 60 s'})
                break
            if reply is None:
                sys.exit(f'Server ended during {method}')
            if reply.get('id') == self.number:  # Skip late answers to cancelled requests.
                break
        return reply, time.monotonic() - start

    def operation(self, stage: str, method: str, name: str, pattern: str) -> dict[str, object]:
        params: Object
        if method == SEARCH:
            symbol = name
            params = {'query': name}
        else:
            path = self.root / 'homeassistant' / name
            text = path.read_text(encoding='utf-8')
            uri = to_uri(str(path))
            if uri not in self.opened:
                self.opened.add(uri)
                doc = {'uri': uri, 'languageId': 'python', 'version': 1, 'text': text}
                self.send(notification('textDocument/didOpen', {'textDocument': doc}))
            params = {'textDocument': {'uri': uri}}
            symbol = path.name
            if pattern:
                match = re.search(pattern, text, re.MULTILINE)
                if not match:
                    sys.exit(f'{path}: no match for {pattern}')
                symbol = match[1]
                before = text[: match.start(1)]
                params['position'] = {'line': before.count('\n'), 'character': len(before.rpartition('\n')[2])}
            if method == REFERENCES:
                params['context'] = {'includeDeclaration': True}

        if method == CALLERS:
            reply, secs = self.request('textDocument/prepareCallHierarchy', params)
            items = reply.get('result')
            if isinstance(items, list) and items:
                reply, more = self.request(method, {'item': items[0]})
                secs += more
        else:
            reply, secs = self.request(method, params)
        result = reply.get('result')
        call: dict[str, object] = {
            'stage': stage,
            'method': method.split('/')[1],
            'symbol': symbol,
            'secs': round(secs, 2),
            'n': len(result) if isinstance(result, list) else int(bool(result)),
            'error': reply.get('error'),
        }
        if method == REFERENCES:
            places = set[tuple[str, int, int]]()
            prefix = to_uri(str(self.root)) + '/'
            for location in cast(list[Location], result or []):
                start = location['range']['start']
                places.add((location['uri'].removeprefix(prefix), start['line'], start['character']))
            call['places'] = sorted(places)
        return call


def measure(client: Client, server: str, stages: list[str]) -> dict[str, object]:
    calls: list[dict[str, object]] = []
    peaks: dict[str, int] = {}
    stop = threading.Event()
    stage = stages[0]

    def sample() -> None:
        while not stop.is_set():
            mb = round(memory_mb(client.process.pid))
            peaks[stage] = max(peaks.get(stage, 0), mb)
            stop.wait(0.5)

    sampler = threading.Thread(target=sample)
    sampler.start()
    try:
        for stage in stages:
            for operation in STAGES[stage]:
                call = client.operation(stage, *operation)
                calls.append(call)
                print(stage, call['method'], call['symbol'], call['secs'], call['error'] or '', flush=True)
            time.sleep(3)
            if stage == 'light' and stage != stages[-1]:
                time.sleep(10)
                if server == 'pyright':
                    client.listed.wait(170)
        stage = 'idle'
        time.sleep(30)
        idle = round(memory_mb(client.process.pid))
    finally:
        stop.set()
        sampler.join()
    return {'server': server, 'peak_mb': peaks, 'idle_mb': idle, 'calls': calls}


def run(directory: Path, server: str, stages: list[str]) -> dict[str, object]:
    root = (directory / 'ha').resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith('TY_LSP_') and k != 'PYTHONPATH'}
    env.update(VIRTUAL_ENV=str(root / '.venv'), PATH=f'{root}/.venv/bin:{directory}/node/bin:{env["PATH"]}')
    if server == 'ty':
        env['TY_LSP_BIN'] = str(directory / 'ty15/bin/ty')
        command = [str(Path(__file__).resolve().parents[1] / 'plugins/ty-lsp/bin/ty-lsp-server')]
    else:
        command = [str(directory / 'pyr/node_modules/.bin/pyright-langserver'), '--stdio']
    with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            client = Client(process, root)
            result = measure(client, server, stages)
            client.request('shutdown', None)
            client.send(frame({'jsonrpc': '2.0', 'method': 'exit'}))
            process.wait(15)
            return result
        except BrokenPipeError:
            sys.exit('Server ended before the session finished')
        finally:
            if process.poll() is None:
                process.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', type=Path)
    parser.add_argument('server', choices=['ty', 'pyright'])
    parser.add_argument('output', type=Path)
    parser.add_argument('--stages', choices=STAGES, nargs='+', default=list(STAGES))
    args = parser.parse_args()
    if not sys.platform.startswith('linux'):
        parser.error('memory sampling requires Linux')
    if len(set(args.stages)) != len(args.stages):
        parser.error('specify each stage at most once')
    result = run(args.directory.resolve(), args.server, args.stages)
    args.output.write_text(json.dumps(result) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
