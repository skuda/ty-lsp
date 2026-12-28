"""The relay passes LSP traffic to `ty server` and changes it in six places:

1. initialize: when the workspace root has no ty configuration, the relay looks below it (at most
   MAX_DEPTH levels) for directories that have one, and gives those to ty as the workspace folders.
2. textDocument/didOpen: the relay walks up from the opened file to the nearest directory with a ty
   configuration. When that directory is not a workspace folder yet, the relay adds it
   (workspace/didChangeWorkspaceFolders) before ty sees the file. Claude Code does not restart its
   language servers when a session moves into a git worktree, so this is how files of the worktree
   are checked against the worktree's own copy and configuration, also when the worktree lies
   inside another ty project.
3. Open documents: before the relay forwards a request, a textDocument/didOpen or a
   textDocument/didChange, it tries to read from disk each document that Claude Code opened and did
   not close, except the document that the didOpen or didChange is for. When the read gives a text
   other than the last full text that the relay has for the document (from Claude Code or from a
   reopen), or it has none, the relay closes the document and opens it again with the disk text.
   These reopens go to ty before the report of item 4, and the scan for that report runs before the
   reads. Claude Code sends a textDocument/didChange for its own edits, but not for a change that a
   shell command makes; ty 0.0.107 did not see such a change by itself and answered from the old
   text. The new didOpen carries the version of Claude Code's last didOpen or didChange for the
   document, because Claude Code drops diagnostics whose version is lower than its own, and in a
   probe ty 0.0.107 returned no references at a moved definition after a didChange with the version
   of the didOpen before it (tested 2026-12-02). When the reopen came only before a request, and after
   the report of item 4, an open document that used a document changed by a shell command kept a
   diagnostic computed from the old text (ty 0.0.107 and 1.4.0, tested 2026-12-11).
4. Files on disk: before the relay forwards a request, a textDocument/didOpen or a
   textDocument/didChange, it compares the directories, Python files (.py, .pyi) and ty
   configuration files (pyproject.toml, ty.toml) below the workspace folders with the previous
   comparison, by modification time, size, inode and mode. It reports to ty the paths that were
   created, changed or deleted since then (workspace/didChangeWatchedFiles). A directory counts
   only when created or deleted, and a path that changed between file and directory counts as
   deleted and created; then the deletions go to ty in a notification before the other changes,
   because with both in one notification ty 0.0.107 did not find a call in a file that replaced a
   directory (tested 2026-12-02). ty 0.0.107 registers a watcher for every file of its project, but
   Claude Code sends no such notification, so without it ty answered from the text it read first (tested 2026-12-02),
   resolved no import of a package directory created after it started unless the directory itself
   was reported (tested 2026-12-02), and kept the settings it loaded at start when a configuration
   was repaired after initialize, for example after a merge left conflict markers in pyproject.toml
   (tested 2026-11-29). A change to a document that Claude Code has open is reported too: ty kept
   the open text on such a report (tested 2026-12-02), and item 3 reopens the document. The deletion
   of an open document, or of a directory above one, is not reported until a comparison after
   Claude Code closes the document: after such a report, ty 0.0.107 no longer listed the references
   in that document (tested 2026-12-02). The comparison skips the directories that the project search
   skips and names that are not UTF-8. A path that it cannot read keeps its previous state, so it is
   not reported as deleted, and so does a path below one, unless the comparison of a workspace folder
   below that path reads it. A folder with more than MAX_WATCHED directories and compared files is
   compared from then on by its own configuration files only. The relay tells the client on stderr and
   with a telemetry/event notification that has NOT_COMPARED. On Linux and macOS the relay leaves the
   comparison out when the system says that nothing changed since the last one (see watch.common.Watch).
5. initialize answer: when ty offers incremental text sync, the relay offers whole-text sync
   instead, so that a client that follows the answer sends the document's full text in each
   didChange. An incremental change that Claude
   Code wrote to disk before a reopen of item 3 and sent after it would otherwise apply twice. Claude
   Code 2.1.345 sent the full text in its didChange before this rule (tested 2026-12-11).
6. workspace/configuration answer: ty asks for one item per workspace folder, and ty 1.4.0 and 1.5.0
   exit with a panic when the answer has another number of entries (tested 2026-12-26). A client that
   does not read the items sends one entry (mcp-language-server, June 2025). The relay gives that entry
   to each folder. It fills another short list with null, and cuts a long one.

"ty configuration" means a ty.toml that is valid TOML or, in a directory without a ty.toml, a
pyproject.toml that is valid TOML and has a [tool.ty] table.

Server-to-client traffic other than the answer of item 5 is
copied unchanged.
"""

