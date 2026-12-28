import sys

from ty_lsp.watch.common import Watch
from ty_lsp.watch.fsevents import FSEvents
from ty_lsp.watch.inotify import Inotify

WATCH = {'linux': Inotify, 'darwin': FSEvents}.get(sys.platform, Watch)
