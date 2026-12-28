"""JSON-RPC messages and the fields the relay reads from LSP notifications."""

from typing import NotRequired, TypedDict

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type Object = dict[str, Json]
type RequestId = str | int | None

NOT_COMPARED = 'tyLspNotCompared'  # the key of a telemetry/event with the path of a folder over MAX_WATCHED


class Message(TypedDict, total=False):
    jsonrpc: str
    id: RequestId
    method: str
    params: Object
    result: Json
    error: Object


class Position(TypedDict):
    line: int
    character: int


class Range(TypedDict):
    start: Position
    end: Position


class Document(TypedDict):
    uri: str


class TextDocument(Document):
    languageId: NotRequired[str]
    version: NotRequired[int]
    text: NotRequired[str]


class ContentChange(TypedDict):
    text: str
    range: NotRequired[Range]


class DocumentParams(TypedDict):
    textDocument: TextDocument
    contentChanges: NotRequired[list[ContentChange]]


class FileEvent(TypedDict):
    uri: str
    type: int
