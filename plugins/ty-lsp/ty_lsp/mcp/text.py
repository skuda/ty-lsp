import os
import re

MAX_LINE = 200  # characters of a source line


def count(number, noun):
    return f'{number} {noun}' if number == 1 else f'{number} {noun}s'


def split_lines(text):
    """The lines as LSP counts them. str.splitlines also splits at a form feed, which Python files can have."""
    return re.split(r'\r\n|\n|\r', text)


def clip(text):
    return text if len(text) <= MAX_LINE else f'{text[:MAX_LINE]} [cut]'


def module_parts(path):
    parts = os.path.splitext(path)[0].split(os.sep)
    return parts[:-1] if parts[-1] == '__init__' else parts


def ends_with(parts, tail):
    return not tail or parts[-len(tail) :] == tail


def flatten(symbols, above=()):
    """(names from the outermost symbol to this one, symbol) for each of the hierarchical symbols."""
    for s in symbols or []:
        names = [*above, s['name']]
        yield names, s
        yield from flatten(s.get('children'), names)
