# Compare ty through the relay with Pyright

From the repository root on Linux x86-64, use Python 3.12 or newer, git, curl, sha256sum, tar, xz and uv.
Choose a new directory outside the repository. The setup downloads Home Assistant Core, its Python 3.14
requirements except four packages without wheels, ty 1.5.0, Node.js 22.23.2 and Pyright 1.1.414.

```sh
bash benchmarks/setup.sh ../bench
for server in ty pyright; do python3 benchmarks/session.py ../bench "$server" "../bench/$server.json"; done
python3 benchmarks/report.py ../bench/ty.json ../bench/pyright.json
```

Each session opens files on demand. It asks for symbols, types and definitions (`light`), searches for
references, callers and workspace symbols (`medium`), then looks up common names (`heavy`). Add
`--stages light` to try the small operations, or `--stages medium` to begin with a search. After `light`,
the program waits 13 seconds, and up to 170 more until Pyright has the list of the source files.

The client sends one request at a time. It cancels a request after 60 seconds and counts that time.
It adds the times of the requests, not the pauses and not the time to send a file that it opens. It samples
Pss plus SwapPss of the server and its children about twice a second. Each peak includes the wait after the
stage: the one above for `light`, and 3 seconds for the others. The server then sits idle for 30 more seconds.
Unlike an interactive client, this one does not edit files or wait for a person to choose the next operation.
It does not measure diagnostic delays. When a server ends early, the program stops and writes no file.

## Saved results

On 2026-12-28 the test ran with relay 0.4.0 on 8 virtual CPUs (AMD EPYC Milan) and 30 GiB of memory.
`session.py` runs the relay in this checkout. Repeat a session with a new output file to measure a range.
`python3 benchmarks/report.py benchmarks/results/*.json` prints the [original table](../README.md#comparison-with-pyright).

An earlier version of the program, which sent the same requests, wrote these files. The memory is in MiB. The
times are rounded to 0.01 seconds, so the sum of the 25 small operations can be wrong by up to 0.13 seconds. The
two sessions with Pyright spent 50 and 55 seconds outside the requests and the pauses, and those with ty 2 seconds.
The likely reason is that Pyright, still busy with a cancelled request, did not read the next file for a time.

The saved files omit the lists of places. [answers.txt](results/answers.txt) compares the first full
session of each server. A place is a file, line and column. To compare your full files, use
`python3 benchmarks/report.py --answers ../bench/ty.json ../bench/pyright.json`.

Two results of the README are not in these files. `--stages medium` repeats the session that began with a search.
The test of changes on disk has no program here. Two other numbers come from the log of Pyright: `Found 21363 source
files`, and the heap limit in `Emptying type cache to avoid heap overflow. Used 3555MB out of 4144MB.`
