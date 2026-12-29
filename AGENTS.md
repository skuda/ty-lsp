# Notes for coding agents

ty-lsp is a relay between coding agents and `ty server`, and an MCP server on top of it. Read
[docs/design.md](docs/design.md) before you change the relay.

- The code is in `plugins/ty-lsp/ty_lsp`. It uses the standard library only, and runs on Linux and macOS with Python
  3.12 or newer.
- Run the commands in [CONTRIBUTING.md](CONTRIBUTING.md) before you commit: the tests, Ruff, and ty for both systems.
- A wrong decision to leave a scan out gives an old answer without an error. When you change `scan.py`, `files.py`,
  `relay.py` or `watch/`, also run `python3 checks/faults.py` and `python3 checks/random_changes.py`.
- Give each behavior a test that fails without the change. `tests/support.py` has a stand-in for ty, and the tests
  with a real ty use the one on `PATH`.
- Write a number or a claim about ty into the docs only after a test showed it, with the version of ty.
- `uv version <version>` writes a new version into `pyproject.toml` and `uv.lock`. Write the same one into
  `plugins/ty-lsp/.claude-plugin/plugin.json` and `plugins/ty-lsp/ty_lsp/__init__.py`. Claude Code updates an installed
  plugin only when its version changes.
