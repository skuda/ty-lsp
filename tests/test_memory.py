import io
import os
import shutil
import subprocess
import sys
import unittest
import unittest.mock
from collections.abc import Callable
from typing import Never

from support import FAKE_TY, SCRIPT, Tree
from ty_lsp.frames import frame
from ty_lsp.memory import cap_memory, memory_bytes, open_pidfd, scope_call
from ty_lsp.uris import to_uri


def user_bus_works() -> bool:
    """Whether busctl gets an answer from the systemd user manager here, within 10 s."""
    if shutil.which('busctl') is None:
        return False
    try:
        return (
            subprocess.run(
                [
                    'busctl',
                    '--user',
                    '--timeout=5',
                    'get-property',
                    'org.freedesktop.systemd1',
                    '/org/freedesktop/systemd1',
                    'org.freedesktop.systemd1.Manager',
                    'Version',
                ],
                check=False,
                capture_output=True,
                timeout=10,
            ).returncode
            == 0
        )
    except subprocess.TimeoutExpired:
        return False


def pidfd_works() -> bool:
    if sys.platform != 'linux':
        return False
    try:
        os.close(os.pidfd_open(os.getpid()))
        return True
    except (AttributeError, OSError):
        return False


@unittest.skipUnless(pidfd_works(), 'no pidfd_open here')
class TestMemoryLimit(Tree):
    def relay(self, record: bool = False, **env_changes: str | None) -> subprocess.CompletedProcess[bytes]:
        """Run the relay over initialize, shutdown and exit with FAKE_TY as ty; return the run. With
        record, the fake writes its cgroup and that cgroup's memory.max to memory.max at shutdown."""
        fake = self.fake_ty(FAKE_TY)
        frames = [
            {
                'jsonrpc': '2.0',
                'id': 0,
                'method': 'initialize',
                'params': {'rootUri': to_uri(self.root), 'rootPath': self.root, 'capabilities': {}},
            },
            {'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'},
            {'jsonrpc': '2.0', 'method': 'exit'},
        ]
        env = dict(os.environ, TY_LSP_BIN=fake, FAKE_LOG=self.p('fake.log'))
        if record:
            env['FAKE_MEMORY_MAX'] = self.p('memory.max')
        for k, v in env_changes.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return subprocess.run(
            [sys.executable, SCRIPT],
            check=False,
            input=b''.join(frame(m) for m in frames),
            capture_output=True,
            env=env,
            cwd=self.root,
            timeout=30,
        )

    def cap(
        self,
        env: dict[str, str],
        run: Callable[..., subprocess.CompletedProcess[bytes]],
        pid: int | None = None,
        wait_secs: float = 5.0,
    ) -> str:
        """Run cap_memory in this process with a pidfd of pid (default: this process); check that it
        closed the pidfd; return what it wrote to stderr."""
        pid = os.getpid() if pid is None else pid
        pidfd = open_pidfd(pid)
        assert pidfd is not None
        err = io.StringIO()
        with unittest.mock.patch.object(sys, 'stderr', err), unittest.mock.patch('ty_lsp.memory.subprocess.run', run):
            cap_memory(pid, pidfd, env, wait_secs=wait_secs)
        with self.assertRaises(OSError):
            os.fstat(pidfd)
        return err.getvalue()

    def assert_limited(self, **env_changes: str | None) -> None:
        """The relay moves ty into a scope with the limit, and writes nothing to stderr."""
        run = self.relay(record=True, TY_LSP_MEMORY_MAX='3G', **env_changes)
        self.assertEqual((run.returncode, run.stderr), (0, b''))
        self.assertIn(b'"id":0', run.stdout.replace(b' ', b''))
        with open(self.p('memory.max')) as f:
            group, limit = f.read().split()
        self.assertRegex(group, r'/ty-lsp-[0-9]+\.scope$')
        self.assertEqual(limit, str(3 << 30))

    @unittest.skipUnless(user_bus_works(), 'busctl gets no answer from the systemd user manager here')
    def test_ty_is_moved_into_a_scope_with_the_limit(self) -> None:
        self.assert_limited()

    @unittest.skipUnless(user_bus_works(), 'busctl gets no answer from the systemd user manager here')
    def test_a_client_that_leaves_out_the_runtime_directory_gets_the_limit(self) -> None:
        self.assert_limited(XDG_RUNTIME_DIR=None, DBUS_SESSION_BUS_ADDRESS=None)

    def test_without_a_user_manager_the_relay_still_answers(self) -> None:
        run = self.relay(DBUS_SESSION_BUS_ADDRESS='unix:path=' + self.p('no-bus'))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(b'"id":0', run.stdout.replace(b' ', b''))

    def test_a_failed_move_is_reported(self) -> None:
        def bus_missing(argv: list[str], **_k: object) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(argv, 1, b'', b'Failed to set bus address')

        def busctl_missing(*_a: object, **_k: object) -> Never:
            raise FileNotFoundError(2, 'No such file or directory', 'busctl')

        self.assertIn(
            'ty runs without a memory limit; busctl failed (exit code 1: Failed to set bus address)',
            self.cap({}, bus_missing),
        )
        self.assertIn('ty runs without a memory limit; busctl failed (', self.cap({}, busctl_missing))

    def test_a_limit_that_does_not_show_in_the_cgroup_is_reported(self) -> None:
        calls = []

        def accepted(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            pass_fds = kwargs['pass_fds']
            assert isinstance(pass_fds, tuple)
            calls.append((argv, pass_fds))
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        note = self.cap({}, accepted, wait_secs=0.2)
        ((argv, pass_fds),) = calls
        fd = pass_fds[0]
        self.assertEqual(argv, scope_call(f'ty-lsp-{os.getpid()}.scope', fd, 4 << 30))
        self.assertEqual(argv[argv.index('PIDFDs') : argv.index('PIDFDs') + 4], ['PIDFDs', 'ah', '1', str(fd)])
        self.assertIn(f'pid {os.getpid()} is not in ty-lsp-{os.getpid()}.scope with memory.max {4 << 30}', note)

    def test_the_limit_is_rounded_down_to_whole_pages(self) -> None:
        calls = []

        def accepted(argv: list[str], **_k: object) -> subprocess.CompletedProcess[bytes]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        page = os.sysconf('SC_PAGE_SIZE')
        self.cap({'TY_LSP_MEMORY_MAX': str((4 << 30) + 1)}, accepted, wait_secs=0)
        self.assertEqual(calls[0][calls[0].index('MemoryMax') + 2], str(4 << 30))
        self.assertIn('is not a size', self.cap({'TY_LSP_MEMORY_MAX': str(page - 1)}, accepted))

    @unittest.skipUnless(user_bus_works(), 'busctl gets no answer from the systemd user manager here')
    def test_a_ty_that_exited_before_the_move_moves_nothing(self) -> None:
        gone = subprocess.Popen(['true'])
        pidfd = open_pidfd(gone.pid)
        assert pidfd is not None
        gone.wait()
        with unittest.mock.patch.object(sys, 'stderr', new_callable=io.StringIO) as err:
            cap_memory(gone.pid, pidfd, {})
        self.assertIn('busctl failed (exit code 1: ', err.getvalue())
        self.assertIn('No such process', err.getvalue())
        units = subprocess.run(
            ['systemctl', '--user', 'list-units', '--all', '--no-legend', f'ty-lsp-{gone.pid}.scope'],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(units.returncode, 0, units.stderr)
        self.assertEqual(units.stdout.strip(), '')

    def test_off_or_a_value_that_is_not_a_size_moves_nothing(self) -> None:
        def no_run(*_a: object, **_k: object) -> Never:
            raise AssertionError('busctl was called')

        self.assertEqual(self.cap({'TY_LSP_MEMORY_MAX': 'off'}, no_run), '')
        for value in ('lots', '4 G', '0', '-1G', '1.5G'):
            with self.subTest(value):
                self.assertIn(
                    f'TY_LSP_MEMORY_MAX={value!r} is not a size', self.cap({'TY_LSP_MEMORY_MAX': value}, no_run)
                )

    def test_without_a_pidfd_nothing_is_moved_and_the_relay_says_why(self) -> None:
        def no_run(*_a: object, **_k: object) -> Never:
            raise AssertionError('busctl was called')

        with (
            unittest.mock.patch.object(sys, 'stderr', new_callable=io.StringIO) as err,
            unittest.mock.patch('ty_lsp.memory.subprocess.run', no_run),
        ):
            cap_memory(1234, None, {})
        self.assertIn('ty runs without a memory limit; no pidfd for pid 1234', err.getvalue())
        with unittest.mock.patch.object(os, 'pidfd_open', side_effect=OSError(38, 'Function not implemented')):
            self.assertIsNone(open_pidfd(os.getpid()))

    def test_sizes_are_read_as_systemd_reads_them(self) -> None:
        self.assertEqual(
            [memory_bytes(v) for v in ('4G', '512M', '4294967296', '2T', '64K')],
            [4 << 30, 512 << 20, 4294967296, 2 << 40, 64 << 10],
        )
