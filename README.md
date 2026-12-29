# ty-lsp

ty as the Python language server for coding agents: a plugin for Claude Code, a language server for
opencode, and a read-only MCP server for Codex and other MCP clients. See [Other agents](#other-agents)
for the last two.

A Python relay runs [`ty server`](https://github.com/astral-sh/ty) for `.py` and `.pyi` files and passes
Language Server Protocol messages between the agent and ty over standard input and output. The MCP
server uses the same relay.

## Install

Use Python 3.12 or newer as `python3`, on Linux or macOS. Native Windows is not supported: the relay
starts ty with `preexec_fn`, which Python provides only on POSIX.

The relay runs the first ty it finds: `TY_LSP_BIN`, then an executable `.venv/bin/ty` in a workspace
folder (including the projects the relay adds) or in its working directory, then `ty` on `PATH`. A
project's `.venv/bin/ty` runs with your permissions, so open only projects you trust, or set
`TY_LSP_BIN` to a trusted absolute path. For example:

```sh
python3 -m pip install ty==1.5.0
```

In Claude Code, run:

```text
/plugin marketplace add skuda/ty-lsp
/plugin install ty-lsp@ty-lsp
```

Installing this plugin does not turn off another Python language server plugin. If one is
installed (for example a Pyright plugin), disable it, reload, and check `/plugin` for errors.

## Other agents

Clone the repository, and use the absolute path of the clone in place of `/path/to/ty-lsp`.
The requirements above apply here too.

### Codex and other MCP clients

`plugins/ty-lsp/bin/ty-lsp-mcp` is an MCP server on standard input and output. For Codex:

```sh
codex mcp add ty-lsp -- /path/to/ty-lsp/plugins/ty-lsp/bin/ty-lsp-mcp
```

The workspace root is `--root DIR`, else `TY_LSP_ROOT`, else the directory that the client starts the
server in. In a test, Codex 0.167.1 did not pass the variables of the Configuration section to the
server. Give it one with `--env`, for example
`codex mcp add ty-lsp --env TY_LSP_BIN=/path/to/ty -- ...`.

| Tool | Answer |
| --- | --- |
| `references` | The places in one ty project that name a symbol, with the source line of each |
| `callers` | The calls of a function, method or class, with the function that makes each call |
| `definition` | The place and source of a definition |
| `hover` | The type or signature, and the docstring |
| `diagnostics` | The errors and warnings of ty for one file |

The tools take a symbol by name, for example `load`, `Store.load` or `package.module.Store`. When
more than one definition matches, the answer lists them. For a local name or a dependency, pass
`file` and `line`, and `column` when the line has the name for more than one symbol.

The server has no tool that changes a file, and it refuses an edit that ty asks for. It starts the
relay with the first tool call, so the workarounds and the memory limit below apply to it. It makes
one tool call at a time. A call that has no answer 50 seconds after it came ends with an error, also
when it waited for other calls. A call that the client cancels ends without an answer. When the relay
stopped comparing a folder because the folder is too large, its answers say that they can miss a later
change on disk.

ty 1.5.0 looks for references only in the project of the file that it is asked about. In a workspace
with several ty projects, the answer names the other projects. To search one of them, find a use there
with `callers`, which covers the ty projects of the workspace, or with a text search. Then pass its
`file` and `line`.

`references` and `callers` can miss a use through a value whose type ty does not know. Search for the
text of the name too before you rename a symbol.

It speaks the MCP revisions 2026-07-28, 2025-11-25, 2025-06-18 and 2024-11-05.

### opencode

opencode has a language server client, so it can start the relay itself. In `opencode.json`:

```json
{
  "lsp": {
    "pyright": { "disabled": true },
    "ty": { "disabled": true },
    "ty-lsp": {
      "command": ["/path/to/ty-lsp/plugins/ty-lsp/bin/ty-lsp-server"],
      "extensions": [".py", ".pyi"]
    }
  }
}
```

It was tested with opencode 1.18.29. There, the model gets the `lsp` tool only with
`OPENCODE_EXPERIMENTAL_LSP_TOOL=true`.

## Configuration

Set these variables before starting Claude Code:

| Variable | Effect |
| --- | --- |
| `TY_LSP_ROOT` | The plugin manifest uses this as `workspaceFolder`, with an empty default. Use an absolute path. The relay reads the root from `initialize`, not directly from this variable. `ty-lsp-mcp` uses it when it gets no `--root`. |
| `TY_LSP_BIN` | A nonempty value selects the ty executable directly, bypassing project lookup and the cache. |
| `XDG_CACHE_HOME` | Base directory for cached ty executables. An unset or empty value selects `~/.cache`. |
| `TY_LSP_MEMORY_MAX` | Linux memory limit. The default is `4G`. Set `off` to skip the scope request. |
| `_RJEM_MALLOC_CONF` | The relay supplies `background_thread:true` to ty if the variable is absent. It keeps an existing setting, including an empty string. |

Without `TY_LSP_BIN`, the relay looks for an executable `.venv/bin/ty` in the
initial project folders in order, then in its working directory. It falls back
to `ty` on `PATH`. If the search fails, the relay writes an error to stderr and
exits. Projects added later share the running server.

## Workarounds

The ty observations below come from tests with ty 1.5.0 without the relay on
2026-12-18. The relay also changes how it forwards document updates.

### Nested projects and worktrees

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

### Project executables

In the test, ty running from project A's virtual environment resolved a package
from A while serving project B. A binary outside the virtual environment did not.
The relay therefore tries to run an automatically selected `.venv/bin/ty` from
`$XDG_CACHE_HOME/ty-lsp/<hash>/ty`. The hash is the first 16 hexadecimal digits
of the executable's SHA-256 digest. The relay checks the full digest before reuse
and recopies a mismatched binary. It falls back to the original executable if
it cannot read the binary, write or verify the copy, or execute it according to
`os.access`. The relay does not prune old cache entries.

### Open documents changed on disk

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

### Watched files and configuration changes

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

On Linux and macOS, the relay leaves the scan out when the system reports no change since the last one.
A system does not report every change, for example a write through a memory map, so the relay also scans
when the last scan is 60 seconds old. It scans each time on another system, when the system refuses the
events, or when the mount list at the last scan had a workspace folder within the limit above, or a mount
below one, that is not on ext2, ext3, ext4, Btrfs, XFS or tmpfs (Linux), or APFS or HFS+ (macOS).

**Linux.** The relay uses inotify. While it leaves scans out, it holds one inotify instance and a watch
for each directory that the scan reads. They count toward the limits that all programs of the user share.
When a watch is refused because `fs.inotify.max_user_watches` is used up, the relay gives its watches back
and scans each time. Raise that limit on a host where it is low for the number of directories and sessions.

**macOS.** The relay uses FSEvents, which gives an event some time after the change. So before a request the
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

### Memory limit

A search replay on `home-assistant/core` measured a lower peak for ty 1.5.0 than
for 0.0.107. ty 1.5.0 still keeps most of the memory of a large search after the search ends (see
[Comparison with Pyright](#comparison-with-pyright)). The open issue
[ty#789](https://github.com/astral-sh/ty/issues/789) is about releasing more of it. The relay
retains a configurable memory limit.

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

### Allocator background threads

The tested ty 1.5.0 binary started with jemalloc background threads disabled
and honored `_RJEM_MALLOC_CONF`. The relay requests background threads by default.
Set `_RJEM_MALLOC_CONF=background_thread:false` to request that they stay disabled.

## Comparison with Pyright

This plugin uses ty in place of Pyright for three reasons. ty was much faster in the test below. Many
Pyright processes, one for each open session, used too much memory. And ty is the type checker that the
author's projects use anyway.

On 2026-12-28, both servers did the same 47 operations on
[home-assistant/core](https://github.com/home-assistant/core) (commit `ea544d48df8`, 21,363 Python
files, 59 of its 63 core requirements installed). ty 1.5.0 ran through this relay (0.4.0), and Pyright
1.1.414 ran as `pyright-langserver --stdio`, each with its default settings. The machine had 8 virtual
CPUs (AMD EPYC Milan) and 30 GiB of memory, and ran nothing else. The requests of a session went to
one server process, one after another. A request without an answer after 60 seconds counts as failed,
and its 60 seconds are in the time. The table has the range of seven sessions with ty and two with
Pyright.

| | ty and the relay | Pyright |
| --- | --- | --- |
| Time of 25 small operations (hover, definition, symbols of a file) | 0.3 to 0.4 s | 2.0 s |
| Time of 10 searches (references and callers of classes and functions, symbols of the workspace) | 2.9 to 3.1 s | 332 to 339 s |
| Time of 12 searches for references of common names (such as `data`, `name`, `state`) | 4.1 to 4.3 s | 332 to 335 s |
| Failed requests | 0 | 6 and 7 |
| Peak memory, small operations | 0.13 GiB | 0.5 GiB |
| Peak memory, 10 searches | 1.8 to 1.9 GiB | 3.9 GiB |
| Peak memory, 12 searches | 2.9 to 3.0 GiB | 3.9 to 4.0 GiB |
| Memory after 30 idle seconds | 2.9 GiB | 3.6 to 3.7 GiB |

Memory is Pss plus SwapPss of the server's processes, the relay included, read about twice a second. A
peak includes the pause after its operations: 13 seconds after the small ones, and 3 seconds after each
group of searches.

- **Answers.** ty answered the 18 reference searches in each session, and Pyright 14 of them in at
  least one. Nine of these 14 answers had the same places, up to 94,129 of them. In the other five,
  Pyright had 1 to 20 places that ty did not have, and in two of them ty had 2 and 17 places that
  Pyright did not have.
- **The first search.** Pyright lists the files of the workspace in the background after it starts. In
  separate runs that began with a search for references, Pyright returned 2 places, without an error,
  and ty returned 358. In the sessions above, both returned 358 for the same search.
- **Changes on disk.** In a small project, one file changed and one was added, and the client did not
  report it. Pyright and ty alone both kept the old answer. ty through the relay gave the new one.
- **Memory.** Neither server gave back much memory after a search. Pyright empties its type cache when
  it comes near the heap limit of Node.js, about 4 GiB here.

This is one large project on one machine. The time and memory of small projects, of diagnostics and of
other settings of Pyright were not measured. See [the benchmark](benchmarks/) for the programs and results.

## Tests

From the repository root, use [uv](https://docs.astral.sh/uv/) to run the tests and checks with the
versions in `uv.lock`:

```sh
uv run --locked python -m unittest discover -s tests -v
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check --python-platform linux
uv run --locked ty check --python-platform darwin
```

Without uv, run `python3 -m unittest discover -s tests -v`. The MCP tests that need a real ty look for
`TY_LSP_TEST_BIN` or `ty` on `PATH` and skip without one. The live systemd scope tests skip when the
systemd user manager does not answer the bus check.

The relay leaves a scan out when the system reports no change. A mistake there gives an old answer and no
error, so two programs in `checks/` look for one:

- `python3 checks/random_changes.py` changes files at random and compares the messages of the relay with those
  of a relay that scans before each request.
- `python3 checks/faults.py` puts the small faults of `checks/faults.diff` into the code, one at a time, and
  checks that a test fails for each of them.

Each pull request and each push to `main` runs these tests and checks with the versions in `uv.lock`. Each night,
the tests run with the newest ty, and the random test runs 600 rounds, on Linux and on macOS.
