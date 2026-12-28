import fcntl
import os
import sys
import time
from collections.abc import Callable, Sequence

from ty_lsp.files import fingerprint, look

LOCAL_FILESYSTEMS = (
    {b'apfs', b'hfs'} if sys.platform == 'darwin' else {b'ext2', b'ext3', b'ext4', b'btrfs', b'xfs', b'tmpfs'}
)  # see Watch
RESCAN_SECS = 60  # see Watch


def true_path(path: str | bytes) -> bytes:
    """The path without symbolic links and, for a directory on macOS, with the letter case of the names on disk, as
    bytes."""
    if sys.platform == 'darwin':
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
            try:
                return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b'\0')
            finally:
                os.close(fd)
        except OSError:
            pass
    return os.fsencode(os.path.realpath(path))


def local_filesystems(folders: Sequence[str | bytes], mounts: Callable[[], dict[bytes, bytes]]) -> bool:
    """Whether each folder, and each mount below it, is on a filesystem of LOCAL_FILESYSTEMS. mounts gives the mount
    points and their filesystem types."""
    try:
        points = mounts()
    except (OSError, IndexError):
        return False
    for folder in folders:
        real = true_path(folder).rstrip(b'/') + b'/'
        above = [point for point in points if real.startswith(point.rstrip(b'/') + b'/')]
        below = [kind for point, kind in points.items() if point.startswith(real)]
        if not above or not LOCAL_FILESYSTEMS.issuperset([points[max(above, key=len)], *below]):
            return False
    return True


class Watch:
    """Answers whether the scan of all folders that starts after it was made would now give another result.
    changed() is False when nothing says so; then the relay leaves the next scan out.

    The system reports a change through the path that the change was made with. So changed() itself looks at the
    paths in noted: the folders that the scan reads, the files that are symbolic links, those for which shared() is
    True, and the configuration files of a folder over MAX_WATCHED. The system does not report everything, for example
    a write through a memory map. So changed() is also True when the scan is RESCAN_SECS old. It is always True when
    sure is False, which start() or drop() decides. This class is for a system without events: Linux has Inotify and
    macOS has FSEvents. Both trust only a folder on LOCAL_FILESYSTEMS in the mount list as the scan starts, because a
    system does not report what another host changes."""

    def __init__(self, folders: list[str]) -> None:
        self.made = time.monotonic()
        self.noted = {folder: look(folder) for folder in folders}  # before start, which can follow a link in folder
        self.sure = self.start(folders)

    def start(self, folders: list[str]) -> bool:
        """Whether changed() can rely on events from now on."""
        return False

    def add(self, directory: str) -> None:
        """Call when the scan has opened directory and before it reads the entries, so that no change falls between
        the two."""

    def drop(self) -> None:
        """changed() is True from now on."""
        self.sure = False

    def done(self, paths: int) -> None:
        """Call at the end of the scan with the number of paths that it compared."""

    def shared(self, st: os.stat_result) -> bool:
        """Whether a change of this file can come without an event because of another hard link."""
        return st.st_nlink > 1

    def stat(self, entry: os.DirEntry[str]) -> os.stat_result:
        """entry.stat(), noted when the file can change without an event in the directory of entry."""
        try:
            st = entry.stat()
        except OSError as error:
            if entry.is_symlink():
                self.noted[entry.path] = error.errno
            raise
        if entry.is_symlink() or self.shared(st):
            self.noted[entry.path] = fingerprint(st)
        return st

    def event(self) -> bool:
        """Whether an event calls for a scan. Without an event source, scan again."""
        return True

    def changed(self) -> bool:
        return (
            not self.sure
            or time.monotonic() - self.made > RESCAN_SECS
            or self.event()
            or any(look(path) != seen for path, seen in self.noted.items())
        )
