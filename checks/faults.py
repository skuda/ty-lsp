"""Put small faults into the code, one at a time. For each of them, a test must fail.

    python3 checks/faults.py [--jobs 8] [NAME ...]

The faults are in faults.diff, as changes without line numbers. The old lines of a fault must be at exactly one place
of the module, so a change that rewrites them needs a change of the fault too. The faults are in the code that decides
whether the relay can leave a scan out, where a mistake gives an old answer and no error."""

import argparse
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PACKAGE = os.path.join('plugins', 'ty-lsp', 'ty_lsp')
# A run stops at the first test that fails, so the fast modules come first.
TESTS = ('test_fsevents', 'test_mounts', 'test_scan', 'test_watch', 'test_projects', 'test_relay', 'test_server')
TIME_LIMIT = 120


@dataclass
class Fault:
    name: str
    module: str
    old: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)

    def code(self) -> str:
        """The module with this fault. ValueError when the fault does not fit the module."""
        with open(os.path.join(ROOT, PACKAGE, self.module)) as f:
            lines = f.readlines()
        size = len(self.old)
        places = [i for i in range(len(lines)) if lines[i : i + size] == self.old]
        if len(places) != 1:
            raise ValueError(f'the old lines are at {len(places)} places')
        lines[places[0] : places[0] + size] = self.new
        code = ''.join(lines)
        compile(code, self.module, 'exec')  # each test would fail with a SyntaxError
        return code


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
                    faults[-1].old.append(line[1:])
                if line[0] in ' +':
                    faults[-1].new.append(line[1:])
    return faults


def failed_test(module: str = '', code: str = '') -> str | None:
    """The first test that fails with this code in the module, or None when all tests pass. RuntimeError when the
    tests do not end in time, or end without a result: that shows nothing about the fault."""
    with tempfile.TemporaryDirectory() as copy:
        for name in ('plugins', 'tests'):
            ignored = shutil.ignore_patterns('__pycache__')
            shutil.copytree(os.path.join(ROOT, name), os.path.join(copy, name), ignore=ignored)
        if module:
            with open(os.path.join(copy, PACKAGE, module), 'w') as f:
                f.write(code)
        command = [sys.executable, '-m', 'unittest', '--failfast', *TESTS]
        tests = os.path.join(copy, 'tests')
        try:
            run = subprocess.run(command, cwd=tests, capture_output=True, text=True, check=False, timeout=TIME_LIMIT)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f'no end after {TIME_LIMIT} s') from error
    if run.returncode == 0:
        return None
    failures = [line for line in run.stderr.splitlines() if line.startswith(('FAIL: ', 'ERROR: '))]
    if run.returncode != 1 or not failures:
        raise RuntimeError(f'no result, exit code {run.returncode}')
    return failures[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--jobs', type=int, default=os.cpu_count())
    parser.add_argument('names', nargs='*', metavar='NAME', help='the names of the faults (default: all)')
    options = parser.parse_args()
    faults = read_faults()
    names = [fault.name for fault in faults]
    if not faults or len(set(names)) != len(names):
        sys.exit('faults.diff has no faults, or two with the same name')
    if unknown := set(options.names) - set(names):
        parser.error(f'no fault has the name {", ".join(sorted(unknown))}')
    if options.names:
        faults = [fault for fault in faults if fault.name in options.names]
    codes: list[str] = []
    for fault in faults:
        try:
            codes.append(fault.code())
        except (OSError, SyntaxError, ValueError) as error:
            print(f'{fault.module}, {fault.name}: {error}')
    if len(codes) != len(faults):
        return 1
    failed = failed_test()
    if failed is not None:
        sys.exit(f'without a fault: {failed}')
    found = 0
    with concurrent.futures.ThreadPoolExecutor(options.jobs) as pool:
        runs = [pool.submit(failed_test, fault.module, code) for fault, code in zip(faults, codes, strict=True)]
        for fault, run in zip(faults, runs, strict=True):
            try:
                failed = run.result()
                result = failed or 'NOT FOUND'
            except RuntimeError as error:
                failed, result = None, f'NOT KNOWN: {error}'
            found += failed is not None
            print(f'{fault.module}, {fault.name}: {result}', flush=True)
    print(f'the tests found {found} of {len(faults)} faults')
    return found != len(faults)


if __name__ == '__main__':
    sys.exit(main())
