# Security

Please report a vulnerability in private, with
[this form](https://github.com/skuda/ty-lsp/security/advisories/new), and not in a public issue. A fix goes into
the newest version.

What ty-lsp does on your machine:

- It runs the ty of `TY_LSP_BIN`, or else `.venv/bin/ty` of a project in the workspace, or else the `ty` on `PATH`,
  with your permissions. So a project that you open can choose the program that runs. For a project that you do not
  trust, set `TY_LSP_BIN` to the absolute path of your own ty, in the environment of the ty-lsp process. Codex
  did not pass on its own environment in a test: [the README](README.md#codex-and-other-mcp-clients) shows the way.
- It reads Python and configuration files in the workspace, the packages that they import, and each Python file that
  the agent names, also outside the workspace. The answers of the MCP server hold lines of these files.
- On Linux, it runs `busctl` from `PATH` to put ty into a systemd scope with a memory limit.
- It writes copies of ty into its cache directory, and on macOS a small file into a directory of its own below
  `$TMPDIR`. It has no tool that changes a file of the workspace, and it opens no network connection.
