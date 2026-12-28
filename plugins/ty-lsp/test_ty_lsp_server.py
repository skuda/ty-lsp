#!/usr/bin/env python3
"""Tests for bin/ty-lsp-server. Run directly: python3 test_ty_lsp_server.py"""
import ctypes
import errno
import fcntl
import gc
import io
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import textwrap
import threading
import time
import types
import unittest
import unittest.mock

from support import BIN, FAKE_IO, Tree, load, write

SCRIPT = os.path.join(BIN, 'ty-lsp-server')
srv = load('ty-lsp-server')

TY_TABLE = '[project]\nname = "x"\n\n[tool.ty.rules]\n'
NO_TY = '[project]\nname = "x"\n\n[tool.ruff]\nline-length = 100\n'

# A stand-in for `ty server`: it appends every frame it receives to $FAKE_LOG, answers initialize
# and shutdown, and exits on the exit notification.
FAKE_TY = FAKE_IO + textwrap.dedent('''\
    if os.environ.get('FAKE_ARGV0'):
        open(os.environ['FAKE_ARGV0'], 'w').write(sys.argv[0])
    def record_memory_max():
        # The relay moves this process into its scope in parallel; wait up to 5 s for the move.
        for _ in range(100):
            group = open('/proc/self/cgroup').read().strip().split(':', 2)[2]
            if '/ty-lsp-' in group:
                break
            time.sleep(0.05)
        open(os.environ['FAKE_MEMORY_MAX'], 'w').write(
            group + ' ' + open('/sys/fs/cgroup' + group + '/memory.max').read().strip())
    log = open(os.environ['FAKE_LOG'], 'a')
    while True:
        msg = read()
        method = msg.get('method')
        log.write(json.dumps(msg) + '\\n'); log.flush()
        if method == 'shutdown' and os.environ.get('FAKE_MEMORY_MAX'):
            record_memory_max()
        if method == 'initialize':
            send({'id': msg['id'], 'result': {'capabilities': {'textDocumentSync': {'openClose': True, 'change': 2}}}})
        if method == 'shutdown':
            send({'id': msg['id'], 'result': None})
        if method == 'initialized' and os.environ.get('FAKE_ITEMS'):
            send({'id': 'c1', 'method': 'workspace/configuration', 'params': {
                'items': [{'section': 'ty'}] * int(os.environ['FAKE_ITEMS'])}})
        if method == 'exit':
            sys.exit(0)
''')


class TestConfigDetection(Tree):
    def test_ty_toml_counts(self):
        write(self.p('ty.toml'))
        self.assertTrue(srv.has_ty_config(self.root))

    def test_pyproject_with_tool_ty_counts(self):
        write(self.p('pyproject.toml'), TY_TABLE)
        self.assertTrue(srv.has_ty_config(self.root))

    def test_pyproject_without_tool_ty_does_not_count(self):
        write(self.p('pyproject.toml'), NO_TY)
        self.assertFalse(srv.has_ty_config(self.root))

    def test_broken_pyproject_does_not_count(self):
        write(self.p('pyproject.toml'), '[tool.ty\n')
        self.assertFalse(srv.has_ty_config(self.root))

    def test_pyproject_whose_tool_is_not_a_table_does_not_count(self):
        write(self.p('pyproject.toml'), 'tool = 1\n')
        self.assertFalse(srv.has_ty_config(self.root))


class TestProjectSearch(Tree):
    def test_nested_project_is_found_and_skipped_dirs_are_not(self):
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        write(self.p('node_modules', 'pkg', 'pyproject.toml'), TY_TABLE)
        write(self.p('.claude', 'worktrees', 'pyproject.toml'), TY_TABLE)
        write(self.p('a', 'b', 'c', 'd', 'pyproject.toml'), TY_TABLE)  # depth 4: beyond MAX_DEPTH
        self.assertEqual(srv.nested_projects(self.root), [self.p('backend', 'api')])

    def test_root_project_wins_over_nested_ones(self):
        write(self.p('ty.toml'))
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        self.assertEqual(srv.project_folders(self.root), [self.root])

    def test_root_without_projects_stays(self):
        write(self.p('src', 'x.py'))
        self.assertEqual(srv.project_folders(self.root), [self.root])

    def test_project_for_file_walks_up(self):
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        write(self.p('backend', 'api', 'core', 'x.py'))
        self.assertEqual(srv.project_for_file(self.p('backend', 'api', 'core', 'x.py')), self.p('backend', 'api'))
        self.assertIsNone(srv.project_for_file(self.p('scripts', 'y.py')))


class TestInitializeRewrite(Tree):
    def init_msg(self, root):
        return {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {
            'rootUri': srv.to_uri(root), 'rootPath': root, 'initializationOptions': {},
            'workspaceFolders': [{'uri': srv.to_uri(root), 'name': 'x'}], 'capabilities': {'a': 1}}}

    def test_root_without_config_becomes_the_nested_project(self):
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        msg, folders = srv.rewrite_initialize(self.init_msg(self.root), '/')
        api = self.p('backend', 'api')
        self.assertEqual(folders, [api])
        self.assertEqual(msg['params']['rootUri'], srv.to_uri(api))
        self.assertEqual(msg['params']['rootPath'], api)
        self.assertEqual(msg['params']['workspaceFolders'], [{'uri': srv.to_uri(api), 'name': 'api'}])
        self.assertEqual(msg['params']['capabilities'], {'a': 1})

    def test_root_with_config_is_unchanged(self):
        write(self.p('pyproject.toml'), TY_TABLE)
        original = self.init_msg(self.root)
        msg, folders = srv.rewrite_initialize(original, '/')
        self.assertIs(msg, original)
        self.assertEqual(folders, [self.root])


class TestFolderAddition(Tree):
    def did_open(self, path):
        return {'jsonrpc': '2.0', 'method': 'textDocument/didOpen', 'params': {'textDocument': {
            'uri': srv.to_uri(path), 'languageId': 'python', 'version': 1, 'text': ''}}}

    def setUp(self):
        super().setUp()
        self.main_api = self.p('main', 'backend', 'api')
        self.wt_api = self.p('wt', 'backend', 'api')
        for api in (self.main_api, self.wt_api):
            write(os.path.join(api, 'pyproject.toml'), TY_TABLE)
        self.relay = srv.Relay(None, [self.main_api])

    def test_file_of_an_unknown_project_adds_its_folder_once(self):
        extra = self.relay.before_forward(self.did_open(os.path.join(self.wt_api, 'core', 'x.py')))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['method'], 'workspace/didChangeWorkspaceFolders')
        self.assertEqual(body['params']['event']['added'], [{'uri': srv.to_uri(self.wt_api), 'name': 'api'}])
        self.assertEqual(self.relay.before_forward(self.did_open(os.path.join(self.wt_api, 'y.py'))), [])

    def test_file_of_a_known_folder_adds_nothing(self):
        self.assertEqual(self.relay.before_forward(self.did_open(os.path.join(self.main_api, 'x.py'))), [])

    def test_file_without_a_project_adds_nothing(self):
        self.assertEqual(self.relay.before_forward(self.did_open(self.p('main', 'scripts', 'y.py'))), [])

    def test_other_messages_add_nothing(self):
        self.assertEqual(self.relay.before_forward({'jsonrpc': '2.0', 'id': 4, 'method': 'textDocument/hover'}), [])
        self.assertEqual(self.relay.before_forward(None), [])

    def test_root_folder_without_config_does_not_hide_a_project(self):
        # initialize found no project, e.g. pyproject.toml held merge conflict markers at that moment
        relay = srv.Relay(None, [self.p('wt')])
        extra = relay.before_forward(self.did_open(os.path.join(self.wt_api, 'x.py')))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['params']['event']['added'], [{'uri': srv.to_uri(self.wt_api), 'name': 'api'}])

    def test_folder_whose_config_is_repaired_reports_it_changed_once(self):
        for name, repaired in (('pyproject.toml', TY_TABLE), ('ty.toml', '[rules]\n')):
            with self.subTest(name):
                root = self.p('repo-' + name)
                write(os.path.join(root, name), '<<<<<<< HEAD\n')  # not valid TOML when the relay starts
                relay = srv.Relay(None, [root])
                write(os.path.join(root, name), repaired)
                extra = relay.before_forward(self.did_open(os.path.join(root, 'src', 'x.py')))
                self.assertEqual(len(extra), 1)
                body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
                self.assertEqual(body['method'], 'workspace/didChangeWatchedFiles')
                self.assertEqual(body['params']['changes'], [{'uri': srv.to_uri(os.path.join(root, name)), 'type': 2}])
                self.assertEqual(relay.before_forward(self.did_open(os.path.join(root, 'y.py'))), [])

    def test_worktree_inside_a_known_project_gets_its_own_folder(self):
        repo = self.p('repo')
        wt = os.path.join(repo, '.claude', 'worktrees', 'w')
        for d in (repo, wt):
            write(os.path.join(d, 'pyproject.toml'), TY_TABLE)
        relay = srv.Relay(None, [repo])
        extra = relay.before_forward(self.did_open(os.path.join(wt, 'src', 'x.py')))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['params']['event']['added'], [{'uri': srv.to_uri(wt), 'name': 'w'}])

    def test_dot_dot_in_a_file_uri_does_not_hide_a_project(self):
        path = os.path.join(self.main_api, '..', '..', '..', 'wt', 'backend', 'api', 'x.py')
        extra = self.relay.before_forward(self.did_open(path))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['params']['event']['added'], [{'uri': srv.to_uri(self.wt_api), 'name': 'api'}])


class TestWholeTextSync(unittest.TestCase):
    def answer(self, sync):
        return {'jsonrpc': '2.0', 'id': 0, 'result': {'capabilities': {'textDocumentSync': sync}}}

    def test_incremental_sync_becomes_whole_text(self):
        self.assertEqual(srv.whole_text_sync(self.answer(2))['result']['capabilities']['textDocumentSync'], 1)
        self.assertEqual(srv.whole_text_sync(self.answer({'openClose': True, 'change': 2}))['result']
                         ['capabilities']['textDocumentSync'], {'openClose': True, 'change': 1})

    def test_other_answers_are_unchanged(self):
        for sync in (0, 1, {'openClose': True, 'change': 1}, {'openClose': True}):
            self.assertEqual(srv.whole_text_sync(self.answer(sync)), self.answer(sync))
        for msg in ({'jsonrpc': '2.0', 'id': 0, 'result': None}, {'jsonrpc': '2.0', 'id': 0, 'error': {'code': 1}}):
            self.assertEqual(srv.whole_text_sync(dict(msg)), msg)


