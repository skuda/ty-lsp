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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NotRequired, TypedDict, cast

sys.path.insert(0, str(PLUGIN := Path(__file__).resolve().parents[1] / 'plugins/ty-lsp'))

from ty_lsp.frames import frame, notification, read_frame
from ty_lsp.mcp.lsp import (
    DEFINITION,
    DOCUMENT_SYMBOL,
    HOVER,
    INCOMING_CALLS,
    INITIALIZE,
    PREPARE_CALL_HIERARCHY,
    REFERENCES,
    WORKSPACE_SYMBOL,
    Location,
)
from ty_lsp.messages import Json, Message, Object
from ty_lsp.uris import to_path, to_uri

REQUEST_SECS = 60
PAUSE_SECS = {'light': 13, 'medium': 3, 'heavy': 3}  # after the operations of a stage, while the memory is still read
LIST_SECS = 170  # Pyright lists the files in the background. An earlier search gets a short answer without an error.
IDLE_SECS = 30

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

# The method, a file below homeassistant/ or the text of a search, and a pattern with the symbol in group 1.
type Operation = tuple[str, str, str]
LIGHT: list[Operation] = []
for file, patterns in {
    'components/hue/light.py': (r'^async def (async_setup_entry)', r'config_entry: (\w+)'),
    'components/light/entity.py': (r'^class (LightEntity)\b', r'^class \w+\((\w+)'),
    'helpers/storage.py': (r'^class (Store)\b', r'^    async def (async_load)\b'),
    'config_entries.py': (r'^class (ConfigEntry)\b', r'^class (ConfigFlow)\b'),
    'components/mqtt/sensor.py': (r'^class (MqttSensor)\b', r'^class \w+\(\w+, (\w+)'),
}.items():
    LIGHT.append((DOCUMENT_SYMBOL, file, ''))
    for pattern in patterns:
        LIGHT.append((HOVER, file, pattern))
        LIGHT.append((DEFINITION, file, pattern))

