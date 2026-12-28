import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence

from ty_lsp.mcp.lsp import Link, Position, Symbol, Target, WorkspaceSymbol
from ty_lsp.mcp.session import ToolError, Ty
from ty_lsp.mcp.text import clip, count, ends_with, flatten, module_parts, split_lines
from ty_lsp.relay import read_text
from ty_lsp.scan import WATCHED_SUFFIXES
from ty_lsp.uris import to_path, to_uri

MAX_LISTED = 20  # candidates in an error message
MAX_CHECKED = 50  # files that can define a dotted name; the relay looks for disk changes before each request
MAX_SOURCE_LINES = 60  # of one definition
UNTYPED = 'Uses through a value without a known type can be missing.'


type NamedSymbol = tuple[list[str], Symbol]
type Definition = tuple[str, int, int, bool]
type Row = tuple[str, int, int] | tuple[str, int, int, str]


class Tools:
    def __init__(self, root: str) -> None:
        self.root = os.path.realpath(root)
        self.ty = Ty(self.root)
        self.files: dict[str, tuple[str | None, list[str]]] = {}  # files can change between calls

    def call(self, name: str, arguments: Mapping[str, str | int], received: float | None = None) -> str:
        """The answer to a call that came at the time received (default: now)."""
        self.notes: list[str] = []
        try:
            self.ty.begin(time.monotonic() if received is None else received)
            tool: Callable[..., str] = getattr(self, name)
            return '\n'.join([tool(**arguments), *self.notes, *self.warnings()])
        except ToolError as e:
            raise ToolError('\n'.join([str(e), *self.warnings()])) from e
        finally:
            self.ty.end()
            self.files = {}

    def warnings(self) -> list[str]:
        return [
            f'Note: {self.shown(folder)} is too large to compare with the disk, so this answer '
            'can miss a change that was made after ty started.'
            for folder in self.ty.stale
        ] + [f'Note: ty reported an error since it started: {clip(text)}' for text in list(self.ty.problems)]

    def folders(self) -> list[str]:
        """Says which folders ty has, when the root is not one of them."""
        known = sorted(self.ty.folders)
        if not known or self.root in known:
            return []
        return [
            f'Note: ty has only these folders of the workspace: {", ".join(map(self.shown, known))}. Files outside '
            'them can be missing.'
        ]

    def one_project(self, path: str) -> list[str]:
        """Names the other projects, for a request that ty answers from the project of path. A project can have the
        files of a project below it too."""
        known = sorted(self.ty.folders)
        own = max((f for f in known if path.startswith(f + os.sep)), key=len, default=None)
        if known == [own] == [self.root]:
            return []
        here = 'that of ' + self.shown(path) if own is None else self.shown(own)
        others = [self.shown(f) for f in known if f != own]
        return [
            f'Note: ty looks in one project only, here {here}. Others: {", ".join(others) or "not known"}. To look '
            'in another one, find a use there with callers or a text search, and pass its file and line.'
        ]

    # Paths and source lines

    def python_file(self, file: str) -> str:
        path = os.path.realpath(os.path.join(self.root, file))
        if not path.endswith(WATCHED_SUFFIXES):
            raise ToolError(f'{file} is not a Python file (.py, .pyi)')
        if not os.path.isfile(path):
            raise ToolError(f'{file} does not exist below {self.root}')
        return path

    def shown(self, path: str) -> str:
        return os.path.relpath(path, self.root) if path.startswith(self.root + os.sep) else path

    def read(self, path: str) -> tuple[str | None, list[str]]:
        """(text, lines) of the file; the text is None when it cannot be read."""
        if path not in self.files:
            text = read_text(path)
            self.files[path] = text, split_lines(text if text is not None else '')
        return self.files[path]

    def open(self, path: str) -> str:
        text, _ = self.read(path)
        if text is None:
            raise ToolError(f'{path} cannot be read')
        return self.ty.open(path, text)

    def line_at(self, path: str, line: int) -> str:
        _, lines = self.read(path)
        return clip(lines[line].strip()) if line < len(lines) else ''

    def place(self, path: str, line: int, column: int, extra: str = '') -> str:
        return f'{self.shown(path)}:{line + 1}:{column + 1}:{extra} {self.line_at(path, line)}'

    # Finding the symbol

    def locate(
        self, symbol: str, file: str | None = None, line: int | None = None, column: int | None = None
    ) -> tuple[str, Position]:
        """(uri, position) of the symbol's name."""
        parts = symbol.split('.')
        if not all(p.isidentifier() for p in parts):
            raise ToolError(f'{symbol!r} is not a Python name such as load, Store.load or package.module.Store')
        if column is not None and line is None:
            raise ToolError('column needs line')
        if line is not None:
            if file is None:
                raise ToolError('line needs file')
            return self.locate_on_line(parts, self.python_file(file), line, column)
        path = self.python_file(file) if file is not None else self.file_defining(parts)
        uri, found = self.open(path), self.defined(path, parts)
        if not found:
            raise ToolError(f'{self.shown(path)} defines no {symbol}. For a use of the name, pass file and line.')
        names, first = found[0]
        rows = [s['selectionRange']['start']['line'] + 1 for _, s in found]
        if any(other != names for other, _ in found):
            listed = [f'{".".join(n)} (line {row})' for (n, _), row in zip(found, rows, strict=True)]
            head = f'{symbol} is ambiguous in {self.shown(path)}. Pass file and line of one of these:'
            raise ToolError('\n'.join([head, *listed]))
        if len(found) > 1:
            self.notes.append(
                f'Note: {self.shown(path)} defines {symbol} on lines {", ".join(map(str, rows))}; '
                f'this answer is for line {rows[0]}.'
            )
        return uri, first['selectionRange']['start']

    def symbols(self, uri: str) -> Iterator[NamedSymbol]:
        return flatten(self.ty.request('textDocument/documentSymbol', {'textDocument': {'uri': uri}}))

    def defined(self, path: str, parts: list[str]) -> list[NamedSymbol]:
        """[(names, symbol)] for the symbols of the file that the dotted name parts means."""
        return [
            (names, s)
            for names, s in self.symbols(to_uri(path))
            if names[-1] == parts[-1] and ends_with(module_parts(path) + names, parts)
        ]

    def locate_on_line(self, parts: list[str], path: str, line: int, column: int | None) -> tuple[str, Position]:
        uri, last = self.open(path), parts[-1]
        _, lines = self.read(path)
        if not 1 <= line <= len(lines):
            raise ToolError(f'{self.shown(path)} has {len(lines)} lines, not {line}')

        def starts(name: str) -> list[int]:
            found = [m.end() - len(last) for m in re.finditer(rf'(?<!\w){re.escape(name)}(?!\w)', lines[line - 1])]
            return [c for c in found if column is None or c <= column - 1 < c + len(last)]

        written, uses = starts('.'.join(parts)), starts(last)
        where = f'line {line} of {self.shown(path)}'
        if not uses:
            raise ToolError(
                f'{where} has no {last}{"" if column is None else f" at column {column}"}: '
                f'{clip(lines[line - 1].strip())}'
            )
        if len(uses) > 1 or not written:
            uses = self.resolved(parts, uri, line, written, uses, where)
        return uri, {'line': line - 1, 'character': uses[0]}

    def resolved(
        self, parts: list[str], uri: str, line: int, written: list[int], uses: list[int], where: str
    ) -> list[int]:
        """The columns that mean one symbol. Those of written, where the line has the name as parts has it, come
        first. When ty resolves none of them, as in a comment, it is the symbol of the other uses that parts names."""
        for columns in (written, sorted(set(uses) - set(written))):
            targets: dict[tuple[Definition, ...], list[int]] = {}  # what ty resolves to -> the columns
            for column in columns:
                key = tuple(
                    sorted(
                        self.target(link)
                        for link in self.links(
                            {'textDocument': {'uri': uri}, 'position': {'line': line - 1, 'character': column}}
                        )
                    )
                )
                if key:
                    targets.setdefault(key, []).append(column)
            if targets:
                break
        else:
            raise ToolError(f'ty does not resolve {parts[-1]} on {where}')
        names = {key: [self.name_at(*place) for place in key] for key in targets}
        fitting = [key for key in targets if columns is written or any(ends_with(n, parts) for n, _ in names[key])]
        if len(fitting) != 1:
            head = (
                f'{where} has {".".join(parts)} for more than one symbol. Pass column:'
                if fitting
                else f'{parts[-1]} on {where} is not {".".join(parts)}. Pass the name as the line has it, and column:'
            )
            raise ToolError(
                '\n'.join(
                    [
                        head,
                        *(
                            f'column {", ".join(str(c + 1) for c in targets[key])}: {names[key][0][1]}'
                            for key in fitting or targets
                        ),
                    ]
                )
            )
        found = targets[fitting[0]]
        if len(columns) > 1:
            self.notes.append(
                f'Note: {where} has {parts[-1]} {len(uses)} times; this answer is for column '
                f'{found[0] + 1}: {names[fitting[0]][0][1]}.'
            )
        return found

    @staticmethod
    def target(link: Link) -> Definition:
        """(uri, line, character, whether it is a module) of a location link. A module is an empty range at the start
        of its file, where the name of a variable can also start."""
        start, end = link['targetSelectionRange']['start'], link['targetSelectionRange']['end']
        return link['targetUri'], start['line'], start['character'], start == end == {'line': 0, 'character': 0}

    def name_at(self, uri: str, line: int, character: int, module: bool) -> tuple[list[str], str]:
        """(module and symbol names, text for the model) of the definition that starts at the position."""
        path, start = to_path(uri), {'line': line, 'character': character}
        names: list[str] = (
            []
            if module
            else next((names for names, s in self.symbols(uri) if s['selectionRange']['start'] == start), [])
        )
        return module_parts(path) + names, f'{".".join(names) or "defined"} in {self.shown(path)}:{line + 1}'

    def links(self, target: Target) -> list[Link]:
        """The definitions of what is at the position, as the location links that start() asks for."""
        links = self.ty.request('textDocument/definition', target)
        return [] if links is None else links

    def workspace_symbols(self, name: str) -> list[WorkspaceSymbol]:
        matches = self.ty.request('workspace/symbol', {'query': name})
        return [] if matches is None else matches

    def file_defining(self, parts: list[str]) -> str:
        """The one file of the workspace that defines the symbol."""
        name = parts[-1]
        near = self.workspace_symbols(name)
        found = {
            (
                to_path(s['location']['uri']),
                s['location']['range']['start']['line'],
                s['location']['range']['start']['character'],
            )
            for s in near
            if s['name'] == name
        }
        places = [(path, ln) for path, ln, _ in sorted(found)]  # ty gives a place once for each project that has it
        if not places:
            similar = sorted({s['name'] for s in near}, key=lambda n: (len(n), n))[:10]
            raise ToolError(
                '\n'.join(
                    [
                        f'ty knows no symbol {name} in the workspace. '
                        'Pass file and line for a local name or a dependency.'
                        + (f' Similar names: {", ".join(similar)}' if similar else ''),
                        *self.folders(),
                    ]
                )
            )
        matches: list[tuple[str, int]] = places
        verb = 'match'
        for q in reversed(parts[:-1]):  # by file only: which name is in which needs the outline of the file
            if not all(q in module_parts(path) for path, _ in matches):
                holding = {to_path(s['location']['uri']) for s in self.workspace_symbols(q) if s['name'] == q}
                matches = [(path, ln) for path, ln in matches if path in holding or q in module_parts(path)]
        files = sorted({path for path, _ in matches})
        if len(files) > MAX_CHECKED:
            verb = 'can match'
        elif len(parts) > 1:
            matches = [
                (path, s['selectionRange']['start']['line']) for path in files for _, s in self.defined(path, parts)
            ]
            files = sorted({path for path, _ in matches})
        if len(files) == 1:
            return files[0]
        rows = [f'{self.shown(path)}:{ln + 1}' for path, ln in matches or places]
        head = (
            f'{len(rows)} definitions {verb} {".".join(parts)}. Pass file, or a longer name such as Class.{name}:'
            if matches
            else f'No {name} is defined in {".".join(parts[:-1])}. ty knows {len(rows)} elsewhere:'
        )
        raise ToolError('\n'.join([head, *rows[:MAX_LISTED], *(['...'] if len(rows) > MAX_LISTED else [])]))

    def at(self, symbol: str, file: str | None, line: int | None, column: int | None) -> tuple[Target, str]:
        uri, position = self.locate(symbol, file, line, column)
        place = self.place(to_path(uri), position['line'], position['character'])
        return {'textDocument': {'uri': uri}, 'position': position}, place

    # The tools

    def references(
        self, symbol: str, file: str | None = None, line: int | None = None, column: int | None = None, limit: int = 100
    ) -> str:
        target, place = self.at(symbol, file, line, column)
        found = self.ty.request('textDocument/references', {**target, 'context': {'includeDeclaration': True}})
        if found is None or not found:
            raise ToolError(f'ty resolves no symbol at {place}')
        rows = sorted((to_path(r['uri']), r['range']['start']['line'], r['range']['start']['character']) for r in found)
        files = len({r[0] for r in rows})
        self.notes += self.one_project(to_path(target['textDocument']['uri']))
        return self.listing(f'{symbol}: {count(len(rows), "place")} in {count(files, "file")}. {UNTYPED}', rows, limit)

    def callers(
        self, symbol: str, file: str | None = None, line: int | None = None, column: int | None = None, limit: int = 100
    ) -> str:
        target, place = self.at(symbol, file, line, column)
        items = self.ty.request('textDocument/prepareCallHierarchy', target)
        if items is None or not items:
            raise ToolError(f'ty sees no function, method or class at {place}')
        rows: set[tuple[str, int, int, str]] = set()
        for item in items:
            calls = self.ty.request('callHierarchy/incomingCalls', {'item': item})
            if calls is None:
                continue
            for call in calls:
                caller, module = call['from'], call['from'].get('kind') == 2
                for r in call['fromRanges']:
                    rows.add(
                        (
                            to_path(caller['uri']),
                            r['start']['line'],
                            r['start']['character'],
                            ' in the module body:' if module else f' in {caller["name"]}:',
                        )
                    )
        self.notes += self.folders()
        if not rows:
            return f'ty finds no call of {symbol} ({place}). {UNTYPED}'
        return self.listing(f'{symbol}: {count(len(rows), "call")}. {UNTYPED}', sorted(rows), limit)

    def definition(
        self, symbol: str, file: str | None = None, line: int | None = None, column: int | None = None
    ) -> str:
        target, place = self.at(symbol, file, line, column)
        found = self.links(target)
        if not found:
            raise ToolError(f'ty resolves no definition at {place}')
        blocks = []
        for link in found:
            uri, whole = link['targetUri'], link['targetRange']
            path, first, last = to_path(uri), whole['start']['line'], whole['end']['line']
            lines = self.read(path)[1][first : min(last + 1, first + MAX_SOURCE_LINES)]
            block = [f'{self.shown(path)}:{first + 1}-{last + 1}']
            block += [f'{first + 1 + i}| {clip(text)}' for i, text in enumerate(lines)]
            if last - first >= MAX_SOURCE_LINES:
                block.append(f'... {last + 1 - first - MAX_SOURCE_LINES} more lines')
            blocks.append('\n'.join(block))
        return '\n\n'.join(blocks)

    def hover(self, symbol: str, file: str | None = None, line: int | None = None, column: int | None = None) -> str:
        target, place = self.at(symbol, file, line, column)
        found = self.ty.request('textDocument/hover', target)
        if found is None or not found:
            raise ToolError(f'ty has no information at {place}')
        contents = found['contents']
        return f'{place}\n{contents["value"] if isinstance(contents, dict) else contents}'

    def diagnostics(self, file: str) -> str:
        path = self.python_file(file)
        uri = self.open(path)
        result = self.ty.request('textDocument/diagnostic', {'textDocument': {'uri': uri}})
        found = (result.get('items', []) or []) if result is not None else []
        severity = {1: 'error', 2: 'warning', 3: 'information'}
        # The hints (4) are for an editor, which greys out an unused name or unreachable code.
        items = [d for d in found if d.get('severity') != 4]
        if not items:
            return f'ty reports nothing for {self.shown(path)}'
        return '\n'.join(
            [f'{self.shown(path)}: {count(len(items), "diagnostic")}']
            + [
                f'{d["range"]["start"]["line"] + 1}:{d["range"]["start"]["character"] + 1}: '
                f'{severity.get(d.get("severity", 1), "error")}[{d.get("code")}] {d["message"]}'
                for d in items
            ]
        )

    def listing(self, head: str, rows: Sequence[Row], limit: int) -> str:
        """rows: the arguments of place() for each result, sorted"""
        more = [f'... {len(rows) - limit} more; pass a higher limit to see them'] if len(rows) > limit else []
        return '\n'.join([head, *(self.place(*row) for row in rows[:limit]), *more])
