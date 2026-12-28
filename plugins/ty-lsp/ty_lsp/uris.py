import os
import pathlib
from urllib.parse import unquote, urlparse


def to_uri(path: str) -> str:
    return pathlib.Path(path).as_uri()


def to_path(uri: str) -> str:
    # normpath only: resolving symlinks could give a folder a spelling that the document URIs from
    # Claude Code do not use.
    return os.path.normpath(unquote(urlparse(uri).path))
