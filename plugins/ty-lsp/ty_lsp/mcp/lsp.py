"""Fields the MCP tools read from ty's LSP responses."""

from typing import NotRequired, TypedDict

from ty_lsp.messages import Document, Position, Range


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


class CallHierarchyItem(TypedDict):
    uri: str
    kind: NotRequired[int]
    name: str


IncomingCall = TypedDict('IncomingCall', {'from': CallHierarchyItem, 'fromRanges': list[Range]})


class Hover(TypedDict):
    contents: str | dict[str, str]


class Diagnostic(TypedDict):
    range: Range
    severity: NotRequired[int]
    code: NotRequired[str | int]
    message: str


class Diagnostics(TypedDict):
    items: NotRequired[list[Diagnostic]]


class InitializeResult(TypedDict):
    capabilities: NotRequired[dict[str, object]]


class Method[Result](str):
    """The name of a request, with the type of its result. This is the form that ty sends for the capabilities in
    Ty.start; LSP allows others."""


INITIALIZE = Method[InitializeResult]('initialize')
DOCUMENT_SYMBOL = Method[list[Symbol]]('textDocument/documentSymbol')
DEFINITION = Method[list[Link]]('textDocument/definition')
WORKSPACE_SYMBOL = Method[list[WorkspaceSymbol]]('workspace/symbol')
REFERENCES = Method[list[Location]]('textDocument/references')
PREPARE_CALL_HIERARCHY = Method[list[CallHierarchyItem]]('textDocument/prepareCallHierarchy')
INCOMING_CALLS = Method[list[IncomingCall]]('callHierarchy/incomingCalls')
HOVER = Method[Hover]('textDocument/hover')
DIAGNOSTIC = Method[Diagnostics]('textDocument/diagnostic')
