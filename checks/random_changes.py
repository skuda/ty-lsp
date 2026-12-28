"""Change files at random and compare two relays: one leaves out the scans that the events of this system make
unnecessary, and the other scans before each request. Both must send the same messages to ty.

    python3 checks/random_changes.py [--rounds 60] [--seed N]

Each round makes a new project and has its own seed. A difference is printed with the seed of its round, and
`--rounds 1 --seed N` makes the same changes again."""

import argparse
import collections
import io
import os
import random
import shutil
import sys
import tempfile
import unittest.mock
from collections.abc import Callable
from typing import override

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'plugins', 'ty-lsp'))

from ty_lsp import relay
from ty_lsp.files import read_text, scanned, skipped
from ty_lsp.messages import Message, Object
from ty_lsp.relay import Relay
from ty_lsp.scan import State
from ty_lsp.uris import to_uri
from ty_lsp.watch import WATCH, fsevents
from ty_lsp.watch.common import Watch

STEPS = 40  # requests in a round
NAMES = ('a.py', 'b.pyi', 'c.txt', '__pycache__', '.hidden', 'pyproject.toml', 'ty.toml', 'd1', 'd2', 'e.py.tmp')
CHANGES = {  # how often each kind comes, compared with the others
    'write': 3,
    'append': 1,
    'mkdir': 1,
    'rmtree': 1,
    'unlink': 1,
    'rename': 2,
    'move-out': 1,
    'move-in': 1,
    'symlink': 1,
    'symlink-directory': 1,
    'hard-link': 3,  # only one that a scan reads is made
    'chmod': 1,
    'chmod-directory': 1,
    'write-target': 1,
    'touch': 1,
    'replace': 1,
    'move-project': 1,
}
REQUEST: Message = {'id': 1, 'method': 'textDocument/references', 'params': {}}


class Difference(Exception):
    """The two relays sent different messages."""


class Counting(Relay):
    """A relay that counts its scans."""

    scans = 0

    @override
    def scan(self) -> tuple[State, dict[str, bool]]:
        self.scans += 1
        return super().scan()


class Scanning(Relay):
    """A relay that uses no events."""

    @override
    def scan(self) -> tuple[State, dict[str, bool]]:
        with unittest.mock.patch.object(relay, 'WATCH', Watch):
            return super().scan()


class Disk:
    """A project at root and other files at outside. Both are below top."""

    def __init__(self, top: str, rnd: random.Random) -> None:
        self.top, self.rnd = top, rnd
        self.root, self.outside = os.path.join(top, 'project'), os.path.join(top, 'outside')
        self.targets = [os.path.join(self.outside, name) for name in ('now.py', 'later.py')]
        package = os.path.join(self.root, 'package')
        os.makedirs(os.path.join(package, 'sub'))
        os.mkdir(self.outside)
        self.write(os.path.join(self.root, 'pyproject.toml'), '[tool.ty]\n')
        for name in ('m0.py', 'm1.py', 'm2.py', 'm3.py'):
            self.write(os.path.join(package, name))
        self.write(self.targets[0])
        os.symlink(self.targets[0], os.path.join(package, 'link.py'))
        os.link(self.targets[0], os.path.join(package, 'hard.py'))

    def write(self, path: str, text: str | None = None) -> None:
        with open(path, 'w') as f:
            f.write(f'a = {self.rnd.randrange(10**6)}\n' if text is None else text)

    def pick(self, paths: list[str]) -> str:
        """One of the paths, or one that does not exist."""
        return self.rnd.choice(sorted(paths) or [os.path.join(self.top, 'none')])

    def directories(self) -> list[str]:
        return [self.outside, *(directory for directory, _, _ in os.walk(self.root))]

    def files(self) -> list[str]:
        return [os.path.join(directory, name) for directory, _, names in os.walk(self.top) for name in names]

    def change(self) -> str:
        """Make one change and return a description, which starts with its kind. An OSError means that the system
        refused the change."""
        (kind,) = self.rnd.choices(list(CHANGES), list(CHANGES.values()))
        file, directories = self.pick(self.files()), self.directories()
        inner = self.pick([d for d in directories if d not in (self.root, self.outside)])
        new = os.path.join(self.pick(directories), self.rnd.choice(NAMES))
        moved = os.path.join(self.outside, f'moved{self.rnd.randrange(3)}')
        match kind:
            case 'write':
                self.write(new)
                return f'write {new}'
            case 'append':
                with open(file, 'a') as f:
                    f.write('x = 1\n')
            case 'mkdir':
                os.mkdir(new)
                return f'mkdir {new}'
            case 'rmtree':
                shutil.rmtree(inner)
                return f'rmtree {inner}'
            case 'unlink':
                os.unlink(file)
            case 'rename':
                os.rename(file, new)
                return f'rename {file} to {new}'
            case 'move-out':
                os.rename(inner, moved)
                return f'move-out {inner} to {moved}'
            case 'move-in':
                os.rename(moved, new)
                return f'move-in {moved} to {new}'
            case 'symlink':
                target = self.rnd.choice([file, *self.targets])
                os.symlink(target, new)
                return f'symlink {new} to {target}'
            case 'symlink-directory':
                os.symlink(self.outside, new)
                return f'symlink-directory {new} to {self.outside}'
            case 'hard-link':
                if not self.is_compared(new):  # a write through a link that no scan reads has no event: a known limit
                    raise FileNotFoundError
                os.link(file, new)
                return f'hard-link {new} to {file}'
            case 'chmod':
                mode = self.rnd.choice([0o600, 0o644, 0])
                os.chmod(file, mode)
                return f'chmod {file} to {mode:o}'
            case 'chmod-directory':
                directory, mode = self.rnd.choice([self.root, inner]), self.rnd.choice([0o700, 0o755, 0o755, 0])
                os.chmod(directory, mode)
                return f'chmod-directory {directory} to {mode:o}'
            case 'write-target':
                target = self.rnd.choice(self.targets)
                self.write(target)
                return f'write-target {target}'
            case 'touch':
                os.utime(file)
            case 'replace':
                self.write(new + '.123')
                os.replace(new + '.123', new)
                return f'replace {new}'
            case _:
                away, back = os.path.join(self.top, 'away'), self.rnd.random() < 0.8
                os.rename(self.root, away)
                if back:
                    os.rename(away, self.root)
                return f'move-project back={back}'
        return f'{kind} {file}'

    def is_compared(self, path: str) -> bool:
        """Whether a scan of the project reads this file."""
        *above, name = os.path.relpath(path, self.root).split(os.sep)
        return scanned(name, 0) and not any(skipped(part) for part in above)

    def allow_all(self) -> None:
        """Make all directories readable, so that they can be deleted."""
        for directory, names, _ in os.walk(self.top):
            for name in names:
                path = os.path.join(directory, name)
                if not os.path.islink(path):
                    os.chmod(path, 0o755)


