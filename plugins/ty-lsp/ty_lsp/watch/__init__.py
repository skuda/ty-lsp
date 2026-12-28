import sys

from ty_lsp.watch.common import Watch

WATCH: type[Watch]
if sys.platform == 'linux':
    from ty_lsp.watch.inotify import Inotify

    WATCH = Inotify
elif sys.platform == 'darwin':
    from ty_lsp.watch.fsevents import FSEvents

    WATCH = FSEvents
else:
    WATCH = Watch