class TestConfigurationAnswer(Tree):
    """Item 6: ty panics when the list has another length than its request."""

    def fit(self, answer, count=2):
        asked = {'c1': count}
        return srv.fit_configuration(answer, asked), asked

    def test_a_list_of_one_entry_is_for_each_folder(self):
        fitted, asked = self.fit({'jsonrpc': '2.0', 'id': 'c1', 'result': [{'a': 1}]})
        self.assertEqual(fitted, {'jsonrpc': '2.0', 'id': 'c1', 'result': [{'a': 1}, {'a': 1}]})
        self.assertEqual(asked, {})

    def test_another_short_list_is_filled_with_null(self):
        for given, expected in (([], [None, None, None]), ([{}, {'a': 1}], [{}, {'a': 1}, None])):
            with self.subTest(given=given):
                self.assertEqual(self.fit({'id': 'c1', 'result': given}, 3)[0]['result'], expected)

    def test_a_long_list_is_cut(self):
        self.assertEqual(self.fit({'id': 'c1', 'result': [{}, {}, {}]})[0]['result'], [{}, {}])

    def test_other_messages_are_unchanged(self):
        for msg in ({'id': 'c1', 'result': [{}, {}]}, {'id': 'c1', 'result': None}, {'id': 'c1', 'error': {}},
                    {'id': 'x', 'result': [{}]}, {'id': 'c1', 'method': 'textDocument/hover'}, None):
            with self.subTest(msg=msg):
                self.assertIsNone(self.fit(msg)[0])

    def test_ty_gets_one_entry_for_each_item_that_it_asked_for(self):
        fake, log = self.fake_ty(FAKE_TY), self.p('fake.log')
        env = dict(os.environ, TY_LSP_BIN=fake, FAKE_LOG=log, FAKE_ITEMS='2', TY_LSP_MEMORY_MAX='off')
        with subprocess.Popen([sys.executable, SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
                              cwd=self.root) as relay:
            def send(*messages):
                relay.stdin.write(b''.join(srv.frame(m) for m in messages))
                relay.stdin.flush()
            send({'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'rootPath': self.root}},
                 {'jsonrpc': '2.0', 'method': 'initialized', 'params': {}})
            self.assertEqual(srv.read_frame(relay.stdout)[1]['id'], 0)
            self.assertEqual(srv.read_frame(relay.stdout)[1]['method'], 'workspace/configuration')
            send({'jsonrpc': '2.0', 'id': 'c1', 'result': [{}]}, {'jsonrpc': '2.0', 'method': 'exit'})
            self.assertEqual(relay.wait(timeout=30), 0)
        with open(log) as f:
            got = [json.loads(line) for line in f]
        self.assertEqual(got[2], {'jsonrpc': '2.0', 'id': 'c1', 'result': [{}, {}]})


class TestDiskResync(Tree):
    def setUp(self):
        super().setUp()
        self.path = self.p('mod.py')
        self.uri = srv.to_uri(self.path)
        write(self.path, 'a = 1\n')
        self.relay = srv.Relay(None, [self.root])
        self.relay.before_forward({'jsonrpc': '2.0', 'method': 'textDocument/didOpen', 'params': {'textDocument': {
            'uri': self.uri, 'languageId': 'python', 'version': 1, 'text': 'a = 1\n'}}})

    def request(self):
        """The reopen frames sent before a request (TestChangedFiles covers the watched-file report)."""
        extra = self.relay.before_forward({'jsonrpc': '2.0', 'id': 7, 'method': 'textDocument/references',
                                           'params': {'textDocument': {'uri': self.uri}}})
        bodies = [json.loads(f.split(b'\r\n\r\n', 1)[1]) for f in extra]
        return [b for b in bodies if b['method'] != 'workspace/didChangeWatchedFiles']

    def notify(self, method, **params):
        """The reopen frames sent before a notification."""
        extra = self.relay.before_forward({'jsonrpc': '2.0', 'method': method, 'params': params})
        return [f for f in extra if b'workspace/didChangeWatchedFiles' not in f]

    def test_disk_text_that_ty_has_sends_nothing(self):
        self.assertEqual(self.request(), [])

    def test_shell_change_reopens_the_document_once_with_the_disk_text(self):
        write(self.path, 'b = 2\r\n')
        got = self.request()
        self.assertEqual([m['method'] for m in got], ['textDocument/didClose', 'textDocument/didOpen'])
        self.assertEqual(got[0]['params'], {'textDocument': {'uri': self.uri}})
        self.assertEqual(got[1]['params']['textDocument'],
                         {'uri': self.uri, 'languageId': 'python', 'version': 1, 'text': 'b = 2\r\n'})
        self.assertEqual(self.request(), [])

    def test_reopen_carries_the_version_of_claude_codes_last_change(self):
        write(self.path, 'c = 3\n')
        self.assertEqual(self.notify('textDocument/didChange', textDocument={'uri': self.uri, 'version': 4},
                                     contentChanges=[{'text': 'c = 3\n'}]), [])
        self.assertEqual(self.request(), [])
        write(self.path, 'd = 4\n')
        self.assertEqual(self.request()[1]['params']['textDocument']['version'], 4)

    def test_notification_sends_nothing(self):
        write(self.path, 'b = 2\n')
        self.assertEqual(self.notify('textDocument/didSave', textDocument={'uri': self.uri}), [])

    def test_didopen_of_another_document_reopens_the_changed_one(self):
        other = self.p('other.py')
        write(other, 'x = 1\n')
        write(self.path, 'b = 2\n')
        got = [json.loads(f.split(b'\r\n\r\n', 1)[1]) for f in self.notify(
            'textDocument/didOpen', textDocument={'uri': srv.to_uri(other), 'languageId': 'python', 'version': 1,
                                                  'text': 'x = 1\n'})]
        self.assertEqual([m['method'] for m in got], ['textDocument/didClose', 'textDocument/didOpen'])
        self.assertEqual(got[1]['params']['textDocument'],
                         {'uri': self.uri, 'languageId': 'python', 'version': 1, 'text': 'b = 2\n'})

    def test_didopen_does_not_reopen_its_own_document(self):
        other = self.p('other.py')
        write(other, 'x = 2\n')
        self.assertEqual(self.notify('textDocument/didOpen', textDocument={
            'uri': srv.to_uri(other), 'languageId': 'python', 'version': 1, 'text': 'x = 1\n'}), [])

    def test_didchange_does_not_reopen_its_own_document(self):
        # An incremental change applies to the text ty has; a reopen before it would apply it twice.
        write(self.path, 'b = 2\n')
        self.assertEqual(self.notify('textDocument/didChange', textDocument={'uri': self.uri, 'version': 2},
                                     contentChanges=[{'range': {'start': {'line': 0, 'character': 0},
                                                                'end': {'line': 0, 'character': 0}},
                                                      'text': 'b'}]), [])

    def test_named_pipe_at_an_open_documents_path_is_not_read(self):
        os.unlink(self.path)
        os.mkfifo(self.path)
        signal.alarm(10)  # a blocking open would hang the test instead of failing it
        try:
            self.assertEqual(self.request(), [])
        finally:
            signal.alarm(0)

    def test_missing_or_closed_document_is_not_reopened(self):
        os.unlink(self.path)
        self.assertEqual(self.request(), [])
        write(self.path, 'b = 2\n')
        self.notify('textDocument/didClose', textDocument={'uri': self.uri})
        self.assertEqual(self.request(), [])


class ChangedFiles(Tree):
    """A relay on a small project with one open document. On macOS, a busy machine does not make a marker late."""

    marker_secs = 5

    def setUp(self):
        super().setUp()
        for name, value in (('MIN_PATHS', 0), ('MARKER_SECS', self.marker_secs)):
            self.enterContext(unittest.mock.patch.object(srv, name, value))
        write(self.p('pyproject.toml'), TY_TABLE)
        for name in ('keep.py', 'edit.py', 'gone.py', 'open.py'):
            write(self.p('pkg', name), 'a = 1\n')
        self.relay = srv.Relay(None, [self.root])
        self.relay.before_forward(self.did_open(self.p('pkg', 'open.py')))

    def did_open(self, path):
        return {'jsonrpc': '2.0', 'method': 'textDocument/didOpen', 'params': {'textDocument': {
            'uri': srv.to_uri(path), 'languageId': 'python', 'version': 1, 'text': 'a = 1\n'}}}

    def did_close(self, path):
        return {'jsonrpc': '2.0', 'method': 'textDocument/didClose',
                'params': {'textDocument': {'uri': srv.to_uri(path)}}}

    def bodies(self, msg):
        return [json.loads(f.split(b'\r\n\r\n', 1)[1]) for f in self.relay.before_forward(msg)]

    def request(self):
        return self.bodies({'jsonrpc': '2.0', 'id': 7, 'method': 'textDocument/references', 'params': {}})

    def watched(self, bodies):
        """(file name, change type) pairs of the didChangeWatchedFiles notifications in bodies."""
        return [(os.path.relpath(srv.to_path(c['uri']), self.root), c['type'])
                for b in bodies if b['method'] == 'workspace/didChangeWatchedFiles' for c in b['params']['changes']]

    def scans(self, report):
        """The number of folders that the next request compares, after a check that it reports report."""
        with unittest.mock.patch.object(srv, 'disk_state', wraps=srv.disk_state) as scan:
            self.assertEqual(self.watched(self.request()), report)
        return scan.call_count


class TestChangedFiles(ChangedFiles):
    def test_unchanged_tree_sends_nothing(self):
        self.assertEqual(self.request(), [])

    def test_created_changed_and_deleted_files_are_reported_once_before_a_request(self):
        write(self.p('pkg', 'new.pyi'), 'b: int\n')
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        os.unlink(self.p('pkg', 'gone.py'))
        write(self.p('pyproject.toml'), TY_TABLE + 'unresolved-import = "ignore"\n')
        got = self.request()
        self.assertEqual(len(got), 1)
        self.assertEqual(self.watched(got), [('pkg/edit.py', 2), ('pkg/gone.py', 3), ('pkg/new.pyi', 1),
                                             ('pyproject.toml', 2)])
        self.assertEqual(self.request(), [])

    def test_document_claude_code_has_open_is_reopened_then_reported(self):
        # ty kept the open text on such a report (tested 2026-12-02). With the reopen after the report, an
        # open document that used this one kept a diagnostic from the old text (tested 2026-12-11).
        write(self.p('pkg', 'open.py'), 'b = 2\n')
        got = self.request()
        self.assertEqual([b['method'] for b in got],
                         ['textDocument/didClose', 'textDocument/didOpen', 'workspace/didChangeWatchedFiles'])
        self.assertEqual(self.watched(got), [('pkg/open.py', 2)])

    def test_didopen_reopens_reports_then_adds_the_folder(self):
        write(self.p('sub', 'pyproject.toml'), TY_TABLE)
        write(self.p('sub', 'x.py'), 'a = 1\n')
        write(self.p('pkg', 'open.py'), 'b = 2\n')
        got = self.bodies(self.did_open(self.p('sub', 'x.py')))
        self.assertEqual([b['method'] for b in got], ['textDocument/didClose', 'textDocument/didOpen',
                                                      'workspace/didChangeWatchedFiles',
                                                      'workspace/didChangeWorkspaceFolders'])
        self.assertEqual(got[1]['params']['textDocument']['uri'], srv.to_uri(self.p('pkg', 'open.py')))

    def test_write_between_scan_and_read_reaches_ty_and_is_reported_next(self):
        scan = self.relay.scan

        def scan_then_write(*args, **kwargs):
            self.relay.scan = scan
            result = scan(*args, **kwargs)
            write(self.p('pkg', 'open.py'), 'c = 3\n')
            return result

        self.relay.scan = scan_then_write
        self.relay.watch.sure = False  # nothing changed yet, and this request must compare
        got = self.request()
        self.assertEqual([b['method'] for b in got], ['textDocument/didClose', 'textDocument/didOpen'])
        self.assertEqual(got[1]['params']['textDocument']['text'], 'c = 3\n')
        self.assertEqual(self.watched(self.request()), [('pkg/open.py', 2)])

    def test_didchange_of_another_document_reopens_then_reports(self):
        write(self.p('pkg', 'open.py'), 'b = 2\n')
        got = self.bodies({'jsonrpc': '2.0', 'method': 'textDocument/didChange', 'params': {
            'textDocument': {'uri': srv.to_uri(self.p('pkg', 'edit.py')), 'version': 2},
            'contentChanges': [{'text': 'a = 1\n'}]}})
        self.assertEqual([b['method'] for b in got],
                         ['textDocument/didClose', 'textDocument/didOpen', 'workspace/didChangeWatchedFiles'])
        self.assertEqual(got[1]['params']['textDocument']['uri'], srv.to_uri(self.p('pkg', 'open.py')))
        self.assertEqual(self.watched(got), [('pkg/open.py', 2)])

    def test_created_and_deleted_directories_are_reported_with_their_files(self):
        write(self.p('newpkg', '__init__.py'))
        write(self.p('newpkg', 'sub', 'mod.py'), 'a = 1\n')
        self.assertEqual(self.watched(self.request()), [('newpkg', 1), ('newpkg/__init__.py', 1), ('newpkg/sub', 1),
                                                        ('newpkg/sub/mod.py', 1)])
        os.unlink(self.p('newpkg', 'sub', 'mod.py'))
        os.rmdir(self.p('newpkg', 'sub'))
        self.assertEqual(self.watched(self.request()), [('newpkg/sub', 3), ('newpkg/sub/mod.py', 3)])

    def test_a_subtree_that_cannot_be_read_is_not_reported_deleted(self):
        os.chmod(self.p('pkg'), 0)
        self.addCleanup(lambda: os.path.isdir(self.p('pkg')) and os.chmod(self.p('pkg'), 0o755))
        if os.access(self.p('pkg'), os.R_OK):
            self.skipTest('this user reads a directory without permissions (root)')
        write(self.p('other.py'), 'b = 2\n')
        self.assertEqual(self.watched(self.request()), [('other.py', 1)])
        os.chmod(self.p('pkg'), 0o755)
        self.assertEqual(self.request(), [])

    @unittest.skipIf(sys.platform == 'darwin', 'APFS refuses the name')
    def test_a_name_that_is_not_utf8_is_skipped_and_its_siblings_are_reported(self):
        os.close(os.open(os.path.join(os.fsencode(self.p('pkg')), b'bad\xff.py'), os.O_CREAT | os.O_WRONLY))
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.assertEqual(self.watched(self.request()), [('pkg/edit.py', 2)])

    def test_the_client_is_told_once_about_a_folder_over_the_limit(self):
        write(self.p('a.py'))
        client = io.BytesIO()
        with unittest.mock.patch.object(srv, 'MAX_WATCHED', 0), unittest.mock.patch.object(srv.sys, 'stderr'):
            srv.Relay(None, [self.root], client).scan()
        client.seek(0)
        self.assertEqual(srv.read_frame(client)[1], {'jsonrpc': '2.0', 'method': 'telemetry/event',
                                                     'params': {'tyLspNotCompared': self.root}})
        self.assertEqual(client.read(), b'')

    def test_crossing_the_limit_reports_no_deletions_and_keeps_the_configuration(self):
        with unittest.mock.patch.object(srv, 'MAX_WATCHED', 8), unittest.mock.patch.object(srv.sys, 'stderr'):
            for i in range(8):
                write(self.p('many', f'm{i}.py'))
            self.assertEqual(self.watched(self.request()), [])
            self.assertEqual(self.relay.unwatched, {self.root})
            write(self.p('pyproject.toml'), TY_TABLE + 'unresolved-import = "ignore"\n')
            self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])
            os.chmod(self.root, 0o600)  # the configuration files cannot be looked up
            try:
                if os.access(self.p('pyproject.toml'), os.F_OK):
                    self.skipTest('this user looks up files in a directory without permissions (root)')
                self.assertEqual(self.watched(self.request()), [])
            finally:
                os.chmod(self.root, 0o755)
            self.assertEqual(self.watched(self.request()), [])
            os.unlink(self.p('pyproject.toml'))
            self.assertEqual(self.watched(self.request()), [('pyproject.toml', 3)])

    def test_other_files_and_skipped_directories_are_not_reported(self):
        for rel in (('README.md',), ('.venv', 'lib', 'x.py'), ('node_modules', 'x.py'), ('pkg', '__pycache__', 'x.py'),
                    ('pkg', '.hidden.py')):
            write(self.p(*rel), 'x = 1\n')
        self.assertEqual(self.request(), [])

    def test_changes_go_before_did_open_and_did_change_but_not_other_notifications(self):
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.assertEqual(self.bodies({'jsonrpc': '2.0', 'method': 'textDocument/didSave', 'params': {
            'textDocument': {'uri': srv.to_uri(self.p('pkg', 'open.py'))}}}), [])
        self.assertEqual(self.watched(self.bodies({'jsonrpc': '2.0', 'method': 'textDocument/didChange', 'params': {
            'textDocument': {'uri': srv.to_uri(self.p('pkg', 'open.py')), 'version': 2},
            'contentChanges': [{'text': 'a = 1\n'}]}})), [('pkg/edit.py', 2)])
        write(self.p('pkg', 'keep.py'), 'a = 22\n')
        got = self.bodies(self.did_open(self.p('pkg', 'edit.py')))
        self.assertEqual(self.watched(got), [('pkg/keep.py', 2)])

    def test_changes_that_no_scan_has_seen_are_reported_after_a_nested_folder_is_added(self):
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(sub, 'mod.py'), 'a = 1\n')
        self.request()
        write(os.path.join(sub, 'mod.py'), 'a = 22\n')
        write(os.path.join(sub, 'new.py'), 'b = 2\n')
        # the folder addition alone, as if the changes came after the scan that a didOpen runs first
        self.assertEqual(len(self.relay.project_frames(srv.to_uri(os.path.join(sub, 'x.py')))), 1)
        self.assertEqual(self.watched(self.request()), [('pkg/sub/mod.py', 2), ('pkg/sub/new.py', 1)])

    def test_deleting_an_open_document_or_its_directory_is_reported_after_it_closes(self):
        shutil.rmtree(self.p('pkg'))
        self.assertEqual(self.watched(self.request()), [('pkg/edit.py', 3), ('pkg/gone.py', 3), ('pkg/keep.py', 3)])
        self.assertEqual(self.request(), [])
        self.bodies(self.did_close(self.p('pkg', 'open.py')))
        self.assertEqual(self.watched(self.request()), [('pkg', 3), ('pkg/open.py', 3)])

    def test_a_path_that_changes_between_file_and_directory_is_deleted_then_created(self):
        # in one notification, ty 0.0.107 did not find a call in a file that replaced a directory
        os.unlink(self.p('pkg', 'edit.py'))
        write(self.p('pkg', 'edit.py', '__init__.py'))
        self.assertEqual([self.watched([b]) for b in self.request()],
                         [[('pkg/edit.py', 3)], [('pkg/edit.py', 1), ('pkg/edit.py/__init__.py', 1)]])
        shutil.rmtree(self.p('pkg', 'edit.py'))
        write(self.p('pkg', 'edit.py'), 'a = 1\n')
        self.assertEqual([self.watched([b]) for b in self.request()],
                         [[('pkg/edit.py', 3), ('pkg/edit.py/__init__.py', 3)], [('pkg/edit.py', 1)]])

    def test_a_folder_replaced_by_a_file_is_reported_deleted(self):
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(sub, 'mod.py'), 'a = 1\n')
        self.request()
        self.bodies(self.did_open(os.path.join(sub, 'x.py')))
        self.bodies(self.did_close(os.path.join(sub, 'x.py')))
        shutil.rmtree(sub)
        write(sub, 'not a directory\n')
        self.assertEqual(self.watched(self.request()),
                         [('pkg/sub', 3), ('pkg/sub/mod.py', 3), ('pkg/sub/pyproject.toml', 3)])

    def test_a_configuration_file_that_becomes_readable_is_reported(self):
        os.chmod(self.p('pyproject.toml'), 0)
        if os.access(self.p('pyproject.toml'), os.R_OK):
            self.skipTest('this user reads a file without permissions (root)')
        self.relay = srv.Relay(None, [self.root])
        os.chmod(self.p('pyproject.toml'), 0o644)
        self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])

    def test_a_configuration_file_with_only_a_new_change_time_is_reported(self):
        # chown can make a file readable and leaves its modification time, size and inode as they were. A
        # test user cannot chown, so a chmod away and back gives the same mode, modification time, size and
        # inode with a new change time.
        path = self.p('pyproject.toml')
        before = os.stat(path)
        mode = before.st_mode & 0o7777
        while os.stat(path).st_ctime_ns == before.st_ctime_ns:  # one clock tick can hold both changes
            os.chmod(path, mode ^ 0o004)
            os.chmod(path, mode)
        after = os.stat(path)
        self.assertEqual((after.st_mtime_ns, after.st_size, after.st_ino, after.st_mode),
                         (before.st_mtime_ns, before.st_size, before.st_ino, before.st_mode))
        self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])

    def test_a_path_that_is_not_a_regular_file_is_not_reported_as_a_file(self):
        # A report of a configuration file makes ty load it again, and a read of a named pipe with no writer
        # blocks: neither a new named pipe nor a configuration file replaced by one is reported. A Python
        # file replaced by one is reported deleted, so ty drops its references.
        os.mkfifo(self.p('ty.toml'))
        os.mkfifo(self.p('pkg', 'pipe.py'))
        self.assertEqual(self.request(), [])
        os.unlink(self.p('pkg', 'keep.py'))
        os.mkfifo(self.p('pkg', 'keep.py'))
        self.assertEqual(self.watched(self.request()), [('pkg/keep.py', 3)])
        state, unread = srv.config_state(self.root)
        self.assertEqual(([os.path.basename(p) for p in state], [os.path.basename(p) for p in unread]),
                         (['pyproject.toml'], ['ty.toml']))
        os.unlink(self.p('pyproject.toml'))
        os.mkfifo(self.p('pyproject.toml'))
        self.assertEqual(self.request(), [])
        os.unlink(self.p('pyproject.toml'))
        write(self.p('pyproject.toml'), TY_TABLE + 'unresolved-import = "ignore"\n')
        self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])

    def test_a_folder_below_one_over_the_limit_is_compared_in_full(self):
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(sub, 'mod.py'), 'a = 1\n')
        write(os.path.join(sub, 'old.py'), 'a = 1\n')
        self.request()
        with unittest.mock.patch.object(srv, 'MAX_WATCHED', 8), unittest.mock.patch.object(srv.sys, 'stderr'):
            for i in range(8):
                write(self.p('many', f'm{i}.py'))
            self.request()
            self.assertEqual(self.relay.unwatched, {self.root})
            write(os.path.join(sub, 'mod.py'), 'a = 22\n')  # no scan compares it now
            got = self.bodies(self.did_open(os.path.join(sub, 'x.py')))
            self.assertEqual([b['method'] for b in got], ['workspace/didChangeWorkspaceFolders'])
            self.bodies(self.did_close(os.path.join(sub, 'x.py')))
            os.unlink(os.path.join(sub, 'old.py'))
            write(os.path.join(sub, 'new.py'), 'b = 2\n')
            self.assertEqual(self.watched(self.request()),
                             [('pkg/sub/mod.py', 2), ('pkg/sub/new.py', 1), ('pkg/sub/old.py', 3)])

    def test_compared_paths_follow_path_components(self):
        self.assertTrue(srv.compared('/a.py', {'/': True}))
        self.assertFalse(srv.compared('/x/a.py', {'/': True, '/x': False}))
        self.assertFalse(srv.compared('/x/.venv/a.py', {'/': True}))
        self.assertTrue(srv.compared('/x/.venv/a.py', {'/': True, '/x/.venv': True}))
        self.assertTrue(srv.compared('/xy/a.py', {'/': True, '/x': False}))

    def test_files_of_an_added_folder_are_not_reported_as_created(self):
        wt = self.p('.claude', 'worktrees', 'w')
        write(os.path.join(wt, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(wt, 'pkg', 'mod.py'), 'a = 1\n')
        got = self.bodies(self.did_open(os.path.join(wt, 'pkg', 'mod.py')))
        self.assertEqual([b['method'] for b in got], ['workspace/didChangeWorkspaceFolders'])
        write(os.path.join(wt, 'pkg', 'other.py'), 'b = 2\n')
        self.assertEqual(self.watched(self.request()), [('.claude/worktrees/w/pkg/other.py', 1)])

    def test_folder_over_the_limit_is_not_compared(self):
        with unittest.mock.patch.object(srv, 'MAX_WATCHED', 3), unittest.mock.patch.object(srv.sys, 'stderr'):
            relay = srv.Relay(None, [self.root])
            self.assertEqual(relay.unwatched, {self.root})
            write(self.p('pkg', 'edit.py'), 'a = 22\n')
            self.assertEqual(relay.before_forward({'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'}), [])


class TestChangedFilesWithoutInotify(TestChangedFiles):
    """The same with a comparison before each request, as on another system or on a network filesystem."""

    def setUp(self):
        self.enterContext(unittest.mock.patch.object(srv, 'LOCAL_FILESYSTEMS', set()))
        super().setUp()
        self.assertFalse(self.relay.watch.sure)


linux_only = unittest.skipUnless(sys.platform == 'linux', 'inotify is of Linux')


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'other systems always compare')
class TestWatch(ChangedFiles):
    """What the relay reports when the system says if a comparison is necessary."""

    def setUp(self):
        super().setUp()
        mounts = srv.linux_mounts if sys.platform == 'linux' else srv.mac_mounts
        if not srv.local_filesystems([self.root], mounts):
            self.skipTest('the temporary directory is on a filesystem without a watch')
        self.request()
        self.assertTrue(self.relay.watch.sure)

    def test_only_a_change_that_the_comparison_reads_starts_one(self):
        self.assertEqual(self.scans([]), 0)
        write(self.p('pkg', 'notes.txt'))
        write(self.p('pkg', '__pycache__', 'edit.py'))
        write(self.p('.venv', 'lib.py'))
        self.assertEqual(self.scans([]), 0)
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_each_kind_of_change_is_seen(self):
        edit, new = self.p('pkg', 'edit.py'), self.p('pkg', 'new.py')
        write(self.p('.tmp'), 'a = 22\n')
        for change, report in [
                (lambda: os.utime(edit, (1, 1)), [('pkg/edit.py', 2)]),
                (lambda: os.chmod(edit, 0o600), [('pkg/edit.py', 2)]),
                (lambda: os.replace(self.p('.tmp'), edit), [('pkg/edit.py', 2)]),
                (lambda: os.rename(edit, new), [('pkg/edit.py', 3), ('pkg/new.py', 1)]),
                (lambda: os.rename(new, self.p('pkg', 'new.txt')), [('pkg/new.py', 3)]),
                (lambda: os.unlink(self.p('pkg', 'gone.py')), [('pkg/gone.py', 3)]),
                (lambda: os.mkdir(self.p('sub')), [('sub', 1)]),
                (lambda: write(self.p('sub', 'deep.py')), [('sub/deep.py', 1)]),
                (lambda: os.rename(self.p('sub'), self.p('sub2')),
                 [('sub', 3), ('sub/deep.py', 3), ('sub2', 1), ('sub2/deep.py', 1)]),
                (lambda: write(self.p('sub2', 'deep.py'), 'b = 2\n'), [('sub2/deep.py', 2)])]:
            change()
            self.assertEqual(self.scans(report), 1)
            self.assertEqual(self.scans([]), 0)

    def outside(self):
        return os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'shared.py')

    def test_a_linked_file_that_changes_outside_the_folder_is_reported(self):
        for link in (os.symlink, os.link):
            with self.subTest(link=link.__name__):
                target = self.outside()
                write(target, 'a = 1\n')
                link(target, self.p('pkg', 'link.py'))
                self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
                self.assertEqual(self.scans([]), 0)
                write(target, 'a = 22\n')
                self.assertEqual(self.scans([('pkg/link.py', 2)]), 1)
                os.unlink(self.p('pkg', 'link.py'))
                self.request()

    def test_a_workspace_folder_that_is_a_link_can_get_a_new_target(self):
        for name in ('a', 'b'):
            write(self.p(name, 'pyproject.toml'), TY_TABLE)
            write(self.p(name, 'm.py'), 'a = 1\n')
        link = os.path.join(os.path.dirname(self.outside()), 'current')
        os.symlink(self.p('a'), link)
        self.relay = srv.Relay(None, [link])
        self.scans([])
        os.unlink(link)
        os.symlink(self.p('b'), link)
        self.request()
        self.assertEqual(self.scans([]), 0)
        write(self.p('b', 'm.py'), 'a = 22\n')
        self.assertEqual(len(self.request()), 1)

    def test_a_workspace_folder_with_an_accent_in_its_name(self):
        for name in ('composed \u00f3', 'decomposed o\u0301', 'Upper'):
            with self.subTest(name=ascii(name)):
                write(self.p(name, 'pyproject.toml'), TY_TABLE)
                write(self.p(name, 'm.py'), 'a = 1\n')
                self.relay = srv.Relay(None, [self.p(name)])
                self.assertEqual(self.scans([]), 0)
                write(self.p(name, 'm.py'), 'a = 22\n')
                self.assertEqual(self.scans([(os.path.join(name, 'm.py'), 2)]), 1)

    def test_a_file_whose_other_hard_link_is_gone_is_reported(self):
        target = self.outside()
        write(target, 'a = 1\n')
        os.link(target, self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
        os.unlink(target)
        self.request()
        self.assertEqual(self.scans([]), 0)
        os.unlink(self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 3)]), 1)

    def test_the_target_of_a_broken_link_is_reported_when_it_appears(self):
        target = self.outside()
        os.symlink(target, self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([]), 1)
        write(target)
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)

    def test_a_link_to_itself_does_not_keep_the_comparison_on(self):
        os.symlink('link.py', self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_a_folder_whose_parent_is_renamed_is_reported_deleted(self):
        root = self.p('up', 'work')
        write(os.path.join(root, 'a.py'))
        self.relay = srv.Relay(None, [root])
        self.assertEqual(self.scans([]), 0)
        os.rename(self.p('up'), self.p('up2'))
        self.assertEqual(self.scans([('up/work', 3), ('up/work/a.py', 3)]), 1)

    def test_a_folder_whose_parent_is_replaced_is_compared_again(self):
        root = self.p('up', 'work')
        write(os.path.join(root, 'a.py'))
        write(self.p('other', 'work', 'b.py'))
        self.relay = srv.Relay(None, [root])
        self.assertEqual(self.scans([]), 0)
        os.rename(self.p('up'), self.p('old'))
        os.rename(self.p('other'), self.p('up'))
        self.assertEqual(self.scans([('up/work/a.py', 3), ('up/work/b.py', 1)]), 1)

    def test_the_close_of_a_deleted_document_starts_a_comparison(self):
        os.unlink(self.p('pkg', 'open.py'))
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)
        self.bodies(self.did_close(self.p('pkg', 'open.py')))
        self.assertEqual(self.scans([('pkg/open.py', 3)]), 1)
        self.assertEqual(self.scans([]), 0)
        self.bodies(self.did_open(self.p('pkg', 'edit.py')))
        self.bodies(self.did_close(self.p('pkg', 'edit.py')))
        self.assertEqual(self.scans([]), 0)

    @linux_only
    def test_dropped_events_start_a_comparison(self):
        with unittest.mock.patch.object(srv.os, 'read', return_value=struct.pack('iIII', -1, 0x4000, 0, 0)):
            self.assertEqual(self.scans([]), 1)  # IN_Q_OVERFLOW
        self.assertEqual(self.scans([]), 0)

    @linux_only
    def test_events_that_do_not_matter_and_do_not_end_do_not_hold_a_request(self):
        event = struct.pack('iIII16s', 1, 0x2, 0, 16, b'some.log')
        with unittest.mock.patch.object(srv.os, 'read', return_value=event):
            self.assertFalse(self.relay.watch.changed())
        with unittest.mock.patch.object(srv.os, 'read', return_value=event * (srv.EVENTS_SIZE // 32)):
            self.assertTrue(self.relay.watch.changed())  # an event that matters can wait behind these

    @linux_only  # FSEvents reports the new link
    def test_an_old_scan_is_repeated(self):
        # a hard link outside the folder that is newer than the scan: inotify tells the relay nothing
        link = self.outside()
        os.link(self.p('pkg', 'edit.py'), link)
        write(link, 'a = 22\n')
        self.assertEqual(self.scans([]), 0)
        with unittest.mock.patch.object(srv, 'RESCAN_SECS', 0):
            self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_a_link_whose_target_goes_while_it_cannot_be_looked_up_is_reported(self):
        target = os.path.join(os.path.dirname(self.outside()), 'sub', 'shared.py')
        write(target)
        os.symlink(target, self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
        os.chmod(os.path.dirname(target), 0)
        self.addCleanup(os.chmod, os.path.dirname(target), 0o700)
        if os.access(target, os.F_OK):
            self.skipTest('this user looks up files in a directory without permissions (root)')
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)
        os.chmod(os.path.dirname(target), 0o700)
        os.unlink(target)
        self.assertEqual(self.scans([('pkg/link.py', 3)]), 1)

    def test_an_added_project_whose_parent_is_renamed_is_reported_deleted(self):
        wt = self.p('.claude', 'w')
        write(os.path.join(wt, 'pyproject.toml'), TY_TABLE)
        self.assertEqual(len(self.relay.project_frames(srv.to_uri(os.path.join(wt, 'x.py')))), 1)
        self.assertEqual(self.scans([]), 2)
        self.assertEqual(self.scans([]), 0)
        os.rename(self.p('.claude'), self.p('.claude2'))
        self.assertEqual(self.scans([('.claude/w', 3), ('.claude/w/pyproject.toml', 3)]), 2)
        self.assertEqual(self.scans([]), 0)  # a folder that is gone does not keep the comparison on

    def close_directory(self, path):
        os.chmod(path, 0o300)
        self.addCleanup(os.chmod, path, 0o700)
        if os.access(path, os.R_OK):
            self.skipTest('this user reads a directory without permissions (root)')

    def test_a_directory_that_cannot_be_read_does_not_keep_the_comparison_on(self):
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'old.py'))
        self.assertEqual(self.scans([('pkg/sub', 1), ('pkg/sub/old.py', 1)]), 1)
        self.close_directory(sub)
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)
        self.bodies(self.did_close(self.p('pkg', 'open.py')))
        self.assertEqual(self.scans([]), 0)
        write(os.path.join(sub, 'deep.py'))
        os.chmod(sub, 0o700)
        self.assertEqual(self.scans([('pkg/sub/deep.py', 1)]), 1)

    def test_a_folder_that_cannot_be_read_keeps_the_comparison_on(self):
        self.close_directory(self.root)  # an access control list can open it with no change in os.stat
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 1)
        os.chmod(self.root, 0o700)
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_a_directory_with_an_error_that_passes_is_compared_again(self):
        real, sub = os.scandir, self.p('pkg')
        broken = unittest.mock.MagicMock()
        broken.__iter__.side_effect = OSError(errno.EIO, 'Input/output error')
        no_descriptor = OSError(errno.ENFILE, 'Too many open files in system')
        self.bodies(self.did_open(self.p('pkg', 'gone.py')))
        for name, result in (('open.py', no_descriptor), ('gone.py', broken)):
            with self.subTest(name):
                os.unlink(self.p('pkg', name))
                self.assertEqual(self.scans([]), 1)
                write(self.p('pkg', 'edit.py'), f'# {name}\n')
                with unittest.mock.patch.object(srv.os, 'scandir', side_effect=lambda path, result=result: (
                        real(path) if path != sub else unittest.mock.Mock(side_effect=[result])())):
                    self.assertEqual(self.scans([]), 1)
                self.bodies(self.did_close(self.p('pkg', name)))
                self.assertEqual(self.scans([('pkg/edit.py', 2), (f'pkg/{name}', 3)]), 1)
                self.assertEqual(self.scans([]), 0)

    def test_an_entry_with_an_error_that_passes_is_compared_again(self):
        real = os.scandir

        class Entry:
            def __init__(self, entry):
                self.entry = entry

            def __getattr__(self, name):
                if (self.entry.name, name) == broken:
                    raise OSError(code, os.strerror(code))
                return getattr(self.entry, name)

        def scandir(path):
            found = unittest.mock.MagicMock()
            found.__iter__.return_value = [Entry(e) for e in real(path)]
            return found

        for broken in (('pkg', 'is_dir'), ('edit.py', 'stat')):
            for code, sure in ((errno.EIO, False), (errno.EACCES, True)):
                with self.subTest(broken=broken, code=code):
                    self.relay.watch.drop()
                    with unittest.mock.patch.object(srv.os, 'scandir', scandir):
                        self.assertEqual(self.scans([]), 1)
                    self.assertEqual(self.relay.watch.sure, sure)

    def test_a_folder_of_another_type_with_the_same_inode_is_a_change(self):
        times = (1, 0, 0, 0, 0, 0, 0)
        directory, pipe = (os.stat_result((mode, 7, 7, *times)) for mode in (0o040700, 0o010700))
        self.assertNotEqual(srv.fingerprint(directory), srv.fingerprint(pipe))

    def refuse_watches(self, code):
        real = ctypes.CDLL(None, use_errno=True)

        def add(*args):
            ctypes.set_errno(code)
            return -1

        libc = unittest.mock.Mock(inotify_init1=real.inotify_init1, inotify_add_watch=add)
        return unittest.mock.patch.object(srv.ctypes, 'CDLL', return_value=libc)

    @linux_only
    def test_each_request_compares_until_each_directory_has_a_watch(self):
        with self.refuse_watches(errno.EACCES):
            write(self.p('pkg', 'edit.py'), 'a = 22\n')
            self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
            self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    @linux_only
    def test_without_watches_left_each_request_compares(self):
        self.addCleanup(setattr, srv.Inotify, 'full', False)
        with self.refuse_watches(errno.ENOSPC):
            write(self.p('pkg', 'edit.py'), 'a = 22\n')
            self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertRaises(OSError, os.fstat, self.relay.watch.fd)  # other programs can have the watches
        write(self.p('pkg', 'edit.py'), 'a = 333\n')
        self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 1)

    def test_a_folder_over_the_limit_gives_its_watches_back(self):
        with unittest.mock.patch.object(srv, 'MAX_WATCHED', 8), unittest.mock.patch.object(srv.sys, 'stderr'):
            for i in range(8):
                write(self.p('many', f'm{i}.py'))
            self.request()
            if sys.platform == 'linux':
                self.assertRaises(OSError, os.fstat, self.relay.watch.fd)
            self.request()
            write(self.p('many', 'm1.py'), 'a = 22\n')
            self.assertFalse(self.relay.watch.changed())
            target = self.outside()
            write(target, TY_TABLE + 'unresolved-import = "ignore"\n')
            os.unlink(self.p('pyproject.toml'))
            os.symlink(target, self.p('pyproject.toml'))
            self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])
            self.assertFalse(self.relay.watch.changed())
            write(target, TY_TABLE)
            self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])


