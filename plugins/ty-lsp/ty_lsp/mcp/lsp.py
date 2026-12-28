"""Fields the MCP tools read from ty's LSP responses."""

from typing import NotRequired, TypedDict


class Position(TypedDict):
    line: int
    character: int


class Range(TypedDict):
    start: Position
    end: Position


class Document(TypedDict):
    uri: str


class Target(TypedDict):
    textDocument: Document
    position: Position


class Location(TypedDict):
    uri: str
    range: Range


class Link(TypedDict):
    targetUri: str
    targetSelectionRange: Range
    targetRange: Range


class Symbol(TypedDict):
    name: str
    selectionRange: Range
    children: NotRequired[list['Symbol']]


class WorkspaceSymbol(TypedDict):
    name: str
    location: Location


class Caller(TypedDict):
    uri: str
    kind: int
    name: str


IncomingCall = TypedDict('IncomingCall', {'from': Caller, 'fromRanges': list[Range]})


class Hover(TypedDict):
    contents: str | dict[str, str]


class Diagnostic(TypedDict):
    range: Range
    severity: NotRequired[int]
    code: NotRequired[str | int]
    message: str


class Diagnostics(TypedDict):
    items: list[Diagnostic]


class InitializeResult(TypedDict):
    capabilities: dict[str, object]
