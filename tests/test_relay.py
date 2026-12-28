import io
import json
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from typing import cast, override

from support import FAKE_TY, SCRIPT, TY_TABLE, Notification, Tree, read_message, write
from ty_lsp.frames import frame
from ty_lsp.messages import Json, Message, RequestId
from ty_lsp.relay import Relay, fit_configuration, rewrite_initialize, whole_text_sync
from ty_lsp.uris import to_uri


class TestFileUri(Tree):
    def test_file_uri_quotes_the_bytes_of_a_path(self) -> None:
        path = self.p('100% café ' + os.fsdecode(b'\xff') + '.py')
        self.assertEqual(to_uri(path), Path(path).as_uri())


class TestInitializeRewrite(Tree):
    def init_msg(self, root: str) -> Message:
        return {
            'jsonrpc': '2.0',
            'id': 0,
            'method': 'initialize',
            'params': {
                'rootUri': to_uri(root),
                'rootPath': root,
                'initializationOptions': {},
                'workspaceFolders': [{'uri': to_uri(root), 'name': 'x'}],
                'capabilities': {'a': 1},
            },
        }

    def test_root_without_config_becomes_the_nested_project(self) -> None:
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        msg, folders = rewrite_initialize(self.init_msg(self.root), '/')
        api = self.p('backend', 'api')
        self.assertEqual(folders, [api])
        assert isinstance(msg['params'], dict)
        self.assertEqual(msg['params']['rootUri'], to_uri(api))
        self.assertEqual(msg['params']['rootPath'], api)
        self.assertEqual(msg['params']['workspaceFolders'], [{'uri': to_uri(api), 'name': 'api'}])
        self.assertEqual(msg['params']['capabilities'], {'a': 1})

    def test_root_with_config_is_unchanged(self) -> None:
        write(self.p('pyproject.toml'), TY_TABLE)
        original = self.init_msg(self.root)
        msg, folders = rewrite_initialize(original, '/')
        self.assertIs(msg, original)
        self.assertEqual(folders, [self.root])