class TestFSEvents(ChangedFiles):
    """The macOS part with a stand-in for macOS. Each marker gets the next group of the events that event() made, and
    its own event when marker_comes is true. The last flush gives the events in late."""

    marker_secs = 0.01

    def setUp(self):
        self.groups, self.late, self.streams, self.marker_comes = [], [], [], True
        for name, value in (('stream', None), ('small', False), ('linked', set())):
            self.addCleanup(setattr, srv.FSEvents, name, value)
        for owner, name, value in ((srv, 'WATCH', srv.FSEvents),
                                   (srv, 'local_filesystems', lambda folders, mounts: True),
                                   (srv.Stream, 'create', lambda stream: self.create(stream)),
                                   (srv.Stream, 'flush', lambda stream, call: self.flush(stream, call))):
            self.enterContext(unittest.mock.patch.object(owner, name, value))
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(unittest.mock.patch.object(srv.tempfile, 'gettempdir', lambda: self.home))
        super().setUp()
        self.request()

    def create(self, stream):
        self.streams.append(stream)
        stream.close = lambda: self.streams.remove(stream)

    def flush(self, stream, call):
        if call == 'Sync':
            events, self.late = self.late, []
        else:
            events = self.groups.pop(0) if self.groups else []
            if self.marker_comes:
                events += [(os.path.join(stream.home, os.fsencode(name)), srv.FS_FILE)
                           for name in os.listdir(stream.home)]
        stream.events(events)

    def event(self, *path, flags=srv.FS_FILE, group=0):
        while len(self.groups) <= group:
            self.groups.append([])
        self.groups[group].append((os.fsencode(os.path.normpath(self.p(*path))), flags))

    def test_only_an_event_for_a_compared_path_starts_a_comparison(self):
        self.assertEqual(self.scans([]), 0)
        for path in (('pkg', 'notes.txt'), ('pkg', '__pycache__', 'edit.py'), ('.venv', 'lib.py')):
            self.event(*path)
        self.assertEqual(self.scans([]), 0)
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.event('pkg', 'edit.py')
        self.event('pkg', 'edit.py', group=1)  # comes before the comparison starts
        first = self.streams[-1]
        self.assertEqual(self.scans([('pkg/edit.py', 2)]), 1)
        self.assertEqual(self.scans([]), 0)
        self.assertEqual(self.streams, [first])
        self.assertEqual(os.listdir(first.home), [])

    def test_an_event_that_comes_after_the_marker_starts_a_comparison(self):
        self.late = [(os.fsencode(self.p('pkg', 'new.py')), srv.FS_FILE)]
        write(self.p('pkg', 'new.py'))
        self.assertEqual(self.scans([('pkg/new.py', 1)]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_events_that_start_a_comparison(self):
        for path, flags in ((('pkg', 'sub'), srv.FS_DIR), (('pkg', 'sub'), 0), (('pkg', 'link.py'), srv.FS_LINK),
                            (('pkg', 'was_a_file'), srv.FS_DIR | srv.FS_FILE),
                            (('pyproject.toml',), srv.FS_FILE), ((), srv.FS_DIR), (('pkg', 'notes.txt'), 0x1),
                            ((), 0x20), (('.venv',), 0x40), (('..', 'another spelling', 'x.txt'), srv.FS_FILE)):
            with self.subTest(path=path, flags=flags):
                self.event(*path, flags=flags)
                self.assertEqual(self.scans([]), 1)
                self.assertEqual(self.scans([]), 0)

    def test_old_markers_are_no_change(self):
        home = self.streams[-1].home
        self.late = [(home, srv.FS_DIR), (os.path.join(home, b'1-1'), srv.FS_FILE)]
        self.assertEqual(self.scans([]), 0)

    def test_the_directory_of_the_markers_can_be_in_the_workspace(self):
        self.home = self.p('tmp')
        os.mkdir(self.home)
        srv.FSEvents.stream = None
        self.relay = srv.Relay(None, [self.root])
        home = os.path.relpath(os.fsdecode(self.streams[-1].home), os.path.realpath(self.root))
        for name, flags, scans in (('1-1', srv.FS_FILE, 0), ('module.py', srv.FS_FILE, 1), ('moved', srv.FS_DIR, 1)):
            with self.subTest(name):
                self.event(home, name, flags=flags)
                self.assertEqual(self.scans([]), scans)

    def test_the_directory_of_the_markers_can_go(self):
        shutil.rmtree(self.streams[-1].home)
        self.assertEqual(self.scans([]), 0)

    def test_a_change_that_is_known_needs_one_marker(self):
        number = srv.Stream.marker
        self.streams[-1].events([(os.fsencode(self.p('pkg', 'edit.py')), srv.FS_FILE)])
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(srv.Stream.marker, number + 1)

    def test_a_small_workspace_is_compared_each_time_without_a_marker(self):
        number = srv.Stream.marker
        with unittest.mock.patch.object(srv, 'MIN_PATHS', 100):
            self.event('pkg', 'edit.py')
            for _ in range(3):
                self.assertEqual(self.scans([]), 1)
            self.assertEqual(srv.Stream.marker, number + 2)  # those of the first request
            self.assertEqual(self.streams, [])
        for scans in (1, 1, 0):
            self.assertEqual(self.scans([]), scans)

    def test_a_file_whose_other_hard_link_is_gone_needs_no_event(self):
        target = os.path.join(self.home, 'other.py')
        write(target)
        os.link(target, self.p('pkg', 'link.py'))
        self.event('pkg', 'link.py')
        self.assertEqual(self.scans([('pkg/link.py', 1)]), 1)
        os.unlink(target)
        self.request()
        self.assertEqual(self.scans([]), 0)
        os.unlink(self.p('pkg', 'link.py'))
        self.assertEqual(self.scans([('pkg/link.py', 3)]), 1)
        self.assertEqual(srv.FSEvents.linked, set())

    def test_a_folder_over_the_limit_is_in_no_stream(self):
        with unittest.mock.patch.object(srv, 'MAX_WATCHED', 0), unittest.mock.patch.object(srv.sys, 'stderr'):
            self.event('pkg', 'edit.py')
            self.request()
            self.request()
        self.assertEqual([s.roots for s in self.streams], [[]])

    def test_an_event_during_a_comparison_starts_the_next_one(self):
        def disk_state(folder, watch, real=srv.disk_state):
            result = real(folder, watch)
            write(self.p('pkg', 'late.py'))
            self.event('pkg', 'late.py')
            return result

        self.event('pkg', 'edit.py')
        with unittest.mock.patch.object(srv, 'disk_state', disk_state):
            self.assertEqual(self.request(), [])
        self.assertEqual(self.scans([('pkg/late.py', 1)]), 1)

    def test_without_the_marker_each_request_compares_for_a_time(self):
        self.marker_comes = False
        self.assertEqual(self.scans([]), 1)
        number, self.marker_comes = srv.Stream.marker, True
        for _ in range(3):
            self.assertEqual(self.scans([]), 1)
        self.assertEqual(srv.Stream.marker, number)  # and no request waits for a marker again
        self.streams[-1].slow = 0
        self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_the_marker_of_another_process_or_stream_does_not_count(self):
        stream, number = self.streams[-1], srv.Stream.marker
        self.marker_comes = False
        for name in (f'{os.getpid() + 1}-{number + 1}', f'{os.getpid()}-{number}'):
            self.late.append((os.path.join(stream.home, name.encode()), srv.FS_FILE))
        stream.events(self.late)
        self.assertFalse(stream.caught_up())

    def test_a_link_in_place_of_the_marker_is_not_followed(self):
        target = self.p('made_through_the_link.py')
        os.symlink(target, os.path.join(self.streams[-1].home, b'%d-%d' % (os.getpid(), srv.Stream.marker + 1)))
        self.assertFalse(self.streams[-1].caught_up())
        self.assertFalse(os.path.lexists(target))

    def test_an_added_project_gets_a_new_stream(self):
        first, number = self.streams[-1], srv.Stream.marker
        write(self.p('.claude', 'w', 'pyproject.toml'), TY_TABLE)
        self.relay.project_frames(srv.to_uri(self.p('.claude', 'w', 'x.py')))
        self.assertEqual(self.scans([]), 2)
        self.assertEqual([s.roots for s in self.streams],
                         [[os.fsencode(os.path.realpath(f)) for f in (self.root, self.p('.claude', 'w'))]])
        self.assertIsNot(self.streams[-1], first)
        self.assertGreater(srv.Stream.marker, number)
        self.event('.claude', 'w', 'x.py')
        self.assertEqual(self.scans([]), 2)

    def test_a_workspace_folder_that_is_a_link_gets_a_stream_for_each_target(self):
        link = os.path.join(self.home, 'current')
        os.symlink(self.p('pkg'), link)
        self.relay = srv.Relay(None, [link])
        self.assertEqual([s.roots for s in self.streams], [[os.fsencode(os.path.realpath(self.p('pkg')))]])
        os.unlink(link)
        os.symlink(self.root, link)
        self.request()
        self.assertEqual([s.roots for s in self.streams], [[os.fsencode(os.path.realpath(self.root))]])

    def test_a_stream_for_another_target_of_a_link_is_not_used(self):
        link, other = os.path.join(self.home, 'current'), self.p('other')
        os.mkdir(other)
        os.symlink(self.p('pkg'), link)

        def true_path(path, real=srv.true_path):
            return real(other if path == link else path)  # the link had this target for a moment

        with unittest.mock.patch.object(srv, 'true_path', true_path):
            self.relay = srv.Relay(None, [link])
        self.assertTrue(self.relay.watch.changed())
        self.request()
        self.assertFalse(self.relay.watch.changed())

    def test_an_event_that_cannot_be_read_is_a_change(self):
        with unittest.mock.patch.object(srv.Stream, 'matters', side_effect=ValueError):
            self.event('pkg', 'notes.txt')
            self.assertEqual(self.scans([]), 1)
        self.assertEqual(self.scans([]), 0)

    def test_without_a_stream_each_request_compares(self):
        srv.FSEvents.stream = None
        with unittest.mock.patch.object(srv.Stream, 'create', side_effect=OSError):
            self.relay = srv.Relay(None, [self.root])
            self.assertEqual(self.scans([]), 1)
            self.assertEqual(self.scans([]), 1)


@unittest.skipUnless(sys.platform == 'darwin', 'FSEvents is of macOS')
class TestStream(ChangedFiles):
    def test_a_stream_can_end_while_events_come(self):
        for i in range(60):  # a callback that Python has freed stops the process
            stream = srv.Stream([srv.true_path(self.root)])
            for j in range(20):
                write(self.p('pkg', f'm{j}.py'), f'a = {i}\n')
            stream.close()
            del stream
            gc.collect()

    def test_a_stream_that_macos_refuses_is_given_back(self):
        for refused in ('CFArrayCreate', 'FSEventStreamStart'):
            def library(path, real=ctypes.CDLL, refused=refused):
                found = real(path)
                setattr(found, refused, lambda *_: None)
                return found

            with self.subTest(refused), unittest.mock.patch.object(srv.ctypes, 'CDLL', library):
                for _ in range(100):  # a second release of an object stops the process
                    self.assertRaises(OSError, srv.Stream, [srv.true_path(self.root)])

    def test_a_folder_that_is_a_pipe_does_not_hold_the_relay(self):
        os.mkfifo(self.p('pipe'))
        self.assertEqual(srv.true_path(self.p('pipe')), os.fsencode(self.p('pipe')))

    def test_the_process_can_end_with_a_stream(self):
        code = ("import sys, support; srv = support.load('ty-lsp-server')\n"
                "s = srv.Stream([srv.true_path(sys.argv[1])])\n"
                "for i in range(200): open(f'{sys.argv[1]}/m{i}.py', 'w').close()")
        for _ in range(5):
            done = subprocess.run([sys.executable, '-c', code, self.root], cwd=os.path.dirname(BIN))
            self.assertEqual(done.returncode, 0)


class TestLocalFilesystems(Tree):
    def test_only_local_filesystems_are_watched(self):
        root = self.p('w s')
        os.mkdir(root)

        def local(*mounts):
            write(self.p('mountinfo'), ''.join(
                f'36 35 98:0 / {point} rw,noatime shared:1 - {kind} /dev/x rw\n' for point, kind in mounts))
            return self.local(root, 'mountinfo')

        self.enterContext(unittest.mock.patch.object(srv, 'LOCAL_FILESYSTEMS', {b'ext4', b'xfs'}))
        point = root.replace(' ', '\\040')
        self.assertTrue(local(('/', 'ext4')))
        self.assertTrue(local(('/', 'nfs4'), (point, 'xfs')))
        self.assertTrue(local(('/', 'ext4'), (point + '-other', 'nfs4')))
        self.assertFalse(local(('/', 'ext4'), (point, 'fuse.sshfs')))
        self.assertFalse(local(('/', 'ext4'), (point + '/sub', 'nfs4')))
        self.assertFalse(local(('/', 'ext4'), (point, 'ext4'), (point, '9p')))
        self.assertTrue(local(('/', 'ext4'), (point + '\rx', 'nfs4')))
        self.assertFalse(local())
        write(self.p('mountinfo'), '36 35 98:0 /\n')
        self.assertFalse(self.local(root, 'mountinfo'))
        self.assertFalse(self.local(root, 'absent'))

    def local(self, root, name):
        return srv.local_filesystems([root], lambda: srv.linux_mounts(self.p(name)))

    def test_a_mount_list_that_can_be_incomplete_is_not_used(self):
        for count, points in ((3, 1), (10, 1), (11, 0), (-1, 0)):  # the relay asks for room for 3 + 8
            with self.subTest(count):
                libc = types.SimpleNamespace(getfsstat=lambda found, _size, _flags, n=count: n if found else 3)
                with unittest.mock.patch.object(srv.ctypes, 'CDLL', return_value=libc):
                    self.assertEqual(len(srv.mac_mounts()), points)


class TestBinary(Tree):
    def venv_ty(self, body='#!/bin/sh\nexit 0\n'):
        ty = self.p('backend', 'api', '.venv', 'bin', 'ty')
        write(ty, body)
        os.chmod(ty, 0o755)
        return ty

    def find(self):
        return srv.find_ty([self.p('backend', 'api')], self.root, {'PATH': '', 'XDG_CACHE_HOME': self.p('cache')})

    def cache_entry(self, ty):
        return self.p('cache', 'ty-lsp', srv.sha256_of(ty)[:16], 'ty')

    def test_explicit_binary_wins(self):
        self.assertEqual(srv.find_ty([self.root], self.root, {'TY_LSP_BIN': '/x/ty', 'PATH': ''}), '/x/ty')

    def test_project_venv_binary_runs_as_a_copy_per_content(self):
        ty = self.venv_ty('#!/bin/sh\necho a\n')
        first = self.find()
        self.assertEqual(first, self.cache_entry(ty))
        self.assertTrue(os.access(first, os.X_OK))
        self.assertEqual(self.find(), first)
        self.venv_ty('#!/bin/sh\necho b\n')  # another build, whatever version it reports
        second = self.find()
        self.assertNotEqual(second, first)
        self.assertEqual(second, self.cache_entry(ty))
        with open(second) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho b\n')
        with open(first) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho a\n')

    def test_unreadable_binary_is_run_itself(self):
        ty = self.venv_ty()
        os.chmod(ty, 0o111)
        self.assertEqual(self.find(), ty)

    def test_copy_that_is_not_executable_keeps_the_venv_binary(self):
        ty = self.venv_ty()
        with open(ty) as f:
            write(self.cache_entry(ty), f.read())  # the right bytes, mode 0644
        self.assertEqual(self.find(), ty)

    def test_cached_copy_with_other_bytes_is_copied_again(self):
        ty = self.venv_ty('#!/bin/sh\necho a\n')
        entry = self.cache_entry(ty)
        write(entry, '#!/bin/sh\n')  # e.g. cut short by a crash
        os.chmod(entry, 0o755)
        self.assertEqual(self.find(), entry)
        with open(entry) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho a\n')

    def test_copy_that_does_not_match_the_hashed_binary_keeps_the_venv_binary(self):
        ty = self.venv_ty()
        expected = self.cache_entry(ty)
        real_copy = srv.shutil.copy2

        def copy_other_bytes(src, dst):
            real_copy(src, dst)
            with open(dst, 'a') as f:
                f.write('# other build\n')

        with unittest.mock.patch.object(srv.shutil, 'copy2', copy_other_bytes):
            self.assertEqual(self.find(), ty)
        self.assertEqual(os.listdir(os.path.dirname(expected)), [])

    def test_no_binary_gives_none(self):
        self.assertIsNone(srv.find_ty([self.root], self.root, {'PATH': ''}))


def user_bus_works():
    """Whether busctl gets an answer from the systemd user manager here, within 10 s."""
    if not shutil.which('busctl'):
        return False
    try:
        return subprocess.run(['busctl', '--user', '--timeout=5', 'get-property', 'org.freedesktop.systemd1',
                               '/org/freedesktop/systemd1', 'org.freedesktop.systemd1.Manager', 'Version'],
                              capture_output=True, timeout=10).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def pidfd_works():
    try:
        os.close(os.pidfd_open(os.getpid()))
        return True
    except (AttributeError, OSError):
        return False


@unittest.skipUnless(pidfd_works(), 'no pidfd_open here')
class TestMemoryLimit(Tree):
    def relay(self, record=False, **env_changes):
        """Run the relay over initialize, shutdown and exit with FAKE_TY as ty; return the run. With
        record, the fake writes its cgroup and that cgroup's memory.max to memory.max at shutdown."""
        fake = self.fake_ty(FAKE_TY)
        frames = [
            {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {
                'rootUri': srv.to_uri(self.root), 'rootPath': self.root, 'capabilities': {}}},
            {'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'},
            {'jsonrpc': '2.0', 'method': 'exit'},
        ]
        env = dict(os.environ, TY_LSP_BIN=fake, FAKE_LOG=self.p('fake.log'))
        if record:
            env['FAKE_MEMORY_MAX'] = self.p('memory.max')
        for k, v in env_changes.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return subprocess.run([sys.executable, SCRIPT], input=b''.join(srv.frame(m) for m in frames),
                              capture_output=True, env=env, cwd=self.root, timeout=30)

    def cap(self, env, run, pid=None, wait_secs=5.0):
        """Run cap_memory in this process with a pidfd of pid (default: this process); check that it
        closed the pidfd; return what it wrote to stderr."""
        pid = os.getpid() if pid is None else pid
        pidfd = os.pidfd_open(pid)
        with unittest.mock.patch.object(srv.sys, 'stderr', new_callable=io.StringIO) as err:
            srv.cap_memory(pid, pidfd, env, run=run, wait_secs=wait_secs)
        with self.assertRaises(OSError):
            os.fstat(pidfd)
        return err.getvalue()

    def assert_limited(self, **env_changes):
        """The relay moves ty into a scope with the limit, and writes nothing to stderr."""
        run = self.relay(record=True, TY_LSP_MEMORY_MAX='3G', **env_changes)
        self.assertEqual((run.returncode, run.stderr), (0, b''))
        self.assertIn(b'"id":0', run.stdout.replace(b' ', b''))
        with open(self.p('memory.max')) as f:
            group, limit = f.read().split()
        self.assertRegex(group, r'/ty-lsp-[0-9]+\.scope$')
        self.assertEqual(limit, str(3 << 30))

    @unittest.skipUnless(user_bus_works(), 'busctl gets no answer from the systemd user manager here')
    def test_ty_is_moved_into_a_scope_with_the_limit(self):
        self.assert_limited()

    @unittest.skipUnless(user_bus_works(), 'busctl gets no answer from the systemd user manager here')
    def test_a_client_that_leaves_out_the_runtime_directory_gets_the_limit(self):
        self.assert_limited(XDG_RUNTIME_DIR=None, DBUS_SESSION_BUS_ADDRESS=None)

    def test_without_a_user_manager_the_relay_still_answers(self):
        run = self.relay(DBUS_SESSION_BUS_ADDRESS='unix:path=' + self.p('no-bus'))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(b'"id":0', run.stdout.replace(b' ', b''))

    def test_a_failed_move_is_reported(self):
        def bus_missing(argv, **_k):
            return subprocess.CompletedProcess(argv, 1, b'', b'Failed to set bus address')

        def busctl_missing(*_a, **_k):
            raise FileNotFoundError(2, 'No such file or directory', 'busctl')
        self.assertIn('ty runs without a memory limit; busctl failed (exit code 1: Failed to set bus address)',
                      self.cap({}, bus_missing))
        self.assertIn('ty runs without a memory limit; busctl failed (', self.cap({}, busctl_missing))

    def test_a_limit_that_does_not_show_in_the_cgroup_is_reported(self):
        calls = []

        def accepted(argv, **kwargs):
            calls.append((argv, kwargs.get('pass_fds')))
            return subprocess.CompletedProcess(argv, 0, b'', b'')
        note = self.cap({}, accepted, wait_secs=0.2)
        (argv, pass_fds), = calls
        fd = pass_fds[0]
        self.assertEqual(argv, srv.scope_call(f'ty-lsp-{os.getpid()}.scope', fd, 4 << 30))
        self.assertEqual(argv[argv.index('PIDFDs'):argv.index('PIDFDs') + 4], ['PIDFDs', 'ah', '1', str(fd)])
        self.assertIn(f'pid {os.getpid()} is not in ty-lsp-{os.getpid()}.scope with memory.max {4 << 30}', note)

    def test_the_limit_is_rounded_down_to_whole_pages(self):
        calls = []

        def accepted(argv, **_k):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, b'', b'')
        page = os.sysconf('SC_PAGE_SIZE')
        self.cap({'TY_LSP_MEMORY_MAX': str((4 << 30) + 1)}, accepted, wait_secs=0)
        self.assertEqual(calls[0][calls[0].index('MemoryMax') + 2], str(4 << 30))
        self.assertIn('is not a size', self.cap({'TY_LSP_MEMORY_MAX': str(page - 1)}, accepted))

    @unittest.skipUnless(user_bus_works(), 'busctl gets no answer from the systemd user manager here')
    def test_a_ty_that_exited_before_the_move_moves_nothing(self):
        gone = subprocess.Popen(['true'])
        pidfd = os.pidfd_open(gone.pid)
        gone.wait()
        with unittest.mock.patch.object(srv.sys, 'stderr', new_callable=io.StringIO) as err:
            srv.cap_memory(gone.pid, pidfd, {})
        self.assertIn('busctl failed (exit code 1: ', err.getvalue())
        self.assertIn('No such process', err.getvalue())
        units = subprocess.run(['systemctl', '--user', 'list-units', '--all', '--no-legend',
                                f'ty-lsp-{gone.pid}.scope'], capture_output=True, text=True, timeout=10)
        self.assertEqual(units.returncode, 0, units.stderr)
        self.assertEqual(units.stdout.strip(), '')

    def test_off_or_a_value_that_is_not_a_size_moves_nothing(self):
        def no_run(*_a, **_k):
            raise AssertionError('busctl was called')
        self.assertEqual(self.cap({'TY_LSP_MEMORY_MAX': 'off'}, no_run), '')
        for value in ('lots', '4 G', '0', '-1G', '1.5G'):
            with self.subTest(value):
                self.assertIn(f"TY_LSP_MEMORY_MAX={value!r} is not a size", self.cap({'TY_LSP_MEMORY_MAX': value}, no_run))

    def test_without_a_pidfd_nothing_is_moved_and_the_relay_says_why(self):
        def no_run(*_a, **_k):
            raise AssertionError('busctl was called')
        with unittest.mock.patch.object(srv.sys, 'stderr', new_callable=io.StringIO) as err:
            srv.cap_memory(1234, None, {}, run=no_run)
        self.assertIn('ty runs without a memory limit; no pidfd for pid 1234', err.getvalue())
        with unittest.mock.patch.object(srv.os, 'pidfd_open', side_effect=OSError(38, 'Function not implemented')):
            self.assertIsNone(srv.open_pidfd(os.getpid()))

    def test_sizes_are_read_as_systemd_reads_them(self):
        self.assertEqual([srv.memory_bytes(v) for v in ('4G', '512M', '4294967296', '2T', '64K')],
                         [4 << 30, 512 << 20, 4294967296, 2 << 40, 64 << 10])


class TestCopyOut(unittest.TestCase):
    def end(self, code, stderr):
        """Run copy_out for a ty that ended with this code; return the exit code of the relay."""
        ty = unittest.mock.Mock(stdout=io.BytesIO(), **{'wait.return_value': code})
        with unittest.mock.patch.object(srv.sys, 'stderr', stderr), \
                unittest.mock.patch.object(srv.os, '_exit') as leave:
            try:
                srv.copy_out(ty, io.BytesIO(), srv.Relay(None, []), None)
            except BrokenPipeError:
                pass
        return leave.call_args.args[0]

    def test_a_signal_is_named_and_only_a_sigkill_with_the_memory_limit(self):
        hint = ' A memory limit can do that; see TY_LSP_MEMORY_MAX.'
        for code, expected in ((-9, f'ty-lsp: signal 9 stopped ty.{hint}\n'), (-15, 'ty-lsp: signal 15 stopped ty.\n'),
                               (0, ''), (7, '')):
            with self.subTest(code=code):
                stderr = io.StringIO()
                self.assertEqual(self.end(code, stderr), max(code, 0) if code >= 0 else 1)
                self.assertEqual(stderr.getvalue(), expected)

    def test_the_relay_ends_also_when_nobody_reads_its_stderr(self):
        self.assertEqual(self.end(-9, unittest.mock.Mock(**{'write.side_effect': BrokenPipeError})), 1)


class TestRelayEndToEnd(Tree):
    def start(self, source, change='pass', **env):
        """The relay as a process that got initialize. change is code that runs before its main(), with the module as
        srv. A timer ends the relay, so that no test waits for it without a limit."""
        code = f'import support, sys\nsrv = support.load("ty-lsp-server")\n{change}\nsys.exit(srv.main())\n'
        relay = subprocess.Popen([sys.executable, '-c', code], cwd=self.root,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env=dict(os.environ, PYTHONPATH=os.path.dirname(BIN), TY_LSP_BIN=self.fake_ty(source),
                                          TY_LSP_MEMORY_MAX='off', **env))
        timer = threading.Timer(30, relay.kill)
        timer.start()
        for end in (relay.stdin.close, relay.stdout.close, relay.stderr.close, relay.wait, relay.kill, timer.cancel):
            self.addCleanup(end)
        self.ask(relay, 'initialize', rootPath=self.root)
        return relay

    @staticmethod
    def ask(relay, method, **params):
        relay.stdin.write(srv.frame({'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params}))
        relay.stdin.flush()

    def answers(self, relay, count):
        return [srv.read_frame(relay.stdout)[1] for _ in range(count)]

    def test_a_sigterm_while_ty_starts_ends_it(self):
        relay = self.start('#!/bin/sh\nexec sleep 60\n', textwrap.dedent('''\
            import os, time
            first = srv.die_with_parent
            def slow():
                os.write(2, b'%d\\n' % os.getpid())
                time.sleep(1)
                first()
            srv.die_with_parent = slow
            '''))
        pid = int(relay.stderr.readline())
        relay.terminate()
        relay.wait(timeout=20)
        self.assert_ends(pid)

    def test_ty_does_not_inherit_a_blocked_sigterm(self):
        relay = self.start(FAKE_IO + textwrap.dedent('''\
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            send({'id': read()['id'], 'result': {'blocked': [int(s) for s in blocked]}})
            read()
            '''))
        self.assertNotIn(signal.SIGTERM, self.answers(relay, 1)[0]['result']['blocked'])

    def test_a_sigterm_ends_a_ty_that_ignores_it(self):
        relay = self.start(FAKE_IO + textwrap.dedent('''\
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            send({'id': read()['id'], 'result': {'pid': os.getpid()}})
            send({'method': 'pid', 'params': os.getpid()})
            time.sleep(60)
            '''))
        pid = self.answers(relay, 2)[1]['params']
        relay.terminate()
        relay.wait(timeout=20)
        self.assert_ends(pid)

    def test_a_notification_of_the_relay_does_not_land_in_an_answer_of_ty(self):
        relay = self.start(FAKE_IO + textwrap.dedent('''\
            while True:
                msg = read()
                send({'id': msg['id'], 'result': 'x' * 3000000 if msg['method'] == 'large' else None})
            '''), 'srv.MAX_WATCHED = 1', PYTHONUNBUFFERED='1')
        self.answers(relay, 1)
        self.ask(relay, 'large')
        while relay.poll() is None and fcntl.ioctl(relay.stdout, termios.FIONREAD, bytes(4)) == bytes(4):
            time.sleep(0.01)
        # The answer is larger than the pipe, so the relay's write of it now waits for a reader.
        for name in ('a.py', 'b.py'):
            write(self.p(name))
        self.ask(relay, 'small')
        self.assertIn(b'more than 1 entries', relay.stderr.readline())
        time.sleep(0.2)  # for the notification, which comes after that line
        self.assertEqual([m.get('id', m.get('method')) for m in self.answers(relay, 3)],
                         ['large', 'telemetry/event', 'small'])
    def test_jemalloc_default_and_user_settings(self):
        fake = self.fake_ty('#!/usr/bin/env python3\nimport os\n'
                            'open(os.environ["FAKE_LOG"], "w").write(os.environ["_RJEM_MALLOC_CONF"])\n')
        env = dict(os.environ, TY_LSP_BIN=fake, TY_LSP_MEMORY_MAX='off', FAKE_LOG=self.p('fake.log'))
        env.pop('_RJEM_MALLOC_CONF', None)
        for value in (None, 'background_thread:false,stats_print:true', ''):
            with self.subTest(value=value):
                if value is not None:
                    env['_RJEM_MALLOC_CONF'] = value
                run = subprocess.run([sys.executable, SCRIPT], input=srv.frame({'jsonrpc': '2.0', 'method': 'exit'}),
                                     capture_output=True, env=env, cwd=self.root, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                with open(self.p('fake.log')) as f:
                    self.assertEqual(f.read(), 'background_thread:true' if value is None else value)

    def test_venv_binary_starts_from_its_cache_copy(self):
        api = self.p('main', 'backend', 'api')
        write(os.path.join(api, 'pyproject.toml'), TY_TABLE)
        venv_ty = os.path.join(api, '.venv', 'bin', 'ty')
        self.fake_ty(FAKE_TY, venv_ty)
        frames = [
            {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {
                'rootUri': srv.to_uri(self.p('main')), 'rootPath': self.p('main'), 'capabilities': {}}},
            {'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'},
            {'jsonrpc': '2.0', 'method': 'exit'},
        ]
        env = {k: v for k, v in os.environ.items() if k != 'TY_LSP_BIN'}
        env.update(FAKE_LOG=self.p('fake.log'), FAKE_ARGV0=self.p('argv0'), XDG_CACHE_HOME=self.p('cache'))
        run = subprocess.run([sys.executable, SCRIPT], input=b''.join(srv.frame(m) for m in frames),
                             capture_output=True, env=env, cwd=self.p('main'), timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(self.p('argv0')) as f:
            self.assertEqual(f.read(), self.p('cache', 'ty-lsp', srv.sha256_of(venv_ty)[:16], 'ty'))

    def test_initialize_is_rewritten_and_folder_added_before_did_open(self):
        main_api, wt_api = self.p('main', 'backend', 'api'), self.p('wt', 'backend', 'api')
        for api in (main_api, wt_api):
            write(os.path.join(api, 'pyproject.toml'), TY_TABLE)
        fake = self.fake_ty(FAKE_TY)
        log = self.p('fake.log')
        frames = [
            {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {
                'rootUri': srv.to_uri(self.p('main')), 'rootPath': self.p('main'), 'capabilities': {}}},
            {'jsonrpc': '2.0', 'method': 'initialized', 'params': {}},
            {'jsonrpc': '2.0', 'method': 'textDocument/didOpen', 'params': {'textDocument': {
                'uri': srv.to_uri(os.path.join(wt_api, 'x.py')), 'languageId': 'python', 'version': 1, 'text': ''}}},
            {'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'},
            {'jsonrpc': '2.0', 'method': 'exit'},
        ]
        data = b''.join(srv.frame(m) for m in frames)
        env = dict(os.environ, TY_LSP_BIN=fake, FAKE_LOG=log)
        run = subprocess.run([sys.executable, SCRIPT], input=data, capture_output=True, env=env,
                             cwd=self.p('main'), timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(log) as f:
            got = [json.loads(line) for line in f]
        self.assertEqual([m.get('method') for m in got], [
            'initialize', 'initialized', 'workspace/didChangeWorkspaceFolders', 'textDocument/didOpen',
            'shutdown', 'exit'])
        self.assertEqual(got[0]['params']['rootUri'], srv.to_uri(main_api))
        self.assertEqual(got[2]['params']['event']['added'][0]['uri'], srv.to_uri(wt_api))
        out = io.BytesIO(run.stdout)
        answers = [srv.read_frame(out)[1] for _ in range(2)]
        self.assertEqual(answers[0]['result']['capabilities']['textDocumentSync'], {'openClose': True, 'change': 1})
        self.assertEqual(answers[1], {'jsonrpc': '2.0', 'id': 1, 'result': None})
        self.assertIn(b'"id":0', run.stdout.replace(b' ', b''))


if __name__ == '__main__':
    unittest.main()
