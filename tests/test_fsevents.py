import ctypes
import gc
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from collections.abc import Callable
from typing import override

from support import BIN, TY_TABLE, ChangedFiles, max_watched, write
from ty_lsp import relay
from ty_lsp.relay import Relay
from ty_lsp.scan import Snapshot
from ty_lsp.uris import to_uri
from ty_lsp.watch import fsevents
from ty_lsp.watch.common import Watch, true_path
from ty_lsp.watch.fsevents import FS_DIR, FS_FILE, FS_LINK, FSEvents, Stream


class TestFSEvents(ChangedFiles):
    """The macOS part with a stand-in for macOS. Each marker gets the next group of the events that event() made, and
    its own event when marker_comes is true. The last flush gives the events in late."""

    marker_secs = 0.01

    @override
    def setUp(self) -> None:
        self.groups: list[list[tuple[bytes, int]]] = []
        self.late: list[tuple[bytes, int]] = []
        self.streams: list[Stream] = []
        self.marker_comes = True
        for name, value in (('stream', None), ('small', False), ('linked', set())):
            self.addCleanup(setattr, FSEvents, name, value)
        for owner, name, value in (
            (relay, 'WATCH', FSEvents),
            (fsevents, 'local_filesystems', lambda folders, mounts: True),
            (Stream, 'create', unittest.mock.create_autospec(Stream.create, side_effect=self.create)),
            (Stream, 'flush', unittest.mock.create_autospec(Stream.flush, side_effect=self.flush)),
        ):
            self.enterContext(unittest.mock.patch.object(owner, name, value))
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(unittest.mock.patch.object(tempfile, 'gettempdir', lambda: self.home))
        super().setUp()
        self.request()

    def create(self, stream: Stream) -> None:
        self.streams.append(stream)
        stream.close = lambda: self.streams.remove(stream)

    def flush(self, stream: Stream, call: str) -> None:
        if call == 'Sync':
            events, self.late = self.late, []
        else:
            events = self.groups.pop(0) if self.groups else []
            if self.marker_comes:
                events += [(os.path.join(stream.home, os.fsencode(name)), FS_FILE) for name in os.listdir(stream.home)]
        stream.events(events)

    def event(self, *path: str, flags: int = FS_FILE, group: int = 0) -> None:
        while len(self.groups) <= group:
            self.groups.append([])
        self.groups[group].append((os.fsencode(os.path.normpath(self.p(*path))), flags))

    def test_only_an_event_for_a_compared_path_starts_a_comparison(self) -> None:
        self.assertEqual(self.scans([]), 0)
        for path in (('pkg', 'notes.txt'), ('pkg', '__pycache__', 'edit.py'), ('.venv', 'lib.py')):
            self.event(*path)
        self.assertEqual(self.scans([]), 0)
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.event('pkg', 'edit.py')
        self.event('pkg', 'edit.py', group=1)  # comes before the comparison starts
        first = self.streams[-1]
        self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 0)
        self.assertEqual(self.streams, [first])
        self.assertEqual(os.listdir(first.home), [])

    def test_an_event_that_comes_after_the_marker_starts_a_comparison(self) -> None:
        self.late = [(os.fsencode(self.p('pkg', 'new.py')), FS_FILE)]
        write(self.p('pkg', 'new.py'))
        self.assertEqual(self.scans([('pkg/new.py', 1)]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_events_that_start_a_comparison(self) -> None:
        for path, flags in (
            (('pkg', 'sub'), FS_DIR),
            (('pkg', 'sub'), 0),
            (('pkg', 'link.py'), FS_LINK),
            (('pkg', 'was_a_file'), FS_DIR | FS_FILE),
            (('pyproject.toml',), FS_FILE),
            ((), FS_DIR),
            (('pkg', 'notes.txt'), 0x1),
            ((), 0x20),
            (('.venv',), 0x40),
            (('..', 'another spelling', 'x.txt'), FS_FILE),
        ):
            with self.subTest(path=path, flags=flags):
                self.event(*path, flags=flags)
                self.assertEqual(self.scans([]), 1)
                self.assertEqual(self.scans([]), 0)

    def test_old_markers_are_no_change(self) -> None:
        home = self.streams[-1].home
        self.late = [(home, FS_DIR), (os.path.join(home, b'1-1'), FS_FILE)]
        self.assertEqual(self.scans([]), 0)

    def test_the_directory_of_the_markers_can_be_in_the_workspace(self) -> None:
        self.home = self.p('tmp')
        os.mkdir(self.home)
        FSEvents.stream = None
        self.relay = Relay(io.BytesIO(), [self.root])
        home = os.path.relpath(os.fsdecode(self.streams[-1].home), os.path.realpath(self.root))
        for name, flags, scans in (('1-1', FS_FILE, 0), ('module.py', FS_FILE, 1), ('moved', FS_DIR, 1)):
            with self.subTest(name):
                self.event(home, name, flags=flags)
                self.assertEqual(self.scans([]), scans)

    def test_the_directory_of_the_markers_can_go(self) -> None:
        shutil.rmtree(self.streams[-1].home)
        self.assertEqual(self.scans([]), 0)

    def test_a_change_that_is_known_needs_one_marker(self) -> None:
        number = Stream.marker
        self.streams[-1].events([(os.fsencode(self.p('pkg', 'edit.py')), FS_FILE)])
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(Stream.marker, number + 1)

    def test_a_small_workspace_is_compared_each_time_without_a_marker(self) -> None:
        number = Stream.marker
        with unittest.mock.patch.object(fsevents, 'MIN_PATHS', 100):
            self.event('pkg', 'edit.py')
            for _ in range(3):
                self.assertEqual(self.scans([]), 1)
            self.assertEqual(Stream.marker, number + 2)  # those of the first request
            self.assertEqual(self.streams, [])
        for scans in (1, 1, 0):
            self.assertEqual(self.scans([]), scans)

    def test_a_file_whose_other_hard_link_is_gone_needs_no_event(self) -> None:
        target = os.path.join(self.home, 'other.py')
        write(target)
        os.link(target, self.p('pkg', 'link.py'))
        self.event('pkg', 'link.py')
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
        os.unlink(target)
        self.request()
        self.assertEqual(self.scans([]), 0)
        os.unlink(self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 3)]), 1)
        self.assertEqual(FSEvents.linked, set())

    def test_a_folder_over_the_limit_is_in_no_stream(self) -> None:
        with max_watched(0), unittest.mock.patch.object(sys, 'stderr'):
            self.event('pkg', 'edit.py')
            self.request()
            self.request()
        self.assertEqual([s.roots for s in self.streams], [[]])

    def test_an_event_during_a_comparison_starts_the_next_one(self) -> None:
        def disk_state(
            folder: str, watch: Watch, real: Callable[[str, Watch], Snapshot | tuple[None, None]] = relay.disk_state
        ) -> Snapshot | tuple[None, None]:
            result = real(folder, watch)
            write(self.p('pkg', 'late.py'))
            self.event('pkg', 'late.py')
            return result

        self.event('pkg', 'edit.py')
        with unittest.mock.patch.object(relay, 'disk_state', disk_state):
            self.assertEqual(self.request(), [])
        self.assertEqual(self.scans([('pkg/late.py', 1)]), 1)

    def test_without_the_marker_each_request_compares_for_a_time(self) -> None:
        self.marker_comes = False
        self.assertEqual(self.scans([]), 1)
        number, self.marker_comes = Stream.marker, True
        for _ in range(3):
            self.assertEqual(self.scans([]), 1)
        self.assertEqual(Stream.marker, number)  # and no request waits for a marker again
        self.streams[-1].slow = 0
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_the_marker_of_another_process_or_stream_does_not_count(self) -> None:
        stream, number = self.streams[-1], Stream.marker
        self.marker_comes = False
        for name in (f'{os.getpid() + 1}-{number + 1}', f'{os.getpid()}-{number}'):
            self.late.append((os.path.join(stream.home, name.encode()), FS_FILE))
        stream.events(self.late)
        self.assertFalse(stream.caught_up())

    def test_a_link_in_place_of_the_marker_is_not_followed(self) -> None:
        target = self.p('made_through_the_link.py')
        os.symlink(target, os.path.join(self.streams[-1].home, b'%d-%d' % (os.getpid(), Stream.marker + 1)))
        self.assertFalse(self.streams[-1].caught_up())
        self.assertFalse(os.path.lexists(target))

    def test_an_added_project_gets_a_new_stream(self) -> None:
        first, number = self.streams[-1], Stream.marker
        write(self.p('.claude', 'w', 'pyproject.toml'), TY_TABLE)
        self.relay.project_frames(to_uri(self.p('.claude', 'w', 'x.py')))
        self.assertEqual(self.scans([]), 2)
        self.assertEqual(
            [s.roots for s in self.streams],
            [[os.fsencode(os.path.realpath(f)) for f in (self.root, self.p('.claude', 'w'))]],
        )
        self.assertIsNot(self.streams[-1], first)
        self.assertGreater(Stream.marker, number)
        self.event('.claude', 'w', 'x.py')
        self.assertEqual(self.scans([]), 2)

    def test_a_workspace_folder_that_is_a_link_gets_a_stream_for_each_target(self) -> None:
        link = os.path.join(self.home, 'current')
        os.symlink(self.p('pkg'), link)
        self.relay = Relay(io.BytesIO(), [link])
        self.assertEqual([s.roots for s in self.streams], [[os.fsencode(os.path.realpath(self.p('pkg')))]])
        os.unlink(link)
        os.symlink(self.root, link)
        self.request()
        self.assertEqual([s.roots for s in self.streams], [[os.fsencode(os.path.realpath(self.root))]])

    def test_a_stream_for_another_target_of_a_link_is_not_used(self) -> None:
        link, other = os.path.join(self.home, 'current'), self.p('other')
        os.mkdir(other)
        os.symlink(self.p('pkg'), link)

        def true_path(path: str | bytes, real: Callable[[str | bytes], bytes] = fsevents.true_path) -> bytes:
            return real(other if path == link else path)  # the link had this target for a moment

        with unittest.mock.patch.object(fsevents, 'true_path', true_path):
            self.relay = Relay(io.BytesIO(), [link])
        self.assertTrue(self.relay.watch.changed())
        self.request()
        self.assertFalse(self.relay.watch.changed())

    def test_an_event_that_cannot_be_read_is_a_change(self) -> None:
        with unittest.mock.patch.object(Stream, 'matters', side_effect=ValueError):
            self.event('pkg', 'notes.txt')
            self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_without_a_stream_each_request_compares(self) -> None:
        FSEvents.stream = None
        with unittest.mock.patch.object(Stream, 'create', side_effect=OSError):
            self.relay = Relay(io.BytesIO(), [self.root])
            self.assertEqual(self.scans([]), 1)
            self.assertEqual(self.scans([]), 1)


