import ctypes
import os
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterable
from typing import ClassVar, override

from ty_lsp.scan import compared, look, scanned
from ty_lsp.watch.common import RESCAN_SECS, Watch, local_filesystems, true_path
from ty_lsp.watch.mounts import mac_mounts

# From FSEvents.h of macOS. FS_STREAM: events for single files, events for the paths above a folder, no delay for the
# first event. FS_SCAN: must scan subdirectories, a path above a folder changed, mount, unmount.
FS_STREAM, FS_SCAN = 0x10 | 0x4 | 0x2, 0x1 | 0x20 | 0x40 | 0x80
FS_FILE, FS_DIR, FS_LINK, FS_SINCE_NOW = 0x10000, 0x20000, 0x40000, 0xFFFFFFFFFFFFFFFF
MARKER_SECS = 0.1  # see Stream
MIN_PATHS = 1000  # see FSEvents


def end_stream(services: ctypes.CDLL, stream: ctypes.c_void_p, queue: ctypes.c_void_p, _callback: object) -> None:
    """End an FSEvents stream. macOS can still run the callback after Invalidate, and Python must not free it then or
    end the process. So this waits until the queue has run what it had, with an empty job: free(NULL)."""
    libc = ctypes.CDLL(None)
    services.FSEventStreamStop(stream)
    services.FSEventStreamInvalidate(stream)
    libc.dispatch_sync_f(queue, None, libc.free)
    services.FSEventStreamRelease(stream)
    libc.dispatch_release(queue)


class Stream:
    """The FSEvents stream of macOS for the roots, which true_path gave. count grows with each event for a path that a
    scan compares.

    macOS gives an event some time after the change. So caught_up() makes a marker, a file in a directory that the
    stream reports too, and waits for its event. macOS gives no guarantee for the order: on a busy machine, an event
    for an earlier change can come after the one of the marker. A marker that takes longer than MARKER_SECS is a sign
    of that, and then caught_up() of this stream is False for RESCAN_SECS."""

    close: Callable[[], object]
    marker = 0  # the number of the last marker of this process: a late event for an earlier stream matches no new one

    def __init__(self, roots: list[bytes]) -> None:
        self.roots, self.count = roots, 0
        self.wanted: bytes | None = None
        self.reached: bytes | None = None
        self.slow = 0.0
        self.below = tuple(root.rstrip(b'/') + b'/' for root in roots)
        self.coverage = {os.fsdecode(root): True for root in roots}  # see compared
        self.news = threading.Condition()
        home = os.path.join(tempfile.gettempdir(), f'ty-lsp-{os.getuid()}')
        os.makedirs(home, mode=0o700, exist_ok=True)
        self.home = true_path(home)
        self.create()

    def create(self) -> None:
        """Start the stream. OSError when macOS refuses it."""
        pointer = ctypes.c_void_p
        foundation = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        services = self.services = ctypes.CDLL('/System/Library/Frameworks/CoreServices.framework/CoreServices')
        text, array, make = (
            foundation.CFStringCreateWithFileSystemRepresentation,
            foundation.CFArrayCreate,
            services.FSEventStreamCreate,
        )
        text.restype, text.argtypes = pointer, [pointer, ctypes.c_char_p]
        array.restype, array.argtypes = pointer, [pointer, pointer, ctypes.c_long, pointer]
        kind = ctypes.CFUNCTYPE(
            None,
            pointer,
            pointer,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_uint32),
            pointer,
        )
        make.restype, make.argtypes = (
            pointer,
            [pointer, kind, pointer, pointer, ctypes.c_uint64, ctypes.c_double, ctypes.c_uint32],
        )
        callback = kind(
            lambda _stream, _info, size, paths, flags, _ids: self.events(zip(paths[:size], flags[:size], strict=True))
        )
        made = [text(None, path) for path in [*self.roots, self.home]]
        if all(made):
            callbacks = ctypes.addressof(ctypes.c_byte.in_dll(foundation, 'kCFTypeArrayCallBacks'))
            made.append(array(None, (pointer * len(made))(*made), len(made), callbacks))
        # When macOS made all of them, the last one is the array.
        self.ref = pointer(make(None, callback, None, made[-1], FS_SINCE_NOW, 0.0, FS_STREAM) if all(made) else None)
        for used in filter(None, made):
            foundation.CFRelease(pointer(used))
        if not self.ref:
            raise OSError('FSEventStreamCreate')
        libc = ctypes.CDLL(None)
        new_queue = libc.dispatch_queue_create
        new_queue.restype, new_queue.argtypes = pointer, [ctypes.c_char_p, pointer]
        queue = pointer(new_queue(b'ty-lsp', None))
        services.FSEventStreamSetDispatchQueue(self.ref, queue)
        services.FSEventStreamStart.restype = ctypes.c_bool
        if not services.FSEventStreamStart(self.ref):  # FSEvents.h allows no Stop now
            services.FSEventStreamInvalidate(self.ref)
            services.FSEventStreamRelease(self.ref)
            libc.dispatch_release(queue)
            raise OSError('FSEventStreamStart')
        # callback keeps self. So the stream ends with close() or with the process, not when nothing uses self.
        self.close = weakref.finalize(self, end_stream, services, self.ref, queue, callback)

    def flush(self, call: str) -> None:
        getattr(self.services, 'FSEventStreamFlush' + call)(self.ref)

    def events(self, events: Iterable[tuple[bytes, int]]) -> None:
        """Runs in a thread of macOS for each group of events, (path, flags) each."""
        with self.news:
            for raw_path, flags in events:
                try:
                    path = raw_path.rstrip(b'/')
                    if path == self.wanted:
                        self.reached = path
                    else:
                        self.count += flags & FS_SCAN != 0 or self.matters(path, flags)
                except Exception:  # ctypes would only print it, and a lost event is worse than a scan
                    self.count += 1
            self.news.notify_all()

    def matters(self, path: bytes, flags: int) -> bool:
        """Whether a scan compares path. True too for a path that is not below a root: it is a root itself, or its
        spelling is not the one of the root."""
        if not path.startswith(self.below):
            # home is no root, and a file in it is a marker of an earlier call or of another relay.
            return self.home not in (path, os.path.dirname(path))
        above, name = os.path.split(os.fsdecode(path))
        return compared(above, self.coverage) and scanned(name, flags & FS_DIR or not flags & (FS_FILE | FS_LINK))

    def caught_up(self) -> bool:
        """Whether the events for the changes before this call came, as far as macOS can show it."""
        if time.monotonic() < self.slow:
            return False
        Stream.marker += 1
        self.wanted = os.path.join(self.home, b'%d-%d' % (os.getpid(), self.marker))
        try:
            os.makedirs(self.home, mode=0o700, exist_ok=True)  # macOS removes old temporary directories
            os.close(os.open(self.wanted, os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600))
            self.flush('Async')
            with self.news:
                came = self.news.wait_for(lambda: self.reached == self.wanted, MARKER_SECS)
            os.unlink(self.wanted)
        except OSError:
            came = False
        if came:
            self.flush('Sync')  # the events that macOS has and did not give yet
        else:
            self.slow = time.monotonic() + RESCAN_SECS
        return came