class TestFolderAddition(Tree):
    def did_open(self, path: str) -> Message:
        return {
            'jsonrpc': '2.0',
            'method': 'textDocument/didOpen',
            'params': {'textDocument': {'uri': to_uri(path), 'languageId': 'python', 'version': 1, 'text': ''}},
        }

    @override
    def setUp(self) -> None:
        super().setUp()
        self.main_api = self.p('main', 'backend', 'api')
        self.wt_api = self.p('wt', 'backend', 'api')
        for api in (self.main_api, self.wt_api):
            write(os.path.join(api, 'pyproject.toml'), TY_TABLE)
        self.relay = Relay(io.BytesIO(), [self.main_api])

    def test_file_of_an_unknown_project_adds_its_folder_once(self) -> None:
        extra = self.relay.before_forward(self.did_open(os.path.join(self.wt_api, 'core', 'x.py')))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['method'], 'workspace/didChangeWorkspaceFolders')
        self.assertEqual(body['params']['event']['added'], [{'uri': to_uri(self.wt_api), 'name': 'api'}])
        self.assertEqual(self.relay.before_forward(self.did_open(os.path.join(self.wt_api, 'y.py'))), [])

    def test_file_of_a_known_folder_adds_nothing(self) -> None:
        self.assertEqual(self.relay.before_forward(self.did_open(os.path.join(self.main_api, 'x.py'))), [])

    def test_file_without_a_project_adds_nothing(self) -> None:
        self.assertEqual(self.relay.before_forward(self.did_open(self.p('main', 'scripts', 'y.py'))), [])

    def test_other_messages_add_nothing(self) -> None:
        self.assertEqual(self.relay.before_forward({'jsonrpc': '2.0', 'id': 4, 'method': 'textDocument/hover'}), [])
        self.assertEqual(self.relay.before_forward(None), [])

    def test_root_folder_without_config_does_not_hide_a_project(self) -> None:
        # initialize found no project, e.g. pyproject.toml held merge conflict markers at that moment
        relay = Relay(io.BytesIO(), [self.p('wt')])
        extra = relay.before_forward(self.did_open(os.path.join(self.wt_api, 'x.py')))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['params']['event']['added'], [{'uri': to_uri(self.wt_api), 'name': 'api'}])

    def test_folder_whose_config_is_repaired_reports_it_changed_once(self) -> None:
        for name, repaired in (('pyproject.toml', TY_TABLE), ('ty.toml', '[rules]\n')):
            with self.subTest(name):
                root = self.p('repo-' + name)
                write(os.path.join(root, name), '<<<<<<< HEAD\n')  # not valid TOML when the relay starts
                relay = Relay(io.BytesIO(), [root])
                write(os.path.join(root, name), repaired)
                extra = relay.before_forward(self.did_open(os.path.join(root, 'src', 'x.py')))
                self.assertEqual(len(extra), 1)
                body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
                self.assertEqual(body['method'], 'workspace/didChangeWatchedFiles')
                self.assertEqual(body['params']['changes'], [{'uri': to_uri(os.path.join(root, name)), 'type': 2}])
                self.assertEqual(relay.before_forward(self.did_open(os.path.join(root, 'y.py'))), [])

    def test_worktree_inside_a_known_project_gets_its_own_folder(self) -> None:
        repo = self.p('repo')
        wt = os.path.join(repo, '.claude', 'worktrees', 'w')
        for d in (repo, wt):
            write(os.path.join(d, 'pyproject.toml'), TY_TABLE)
        relay = Relay(io.BytesIO(), [repo])
        extra = relay.before_forward(self.did_open(os.path.join(wt, 'src', 'x.py')))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['params']['event']['added'], [{'uri': to_uri(wt), 'name': 'w'}])

    def test_dot_dot_in_a_file_uri_does_not_hide_a_project(self) -> None:
        path = os.path.join(self.main_api, '..', '..', '..', 'wt', 'backend', 'api', 'x.py')
        extra = self.relay.before_forward(self.did_open(path))
        self.assertEqual(len(extra), 1)
        body = json.loads(extra[0].split(b'\r\n\r\n', 1)[1])
        self.assertEqual(body['params']['event']['added'], [{'uri': to_uri(self.wt_api), 'name': 'api'}])


class TestWholeTextSync(unittest.TestCase):
    def answer(self, sync: Json) -> Message:
        return {'jsonrpc': '2.0', 'id': 0, 'result': {'capabilities': {'textDocumentSync': sync}}}

    def test_incremental_sync_becomes_whole_text(self) -> None:
        self.assertEqual(whole_text_sync(self.answer(2)), self.answer(1))
        self.assertEqual(
            whole_text_sync(self.answer({'openClose': True, 'change': 2})),
            self.answer({'openClose': True, 'change': 1}),
        )

    def test_other_answers_are_unchanged(self) -> None:
        settings: list[Json] = [0, 1, {'openClose': True, 'change': 1}, {'openClose': True}]
        for sync in settings:
            self.assertEqual(whole_text_sync(self.answer(sync)), self.answer(sync))
        messages: list[Message] = [
            {'jsonrpc': '2.0', 'id': 0, 'result': None},
            {'jsonrpc': '2.0', 'id': 0, 'error': {'code': 1}},
        ]
        for msg in messages:
            self.assertEqual(whole_text_sync(msg.copy()), msg)


