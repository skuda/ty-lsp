import os
import re
from collections.abc import Iterator, Sequence
from typing import cast

from ty_lsp.mcp.lsp import Symbol

MAX_LINE = 200  # characters of a source line


def count(number: int, noun: str) -> str:
    return f'{number} {noun}' if number == 1 else f'{number} {noun}s'


def split_lines(text: str) -> list[str]:
    """The lines as LSP counts them. str.splitlines also splits at a form feed, which Python files can have."""
    return cast(list[str], re.split(r'\r\n|\n|\r', text))  # no capture groups


def clip(text: str) -> str:
    return text if len(text) <= MAX_LINE else f'{text[:MAX_LINE]} [cut]'


def module_parts(path: str) -> list[str]:
    parts = os.path.splitext(path)[0].split(os.sep)
    return parts[:-1] if parts[-1] == '__init__' else parts


def ends_with(parts: list[str], tail: list[str]) -> bool:
    return not tail or parts[-len(tail) :] == tail


def flatten(symbols: list[Symbol] | None, above: Sequence[str] = ()) -> Iterator[tuple[list[str], Symbol]]:
    """(names from the outermost symbol to this one, symbol) for each of the hierarchical symbols."""
    if symbols is None:
        return
    for s in symbols:
        names = [*above, s['name']]
        yield names, s
        yield from flatten(s.get('children'), names)