class FSEvents(Watch):
    """The Watch of macOS. One Stream serves the scans one after the other, as long as the roots are the same.

    A marker took 12 ms on the Macs of GitHub, and the scan of 900 paths 6 to 23 ms. A scan also needs no order of
    events. So done() closes the Stream after a scan of fewer than MIN_PATHS paths."""

    stream: ClassVar[Stream | None] = None
    small = False
    linked: ClassVar[set[tuple[int, int]]] = set()
    before: ClassVar[set[tuple[int, int]]] = set()  # device and inode from the previous scan; see shared

    @override
    def start(self, folders: list[str]) -> bool:
        FSEvents.before, FSEvents.linked = self.linked, set()
        roots = [true_path(folder) for folder in folders]
        if self.small or not local_filesystems(roots, mac_mounts):
            return False
        if self.stream is not None and self.stream.roots != roots:
            self.end()
        try:
            stream = self.stream if self.stream is not None else Stream(roots)
            FSEvents.stream = stream
        except (OSError, AttributeError):  # AttributeError: a library without one of the functions
            return False
        # A folder that is a link can have had another target when true_path followed it.
        ready = stream.caught_up() and all(
            look(root) == self.noted[folder] for folder, root in zip(folders, roots, strict=True)
        )
        self.seen = stream.count  # these events are for changes that the scan, which starts now, sees
        return ready

    def end(self) -> None:
        if self.stream is not None:
            self.stream.close()
        FSEvents.stream = None

    @override
    def done(self, paths: int) -> None:
        FSEvents.small = paths < MIN_PATHS
        if self.small:
            self.drop()
            self.end()

    @override
    def shared(self, st: os.stat_result) -> bool:
        """macOS sent no event for the deletion of a file whose other hard link was gone already. So a file that the
        last scan had here stays here. A file is not here when no scan saw its other link, or when a later scan could
        not read its directory."""
        key = st.st_dev, st.st_ino
        if st.st_nlink > 1 or key in self.before:
            self.linked.add(key)
        return key in self.linked

    @override
    def event(self) -> bool:
        stream = self.stream
        return stream is None or stream.count != self.seen or not stream.caught_up() or stream.count != self.seen