class TestConfigurationAnswer(Tree):
    """Item 6: ty panics when the list has another length than its request."""

    def fit(self, answer: Message | None, count: int = 2) -> tuple[Message | None, dict[RequestId, int]]:
        asked: dict[RequestId, int] = {'c1': count}
        return fit_configuration(answer, asked), asked

    def test_a_list_of_one_entry_is_for_each_folder(self) -> None:
        fitted, asked = self.fit({'jsonrpc': '2.0', 'id': 'c1', 'result': [{'a': 1}]})
        self.assertEqual(fitted, {'jsonrpc': '2.0', 'id': 'c1', 'result': [{'a': 1}, {'a': 1}]})
        self.assertEqual(asked, {})

    def test_another_short_list_is_filled_with_null(self) -> None:
        cases: list[tuple[Json, Json]] = [([], [None, None, None]), ([{}, {'a': 1}], [{}, {'a': 1}, None])]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertEqual(self.fit({'id': 'c1', 'result': given}, 3)[0], {'id': 'c1', 'result': expected})

    def test_a_long_list_is_cut(self) -> None:
        self.assertEqual(self.fit({'id': 'c1', 'result': [{}, {}, {}]})[0], {'id': 'c1', 'result': [{}, {}]})

    def test_other_messages_are_unchanged(self) -> None:
        messages: list[Message | None] = [
            {'id': 'c1', 'result': [{}, {}]},
            {'id': 'c1', 'result': None},
            {'id': 'c1', 'error': {}},
            {'id': 'x', 'result': [{}]},
            {'id': 'c1', 'method': 'textDocument/hover'},
            None,
        ]
        for msg in messages:
            with self.subTest(msg=msg):
                self.assertIsNone(self.fit(msg)[0])

    def test_ty_gets_one_entry_for_each_item_that_it_asked_for(self) -> None:
        fake, log = self.fake_ty(FAKE_TY), self.p('fake.log')
        env = dict(os.environ, TY_LSP_BIN=fake, FAKE_LOG=log, FAKE_ITEMS='2', TY_LSP_MEMORY_MAX='off')
        with subprocess.Popen(
            [sys.executable, SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=self.root
        ) as relay:
            assert relay.stdout is not None

            def send(*messages: Message) -> None:
                assert relay.stdin is not None
                relay.stdin.write(b''.join(frame(m) for m in messages))
                relay.stdin.flush()

            send(
                {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'rootPath': self.root}},
                {'jsonrpc': '2.0', 'method': 'initialized', 'params': {}},
            )
            self.assertEqual(read_message(relay.stdout)['id'], 0)
            self.assertEqual(read_message(relay.stdout)['method'], 'workspace/configuration')
            send({'jsonrpc': '2.0', 'id': 'c1', 'result': [{}]}, {'jsonrpc': '2.0', 'method': 'exit'})
            self.assertEqual(relay.wait(timeout=30), 0)
        with open(log) as f:
            got = [json.loads(line) for line in f]
        self.assertEqual(got[2], {'jsonrpc': '2.0', 'id': 'c1', 'result': [{}, {}]})


