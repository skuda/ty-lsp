import os
import pathlib
from urllib.parse import quote, unquote, urlparse

from ty_lsp.messages import Object


def to_uri(path: str) -> str:
    # Path preserves .. in a client's rootPath, which can cross a symbolic link.
    absolute = pathlib.Path(path)
    if not absolute.is_absolute():
        raise ValueError("relative paths can't be expressed as file URIs")
    return 'file://' + quote(os.fsencode(absolute))


def to_path(uri: str) -> str:
    # normpath only: resolving symlinks could give a folder a spelling that the document URIs from
    # Claude Code do not use.
    return os.path.normpath(unquote(urlparse(uri).path))


def workspace_folder(path: str) -> Object:
    return {'uri': to_uri(path), 'name': os.path.basename(path)}
