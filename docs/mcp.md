# The MCP server

`plugins/ty-lsp/bin/ty-lsp-mcp` is an MCP server on standard input and output. For Codex:

```sh
codex mcp add ty-lsp -- /path/to/ty-lsp/plugins/ty-lsp/bin/ty-lsp-mcp
```

The workspace root is `--root DIR`, else `TY_LSP_ROOT`, else the directory that the client starts the
server in. In a test, Codex 0.167.1 did not pass the [variables](../README.md#configuration) of its own
environment to the server. Give it one with `--env`, for example
`codex mcp add ty-lsp --env TY_LSP_BIN=/path/to/ty -- ...`.

## Tools

| Tool | Answer |
| --- | --- |
| `references` | The places in one ty project that name a symbol, with the source line of each |
| `callers` | The calls of a function, method or class, with the function that makes each call |
| `definition` | The place and source of a definition |
| `hover` | The type or signature, and the docstring |
| `diagnostics` | The errors and warnings of ty for one file |

`diagnostics` takes a file. The other tools take a symbol by name, for example `load`, `Store.load` or
`package.module.Store`. When more than one definition matches, the answer lists them. For a local name or a
dependency, pass `file` and `line`, and `column` when the line has the name for more than one symbol.

## Limits

The server has no tool that changes a file, and it refuses an edit that ty asks for. It starts the
[relay](design.md) with the first tool call, and makes one tool call at a time. A call that has no answer
50 seconds after it came ends with an error, also when it waited for other calls. A call that the client
cancels ends without an answer. When the relay stopped comparing a folder because the folder is too large,
its answers say that they can miss a later change on disk.

ty 1.5.0 looks for references only in the project of the file that it is asked about. In a workspace
with several ty projects, the answer names the other projects. To search one of them, find a use there
with `callers`, which covers the ty projects of the workspace, or with a text search. Then pass its
`file` and `line`.

`references` and `callers` can miss a use through a value whose type ty does not know. Search for the
text of the name too before you rename a symbol.

It speaks the MCP revisions 2026-07-28, 2025-11-25, 2025-06-18 and 2024-11-05.