class TestDiskResync(Tree):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.path = self.p('mod.py')
        self.uri = to_uri(self.path)
        write(self.path, 'a = 1\n')
        self.relay = Relay(io.BytesIO(), [self.root])
        self.relay.before_forward(
            {
                'jsonrpc': '2.0',
                'method': 'textDocument/didOpen',
                'params': {'textDocument': {'uri': self.uri, 'languageId': 'python', 'version': 1, 'text': 'a = 1\n'}},
            }
        )

    def request(self) -> list[Notification]:
        """The reopen frames sent before a request (TestChangedFiles covers the watched-file report)."""
        extra = self.relay.before_forward(
            {
                'jsonrpc': '2.0',
                'id': 7,
                'method': 'textDocument/references',
                'params': {'textDocument': {'uri': self.uri}},
            }
        )
        bodies = [cast(Notification, json.loads(f.split(b'\r\n\r\n', 1)[1])) for f in extra]
        return [b for b in bodies if b['method'] != 'workspace/didChangeWatchedFiles']

    def notify(self, method: str, **params: Json) -> list[bytes]:
        """The reopen frames sent before a notification."""
        extra = self.relay.before_forward({'jsonrpc': '2.0', 'method': method, 'params': params})
        return [f for f in extra if b'workspace/didChangeWatchedFiles' not in f]

    def test_disk_text_that_ty_has_sends_nothing(self) -> None:
        self.assertEqual(self.request(), [])

    def test_shell_change_reopens_the_document_once_with_the_disk_text(self) -> None:
        write(self.path, 'b = 2\r\n')
        got = self.request()
        self.assertEqual([m['method'] for m in got], ['textDocument/didClose', 'textDocument/didOpen'])
        self.assertEqual(got[0]['params'], {'textDocument': {'uri': self.uri}})
        self.assertEqual(
            got[1]['params']['textDocument'],
            {'uri': self.uri, 'languageId': 'python', 'version': 1, 'text': 'b = 2\r\n'},
        )
        self.assertEqual(self.request(), [])

    def test_reopen_carries_the_version_of_claude_codes_last_change(self) -> None:
        write(self.path, 'c = 3\n')
        self.assertEqual(
            self.notify(
                'textDocument/didChange',
                textDocument={'uri': self.uri, 'version': 4},
                contentChanges=[{'text': 'c = 3\n'}],
            ),
            [],
        )
        self.assertEqual(self.request(), [])
        write(self.path, 'd = 4\n')
        self.assertEqual(self.request()[1]['params']['textDocument']['version'], 4)

    def test_notification_sends_nothing(self) -> None:
        write(self.path, 'b = 2\n')
        self.assertEqual(self.notify('textDocument/didSave', textDocument={'uri': self.uri}), [])

    def test_didopen_of_another_document_reopens_the_changed_one(self) -> None:
        other = self.p('other.py')
        write(other, 'x = 1\n')
        write(self.path, 'b = 2\n')
        got = [
            json.loads(f.split(b'\r\n\r\n', 1)[1])
            for f in self.notify(
                'textDocument/didOpen',
                textDocument={'uri': to_uri(other), 'languageId': 'python', 'version': 1, 'text': 'x = 1\n'},
            )
        ]
        self.assertEqual([m['method'] for m in got], ['textDocument/didClose', 'textDocument/didOpen'])
        self.assertEqual(
            got[1]['params']['textDocument'], {'uri': self.uri, 'languageId': 'python', 'version': 1, 'text': 'b = 2\n'}
        )

    def test_didopen_does_not_reopen_its_own_document(self) -> None:
        other = self.p('other.py')
        write(other, 'x = 2\n')
        self.assertEqual(
            self.notify(
                'textDocument/didOpen',
                textDocument={'uri': to_uri(other), 'languageId': 'python', 'version': 1, 'text': 'x = 1\n'},
            ),
            [],
        )

    def test_didchange_does_not_reopen_its_own_document(self) -> None:
        # An incremental change applies to the text ty has; a reopen before it would apply it twice.
        write(self.path, 'b = 2\n')
        self.assertEqual(
            self.notify(
                'textDocument/didChange',
                textDocument={'uri': self.uri, 'version': 2},
                contentChanges=[
                    {'range': {'start': {'line': 0, 'character': 0}, 'end': {'line': 0, 'character': 0}}, 'text': 'b'}
                ],
            ),
            [],
        )

    def test_named_pipe_at_an_open_documents_path_is_not_read(self) -> None:
        os.unlink(self.path)
        os.mkfifo(self.path)
        signal.alarm(10)  # a blocking open would hang the test instead of failing it
        try:
            self.assertEqual(self.request(), [])
        finally:
            signal.alarm(0)

    def test_missing_or_closed_document_is_not_reopened(self) -> None:
        os.unlink(self.path)
        self.assertEqual(self.request(), [])
        write(self.path, 'b = 2\n')
        self.notify('textDocument/didClose', textDocument={'uri': self.uri})
        self.assertEqual(self.request(), [])
