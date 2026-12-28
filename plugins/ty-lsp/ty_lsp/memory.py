"""Memory limit: right after ty starts, a thread tries to move it with busctl into a new systemd user
scope, ty-lsp-<pid>.scope, with MemoryMax=$TY_LSP_MEMORY_MAX (default 4G; digits with an optional K,
M, G or T suffix, rounded down to whole memory pages; `off` turns the limit off). systemd gets ty as
a pidfd, not as a pid number. ty starts the same way whether or not the move works. While the
relay runs, it writes to stderr when busctl fails, or when the limit does not show in ty's cgroup
within 5 s after busctl returns. Memory that ty used before the move stays counted in the
cgroup it started in. The scope sets no MemorySwapMax (README.md, "Memory limit").
"""

import os
import pathlib
import re
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import Protocol

SIZE_UNITS = {'': 1, 'K': 1 << 10, 'M': 1 << 20, 'G': 1 << 30, 'T': 1 << 40}


def memory_bytes(value: str) -> int | None:
    """The bytes of a size such as 4G, 512M or 4294967296 (K, M, G and T are powers of 1024, as in
    systemd's MemoryMax), or None for another value or zero."""
    m = re.fullmatch(r'([0-9]+)([KMGT]?)', value.strip())
    return (int(m.group(1)) * SIZE_UNITS[m.group(2)]) or None if m is not None else None


def open_pidfd(pid: int) -> int | None:
    """A pidfd of pid, or None where there is none (Linux before 5.3, Python before 3.9)."""
    if sys.platform != 'linux':
        return None
    try:
        return os.pidfd_open(pid)
    except (AttributeError, OSError):
        return None


def scope_call(unit: str, pidfd: int, limit: int) -> list[str]:
    """The busctl command that starts the user scope `unit` with the process of pidfd in it and
    MemoryMax=limit bytes. busctl reads an `h` argument as a descriptor number of its own, so the
    caller passes pidfd to it under the same number."""
    return [
        'busctl',
        '--user',
        '--timeout=5',
        'call',
        'org.freedesktop.systemd1',
        '/org/freedesktop/systemd1',
        'org.freedesktop.systemd1.Manager',
        'StartTransientUnit',
        'ssa(sv)a(sa(sv))',
        unit,
        'fail',
        '3',
        'PIDFDs',
        'ah',
        '1',
        str(pidfd),
        'MemoryMax',
        't',
        str(limit),
        'CollectMode',
        's',
        'inactive-or-failed',
        '0',
    ]


def in_scope(pid: int, unit: str, limit: int) -> bool:
    """Whether the cgroup of pid is `unit` and its memory.max is limit."""
    try:
        group = pathlib.Path(f'/proc/{pid}/cgroup').read_text().strip().split(':', 2)[2]
        return group.endswith('/' + unit) and pathlib.Path(
            '/sys/fs/cgroup' + group, 'memory.max'
        ).read_text().strip() == str(limit)
    except (OSError, IndexError):
        return False


def alive(pidfd: int) -> bool:
    if sys.platform != 'linux':
        return False
    try:
        signal.pidfd_send_signal(pidfd, 0)
        return True
    except OSError:
        return False


class Run(Protocol):
    def __call__(
        self, argv: list[str], /, *, stdin: int, stdout: int, stderr: int, timeout: int, pass_fds: tuple[int]
    ) -> subprocess.CompletedProcess[bytes]: ...


def cap_memory(
    pid: int, pidfd: int | None, env: Mapping[str, str], run: Run = subprocess.run, wait_secs: float = 5.0
) -> None:
    """Try to move the running ty server (pid, and pidfd taken before anything could reap it) into a
    new user scope with MemoryMax. Write to stderr when busctl fails, or when the limit does not show
    in ty's cgroup within wait_secs after busctl returns. Closes pidfd."""
    close_fd = pidfd
    try:
        value = env.get('TY_LSP_MEMORY_MAX', '4G')
        if value == 'off':
            return
        limit = memory_bytes(value)
        if limit is not None:
            # The kernel keeps memory.max in whole pages; a request rounded down reads back unchanged.
            limit -= limit % os.sysconf('SC_PAGE_SIZE')
        if limit is None or limit == 0:
            sys.stderr.write(f'ty-lsp: ty runs without a memory limit; TY_LSP_MEMORY_MAX={value!r} is not a size\n')
            return
        if pidfd is None:
            sys.stderr.write(f'ty-lsp: ty runs without a memory limit; no pidfd for pid {pid}\n')
            return
        unit = f'ty-lsp-{pid}.scope'
        try:
            done = run(
                scope_call(unit, pidfd, limit),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=10,
                pass_fds=(pidfd,),
            )
            reason = (
                None
                if done.returncode == 0
                else f'exit code {done.returncode}: {done.stderr.decode(errors="replace").strip()}'
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            reason = str(e)
        if reason is not None:
            sys.stderr.write(f'ty-lsp: ty runs without a memory limit; busctl failed ({reason})\n')
            return
        deadline = time.monotonic() + wait_secs
        while not in_scope(pid, unit, limit):
            if not alive(pidfd):
                return
            if time.monotonic() > deadline:
                sys.stderr.write(
                    f'ty-lsp: ty may run without a memory limit; pid {pid} is not in {unit} with '
                    f'memory.max {limit} {wait_secs:g} s after busctl returned\n'
                )
                return
            time.sleep(0.05)
    finally:
        if close_fd is not None:
            os.close(close_fd)