import os
import stat
import sys
from dataclasses import dataclass
from typing import IO, cast

from ty_lsp.frames import frame
from ty_lsp.messages import DocumentParams, FileEvent, InitializeParams, Json, Message, RequestId
from ty_lsp.projects import project_folders, project_for_file
from ty_lsp.scan import DIR, MAX_WATCHED, State, compared, config_paths, config_state, disk_state, look
from ty_lsp.uris import to_path, to_uri
from ty_lsp.watch import WATCH

NOT_COMPARED = 'tyLspNotCompared'  # the key of a telemetry/event with the path of a folder over MAX_WATCHED


def rewrite_initialize(msg: Message, cwd: str) -> tuple[Message, list[str]]:
    """Return (message, folders) with the workspace folders replaced by the ty project folders."""
    params = cast(Message, msg.get('params') or {})
    init = cast(InitializeParams, params)
    root_uri = init.get('rootUri')
    root = to_path(root_uri) if root_uri else (init.get('rootPath') or cwd)
    folders = project_folders(root)
    if folders == [root]:
        return msg, folders
    updated: Message = {
        **params,
        'rootUri': to_uri(folders[0]),
        'rootPath': folders[0],
        'workspaceFolders': [{'uri': to_uri(f), 'name': os.path.basename(f)} for f in folders],
    }
    return {**msg, 'params': updated}, folders


