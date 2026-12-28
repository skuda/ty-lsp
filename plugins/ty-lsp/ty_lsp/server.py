"""Run ty's language server for Claude Code, rooted at the ty project(s) of the session.

Claude Code starts this relay from the plugin's lspServers entry and talks LSP over stdio.
"""

import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import threading
from types import FrameType
from typing import IO, cast

from ty_lsp.executable import find_ty
from ty_lsp.frames import decoded, frame, read_frame, read_raw
from ty_lsp.memory import cap_memory, open_pidfd
from ty_lsp.messages import RequestId
from ty_lsp.relay import Relay, rewrite_initialize, whole_text_sync


def die_with_parent() -> None:
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})  # main() blocks it, and ty would inherit that
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def end_ty_on_sigterm(server: subprocess.Popen[bytes]) -> None:
    """End ty with this process. The signal of die_with_parent is for Linux only, and a process can ignore it. No
    wait here: ty-lsp-mcp sends this process a SIGKILL soon after the SIGTERM."""

    def end(signum: int, _frame: FrameType | None) -> None:
        server.kill()
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, end)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


def copy_frame(header: bytes, body: bytes, dst: IO[bytes], relay: Relay, init_id: RequestId) -> RequestId:
    raw = header + body
    # Decode only the frames that can matter: an answer can hold tens of thousands of symbols.
    msg = decoded(body) if init_id is not None or b'workspace/configuration' in body else None
    if msg is not None:
        if msg.get('method') == 'workspace/configuration':
            params = msg.get('params') or {}
            relay.asked[msg.get('id')] = len(cast(list[object], params.get('items') or []))
        elif 'method' not in msg and init_id is not None and msg.get('id') == init_id:
            raw, init_id = frame(whole_text_sync(msg)), None
    dst.write(raw)  # one call per frame: the relay's main thread can write a notification
    dst.flush()
    return init_id


def copy_out(server: subprocess.Popen[bytes], dst: IO[bytes], relay: Relay, init_id: RequestId) -> None:
    """Copy ty's stdout to ours, with ty's answer to the initialize request init_id passed through
    whole_text_sync, and note in relay.asked the number of items of each workspace/configuration request.
    When ty closes it, end this process with ty's exit code, so the relay never outlives the server
    while it waits on stdin."""
    assert server.stdout is not None
    while (parts := read_raw(server.stdout)) is not None:
        init_id = copy_frame(*parts, dst, relay, init_id)
        del parts  # an answer can be large, and the next one can come hours later
    try:
        code = server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.terminate()
        code = server.wait()
    try:
        if code < 0:
            hint = ' A memory limit can do that; see TY_LSP_MEMORY_MAX.' if code == -signal.SIGKILL else ''
            sys.stderr.write(f'ty-lsp: signal {-code} stopped ty.{hint}\n')
            sys.stderr.flush()
    finally:
        os._exit(code if code >= 0 else 1)


def main() -> int:
    stdin = sys.stdin.buffer
    # Two threads write to stdout. With PYTHONUNBUFFERED, sys.stdout.buffer has no lock that keeps a frame whole.
    stdout = open(sys.stdout.fileno(), 'wb', closefd=False)  # noqa: SIM115 - it lives as long as the process
    cwd = os.getcwd()
    raw, msg = read_frame(stdin)
    if raw is None:
        return 0
    folders, init_id = [cwd], None
    if msg is not None and msg.get('method') == 'initialize':
        msg, folders = rewrite_initialize(msg, cwd)
        raw, init_id = frame(msg), msg.get('id')
    ty = find_ty(folders, cwd, os.environ)
    if ty is None:
        sys.stderr.write(
            f'ty-lsp: no ty binary: TY_LSP_BIN is unset, no .venv/bin/ty in {[*folders, cwd]}, and PATH has no ty\n'
        )
        return 1
    env = os.environ.copy()
    env.setdefault('_RJEM_MALLOC_CONF', 'background_thread:true')
    runtime = f'/run/user/{os.getuid()}'
    if os.path.isdir(runtime):  # busctl needs the variable, and a client can start the relay without it
        os.environ.setdefault('XDG_RUNTIME_DIR', runtime)
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})  # until its handler can end ty
    server = subprocess.Popen(
        [ty, 'server'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        preexec_fn=die_with_parent,  # noqa: PLW1509 - the relay starts its threads after Popen
        env=env,
    )
    end_ty_on_sigterm(server)
    # Taken before copy_out can reap ty, so the pidfd names ty and not a process that reuses its pid.
    pidfd = open_pidfd(server.pid)
    threading.Thread(target=cap_memory, args=(server.pid, pidfd, os.environ), daemon=True).start()
    assert server.stdin is not None
    relay = Relay(server.stdin, folders, stdout)
    threading.Thread(target=copy_out, args=(server, stdout, relay, init_id), daemon=True).start()
    try:
        relay.send(raw)
        while True:
            raw, msg = read_frame(stdin)
            if raw is None:
                break
            relay.forward(raw, msg)
    except BrokenPipeError:
        pass
    with contextlib.suppress(BrokenPipeError):
        server.stdin.close()
    # copy_out ends the process when ty exits; this wait only bounds a server that ignores EOF.
    try:
        server.wait(timeout=30)
    except subprocess.TimeoutExpired:
        server.terminate()
    threading.Event().wait(10)
    return 1
