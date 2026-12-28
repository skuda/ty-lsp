# Comparison with Pyright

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
other settings of Pyright were not measured. See [the benchmark](../benchmarks/) for the programs and results.
