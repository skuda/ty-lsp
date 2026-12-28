import io
import os
import shutil
import sys
import unittest
import unittest.mock
from typing import override

from support import TY_TABLE, ChangedFiles, max_watched, write
from ty_lsp.frames import read_frame
from ty_lsp.relay import Relay
from ty_lsp.scan import State, compared, config_state
from ty_lsp.uris import to_uri
from ty_lsp.watch import common


class TestChangedFiles(ChangedFiles):
    def test_unchanged_tree_sends_nothing(self) -> None:
        self.assertEqual(self.request(), [])

    def test_created_changed_and_deleted_files_are_reported_once_before_a_request(self) -> None:
        write(self.p('pkg', 'new.pyi'), 'b: int\n')
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        os.unlink(self.p('pkg', 'gone.py'))
        write(self.p('pyproject.toml'), TY_TABLE + 'unresolved-import = "ignore"\n')
        got = self.request()
        self.assertEqual(len(got), 1)
        self.assertEqual(
            self.watched(got), [('pkg/edit.py', 2), ('pkg/gone.py', 3), ('pkg/new.pyi', 1), ('pyproject.toml', 2)]
        )
        self.assertEqual(self.request(), [])

    def test_document_claude_code_has_open_is_reopened_then_reported(self) -> None:
        # ty kept the open text on such a report (tested 2026-12-02). With the reopen after the report, an
        # open document that used this one kept a diagnostic from the old text (tested 2026-12-11).
        write(self.p('pkg', 'open.py'), 'b = 2\n')
        got = self.request()
        self.assertEqual(
            [b['method'] for b in got],
            ['textDocument/didClose', 'textDocument/didOpen', 'workspace/didChangeWatchedFiles'],
        )
        self.assertEqual(self.watched(got), [('pkg/open.py', 2)])

    def test_didopen_reopens_reports_then_adds_the_folder(self) -> None:
        write(self.p('sub', 'pyproject.toml'), TY_TABLE)
        write(self.p('sub', 'x.py'), 'a = 1\n')
        write(self.p('pkg', 'open.py'), 'b = 2\n')
        got = self.bodies(self.did_open(self.p('sub', 'x.py')))
        self.assertEqual(
            [b['method'] for b in got],
            [
                'textDocument/didClose',
                'textDocument/didOpen',
                'workspace/didChangeWatchedFiles',
                'workspace/didChangeWorkspaceFolders',
            ],
        )
        self.assertEqual(got[1]['params']['textDocument']['uri'], to_uri(self.p('pkg', 'open.py')))

    def test_write_between_scan_and_read_reaches_ty_and_is_reported_next(self) -> None:
        scan = self.relay.scan

        def scan_then_write(folders: list[str] | None = None) -> tuple[State, dict[str, bool]]:
            self.relay.scan = scan
            result = scan(folders)
            write(self.p('pkg', 'open.py'), 'c = 3\n')
            return result

        self.relay.scan = scan_then_write
        self.relay.watch.sure = False  # nothing changed yet, and this request must compare
        got = self.request()
        self.assertEqual([b['method'] for b in got], ['textDocument/didClose', 'textDocument/didOpen'])
        self.assertEqual(got[1]['params']['textDocument']['text'], 'c = 3\n')
        self.assertEqual(self.watched(self.request()), [('pkg/open.py', 2)])

    def test_didchange_of_another_document_reopens_then_reports(self) -> None:
        write(self.p('pkg', 'open.py'), 'b = 2\n')
        got = self.bodies(
            {
                'jsonrpc': '2.0',
                'method': 'textDocument/didChange',
                'params': {
                    'textDocument': {'uri': to_uri(self.p('pkg', 'edit.py')), 'version': 2},
                    'contentChanges': [{'text': 'a = 1\n'}],
                },
            }
        )
        self.assertEqual(
            [b['method'] for b in got],
            ['textDocument/didClose', 'textDocument/didOpen', 'workspace/didChangeWatchedFiles'],
        )
        self.assertEqual(got[1]['params']['textDocument']['uri'], to_uri(self.p('pkg', 'open.py')))
        self.assertEqual(self.watched(got), [('pkg/open.py', 2)])

    def test_created_and_deleted_directories_are_reported_with_their_files(self) -> None:
        write(self.p('newpkg', '__init__.py'))
        write(self.p('newpkg', 'sub', 'mod.py'), 'a = 1\n')
        self.assertEqual(
            self.watched(self.request()),
            [('newpkg', 1), ('newpkg/__init__.py', 1), ('newpkg/sub', 1), ('newpkg/sub/mod.py', 1)],
        )
        os.unlink(self.p('newpkg', 'sub', 'mod.py'))
        os.rmdir(self.p('newpkg', 'sub'))
        self.assertEqual(self.watched(self.request()), [('newpkg/sub', 3), ('newpkg/sub/mod.py', 3)])

    def test_a_subtree_that_cannot_be_read_is_not_reported_deleted(self) -> None:
        os.chmod(self.p('pkg'), 0)
        self.addCleanup(lambda: os.path.isdir(self.p('pkg')) and os.chmod(self.p('pkg'), 0o755))
        if os.access(self.p('pkg'), os.R_OK):
            self.skipTest('this user reads a directory without permissions (root)')
        write(self.p('other.py'), 'b = 2\n')
        self.assertEqual(self.watched(self.request()), [('other.py', 1)])
        os.chmod(self.p('pkg'), 0o755)
        self.assertEqual(self.request(), [])

    @unittest.skipIf(sys.platform == 'darwin', 'APFS refuses the name')
    def test_a_name_that_is_not_utf8_is_skipped_and_its_siblings_are_reported(self) -> None:
        os.close(os.open(os.path.join(os.fsencode(self.p('pkg')), b'bad\xff.py'), os.O_CREAT | os.O_WRONLY))
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.assertEqual(self.watched(self.request()), [('pkg/edit.py', 2)])

    def test_the_client_is_told_once_about_a_folder_over_the_limit(self) -> None:
        write(self.p('a.py'))
        client = io.BytesIO()
        with max_watched(0), unittest.mock.patch.object(sys, 'stderr'):
            Relay(io.BytesIO(), [self.root], client).scan()
        client.seek(0)
        self.assertEqual(
            read_frame(client)[1],
            {'jsonrpc': '2.0', 'method': 'telemetry/event', 'params': {'tyLspNotCompared': self.root}},
        )
        self.assertEqual(client.read(), b'')

    def test_crossing_the_limit_reports_no_deletions_and_keeps_the_configuration(self) -> None:
        with max_watched(8), unittest.mock.patch.object(sys, 'stderr'):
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

    def test_other_files_and_skipped_directories_are_not_reported(self) -> None:
        for rel in (
            ('README.md',),
            ('.venv', 'lib', 'x.py'),
            ('node_modules', 'x.py'),
            ('pkg', '__pycache__', 'x.py'),
            ('pkg', '.hidden.py'),
        ):
            write(self.p(*rel), 'x = 1\n')
        self.assertEqual(self.request(), [])

    def test_changes_go_before_did_open_and_did_change_but_not_other_notifications(self) -> None:
        write(self.p('pkg', 'edit.py'), 'a = 22\n')
        self.assertEqual(
            self.bodies(
                {
                    'jsonrpc': '2.0',
                    'method': 'textDocument/didSave',
                    'params': {'textDocument': {'uri': to_uri(self.p('pkg', 'open.py'))}},
                }
            ),
            [],
        )
        self.assertEqual(
            self.watched(
                self.bodies(
                    {
                        'jsonrpc': '2.0',
                        'method': 'textDocument/didChange',
                        'params': {
                            'textDocument': {'uri': to_uri(self.p('pkg', 'open.py')), 'version': 2},
                            'contentChanges': [{'text': 'a = 1\n'}],
                        },
                    }
                )
            ),
            [('pkg/edit.py', 2)],
        )
        write(self.p('pkg', 'keep.py'), 'a = 22\n')
        got = self.bodies(self.did_open(self.p('pkg', 'edit.py')))
        self.assertEqual(self.watched(got), [('pkg/keep.py', 2)])

    def test_changes_that_no_scan_has_seen_are_reported_after_a_nested_folder_is_added(self) -> None:
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(sub, 'mod.py'), 'a = 1\n')
        self.request()
        write(os.path.join(sub, 'mod.py'), 'a = 22\n')
        write(os.path.join(sub, 'new.py'), 'b = 2\n')
        # the folder addition alone, as if the changes came after the scan that a didOpen runs first
        self.assertEqual(len(self.relay.project_frames(to_uri(os.path.join(sub, 'x.py')))), 1)
        self.assertEqual(self.watched(self.request()), [('pkg/sub/mod.py', 2), ('pkg/sub/new.py', 1)])

    def test_deleting_an_open_document_or_its_directory_is_reported_after_it_closes(self) -> None:
        shutil.rmtree(self.p('pkg'))
        self.assertEqual(self.watched(self.request()), [('pkg/edit.py', 3), ('pkg/gone.py', 3), ('pkg/keep.py', 3)])
        self.assertEqual(self.request(), [])
        self.bodies(self.did_close(self.p('pkg', 'open.py')))
        self.assertEqual(self.watched(self.request()), [('pkg', 3), ('pkg/open.py', 3)])

    def test_a_path_that_changes_between_file_and_directory_is_deleted_then_created(self) -> None:
        # in one notification, ty 0.0.107 did not find a call in a file that replaced a directory
        os.unlink(self.p('pkg', 'edit.py'))
        write(self.p('pkg', 'edit.py', '__init__.py'))
        self.assertEqual(
            [self.watched([b]) for b in self.request()],
            [[('pkg/edit.py', 3)], [('pkg/edit.py', 1), ('pkg/edit.py/__init__.py', 1)]],
        )
        shutil.rmtree(self.p('pkg', 'edit.py'))
        write(self.p('pkg', 'edit.py'), 'a = 1\n')
        self.assertEqual(
            [self.watched([b]) for b in self.request()],
            [[('pkg/edit.py', 3), ('pkg/edit.py/__init__.py', 3)], [('pkg/edit.py', 1)]],
        )

    def test_a_folder_replaced_by_a_file_is_reported_deleted(self) -> None:
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(sub, 'mod.py'), 'a = 1\n')
        self.request()
        self.bodies(self.did_open(os.path.join(sub, 'x.py')))
        self.bodies(self.did_close(os.path.join(sub, 'x.py')))
        shutil.rmtree(sub)
        write(sub, 'not a directory\n')
        self.assertEqual(
            self.watched(self.request()), [('pkg/sub', 3), ('pkg/sub/mod.py', 3), ('pkg/sub/pyproject.toml', 3)]
        )

    def test_a_configuration_file_that_becomes_readable_is_reported(self) -> None:
        os.chmod(self.p('pyproject.toml'), 0)
        if os.access(self.p('pyproject.toml'), os.R_OK):
            self.skipTest('this user reads a file without permissions (root)')
        self.relay = Relay(io.BytesIO(), [self.root])
        os.chmod(self.p('pyproject.toml'), 0o644)
        self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])

    def test_a_configuration_file_with_only_a_new_change_time_is_reported(self) -> None:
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
        self.assertEqual(
            (after.st_mtime_ns, after.st_size, after.st_ino, after.st_mode),
            (before.st_mtime_ns, before.st_size, before.st_ino, before.st_mode),
        )
        self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])

    def test_a_path_that_is_not_a_regular_file_is_not_reported_as_a_file(self) -> None:
        # A report of a configuration file makes ty load it again, and a read of a named pipe with no writer
        # blocks: neither a new named pipe nor a configuration file replaced by one is reported. A Python
        # file replaced by one is reported deleted, so ty drops its references.
        os.mkfifo(self.p('ty.toml'))
        os.mkfifo(self.p('pkg', 'pipe.py'))
        self.assertEqual(self.request(), [])
        os.unlink(self.p('pkg', 'keep.py'))
        os.mkfifo(self.p('pkg', 'keep.py'))
        self.assertEqual(self.watched(self.request()), [('pkg/keep.py', 3)])
        state, unread = config_state(self.root)
        self.assertEqual(
            ([os.path.basename(p) for p in state], [os.path.basename(p) for p in unread]),
            (['pyproject.toml'], ['ty.toml']),
        )
        os.unlink(self.p('pyproject.toml'))
        os.mkfifo(self.p('pyproject.toml'))
        self.assertEqual(self.request(), [])
        os.unlink(self.p('pyproject.toml'))
        write(self.p('pyproject.toml'), TY_TABLE + 'unresolved-import = "ignore"\n')
        self.assertEqual(self.watched(self.request()), [('pyproject.toml', 2)])

    def test_a_folder_below_one_over_the_limit_is_compared_in_full(self) -> None:
        sub = self.p('pkg', 'sub')
        write(os.path.join(sub, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(sub, 'mod.py'), 'a = 1\n')
        write(os.path.join(sub, 'old.py'), 'a = 1\n')
        self.request()
        with max_watched(8), unittest.mock.patch.object(sys, 'stderr'):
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
            self.assertEqual(
                self.watched(self.request()), [('pkg/sub/mod.py', 2), ('pkg/sub/new.py', 1), ('pkg/sub/old.py', 3)]
            )

    def test_compared_paths_follow_path_components(self) -> None:
        self.assertTrue(compared('/a.py', {'/': True}))
        self.assertFalse(compared('/x/a.py', {'/': True, '/x': False}))
        self.assertFalse(compared('/x/.venv/a.py', {'/': True}))
        self.assertTrue(compared('/x/.venv/a.py', {'/': True, '/x/.venv': True}))
        self.assertTrue(compared('/xy/a.py', {'/': True, '/x': False}))

    def test_files_of_an_added_folder_are_not_reported_as_created(self) -> None:
        wt = self.p('.claude', 'worktrees', 'w')
        write(os.path.join(wt, 'pyproject.toml'), TY_TABLE)
        write(os.path.join(wt, 'pkg', 'mod.py'), 'a = 1\n')
        got = self.bodies(self.did_open(os.path.join(wt, 'pkg', 'mod.py')))
        self.assertEqual([b['method'] for b in got], ['workspace/didChangeWorkspaceFolders'])
        write(os.path.join(wt, 'pkg', 'other.py'), 'b = 2\n')
        self.assertEqual(self.watched(self.request()), [('.claude/worktrees/w/pkg/other.py', 1)])

    def test_folder_over_the_limit_is_not_compared(self) -> None:
        with max_watched(3), unittest.mock.patch.object(sys, 'stderr'):
            relay = Relay(io.BytesIO(), [self.root])
            self.assertEqual(relay.unwatched, {self.root})
            write(self.p('pkg', 'edit.py'), 'a = 22\n')
            self.assertEqual(relay.before_forward({'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'}), [])


class TestChangedFilesWithoutInotify(TestChangedFiles):
    """The same with a comparison before each request, as on another system or on a network filesystem."""

    @override
    def setUp(self) -> None:
        self.enterContext(unittest.mock.patch.object(common, 'LOCAL_FILESYSTEMS', set()))
        super().setUp()
        self.assertFalse(self.relay.watch.sure)