class Round:
    def __init__(self, top: str, seed: int) -> None:
        self.rnd = random.Random(seed)
        self.disk = Disk(top, self.rnd)
        self.events, self.scanning = Counting(io.BytesIO(), [self.disk.root]), Scanning(io.BytesIO(), [self.disk.root])
        self.opened: list[str] = []
        self.done: list[str] = []  # since the last request
        self.left_out = 0

    def compare(self, what: str, call: Callable[[Relay], list[bytes]]) -> None:
        with_events, with_scans = call(self.events), call(self.scanning)
        if with_events != with_scans:
            lines = [what, *self.done, f'with events: {with_events}', f'with scans: {with_scans}']
            raise Difference('\n  '.join(lines).replace(self.disk.top, ''))

    def message(self) -> None:
        """Send a message about a document."""
        kind = self.rnd.choice(['open', 'close', 'project'])
        if kind == 'open':
            path = self.disk.pick([f for f in self.disk.files() if f.startswith(self.disk.root) and f.endswith('.py')])
            text = read_text(path)
            if text is not None:
                uri = to_uri(path)
                document: Object = {'uri': uri, 'languageId': 'python', 'version': 1, 'text': text}
                self.opened.append(uri)
                self.both('textDocument/didOpen', document)
        elif kind == 'close' and self.opened:
            self.both('textDocument/didClose', {'uri': self.opened.pop()})
        elif kind == 'project':
            uri = to_uri(os.path.join(self.disk.pick(self.disk.directories()), 'p.py'))
            self.compare(f'project of {uri}', lambda relay: relay.project_frames(uri))

    def both(self, method: str, document: Object) -> None:
        self.compare(
            f'{method} {document["uri"]}',
            lambda relay: relay.before_forward({'method': method, 'params': {'textDocument': document}}),
        )

    def step(self, done: collections.Counter[str]) -> None:
        for _ in range(self.rnd.choice([0, 0, 1, 1, 1, 2, 4])):
            if self.rnd.random() < 0.15:
                self.message()
                continue
            try:
                change = self.disk.change()
            except OSError:
                continue
            self.done.append(change)
            done[change.split()[0]] += 1
        before = self.events.scans
        self.compare('request', lambda relay: relay.before_forward(REQUEST))
        self.left_out += self.events.scans == before
        self.done.clear()


def run_round(seed: int, done: collections.Counter[str]) -> tuple[int, str | None]:
    """The number of requests without a scan, and the difference that ended the round."""
    with tempfile.TemporaryDirectory() as top:
        current = Round(os.path.realpath(top), seed)
        try:
            for _ in range(STEPS):
                current.step(done)
        except Difference as difference:
            return current.left_out, str(difference)
        finally:
            current.disk.allow_all()
        return current.left_out, None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--rounds', type=int, default=60)
    parser.add_argument('--seed', type=int, default=random.randrange(10**6))
    options = parser.parse_args()
    if WATCH is Watch:
        sys.exit('the relay uses no events on this system')
    done: collections.Counter[str] = collections.Counter()
    differences = left_out = 0
    # Use the events also in these small projects, and on a busy Mac.
    with unittest.mock.patch.multiple(fsevents, MIN_PATHS=0, MARKER_SECS=5):
        for seed in range(options.seed, options.seed + options.rounds):
            without_scan, difference = run_round(seed, done)
            left_out += without_scan
            if difference is not None:
                differences += 1
                print(f'DIFFERENT seed {seed}: {difference}\n', flush=True)
    requests = options.rounds * STEPS
    print(f'seeds from {options.seed}, {options.rounds} rounds, changes: {dict(sorted(done.items()))}')
    print(f'{left_out} of {requests} requests without a scan, {differences} rounds with a difference')
    if left_out < requests / 4:  # then the two relays did the same work, and the comparison shows nothing
        print('too few: the relay did not use the events')
        return 1
    return bool(differences)


if __name__ == '__main__':
    sys.exit(main())
