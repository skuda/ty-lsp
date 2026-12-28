"""Put small faults into the code, one at a time. For each of them, a test must fail.

    python3 checks/faults.py [--jobs 8] [NAME ...]

The faults are in faults.diff, as changes without line numbers. The old lines of a fault must be at exactly one place
of the module, so a change of the code that moves or rewrites them needs a change of the fault too. The faults are in
the code that decides whether the relay can leave a scan out, where a mistake gives an old answer and no error."""

import argparse
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PACKAGE = os.path.join('plugins', 'ty-lsp', 'ty_lsp')
TESTS = ('test_scan', 'test_watch', 'test_mounts', 'test_relay', 'test_server', 'test_projects', 'test_fsevents')
TIME_LIMIT = 120


@dataclass
class Fault:
    name: str
    module: str
    old: str = ''
    new: str = ''

    def apply(self, root: str) -> None:
        path = os.path.join(root, PACKAGE, self.module)
        with open(path) as f:
            code = '\n' + f.read()
        places = code.count('\n' + self.old)
        if places != 1:
            sys.exit(f'{self.module}, {self.name}: the old lines are at {places} places')
        code = code.replace('\n' + self.old, '\n' + self.new)
        compile(code, path, 'exec')  # a syntax error would make each test fail
        with open(path, 'w') as f:
            f.write(code)


def read_faults() -> list[Fault]:
    faults: list[Fault] = []
    module = ''
    with open(os.path.join(HERE, 'faults.diff')) as f:
        for line in f:
            if line.startswith('--- '):
                module = line[4:].strip()
            elif line.startswith('@@ '):
                faults.append(Fault(line[3:].strip(), module))
            else:
                if line[0] in ' -':
                    faults[-1].old += line[1:]
                if line[0] in ' +':
                    faults[-1].new += line[1:]
    return faults


def tests_fail(fault: Fault | None) -> bool:
    """Whether a test fails, or does not end, on a copy of the code with this fault."""
    with tempfile.TemporaryDirectory() as copy:
        for name in ('plugins', 'tests'):
            ignored = shutil.ignore_patterns('__pycache__')
            shutil.copytree(os.path.join(ROOT, name), os.path.join(copy, name), ignore=ignored)
        if fault is not None:
            fault.apply(copy)
        command = [sys.executable, '-m', 'unittest', '--failfast', *TESTS]
        tests = os.path.join(copy, 'tests')
        try:
            run = subprocess.run(command, cwd=tests, capture_output=True, check=False, timeout=TIME_LIMIT)
        except subprocess.TimeoutExpired:
            return True
        return run.returncode != 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--jobs', type=int, default=os.cpu_count())
    parser.add_argument('names', nargs='*', metavar='NAME', help='the names of the faults (default: all)')
    options = parser.parse_args()
    faults = [fault for fault in read_faults() if not options.names or fault.name in options.names]
    if not faults or len({fault.name for fault in faults}) != len(faults):
        sys.exit('no fault with this name, or two faults with the same name')
    if tests_fail(None):
        sys.exit('the tests fail without a fault')
    with concurrent.futures.ThreadPoolExecutor(options.jobs) as pool:
        found = list(pool.map(tests_fail, faults))
    for fault, failed in zip(faults, found, strict=True):
        if not failed:
            print(f'NOT FOUND {fault.module}: {fault.name}')
    print(f'the tests found {sum(found)} of {len(faults)} faults')
    return not all(found)


if __name__ == '__main__':
    sys.exit(main())
