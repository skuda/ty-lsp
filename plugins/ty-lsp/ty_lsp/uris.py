import os
import pathlib
from urllib.parse import unquote, urlparse

from ty_lsp.messages import Object


def to_uri(path: str) -> str:
    return pathlib.Path(path).as_uri()


def to_path(uri: str) -> str:
    # normpath only: resolving symlinks could give a folder a spelling that the document URIs from
    # Claude Code do not use.
    return os.path.normpath(unquote(urlparse(uri).path))


def workspace_folder(path: str) -> Object:
    return {'uri': to_uri(path), 'name': os.path.basename(path)}
