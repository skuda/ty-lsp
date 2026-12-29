# Changelog

The version numbers follow [semantic versioning](https://semver.org/). Before 1.0, a minor version can change
behavior.

## 0.6.0 (not released yet)

- ty-lsp is a Python package with the commands `ty-lsp-server` and `ty-lsp-mcp`, so an agent can start it with
  `uvx` and without a clone of the repository.
- The code moved from two scripts into the package `ty_lsp`, with types. The files in `plugins/ty-lsp/bin` still
  start it.

## 0.5.0 (2026-12-28)

- On macOS, the relay leaves the scan of the project out when FSEvents reports no change.

## 0.4.0 (2026-12-28)

- The first public version: a relay between an agent and `ty server` for Claude Code and opencode, and a read-only
  MCP server for Codex and other MCP clients.
