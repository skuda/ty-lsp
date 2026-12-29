# Contributing

Bug reports and pull requests are welcome. For a wrong or old answer, please give the version of ty, the
agent, and the steps that lead to it. A small project that shows the problem helps most.

## Set up

The code needs Python 3.12 or newer and no package outside the standard library. Use
[uv](https://docs.astral.sh/uv/) to run the tests and checks with the versions of Ruff and ty in `uv.lock`:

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

To try a change in Claude Code, start it with `claude --plugin-dir plugins/ty-lsp`.

## Checks for old answers

The relay leaves a scan out when the system reports no change. A mistake there gives an old answer and no
error, so two programs in `checks/` look for one:

- `python3 checks/random_changes.py` changes files at random and compares the messages of the relay with those
  of a relay that scans before each request.
- `python3 checks/faults.py` puts the small faults of `checks/faults.diff` into the code, one at a time, and
  checks that a test fails for each of them. When you change a line that a fault names, change the fault too.
  When you add a condition that decides about a scan, add a fault for it.

## What the CI runs

Each pull request and each push to `main` runs these tests and checks with the versions in `uv.lock`: the tests on
Linux and on macOS, and on Linux also with Python 3.13 and 3.14. It also builds the package, installs it, and asks
it a question (`checks/installed.py`). A pull request can merge only when the tests pass on both systems. Each night,
the tests run with the newest ty, and the random test runs 600 rounds, on Linux and on macOS.

[How the relay works](docs/design.md) is the place to start reading. [The benchmark](benchmarks/README.md)
repeats the comparison with Pyright.
