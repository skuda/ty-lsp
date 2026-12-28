# Compare ty through the relay with Pyright

From the repository root on Linux x86-64, use Python 3.12 or newer, git, curl, sha256sum, tar and uv.
Choose a new directory outside the repository. The setup downloads Home Assistant Core, its Python 3.14
requirements except four packages without wheels, ty 1.5.0, Node.js 22.23.2 and Pyright 1.1.414.

```sh
bash benchmarks/setup.sh ../bench
for server in ty pyright; do python3 benchmarks/session.py ../bench "$server" "$server.json"; done
python3 benchmarks/report.py ty.json pyright.json
```

Each session opens files on demand. It asks for symbols, types and definitions (`light`), searches for
references, callers and workspace symbols (`medium`), then looks up common names (`heavy`). Add
`--stages light` to try the small operations, or `--stages medium` to begin with a search. Between `light`
and `medium`, the program waits 10 seconds, and up to 170 more until Pyright has the list of the source files.

The client sends one request at a time. It cancels a request after 60 seconds and counts that time.
It adds the times of the requests, not the pauses. It samples Pss plus SwapPss of the server and its
children about twice a second. Each peak includes a 3-second pause and, for `light`, the wait above.
The server then sits idle for 30 more seconds. Unlike an interactive client, this one does not edit
files or wait for a person to choose the next operation. It does not measure diagnostic delays.

## Saved results

On 2026-12-28 the test ran with relay 0.4.0 on 8 virtual CPUs (AMD EPYC Milan) and 30 GiB of memory.
`session.py` runs the relay in this checkout. Repeat a session with a new output file to measure a range.
`python3 benchmarks/report.py benchmarks/results/*.json` prints the [original table](../README.md#comparison-with-pyright).

The saved files omit the lists of places. [answers.txt](results/answers.txt) compares the first full
session of each server. A place is a file, line and column. To compare your full files, use
`python3 benchmarks/report.py --answers ty.json pyright.json`.
