import os
import stat
from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal

from ty_lsp.projects import SKIP_DIRS

if TYPE_CHECKING:
    from ty_lsp.watch.common import Watch

type FileKey = tuple[int, int, int, int, int]
type Fingerprint = FileKey | tuple[int, int, int]
type State = dict[str, Literal['dir'] | FileKey]
type Snapshot = tuple[State, list[str]]

MAX_WATCHED = 50000
WATCHED_SUFFIXES = ('.py', '.pyi')
WATCHED_NAMES = ('pyproject.toml', 'ty.toml')
DIR: Literal['dir'] = 'dir'  # the disk_state value of a directory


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
    a report of a configuration file makes ty load its configuration again (from a review's reading of
    ty's source), and a read of a named pipe with no writer blocks. A Python file of another kind counts
    as absent, so a regular one that it replaced is reported as deleted."""
    if not stat.S_ISREG(st.st_mode):
        return None
    # The mode and the change time too: a configuration file that ty could not read at start is reported when
    # chmod or chown makes it readable. chown leaves the modification time, size and inode as they were.
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode, st.st_ctime_ns)


def fingerprint(st: os.stat_result) -> Fingerprint:
    """What Watch compares of a path that it looks at itself: the file_key of a regular file, else its device,
    inode and type."""
    key = file_key(st)
    return key if key is not None else (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode))


def look(path: str | bytes) -> Fingerprint | int | None:
    """The fingerprint of path now, or the error number when it cannot be looked up."""
    try:
        return fingerprint(os.stat(path))
    except OSError as error:
        return error.errno


def disk_state(folder: str, watch: 'Watch') -> Snapshot | tuple[None, None]:
    """(state, unread) of folder and below. state maps the path of folder and of each directory below it
    to DIR, and the path of each Python file and ty configuration file below it that is a regular file
    to its file_key. unread lists the paths that could not be read for a reason other than being gone,
    and the configuration files that are not regular files. (None, None) when the walk meets
    more than MAX_WATCHED entries below folder. A name that is not UTF-8 is skipped: ty 0.0.107 stops on a
    file URI that does not decode to UTF-8. watch is the Watch of this scan."""
    folder = os.path.normpath(folder)
    state: State = {}
    unread: list[str] = []
    stack, seen = [folder], 0
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            # The watch on the parent of d reports a change of the permissions of d. A folder has none on its parent.
            # Another error, for example no free descriptor, can pass without an event.
            if d == folder or not isinstance(error, PermissionError):
                watch.drop()
            unread.append(d)
            continue
        state[d] = DIR
        with it:
            watch.add(d)
            try:
                for e in it:
                    if skipped(e.name):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                            state[e.path] = DIR
                        elif compared_name(e.name):
                            key = file_key(watch.stat(e))
                            if key is None:
                                if e.name in WATCHED_NAMES:
                                    unread.append(e.path)
                                continue
                            state[e.path] = key
                        else:
                            continue
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        if not isinstance(error, PermissionError) and e.path not in watch.noted:
                            watch.drop()
                        unread.append(e.path)
                        continue
                    seen += 1
                    if seen > MAX_WATCHED:
                        return None, None
            except OSError:
                watch.drop()
                unread.append(d)
    return state, unread


def config_paths(folder: str) -> list[str]:
    return [os.path.join(os.path.normpath(folder), name) for name in WATCHED_NAMES]


def config_state(folder: str) -> Snapshot:
    """(state, unread) as disk_state gives them, for the ty configuration files directly in folder."""
    state: State = {}
    unread: list[str] = []
    for path in config_paths(folder):
        try:
            key = file_key(os.stat(path))
            if key is None:
                unread.append(path)
            else:
                state[path] = key
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            unread.append(path)
    return state, unread


def compared(path: str, coverage: Mapping[str, bool]) -> bool:
    """Whether a scan with this coverage (Relay.scan) compares path: the nearest of path and its
    ancestors that is in coverage was read, and no name below that one is skipped."""
    while path not in coverage:
        parent = os.path.dirname(path)
        if parent == path or skipped(os.path.basename(path)):
            return False
        path = parent
    return coverage[path]
