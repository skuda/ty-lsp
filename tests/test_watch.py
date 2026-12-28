import ctypes
import errno
import io
import os
import struct
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import AbstractContextManager
from typing import override

from support import TY_TABLE, ChangedFiles, max_watched, write
from ty_lsp.files import fingerprint
from ty_lsp.relay import Relay
from ty_lsp.uris import to_uri
from ty_lsp.watch import common
from ty_lsp.watch.common import local_filesystems
from ty_lsp.watch.inotify import EVENTS_SIZE, Inotify
from ty_lsp.watch.mounts import linux_mounts, mac_mounts

linux_only = unittest.skipUnless(sys.platform == 'linux', 'inotify is of Linux')


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'other systems always compare')
class TestWatch(ChangedFiles):
    """What the relay reports when the system says if a comparison is necessary."""

    @override
    def setUp(self) -> None:
        super().setUp()
        mounts = linux_mounts if sys.platform == 'linux' else mac_mounts
        if not local_filesystems([self.root], mounts):
            self.skipTest('the temporary directory is on a filesystem without a watch')
        self.request()
        self.assertTrue(self.relay.watch.sure)

    def test_only_a_change_that_the_comparison_reads_starts_one(self) -> None:
        self.assertEqual(self.scans([]), 0)
        write(self.p('pkg', 'notes.txt'))
        write(self.p('pkg', '__pycache__', 'edit.py'))
        write(self.p('.venv', 'lib.py'))
        self.assertEqual(self.scans([]), 0)
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_each_kind_of_change_is_seen(self) -> None:
        edit, new = self.p('pkg', 'edit.py'), self.p('pkg', 'new.py')
        write(self.p('.tmp'), 'a = 22\n')
        for change, report in [
            (lambda: os.utime(edit, (1, 1)), [('pkg/edit.py', 2)]),
            (lambda: os.chmod(edit, 0o600), [('pkg/edit.py', 2)]),
            (lambda: os.replace(self.p('.tmp'), edit), [('pkg/edit.py', 2)]),
            (lambda: os.rename(edit, new), [('pkg/edit.py', 3), ('pkg/new.py', 1)]),
            (lambda: os.rename(new, self.p('pkg', 'new.txt')), [('pkg/new.py', 3)]),
            (lambda: os.unlink(self.p('pkg', 'gone.py')), [('pkg/gone.py', 3)]),
            (lambda: os.mkdir(self.p('sub')), [('sub', 1)]),
            (lambda: write(self.p('sub', 'deep.py')), [('sub/deep.py', 1)]),
            (
                lambda: os.rename(self.p('sub'), self.p('sub2')),
                [('sub', 3), ('sub/deep.py', 3), ('sub2', 1), ('sub2/deep.py', 1)],
            ),
            (lambda: write(self.p('sub2', 'deep.py'), 'b = 2\n'), [('sub2/deep.py', 2)]),
        ]:
            change()
            self.assertEqual(self.scans(report), 1)
            self.assertEqual(self.scans([]), 0)

    def outside(self) -> str:
        return os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'shared.py')

    def test_a_linked_file_that_changes_outside_the_folder_is_reported(self) -> None:
        for link in (os.symlink, os.link):
            with self.subTest(link=link.__name__):
                target = self.outside()
                write(target, 'a = 1\n')
                link(target, self.p('pkg', 'link.py'))
                self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
                self.assertEqual(self.scans([]), 0)
                write(target, 'a = 22\n')
                self.assertEqual(self.scans([('pkg/link.py', 2)]), 1)
                os.unlink(self.p('pkg', 'link.py'))
                self.request()

    def test_a_workspace_folder_that_is_a_link_can_get_a_new_target(self) -> None:
        for name in ('a', 'b'):
            write(self.p(name, 'pyproject.toml'), TY_TABLE)
            write(self.p(name, 'm.py'), 'a = 1\n')
        link = os.path.join(os.path.dirname(self.outside()), 'current')
        os.symlink(self.p('a'), link)
        self.relay = Relay(io.BytesIO(), [link])
        self.scans([])
        os.unlink(link)
        os.symlink(self.p('b'), link)
        self.request()
        self.assertEqual(self.scans([]), 0)
        write(self.p('b', 'm.py'), 'a = 22\n')
        self.assertEqual(len(self.request()), 1)

    def test_a_workspace_folder_with_an_accent_in_its_name(self) -> None:
        for name in ('composed \u00f3', 'decomposed o\u0301', 'Upper'):
            with self.subTest(name=ascii(name)):
                write(self.p(name, 'pyproject.toml'), TY_TABLE)
                write(self.p(name, 'm.py'), 'a = 1\n')
                self.relay = Relay(io.BytesIO(), [self.p(name)])
                self.assertEqual(self.scans([]), 0)
                write(self.p(name, 'm.py'), 'a = 22\n')
                self.assertEqual(self.scans([(os.path.join(name, 'm.py'), 2)]), 1)

    def test_a_file_whose_other_hard_link_is_gone_is_reported(self) -> None:
        target = self.outside()
        write(target, 'a = 1\n')
        os.link(target, self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
        os.unlink(target)
        self.request()
        self.assertEqual(self.scans([]), 0)
        os.unlink(self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 3)]), 1)

    def test_the_target_of_a_broken_link_is_reported_when_it_appears(self) -> None:
        target = self.outside()
        os.symlink(target, self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([]), 1)
        write(target)
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)

    def test_a_link_to_itself_does_not_keep_the_comparison_on(self) -> None:
        os.symlink('link.py', self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_a_folder_whose_parent_is_renamed_is_reported_deleted(self) -> None:
        root = self.p('up', 'work')
        write(os.path.join(root, 'a.py'))
        self.relay = Relay(io.BytesIO(), [root])
        self.assertEqual(self.scans([]), 0)
        os.rename(self.p('up'), self.p('up2'))
        self.assertEqual(self.scans([('up/work', 3), ('up/work/a.py', 3)]), 1)

    def test_a_folder_whose_parent_is_replaced_is_compared_again(self) -> None:
        root = self.p('up', 'work')
        write(os.path.join(root, 'a.py'))
        write(self.p('other', 'work', 'b.py'))
        self.relay = Relay(io.BytesIO(), [root])
        self.assertEqual(self.scans([]), 0)
        os.rename(self.p('up'), self.p('old'))
        os.rename(self.p('other'), self.p('up'))
        self.assertEqual(self.scans([('up/work/a.py', 3), ('up/work/b.py', 1)]), 1)

    def test_the_close_of_a_deleted_document_starts_a_comparison(self) -> None:
        os.unlink(self.p('pkg', 'open.py'))
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)
        self.bodies(self.did_close(self.p('pkg', 'open.py')))
        self.assertEqual(self.scans([('pkg/open.py', 3)]), 1)
        self.assertEqual(self.scans([]), 0)
        self.bodies(self.did_open(self.p('pkg', 'edit.py')))
        self.bodies(self.did_close(self.p('pkg', 'edit.py')))
        self.assertEqual(self.scans([]), 0)

    @linux_only
    def test_dropped_events_start_a_comparison(self) -> None:
        with unittest.mock.patch.object(os, 'read', return_value=struct.pack('iIII', -1, 0x4000, 0, 0)):
            self.assertEqual(self.scans([]), 1)  # IN_Q_OVERFLOW
        self.assertEqual(self.scans([]), 0)

    @linux_only
    def test_events_that_do_not_matter_and_do_not_end_do_not_hold_a_request(self) -> None:
        event = struct.pack('iIII16s', 1, 0x2, 0, 16, b'some.log')
        with unittest.mock.patch.object(os, 'read', return_value=event):
            self.assertFalse(self.relay.watch.changed())
        with unittest.mock.patch.object(os, 'read', return_value=event * (EVENTS_SIZE // 32)):
            self.assertTrue(self.relay.watch.changed())  # an event that matters can wait behind these

    @linux_only  # FSEvents reports the new link
    def test_an_old_scan_is_repeated(self) -> None:
        # a hard link outside the folder that is newer than the scan: inotify tells the relay nothing
        link = self.outside()
        os.link(self.p('pkg', 'edit.py'), link)
        write(link, 'a = 22\n')
        self.assertEqual(self.scans([]), 0)
        with unittest.mock.patch.object(common, 'RESCAN_SECS', 0):
            self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_a_link_whose_target_goes_while_it_cannot_be_looked_up_is_reported(self) -> None:
        target = os.path.join(os.path.dirname(self.outside()), 'sub', 'shared.py')
        write(target)
        os.symlink(target, self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
        os.chmod(os.path.dirname(target), 0)
        self.addCleanup(os.chmod, os.path.dirname(target), 0o700)
        if os.access(target, os.F_OK):
            self.skipTest('this user looks up files in a directory without permissions (root)')
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)
        os.chmod(os.path.dirname(target), 0o700)
        os.unlink(target)
        self.assertEqual(self.scans([('pkg/link.py', 3)]), 1)

    def test_an_added_project_whose_parent_is_renamed_is_reported_deleted(self) -> None:
        wt = self.p('.claude', 'w')
        write(os.path.join(wt, 'pyproject.toml'), TY_TABLE)
        self.assertEqual(len(self.relay.project_frames(to_uri(os.path.join(wt, 'x.py')))), 1)
        self.assertEqual(self.scans([]), 2)
        self.assertEqual(self.scans([]), 0)
        os.rename(self.p('.claude'), self.p('.claude2'))
        self.assertEqual(self.scans([('.claude/w', 3), ('.claude/w/pyproject.toml', 3)]), 2)
        self.assertEqual(self.scans([]), 0)  # a folder that is gone does not keep the comparison on

    def close_directory(self, path: str) -> None:
        os.chmod(path, 0o300)
        self.addCleanup(os.chmod, path, 0o700)
        if os.access(path, os.R_OK):
            self.skipTest('this user reads a directory without permissions (root)')

    def test_a_directory_that_cannot_be_read_does_not_keep_the_comparison_on(self) -> None:
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'old.py'))
        self.assertEqual(self.scans([('pkg/sub', 1), ('pkg/sub/old.py', 1)]), 1)
        self.close_directory(sub)
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)
        self.bodies(self.did_close(self.p('pkg', 'open.py')))
        self.assertEqual(self.scans([]), 0)
        write(os.path.join(sub, 'deep.py'))
        os.chmod(sub, 0o700)
        self.assertEqual(self.scans([('pkg/sub/deep.py', 1)]), 1)

    def test_a_folder_that_cannot_be_read_keeps_the_comparison_on(self) -> None:
        self.close_directory(self.root)  # an access control list can open it with no change in os.stat
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 1)
        os.chmod(self.root, 0o700)
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_a_directory_with_an_error_that_passes_is_compared_again(self) -> None:
        real, sub = os.scandir, self.p('pkg')
        broken = unittest.mock.MagicMock()
        broken.__iter__.side_effect = OSError(errno.EIO, 'Input/output error')
        no_descriptor = OSError(errno.ENFILE, 'Too many open files in system')
        self.bodies(self.did_open(self.p('pkg', 'gone.py')))
        for name, result in (('open.py', no_descriptor), ('gone.py', broken)):
            with self.subTest(name):
                os.unlink(self.p('pkg', name))
                self.assertEqual(self.scans([]), 1)
                write(self.p('pkg', 'edit.py'), f'# {name}\n')
                with unittest.mock.patch.object(
                    os,
                    'scandir',
                    side_effect=lambda path, result=result: (
                        real(path) if path != sub else unittest.mock.Mock(side_effect=[result])()
                    ),
                ):
                    self.assertEqual(self.scans([]), 1)
                self.bodies(self.did_close(self.p('pkg', name)))
                self.assertEqual(self.scans([('pkg/edit.py', 2), (f'pkg/{name}', 3)]), 1)
                self.assertEqual(self.scans([]), 0)

    def test_an_entry_with_an_error_that_passes_is_compared_again(self) -> None:
        real = os.scandir

        class Entry:
            def __init__(self, entry: os.DirEntry[str]) -> None:
                self.entry = entry

            def __getattr__(self, name: str) -> object:
                if (self.entry.name, name) == broken:
                    raise OSError(code, os.strerror(code))
                return getattr(self.entry, name)

        def scandir(path: str) -> unittest.mock.MagicMock:
            found = unittest.mock.MagicMock()
            found.__iter__.return_value = [Entry(e) for e in real(path)]
            return found

        for broken in (('pkg', 'is_dir'), ('edit.py', 'stat')):
            for code, sure in ((errno.EIO, False), (errno.EACCES, True)):
                with self.subTest(broken=broken, code=code):
                    self.relay.watch.drop()
                    with unittest.mock.patch.object(os, 'scandir', scandir):
                        self.assertEqual(self.scans([]), 1)
                    self.assertEqual(self.relay.watch.sure, sure)

    def test_a_folder_of_another_type_with_the_same_inode_is_a_change(self) -> None:
        times = (1, 0, 0, 0, 0, 0, 0)
        directory, pipe = (os.stat_result((mode, 7, 7, *times)) for mode in (0o040700, 0o010700))
        self.assertNotEqual(fingerprint(directory), fingerprint(pipe))

    def refuse_watches(self, code: int) -> AbstractContextManager[unittest.mock.Mock]:
        real = ctypes.CDLL(None, use_errno=True)

        def add(*args: object) -> int:
            ctypes.set_errno(code)
            return -1

        libc = unittest.mock.Mock(inotify_init1=real.inotify_init1, inotify_add_watch=add)
        return unittest.mock.patch.object(ctypes, 'CDLL', return_value=libc)

    @linux_only
    def test_each_request_compares_until_each_directory_has_a_watch(self) -> None:
        with self.refuse_watches(errno.EACCES):
            write(self.p('pkg', 'edit.py'), 'a = 22\n')
            self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
            self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    @linux_only
    def test_without_watches_left_each_request_compares(self) -> None:
        self.addCleanup(setattr, Inotify, 'full', False)
        with self.refuse_watches(errno.ENOSPC):
            write(self.p('pkg', 'edit.py'), 'a = 22\n')
            self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        assert isinstance(self.relay.watch, Inotify)
        self.assertRaises(OSError, os.fstat, self.relay.watch.fd)  # other programs can have the watches
        write(self.p('pkg', 'edit.py'), 'a = 333\n')
        self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 1)

    def test_a_folder_over_the_limit_gives_its_watches_back(self) -> None:
        with max_watched(8), unittest.mock.patch.object(sys, 'stderr'):
            for i in range(8):
                write(self.p('many', f'm{i}.py'))
            self.request()
            if sys.platform == 'linux':
                assert isinstance(self.relay.watch, Inotify)
                self.assertRaises(OSError, os.fstat, self.relay.watch.fd)
            self.request()
            write(self.p('many', 'm1.py'), 'a = 22\n')
            self.assertFalse(self.relay.watch.changed())
            target = self.outside()
            write(target, TY_TABLE + 'unresolved-import = "ignore"\n')
            os.unlink(self.p('pyproject.toml'))
            os.symlink(target, self.p('pyproject.toml'))
            self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])
            self.assertFalse(self.relay.watch.changed())
            write(target, TY_TABLE)
            self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])
