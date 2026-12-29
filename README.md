# ty-lsp

[![test](https://github.com/skuda/ty-lsp/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/skuda/ty-lsp/actions/workflows/test.yml)
[![nightly](https://github.com/skuda/ty-lsp/actions/workflows/nightly.yml/badge.svg?branch=main)](https://github.com/skuda/ty-lsp/actions/workflows/nightly.yml)

ty-lsp answers a coding agent's questions about Python code: where a function is defined, who calls it, what
type a value has, and which errors a file has. The answers come from [ty](https://github.com/astral-sh/ty),
Astral's type checker and language server, so they follow imports and types, not only the text of a name.

It is a plugin for Claude Code, a language server for opencode, and a read-only MCP server for Codex and
other MCP clients. An agent that asks the MCP server for the callers of `read_frame` in this repository gets:

```text
read_frame: 5 calls. Uses through a value without a known type can be missing.
benchmarks/session.py:183:28: in read: raw, msg = read_frame(self.process.stdout)
plugins/ty-lsp/ty_lsp/server.py:84:16: in main: raw, msg = read_frame(stdin)
plugins/ty-lsp/ty_lsp/server.py:120:24: in main: raw, msg = read_frame(stdin)
tests/support.py:127:14: in read_message: _, msg = read_frame(pipe)
tests/test_scan.py:130:13: in test_the_client_is_told_once_about_a_folder_over_the_limit: read_frame(client)[1],
```

## Why ty needs a relay here

An editor tells its language server about each change. A coding agent also changes files with shell
commands, switches branches and works in new worktrees, and nobody tells the server. ty alone then answers
from the old text. ty-lsp runs `ty server` behind a relay that closes this gap:

- **Changes on disk.** Before it passes on a request, the relay tells ty which files changed. It scans the
  project for that, and on Linux and macOS it leaves the scan out when the system reports no change.
- **Monorepos and worktrees.** It finds the nested projects that have a ty configuration. When the agent opens
  a file of another such project or worktree, the relay adds it to the running server.
- **Memory.** On Linux with systemd, it limits the memory of ty, by default to 4 GiB.
- **Known problems of ty.** It avoids them until a release has the fix.

[How the relay works](https://github.com/skuda/ty-lsp/blob/main/docs/design.md) describes each point, with
the observation or the ty issue behind it.

## Compared with Pyright

Both servers did the same 47 operations on [home-assistant/core](https://github.com/home-assistant/core)
(21,363 Python files), on a machine that ran nothing else. The table has the range of seven sessions with ty
and two with Pyright. In each session, one server did the three groups of operations in the order of the
table, so a peak includes what the server kept from the groups before. The memory is that of the server's
processes, the relay included.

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

A request without an answer after 60 seconds counts as failed, and its 60 seconds are in the time.

This is one large project on one machine. The answers were not always the same: in 5 of the 14 reference
searches that both answered, Pyright had 1 to 20 places that ty did not have, and in 2 of them ty had 2 and 17
places that Pyright did not have.
[The comparison](https://github.com/skuda/ty-lsp/blob/main/docs/comparison.md) says how this was measured, and
[the benchmark](https://github.com/skuda/ty-lsp/tree/main/benchmarks) has the programs to repeat it.

## Install

You need Linux or macOS, Python 3.12 or newer as `python3`, and ty:

```sh
python3 -m pip install ty==1.5.0
```

The relay runs the first ty it finds: `TY_LSP_BIN`, then `.venv/bin/ty` in a project of the workspace or in the
directory that the relay starts in, then `ty` on `PATH`. A project's `.venv/bin/ty` runs with your permissions,
so open only projects you trust, or set `TY_LSP_BIN` to the absolute path of a ty that you trust.

### Claude Code

```text
/plugin marketplace add skuda/ty-lsp
/plugin install ty-lsp@ty-lsp
```

The plugin does not turn off another Python language server. If you have one, for example a Pyright plugin,
disable it and reload.

### Codex and other MCP clients

With [uv](https://docs.astral.sh/uv/), for Codex:

```sh
codex mcp add ty-lsp -- uvx --from ty-lsp ty-lsp-mcp
```

In a test, Codex 0.167.1 did not pass the variables of its own environment to the server. Give a
[variable](https://github.com/skuda/ty-lsp#configuration) with `--env`:

```sh
codex mcp add ty-lsp --env TY_LSP_BIN=/path/to/ty -- uvx --from ty-lsp ty-lsp-mcp
```

The server has the tools `references`, `callers`, `definition`, `hover` and `diagnostics`. None of them
changes a file. [The MCP server](https://github.com/skuda/ty-lsp/blob/main/docs/mcp.md) describes the tools,
the choice of the workspace, and the limits.

### opencode

Add the server to `opencode.json`:

```json
{
  "lsp": {
    "pyright": { "disabled": true },
    "ty": { "disabled": true },
    "ty-lsp": {
      "command": ["uvx", "--from", "ty-lsp", "ty-lsp-server"],
      "extensions": [".py", ".pyi"]
    }
  }
}
```

Without uv, run `python3 -m pip install ty-lsp` and use the commands `ty-lsp-mcp` and `ty-lsp-server`, or clone
this repository and use the absolute paths of the files in `plugins/ty-lsp/bin`.

In opencode 1.18.29, the model gets the `lsp` tool only with `OPENCODE_EXPERIMENTAL_LSP_TOOL=true`.

## Configuration

Set these variables before you start the agent, and for Codex with `--env` as above:

| Variable | Effect |
| --- | --- |
| `TY_LSP_BIN` | The ty to run. Without it, the relay looks for one as described above. |
| `TY_LSP_ROOT` | The workspace of the Claude Code plugin and of the MCP server, as an absolute path. Without it, they use the directory that the agent works in. |
| `TY_LSP_MEMORY_MAX` | The memory limit of ty on Linux, in bytes or with `K`, `M`, `G` or `T`. The default is `4G`, and `off` sets no limit. |

[How the relay works](https://github.com/skuda/ty-lsp/blob/main/docs/design.md) also describes
`XDG_CACHE_HOME` and `_RJEM_MALLOC_CONF`.

## Limits

- Native Windows is not supported.
- `references` and `callers` miss a use through a value whose type ty does not know. Before you rename a
  symbol, search for the text of its name too.
- On macOS, an answer in a large workspace can miss
  [some kinds of changes](https://github.com/skuda/ty-lsp/blob/main/docs/design.md#macos) for up to 60 seconds.
- In a workspace folder with more than 50,000 directories and Python files, the relay compares only the
  configuration files of the folder. An answer can then miss a change on disk.
- The memory limit needs a systemd user manager and a `busctl` that can pass a pidfd. Ubuntu 26.04 has one,
  and Ubuntu 24.04 does not. Without it, ty runs without a limit.

## Development

[CONTRIBUTING.md](https://github.com/skuda/ty-lsp/blob/main/CONTRIBUTING.md) describes the tests and checks.
The package has no dependencies outside the standard library.

ty-lsp has the [MIT license](https://github.com/skuda/ty-lsp/blob/main/LICENSE). It is an independent
project: Astral does not make or support it.
