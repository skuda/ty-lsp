import ctypes
import re


class Mount(ctypes.Structure):
    """struct statfs of macOS with 64-bit inode numbers."""

    _fields_ = [
        ('sizes', ctypes.c_uint32 * 2),
        ('counts', ctypes.c_uint64 * 5),
        ('numbers', ctypes.c_uint32 * 6),
        ('kind', ctypes.c_char * 16),
        ('point', ctypes.c_char * 1024),
        ('source', ctypes.c_char * 1024),
        ('rest', ctypes.c_uint32 * 8),
    ]


def linux_mounts(mountinfo: str = '/proc/self/mountinfo') -> dict[bytes, bytes]:
    """Mount point -> filesystem type. A later mount on the same point hides the earlier one."""
    points = {}
    with open(mountinfo, 'rb') as f:
        for line in f:
            left, _, right = line.partition(b' - ')
            point = re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), left.split(b' ')[4])
            points[point] = right.split(b' ')[0]
    return points


def mac_mounts() -> dict[bytes, bytes]:
    """The same for macOS. Empty when macOS does not give the complete list."""
    libc = ctypes.CDLL(None)
    getfsstat = getattr(libc, 'getfsstat$INODE64', None) or libc.getfsstat  # the first name is for x86_64
    found = (Mount * (getfsstat(None, 0, 2) + 8))()  # 2: MNT_NOWAIT
    count = getfsstat(found, ctypes.sizeof(found), 2)
    return {m.point: m.kind for m in found[:count]} if 0 < count < len(found) else {}
