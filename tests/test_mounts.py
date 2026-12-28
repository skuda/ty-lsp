import ctypes
import os
import types
import unittest.mock

from support import Tree, write
from ty_lsp.watch import common
from ty_lsp.watch.common import local_filesystems
from ty_lsp.watch.mounts import linux_mounts, mac_mounts


class TestLocalFilesystems(Tree):
    def test_only_local_filesystems_are_watched(self) -> None:
        root = self.p('w s')
        os.mkdir(root)

        def local(*mounts: tuple[str, str]) -> bool:
            write(
                self.p('mountinfo'),
                ''.join(f'36 35 98:0 / {point} rw,noatime shared:1 - {kind} /dev/x rw\n' for point, kind in mounts),
            )
            return self.local(root, 'mountinfo')

        self.enterContext(unittest.mock.patch.object(common, 'LOCAL_FILESYSTEMS', {b'ext4', b'xfs'}))
        point = root.replace(' ', '\\040')
        self.assertTrue(local(('/', 'ext4')))
        self.assertTrue(local(('/', 'nfs4'), (point, 'xfs')))
        self.assertTrue(local(('/', 'ext4'), (point + '-other', 'nfs4')))
        self.assertFalse(local(('/', 'ext4'), (point, 'fuse.sshfs')))
        self.assertFalse(local(('/', 'ext4'), (point + '/sub', 'nfs4')))
        self.assertFalse(local(('/', 'ext4'), (point, 'ext4'), (point, '9p')))
        self.assertTrue(local(('/', 'ext4'), (point + '\rx', 'nfs4')))
        self.assertFalse(local())
        write(self.p('mountinfo'), '36 35 98:0 /\n')
        self.assertFalse(self.local(root, 'mountinfo'))
        self.assertFalse(self.local(root, 'absent'))

    def local(self, root: str, name: str) -> bool:
        return local_filesystems([root], lambda: linux_mounts(self.p(name)))

    def test_a_mount_list_that_can_be_incomplete_is_not_used(self) -> None:
        for count, points in ((3, 1), (10, 1), (11, 0), (-1, 0)):  # the relay asks for room for 3 + 8
            with self.subTest(count):
                libc = types.SimpleNamespace(getfsstat=lambda found, _size, _flags, n=count: n if found else 3)
                with unittest.mock.patch.object(ctypes, 'CDLL', return_value=libc):
                    self.assertEqual(len(mac_mounts()), points)