@unittest.skipUnless(sys.platform == 'darwin', 'FSEvents is of macOS')
class TestStream(ChangedFiles):
    def test_a_stream_can_end_while_events_come(self) -> None:
        for i in range(60):  # a callback that Python has freed stops the process
            stream = Stream([true_path(self.root)])
            for j in range(20):
                write(self.p('pkg', f'm{j}.py'), f'a = {i}\n')
            stream.close()
            del stream
            gc.collect()

    def test_a_stream_that_macos_refuses_is_given_back(self) -> None:
        for refused in ('CFArrayCreate', 'FSEventStreamStart'):

            def library(path: str | None, real: type[ctypes.CDLL] = ctypes.CDLL, refused: str = refused) -> ctypes.CDLL:
                found = real(path)
                setattr(found, refused, lambda *_: None)
                return found

            with self.subTest(refused), unittest.mock.patch.object(ctypes, 'CDLL', library):
                for _ in range(100):  # a second release of an object stops the process
                    self.assertRaises(OSError, Stream, [true_path(self.root)])

    def test_a_folder_that_is_a_pipe_does_not_hold_the_relay(self) -> None:
        os.mkfifo(self.p('pipe'))
        self.assertEqual(true_path(self.p('pipe')), os.fsencode(self.p('pipe')))

    def test_the_process_can_end_with_a_stream(self) -> None:
        code = (
            'import sys\n'
            'from ty_lsp.watch.common import true_path\n'
            'from ty_lsp.watch.fsevents import Stream\n'
            's = Stream([true_path(sys.argv[1])])\n'
            "for i in range(200): open(f'{sys.argv[1]}/m{i}.py', 'w').close()"
        )
        for _ in range(5):
            done = subprocess.run([sys.executable, '-c', code, self.root], check=False, cwd=os.path.dirname(BIN))
            self.assertEqual(done.returncode, 0)