def read_text(path: str) -> str | None:
    """The file's text as Claude Code reads it (UTF-8, line endings kept), or None when it is not a
    regular file or cannot be read. The open does not wait for a writer: a named pipe at the path
    would block it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, encoding='utf-8', errors='replace', newline='') as f:
            fd = None
            return f.read()
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def whole_text_sync(msg: Message) -> Message:
    """msg, ty's answer to initialize, with incremental text sync (2) replaced by whole-text sync (1)
    (item 5 of the module docstring)."""
    result = msg.get('result')
    caps = result.get('capabilities') if isinstance(result, dict) else None
    if not isinstance(caps, dict):
        return msg
    sync = caps.get('textDocumentSync')
    if sync == 2:
        caps['textDocumentSync'] = 1
    elif isinstance(sync, dict) and sync.get('change') == 2:
        sync['change'] = 1
    return msg


def fit_configuration(msg: Json, asked: dict[RequestId, int]) -> Message | None:
    """The client's answer msg with one entry for each item that ty asked for (item 6 of the module
    docstring), or None when msg needs no change. asked maps the id of each open
    workspace/configuration request to its number of items."""
    if not isinstance(msg, dict) or 'method' in msg:
        return None
    count, result = asked.pop(cast(RequestId, msg.get('id')), None), msg.get('result')
    if count is None or not isinstance(result, list) or len(result) == count:
        return None
    fill = result[0] if len(result) == 1 else None
    return dict(msg, result=(result + [fill] * count)[:count])


@dataclass
class OpenDocument:
    """An open document as ty has it. text is None when it is not known."""

    language: str | None
    version: int | None
    text: str | None


class Relay:
    def __init__(self, server_stdin: IO[bytes], folders: list[str], client: IO[bytes] | None = None) -> None:
        self.server_stdin, self.client = server_stdin, client
        # id of each open workspace/configuration request of ty -> its number of items
        self.asked: dict[RequestId, int] = {}
        self.folders = [os.path.normpath(f) for f in folders]
        self.docs: dict[str, OpenDocument] = {}  # by uri
        self.unwatched: set[str] = set()  # folders over MAX_WATCHED
        self.held = False  # whether the last scan kept a path only for an open document; a didClose can end that
        # path -> disk_state entry below the folders, and the coverage, of the last scan
        self.disk, self.coverage = self.scan()

    def send(self, data: bytes) -> None:
        self.server_stdin.write(data)
        self.server_stdin.flush()

    def forward(self, raw: bytes, msg: Json) -> None:
        """Send to ty the client's frame raw, which holds msg, after the frames that belong before it."""
        for extra in self.before_forward(msg):
            self.send(extra)
        fitted = fit_configuration(msg, self.asked)
        self.send(raw if fitted is None else frame(fitted))

    def before_forward(self, msg: Json) -> list[bytes]:
        """Frames to send to ty before forwarding msg."""
        if not isinstance(msg, dict):
            return []
        method = msg.get('method')
        params = cast(DocumentParams, msg.get('params') or {})
        if method == 'textDocument/didOpen':
            doc = params['textDocument']
            self.docs[doc['uri']] = OpenDocument(doc.get('languageId'), doc.get('version'), doc.get('text'))
            return self.reopen_then_report(skip=doc['uri']) + self.project_frames(doc['uri'])
        if method == 'textDocument/didChange':
            uri = params['textDocument']['uri']
            doc = self.docs.get(uri)
            changes = params.get('contentChanges', [])
            if doc is not None:
                doc.version = params['textDocument'].get('version')
                doc.text = changes[-1].get('text') if changes and 'range' not in changes[-1] else None
            return self.reopen_then_report(skip=uri)
        if method == 'textDocument/didClose':
            self.docs.pop(params['textDocument']['uri'], None)
            if self.held:  # the next scan can report the deletion now
                self.watch.drop()
            return []
        if method is not None and 'id' in msg:
            return self.reopen_then_report()
        return []

    def reopen_then_report(self, skip: str | None = None) -> list[bytes]:
        """The reopen frames (item 3), then the watched-file report (item 4). The scan for the report runs
        before the documents are read."""
        report = self.changed_files_frames()
        return self.resync_frames(skip=skip) + report

    def scan(self, folders: list[str] | None = None) -> tuple[State, dict[str, bool]]:
        """(state, coverage) of the folders (default: all). state merges what disk_state gives for each
        folder. coverage maps each folder, and each path that disk_state could not read, to whether the
        scan read it (see compared). A folder over MAX_WATCHED is compared from then on by its own
        configuration files only: coverage has the folder as not read and those files as read."""
        state: State = {}
        coverage: dict[str, bool] = {}
        whole = folders is None
        if folders is None:
            folders = self.folders
            self.watch = WATCH([folder for folder in folders if folder not in self.unwatched])
        for folder in folders:
            part, unread = (None, None) if folder in self.unwatched else disk_state(folder, self.watch)
            if part is None or unread is None:
                if folder not in self.unwatched:
                    self.unwatched.add(folder)
                    self.watch.drop()  # the next scan needs no watches below folder
                    sys.stderr.write(
                        f'ty-lsp: {folder} has more than {MAX_WATCHED} entries to compare; the relay '
                        'reports only the changes of its own ty configuration files to ty\n'
                    )
                    if self.client is not None:
                        self.client.write(
                            frame({'jsonrpc': '2.0', 'method': 'telemetry/event', 'params': {NOT_COMPARED: folder}})
                        )
                        self.client.flush()
                coverage[folder] = False
                for path in config_paths(folder):
                    self.watch.noted[path], coverage[path] = look(path), True
                part, unread = config_state(folder)
            else:
                coverage[folder] = True
            coverage.update(dict.fromkeys(unread, False))
            state.update(part)
        if whole:
            self.watch.done(len(state))
        return state, coverage

    def changed_files_frames(self) -> list[bytes]:
        """A workspace/didChangeWatchedFiles notification for the paths that were created, changed or
        deleted since the last scan. A directory counts only when created or deleted, and a path that
        changed between file and directory counts as deleted and created; then the deletions come in a
        notification of their own, before the other changes. Two kinds of path keep their
        previous state, to be compared again at the next scan: one that is gone below a path that this
        scan could not read, and one whose deletion or change of kind would remove a document that
        Claude Code has open."""
        if not self.watch.changed():
            return []
        old = self.disk
        new, coverage = self.scan()
        self.held = False
        if new == old:  # the usual case; the loop below sorts every path
            self.coverage = coverage
            return []
        open_paths = set()  # the open documents and their ancestor directories
        for uri in self.docs:
            path = to_path(uri)
            while path not in open_paths:
                open_paths.add(path)
                path = os.path.dirname(path)
        changes: list[FileEvent] = []
        any_switched = False
        for path in sorted(old.keys() | new.keys()):
            before, after = old.get(path), new.get(path)
            switched = before is not None and after is not None and (before == DIR) != (after == DIR)
            if before is not None and (after is None or switched):
                unknown = after is None and not compared(path, coverage)
                if unknown or path in open_paths:
                    new[path] = before
                    self.held = self.held or not unknown
                    continue
            if before == after:
                continue
            uri = to_uri(path)
            if switched:
                changes += [{'uri': uri, 'type': 3}, {'uri': uri, 'type': 1}]
                any_switched = True
            else:
                changes.append({'uri': uri, 'type': 1 if before is None else 3 if after is None else 2})
        self.disk, self.coverage = new, coverage
        batches = [changes]
        if any_switched:
            batches = [[c for c in changes if c['type'] == 3], [c for c in changes if c['type'] != 3]]
        return [
            frame({'jsonrpc': '2.0', 'method': 'workspace/didChangeWatchedFiles', 'params': {'changes': batch}})
            for batch in batches
            if batch
        ]

    def resync_frames(self, skip: str | None = None) -> list[bytes]:
        """didClose and didOpen with the disk text for each open document other than skip whose disk text
        is not ty's."""
        frames = []
        for uri, doc in self.docs.items():
            if uri == skip:
                continue
            text = read_text(to_path(uri))
            if text is None or text == doc.text:
                continue
            doc.text = text
            frames.append(
                frame({'jsonrpc': '2.0', 'method': 'textDocument/didClose', 'params': {'textDocument': {'uri': uri}}})
            )
            frames.append(
                frame(
                    {
                        'jsonrpc': '2.0',
                        'method': 'textDocument/didOpen',
                        'params': {
                            'textDocument': {
                                'uri': uri,
                                'languageId': doc.language,
                                'version': doc.version,
                                'text': text,
                            }
                        },
                    }
                )
            )
        return frames

    def project_frames(self, uri: str) -> list[bytes]:
        """A folder addition for a file whose nearest ty project is not a workspace folder yet."""
        project = project_for_file(to_path(uri))
        if project is None or project in self.folders:
            return []
        self.folders.append(project)
        # ty reads the new folder's files when it adds the folder; later changes are compared with this
        # state. A path that the last scan compared is left to the next scan, so its change or creation
        # since then is still reported. An entry that the last state has is not replaced.
        self.watch.drop()  # it was made without this folder
        for path, value in self.scan([project])[0].items():
            if not compared(path, self.coverage):
                self.disk.setdefault(path, value)
        return [
            frame(
                {
                    'jsonrpc': '2.0',
                    'method': 'workspace/didChangeWorkspaceFolders',
                    'params': {
                        'event': {'added': [{'uri': to_uri(project), 'name': os.path.basename(project)}], 'removed': []}
                    },
                }
            )
        ]
