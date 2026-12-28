# How the relay works

```text
Claude Code, opencode  -- LSP -->  ty-lsp-server  -- LSP -->  ty server
Codex, other clients   -- MCP -->  ty-lsp-mcp  -- LSP -->  ty-lsp-server  -- LSP -->  ty server
```

`ty-lsp-server` starts `ty server` and passes the messages between the agent and ty over standard input and
output. The sections below say what it changes or adds, and why. `ty-lsp-mcp` starts the same relay with its
first tool call, so they apply to it too.

| Module in `plugins/ty-lsp/ty_lsp` | Work |
| --- | --- |
| `server.py` | Starts ty and passes the messages |
| `relay.py` | Decides what to change or add before a message goes to ty |
| `projects.py`, `executable.py` | Find the ty projects of a workspace, and the ty to run |
| `scan.py`, `files.py` | Compare the files on disk with the last scan |
| `watch/` | Asks the system whether a scan is necessary: inotify on Linux, FSEvents on macOS |
| `memory.py` | Limits the memory of ty on Linux |
| `mcp/` | The MCP server |

The observations about ty below come from tests with ty 1.5.0 without the relay on 2026-12-18.

## Nested projects and worktrees

With a parent directory as its workspace folder, ty ignored a nested `[tool.ty]`
configuration in the test. Adding the project as a workspace folder made ty
apply it. See [ty#2034](https://github.com/astral-sh/ty/issues/2034).

At `initialize`, the relay checks `rootUri`, then `rootPath`, then its working
directory. It looks for a `ty.toml` that parses as TOML or, in the absence of that file,
a `pyproject.toml` that parses as TOML and has a `tool.ty` entry. If the root lacks a recognized
configuration, the relay searches up to three levels below it, checking up to
20,000 directories. It sends the projects it finds as workspace folders. If it
finds none, it leaves the message unchanged.

For example, a monorepo might have `services/api/pyproject.toml` with `[tool.ty]`
and `packages/client/ty.toml`, but no root configuration. The relay sends both
project directories to ty. Before forwarding `didOpen`, the relay looks up the
file's nearest configured project. It adds that folder if needed, including for
files in a separate Git worktree.

ty asks the client for one configuration item per workspace folder, and ty 1.4.0 and 1.5.0 exit with a
panic when the answer has another number of entries. A client that does not read the items can answer
with one entry. The relay gives that entry to each folder. It fills another short list with `null`, and
cuts a long one.

## Project executables

Without `TY_LSP_BIN`, the relay looks for an executable `.venv/bin/ty` in the initial project folders in order,
then in its working directory, then for `ty` on `PATH`. If it finds none, it writes an error to stderr and exits.
Projects added later share the running server.

In the test, ty running from project A's virtual environment resolved a package
from A while serving project B. A binary outside the virtual environment did not.
The relay therefore tries to run an automatically selected `.venv/bin/ty` from
`$XDG_CACHE_HOME/ty-lsp/<hash>/ty`, by default below `~/.cache`. The hash is the first 16 hexadecimal digits
of the executable's SHA-256 digest. The relay checks the full digest before reuse
and recopies a mismatched binary. It falls back to the original executable if
it cannot read the binary, write or verify the copy, or execute it according to
`os.access`. The relay does not prune old cache entries.

## Open documents changed on disk

A disk edit did not update ty's open text. A `didChange` with the same version
as `didOpen` also failed to move the references in the test. A higher version
worked.

Before forwarding a subsequent request, `didOpen`, or `didChange`, the relay looks
for changes in the workspace and then reads open documents from disk. It skips the target
of the current `didOpen` or `didChange`. If the disk text differs from the last
known full text, or the relay lacks that text, it sends `didClose` and `didOpen`
with the disk text and the last client version. These messages precede the
watched-file notifications.

When ty offers incremental text updates, the relay advertises full-text updates
in the `initialize` response instead. This avoids applying an incremental edit
twice when the reopened file already contains the edit.

## Files changed on disk

The relay supplies `workspace/didChangeWatchedFiles` notifications to cover
missing client events. See [ty#3396](https://github.com/astral-sh/ty/issues/3396)
and [Claude Code#85225](https://github.com/anthropics/claude-code/issues/85225).

- **Unopened files and packages.** Without a change event, ty kept stale text for
  an unopened file. The relay compares `.py` and `.pyi` files and reports directory
  creation and deletion. The test needed a creation event for the new package
  directory as well as its files.
- **Repaired or new configuration.** The relay tracks `pyproject.toml` and `ty.toml`.
  In the tests, ty applied a repaired `pyproject.toml` after a `Changed` event and
  a newly added one after a `Created` event.
- **File and directory replacements.** When a file replaced a directory, ty missed
  a call in the new file if deletion and creation arrived together. The relay sends
  deletions first in a separate notification when a path switches type.
  See [ty#5365](https://github.com/astral-sh/ty/issues/5365). [ruff#32074](https://github.com/astral-sh/ruff/pull/32074)
  fixed it on 2026-12-21, after the release of ty 1.5.0, so 1.5.0 still needs this.
- **Deleted open documents.** A `Deleted` event removed an open document from
  Find References. The relay defers deletion of that path and its parent directories
  while the document remains open. A later scan after close can report the deletion.
  See [ty#5366](https://github.com/astral-sh/ty/issues/5366).

The scan compares modification time, size, inode, mode, and change time. It skips
names starting with a dot, `node_modules`, `__pycache__`, `site-packages`, and
names that are not UTF-8. It does not track packages inside `.venv` or changes to
`.gitignore`. It treats nonregular configuration files as unreadable and nonregular
Python files as absent. If the scan exceeds 50,000 directories and tracked files
below a workspace folder, the relay warns on stderr and sends the client a `telemetry/event`
notification. It then restricts that folder's
scan to `pyproject.toml` and `ty.toml` directly inside it.

## When the relay leaves the scan out

On Linux and macOS, the relay leaves the scan out when the system reports no change since the last one.
A system does not report every change, for example a write through a memory map, so the relay also scans
when the last scan is 60 seconds old. It scans each time on another system, when the system refuses the
events, or when the mount list at the last scan had a workspace folder within the limit above, or a mount
below one, that is not on ext2, ext3, ext4, Btrfs, XFS or tmpfs (Linux), or APFS or HFS+ (macOS).

### Linux

The relay uses inotify. While it leaves scans out, it holds one inotify instance and a watch
for each directory that the scan reads. They count toward the limits that all programs of the user share.
When a watch is refused because `fs.inotify.max_user_watches` is used up, the relay gives its watches back
and scans each time. Raise that limit on a host where it is low for the number of directories and sessions.

### macOS

The relay uses FSEvents, which gives an event some time after the change. So before a request the
relay makes a small file in `$TMPDIR/ty-lsp-<uid>` and waits up to 0.1 seconds for the event of that file.
When it does not come in that time, earlier events can be late too, and the relay scans before each request
for a time. When a scan compares fewer than 1,000 files and directories, the relay scans each time. On GitHub's
Macs, a scan of 900 took 6 to 23 ms, and the wait took 12 ms. While four programs wrote files all the time, a
single request sometimes waited 1 second. In a larger workspace, an answer can miss these changes for up to 60
seconds:

- a change whose event comes after the one of the small file: macOS gives no guarantee for the order;
- a write to a file that the other program still has open: macOS gives the event when the file is closed;
- the deletion of a file that had another hard link, when no scan saw that link before it was gone, or when
  a later scan could not read the directory of the file.

## Memory limit

A search replay on `home-assistant/core` measured a lower peak for ty 1.5.0 than
for 0.0.107. ty 1.5.0 still keeps most of the memory of a large search after the search ends (see
[Comparison with Pyright](comparison.md)). The open issue
[ty#789](https://github.com/astral-sh/ty/issues/789) is about releasing more of it. So the relay
limits the memory of ty to `TY_LSP_MEMORY_MAX`, by default `4G`. The value `off` skips the scope request.

On Linux, after starting ty, a background thread tries to move it into a systemd
user scope named `ty-lsp-<pid>.scope`. It uses `busctl` and a process file
descriptor (pidfd) to request `MemoryMax`. It does not set `MemorySwapMax`.
Use a positive integer in bytes or append `K`, `M`, `G`, or `T` for powers of
1024. The relay rounds down to whole memory pages. A limit that rounds to zero
produces a warning instead of a scope request.

If the relay cannot obtain a pidfd or `busctl` fails, for example because the
systemd user manager is unavailable, the thread writes to stderr. ty keeps
running, and the cap is not guaranteed. It also warns if it cannot verify
the scope and limit within five seconds after `busctl` returns while ty is alive.
The `busctl` of systemd 255 (Ubuntu 24.04) cannot pass a pidfd, so ty ran without the limit there. With
systemd 259 (Ubuntu 26.04) the limit worked. On macOS, ty runs without the limit.

## Allocator background threads

The tested ty 1.5.0 binary started with jemalloc background threads disabled
and honored `_RJEM_MALLOC_CONF`. The relay sets it to `background_thread:true` when the variable is absent,
and keeps an existing value, also an empty one. Set `_RJEM_MALLOC_CONF=background_thread:false` to keep the
threads disabled.
