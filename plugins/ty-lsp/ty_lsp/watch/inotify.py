import ctypes
import errno
import os
import struct
import weakref
from typing import override

from ty_lsp.files import scanned
from ty_lsp.watch.common import Watch, local_filesystems
from ty_lsp.watch.mounts import linux_mounts

# From linux/inotify.h. IN_CHANGES: content, attributes, moved from, moved to, created, deleted.
IN_CHANGES, IN_ONLYDIR, IN_ISDIR = 0x2 | 0x4 | 0x40 | 0x80 | 0x100 | 0x200, 0x1000000, 0x40000000
EVENTS_SIZE = 1 << 20  # bytes; the events of a kernel queue of the default length with short names need half of it


class Inotify(Watch):
    """The Watch of Linux. It puts an inotify watch on each directory that the scan reads."""

    full = False  # the user has no inotify watches left

    @override
    def start(self, folders: list[str]) -> bool:
        if self.full or not local_filesystems(folders, linux_mounts):
            return False
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.fd: int = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            return False
        self.close = weakref.finalize(self, os.close, self.fd)
        return True

    @override
    def add(self, directory: str) -> None:
        if self.sure and self.libc.inotify_add_watch(self.fd, os.fsencode(directory), IN_CHANGES | IN_ONLYDIR) < 0:
            Inotify.full = ctypes.get_errno() == errno.ENOSPC
            self.drop()

    @override
    def drop(self) -> None:
        """Give the watches back too."""
        if self.sure:
            self.sure = False
            self.close()

    @override
    def event(self) -> bool:
        """Whether an event came for a path that a scan compares, or for a watched directory itself, or because the
        kernel dropped events."""
        try:
            data = os.read(self.fd, EVENTS_SIZE)
        except BlockingIOError:
            return False
        at = 0
        while at < len(data):
            _, mask, _, size = struct.unpack_from('iIII', data, at)
            name = os.fsdecode(data[at + 16 : at + 16 + size].rstrip(b'\0'))
            at += 16 + size
            if not name or scanned(name, mask & IN_ISDIR):
                return True
        return len(data) > EVENTS_SIZE - 272  # more events can wait: one has 16 bytes and a name of up to 256
