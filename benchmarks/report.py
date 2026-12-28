"""Print the table of the benchmark or compare the answers to reference searches.

python3 benchmarks/report.py benchmarks/results/*.json
python3 benchmarks/report.py --answers TY.json PYRIGHT.json
"""

import argparse
import json
import sys
from pathlib import Path

from session import STAGES, Place, Session

light, medium, heavy = (len(operations) for operations in STAGES.values())
ROWS = (
    f'Time of {light} small operations (hover, definition, symbols of a file)',
    f'Time of {medium} searches (references and callers of classes and functions, symbols of the workspace)',
    f'Time of {heavy} searches for references of common names (such as `data`, `name`, `state`)',
    'Failed requests',
    'Peak memory, small operations',
    f'Peak memory, {medium} searches',
    f'Peak memory, {heavy} searches',
    'Memory 33 seconds after the last request',
)


def span(values: list[float], unit: str) -> str:
    """The lowest and the highest value, or one value when both look the same."""
    if not values:
        return '-'
    low, high = min(values), max(values)
    digits = 0 if low >= 100 else 1 if high >= 0.2 else 2
    first, last = f'{low:.{digits}f}', f'{high:.{digits}f}'
    return f'{first} {unit}' if first == last else f'{first} to {last} {unit}'


def column(sessions: list[Session]) -> list[str]:
    if not sessions:
        return ['-'] * len(ROWS)
    times, peaks = [], []
    for stage in STAGES:
        runs = [s for s in sessions if stage in s['peak_mb']]
        times.append(span([sum(c['secs'] for c in s['calls'] if c['stage'] == stage) for s in runs], 's'))
        peaks.append(span([s['peak_mb'][stage] / 1024 for s in runs], 'GiB'))
    failures = sorted({sum(c['error'] is not None for c in s['calls']) for s in sessions})
    idle = span([s['idle_mb'] / 1024 for s in sessions], 'GiB')
    return [*times, ' and '.join(map(str, failures)), *peaks, idle]


def table(sessions: list[Session]) -> None:
    if len({tuple(s['peak_mb']) for s in sessions}) > 1:
        sys.exit('The sessions have different stages')
    ty, pyright = (column([s for s in sessions if s['server'] == server]) for server in ('ty', 'pyright'))
    print('| | ty and the relay | Pyright |')
    print('| --- | --- | --- |')
    for row in zip(ROWS, ty, pyright, strict=True):
        print('|', ' | '.join(row), '|')


def references(session: Session) -> dict[str, set[Place] | None]:
    answers: dict[str, set[Place] | None] = {}
    for call in session['calls']:
        if call['method'] == 'references':
            if 'places' not in call:
                sys.exit('--answers needs full session files with places')
            answers[call['symbol']] = None if call['error'] else {tuple(place) for place in call['places']}
    return answers


def count(places: set[Place] | None) -> str:
    return 'no answer' if places is None else str(len(places))


def compare(ty: Session, pyright: Session) -> None:
    left, right = references(ty), references(pyright)
    if not left or left.keys() != right.keys():
        sys.exit('The two sessions need the same reference searches')
    for symbol, a in left.items():
        b = right[symbol]
        line = f'{symbol}: ty {count(a)}, Pyright {count(b)}'
        if a is not None and b is not None:
            line += f'; ty only {len(a - b)}, Pyright only {len(b - a)}'
        print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--answers', action='store_true')
    parser.add_argument('files', nargs='+', type=Path)
    args = parser.parse_args()
    sessions: list[Session] = [json.loads(path.read_text()) for path in args.files]
    if args.answers:
        if [s['server'] for s in sessions] != ['ty', 'pyright']:
            parser.error('use --answers TY.json PYRIGHT.json')
        compare(sessions[0], sessions[1])
    else:
        table(sessions)
    return 0


if __name__ == '__main__':
    sys.exit(main())
