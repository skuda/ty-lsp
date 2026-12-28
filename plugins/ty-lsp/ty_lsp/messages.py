"""JSON-RPC messages and the fields the relay reads from LSP notifications."""

from typing import NotRequired, TypedDict

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type Message = dict[str, Json]
type RequestId = str | int | None


class InitializeParams(TypedDict, total=False):
    rootPath: str | None
    rootUri: str | None


class TextDocument(TypedDict):
    uri: str
    languageId: NotRequired[str]
    version: NotRequired[int]
    text: NotRequired[str]


class ContentChange(TypedDict):
    text: str
    range: NotRequired[Message]


class DocumentParams(TypedDict):
    textDocument: TextDocument
    contentChanges: NotRequired[list[ContentChange]]


class FileEvent(TypedDict):
    uri: str
    type: int
