"""File names, fingerprints and text shared by the scan, the watchers and the MCP tools."""

import os
import stat
from collections.abc import Mapping

from ty_lsp.projects import SKIP_DIRS

type FileKey = tuple[int, int, int, int, int]
type Fingerprint = FileKey | tuple[int, int, int]

WATCHED_SUFFIXES = ('.py', '.pyi')
WATCHED_NAMES = ('pyproject.toml', 'ty.toml')


def utf8(name: str) -> bool:
    try:
        name.encode('utf-8')
        return True
    except UnicodeEncodeError:  # a name with bytes that are not UTF-8 (decoded with surrogateescape)
        return False


def skipped(name: str) -> bool:
    """Whether the comparison of files on disk skips a directory or file with this name."""
    return name.startswith('.') or name in SKIP_DIRS or not utf8(name)


def compared_name(name: str) -> bool:
    """Whether the comparison reads a file with this name, when it is not skipped."""
    return name.endswith(WATCHED_SUFFIXES) or name in WATCHED_NAMES


def scanned(name: str, directory: int) -> bool:
    """Whether the comparison reads a file, or a directory, with this name."""
    return not skipped(name) and bool(directory or compared_name(name))


def file_key(st: os.stat_result) -> FileKey | None:
    """The fingerprint of a regular file, None for another kind (a named pipe, a device). The scan lists
    a configuration file of another kind as unread, so it keeps its previous state and is not reported:
    a report of a configuration file makes ty load its configuration again, and a read of a named pipe
    with no writer blocks. A Python file of another kind counts as absent, so a regular one that it
    replaced is reported as deleted."""
    if not stat.S_ISREG(st.st_mode):
        return None
    # The mode and the change time too: a configuration file that ty could not read at start is reported when
    # chmod or chown makes it readable. chown leaves the modification time, size and inode as they were.
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode, st.st_ctime_ns)


def fingerprint(st: os.stat_result) -> Fingerprint:
    """What Watch compares of a path that it looks at itself: the file_key of a regular file, else its device,
    inode and type."""
    return file_key(st) or (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode))


def look(path: str | bytes) -> Fingerprint | int | None:
    """The fingerprint of path now, or the error number when it cannot be looked up."""
    try:
        return fingerprint(os.stat(path))
    except OSError as error:
        return error.errno


def compared(path: str, coverage: Mapping[str, bool]) -> bool:
    """Whether a scan with this coverage (Relay.scan_folders) compares path: the nearest of path and its
    ancestors that is in coverage was read, and no name below that one is skipped."""
    while path not in coverage:
        parent = os.path.dirname(path)
        if parent == path or skipped(os.path.basename(path)):
            return False
        path = parent
    return coverage[path]


def nonblocking(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK)


def read_text(path: str) -> str | None:
    """The file's text as Claude Code reads it (UTF-8, line endings kept), or None when it is not a
    regular file or cannot be read. The open does not wait for a writer: a named pipe at the path
    would block it."""
    try:
        with open(path, encoding='utf-8', errors='replace', newline='', opener=nonblocking) as f:
            return f.read() if stat.S_ISREG(os.fstat(f.fileno()).st_mode) else None
    except OSError:
        return None
