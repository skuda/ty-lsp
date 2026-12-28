"""Compare a folder's Python and configuration files with the help of a filesystem watch."""

import os
from typing import Literal

from ty_lsp.files import WATCHED_NAMES, FileKey, compared_name, file_key, skipped
from ty_lsp.watch.common import Watch

type State = dict[str, Literal['dir'] | FileKey]
type Snapshot = tuple[State, list[str]]

MAX_WATCHED = 50000
DIR: Literal['dir'] = 'dir'  # the disk_state value of a directory


def disk_state(folder: str, watch: Watch) -> Snapshot | None:
    """(state, unread) of folder and below. state maps the path of folder and of each directory below it
    to DIR, and the path of each Python file and ty configuration file below it that is a regular file
    to its file_key. unread lists the paths that could not be read for a reason other than being gone,
    and the configuration files that are not regular files. None when the walk meets
    more than MAX_WATCHED entries below folder. A name that is not UTF-8 is skipped: ty 0.0.107 stops on a
    file URI that does not decode to UTF-8. watch is the Watch of this scan."""
    folder = os.path.normpath(folder)
    state: State = {}
    unread: list[str] = []
    stack = [folder]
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
                            if key is not None:
                                state[e.path] = key
                            elif e.name in WATCHED_NAMES:
                                unread.append(e.path)
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        if not isinstance(error, PermissionError) and e.path not in watch.noted:
                            watch.drop()
                        unread.append(e.path)
                    if len(state) > MAX_WATCHED + 1:  # folder itself does not count
                        return None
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