STAGES: dict[str, list[Operation]] = {
    'light': LIGHT,
    'medium': [
        (REFERENCES, 'helpers/storage.py', r'^class (Store)\b'),
        (REFERENCES, 'helpers/event.py', r'^def (async_track_time_interval)\b'),
        (REFERENCES, 'helpers/update_coordinator.py', r'^class (DataUpdateCoordinator)\b'),
        (REFERENCES, 'helpers/device_registry.py', r'^class (DeviceInfo)\b'),
        (REFERENCES, 'config_entries.py', r'^class (ConfigEntry)\b'),
        (REFERENCES, 'core.py', r'^class (HomeAssistant)\b'),
        (INCOMING_CALLS, 'helpers/aiohttp_client.py', r'^def (async_get_clientsession)\b'),
        (INCOMING_CALLS, 'helpers/event.py', r'^def (async_track_time_interval)\b'),
        (WORKSPACE_SYMBOL, 'DataUpdateCoordinator', ''),
        (WORKSPACE_SYMBOL, 'HueLight', ''),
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


type Place = tuple[str, int, int]


class Call(TypedDict):
    stage: str
    method: str
    symbol: str
    secs: float
    n: int  # the number of results
    error: str | None
    places: NotRequired[list[Place]]  # of a search for references


class Session(TypedDict):
    """The file that this program writes. The memory is in MiB."""

    server: str
    peak_mb: dict[str, int]
    idle_mb: int
    calls: list[Call]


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
    if not kb:
        sys.exit('The server ended, or its memory cannot be read')
    return kb / 1024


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
        reply, _ = self.request(INITIALIZE, params)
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
                raw, msg = read_frame(self.process.stdout)
                if raw is None:
                    return
                if msg is None:
                    continue
                params = msg.get('params') or {}
                if 'method' in msg and 'id' in msg:
                    result: Json = None
                    if msg['method'] == 'workspace/configuration':
                        result = [None] * len(cast(list[Json], params['items']))
                    self.send(frame({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}))
                elif msg.get('method') == 'window/logMessage':
                    if re.match(r'Found \d+ source file', str(params['message'])):
                        self.listed.set()
                elif 'id' in msg:
                    self.replies.put(msg)
        finally:
            self.replies.put(None)

    def request(self, method: str, params: Object) -> tuple[Message, float]:
        self.number += 1
        start = time.monotonic()
        self.send(frame({'jsonrpc': '2.0', 'id': self.number, 'method': method, 'params': params}))
        while True:
            try:
                reply = self.replies.get(timeout=max(0, start + REQUEST_SECS - time.monotonic()))
            except queue.Empty:
                secs = time.monotonic() - start
                self.send(notification('$/cancelRequest', {'id': self.number}))
                return Message(error={'message': f'no answer in {REQUEST_SECS} s'}), secs
            if reply is None:
                sys.exit(f'Server ended during {method}')
            if reply.get('id') == self.number:  # Skip late answers to cancelled requests.
                return reply, time.monotonic() - start

    def locate(self, name: str, pattern: str) -> tuple[str, Object]:
        """Open a file, and return its symbol and the parameters of a request about it."""
        path = self.root / 'homeassistant' / name
        text = path.read_text(encoding='utf-8')
        uri = to_uri(str(path))
        if uri not in self.opened:
            self.opened.add(uri)
            doc = {'uri': uri, 'languageId': 'python', 'version': 1, 'text': text}
            self.send(notification('textDocument/didOpen', {'textDocument': doc}))
        if not pattern:
            return path.name, {'textDocument': {'uri': uri}}
        match = re.search(pattern, text, re.MULTILINE)
        if not match:
            sys.exit(f'{path}: no match for {pattern}')
        before = text[: match.start(1)]
        position = {'line': before.count('\n'), 'character': len(before.rpartition('\n')[2])}
        return str(match[1]), {'textDocument': {'uri': uri}, 'position': position}

    def operation(self, stage: str, method: str, name: str, pattern: str) -> Call:
        if method == WORKSPACE_SYMBOL:
            symbol = name
            params: Object = {'query': name}
        else:
            symbol, params = self.locate(name, pattern)
        if method == REFERENCES:
            params['context'] = {'includeDeclaration': True}
        if method == INCOMING_CALLS:
            reply, secs = self.request(PREPARE_CALL_HIERARCHY, params)
            items = reply.get('result')
            if isinstance(items, list) and items:
                reply, more = self.request(method, {'item': items[0]})
                secs += more
        else:
            reply, secs = self.request(method, params)
        result, error = reply.get('result'), reply.get('error')
        call = Call(
            stage=stage,
            method=method.split('/')[1],
            symbol=symbol,
            secs=round(secs, 4),
            n=len(result) if isinstance(result, list) else int(bool(result)),
            error=str(error['message']) if error else None,
        )
        if method == REFERENCES:
            starts = [(to_path(place['uri']), place['range']['start']) for place in cast(list[Location], result or [])]
            root = f'{self.root}/'
            call['places'] = sorted({(path.removeprefix(root), at['line'], at['character']) for path, at in starts})
        return call


def measure(client: Client, server: str, stages: list[str]) -> Session:
    calls: list[Call] = []
    peaks: dict[str, int] = {}
    stop = threading.Event()
    stage = stages[0]

    def sample() -> None:
        while True:
            now, mb = stage, round(memory_mb(client.process.pid))
            if now == stage:  # a stage can end during the read
                peaks[now] = max(peaks.get(now, 0), mb)
            if stop.wait(0.5):
                return

    with ThreadPoolExecutor(1) as pool:
        sampler = pool.submit(sample)
        try:
            for stage in stages:
                for operation in STAGES[stage]:
                    call = client.operation(stage, *operation)
                    calls.append(call)
                    print(stage, call['method'], call['symbol'], call['secs'], call['error'] or '', flush=True)
                time.sleep(PAUSE_SECS[stage])
                if stage == 'light' and server == 'pyright' and not client.listed.wait(LIST_SECS):
                    sys.exit('Pyright did not list the source files')
        finally:
            stop.set()
        sampler.result()  # raises the error that ended the sampler
    if peaks.keys() != set(stages):
        sys.exit('A stage has no reading of the memory')
    time.sleep(IDLE_SECS)
    idle = round(memory_mb(client.process.pid))
    if client.process.poll() is not None:
        sys.exit('Server ended before the session finished')
    return Session(server=server, peak_mb=peaks, idle_mb=idle, calls=calls)


def run(directory: Path, server: str, stages: list[str]) -> Session:
    root = directory / 'ha'
    env = {k: v for k, v in os.environ.items() if not k.startswith('TY_LSP_') and k != 'PYTHONPATH'}
    env.update(VIRTUAL_ENV=str(root / '.venv'), PATH=f'{root}/.venv/bin:{directory}/node/bin:{env["PATH"]}')
    if server == 'ty':
        env['TY_LSP_BIN'] = str(directory / 'ty/bin/ty')
        command = [str(PLUGIN / 'bin/ty-lsp-server')]
    else:
        command = [str(directory / 'pyright/node_modules/.bin/pyright-langserver'), '--stdio']
    try:
        with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                return measure(Client(process, root), server, stages)
            finally:
                process.kill()  # ty ends with the relay
    except BrokenPipeError:
        sys.exit('Server ended before the session finished')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', type=Path)
    parser.add_argument('server', choices=['ty', 'pyright'])
    parser.add_argument('output', type=Path)
    parser.add_argument('--stages', choices=STAGES, nargs='+', default=list(STAGES))
    args = parser.parse_args()
    if not sys.platform.startswith('linux'):
        parser.error('memory sampling requires Linux')
    session = run(args.directory.resolve(), args.server, [stage for stage in STAGES if stage in args.stages])
    args.output.write_text(json.dumps(session) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
