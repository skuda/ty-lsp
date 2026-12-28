"""ty binary: $TY_LSP_BIN; else the .venv/bin/ty of the first folder that has one, then of the working
directory; else `ty` on PATH. A binary from a .venv runs as a copy in
$XDG_CACHE_HOME/ty-lsp/<first 16 hex digits of its SHA-256>/ (default ~/.cache), because ty 0.0.107
started from the start checkout's .venv resolved a worktree file's packages from that .venv, not
from the worktree's own. The copy has the bytes of the project's binary, so it keeps the version the
project pins. A cached copy whose bytes do not match the binary is copied again. When the binary
cannot be read, or the copy cannot be written, does not match the binary after copying, or is not
executable, the .venv binary itself runs.
"""

import contextlib
import hashlib
import os
import shutil
from collections.abc import Mapping, Sequence


def find_ty(folders: Sequence[str], cwd: str, env: Mapping[str, str]) -> str | None:
    explicit = env.get('TY_LSP_BIN')
    if explicit not in (None, ''):
        return explicit
    for root in (*folders, cwd):
        local = os.path.join(root, '.venv', 'bin', 'ty')
        if os.access(local, os.X_OK):
            return outside_venv(local, env)
    return shutil.which('ty', path=env.get('PATH'))


def sha256_of(path: str) -> str:
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def has_digest(path: str, digest: str) -> bool:
    try:
        return sha256_of(path) == digest
    except OSError:
        return False


def outside_venv(ty: str, env: Mapping[str, str]) -> str:
    """A copy of ty in the cache directory, named after the SHA-256 of its bytes, or ty itself when
    ty cannot be read, or when the copy cannot be written, does not match ty, or is not executable."""
    try:
        digest = sha256_of(ty)
    except OSError:
        return ty
    base = env.get('XDG_CACHE_HOME')
    cache = os.path.join(
        base if base not in (None, '') else os.path.join(os.path.expanduser('~'), '.cache'), 'ty-lsp', digest[:16]
    )
    copy = os.path.join(cache, 'ty')
    if not has_digest(copy, digest):
        tmp = f'{copy}.{os.getpid()}.tmp'
        try:
            os.makedirs(cache, exist_ok=True)
            shutil.copy2(ty, tmp)
            # ty can change on disk between the hash above and the copy.
            if not has_digest(tmp, digest):
                raise OSError(f'{tmp} does not match the hash of {ty}')
            os.replace(tmp, copy)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            return ty
    # access(X_OK) also fails for a file on a noexec mount, where the copy would not start.
    return copy if os.access(copy, os.X_OK) else ty
