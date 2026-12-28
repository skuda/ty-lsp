"""The TestWithTy tests need a real ty (TY_LSP_TEST_BIN, else `ty` on PATH) and skip without one."""

import os
import shutil
import textwrap
import unittest
import unittest.mock
from typing import override

from mcp_support import MODERN_META, Client
from support import Tree, write
from ty_lsp.mcp import tools
from ty_lsp.mcp.session import ToolError, Ty
from ty_lsp.mcp.tools import UNTYPED, Tools

TY = os.environ.get('TY_LSP_TEST_BIN') or shutil.which('ty')


@unittest.skipUnless(TY, 'no ty binary')
class TestWithTy(Tree):
    """A root without ty configuration above two ty projects, so ty gets two workspace folders."""

    @override
    def setUp(self) -> None:
        super().setUp()
        env = unittest.mock.patch.dict(os.environ, TY_LSP_BIN=TY, TY_LSP_MEMORY_MAX='off')
        self.enterContext(env)
        write(self.p('api', 'pyproject.toml'), '[tool.ty.src]\nexclude = ["skipped"]\n')
        write(self.p('client', 'ty.toml'))
        write(self.p('client', 'main.py'), 'def start() -> str:\n    return 1\n')
        write(self.p('api', 'pkg', '__init__.py'))
        write(self.p('api', 'pkg', 'defs.py'), 'def target(x: int) -> int:\n    return x\n')
        write(self.p('api', 'pkg', 'hints.py'), 'def quiet(unused):\n    return 1\n    print()\n')
        write(
            self.p('api', 'pkg', 'store.py'),
            textwrap.dedent('''\
            from pkg.defs import target


            class Store:
                def load(self, key: int) -> int:
                    """Load one."""
                    return target(key)


            class Other:
                def load(self) -> int:
                    return 0


            def run(thing) -> int:
                store = Store()
                thing.load(0)
                name = "😀"; store.load(1)
                return Other().load()
            '''),
        )
        self.tools = Tools(self.root)
        self.addCleanup(self.tools.ty.stop)

    def call(self, name: str, **arguments: str | int) -> list[str]:
        return self.tools.call(name, arguments).split('\n')

    def assertRefused(self, pattern: str, name: str, **arguments: str | int) -> None:
        with self.assertRaisesRegex(ToolError, pattern):
            self.call(name, **arguments)

    def test_references_by_name(self) -> None:
        self.assertEqual(
            self.call('references', symbol='target'),
            [
                'target: 3 places in 2 files. ' + UNTYPED,
                'api/pkg/defs.py:1:5: def target(x: int) -> int:',
                'api/pkg/store.py:1:22: from pkg.defs import target',
                'api/pkg/store.py:7:16: return target(key)',
                'Note: ty looks in one project only, here api. Others: client. To look in another one, find a use '
                'there with callers or a text search, and pass its file and line.',
            ],
        )

    def test_a_limit_says_what_it_left_out(self) -> None:
        got = self.call('references', symbol='target', limit=1)
        self.assertEqual((len(got), got[2]), (4, '... 2 more; pass a higher limit to see them'))

    def test_a_common_name_needs_a_longer_name_and_methods_are_not_mixed(self) -> None:
        for where in ({}, {'file': 'api/pkg/store.py'}):
            self.assertRefused(
                r'ambiguous in api/pkg/store.py[\s\S]*Store.load \(line 5\)\nOther.load \(line 11\)',
                'references',
                symbol='load',
                **where,
            )
        write(self.p('client', 'more.py'), 'def load() -> None: ...\n')
        self.assertRefused(r'3 definitions match load[\s\S]*client/more.py:1', 'references', symbol='load')
        for symbol in ('Store.load', 'pkg.store.Store.load'):
            with self.subTest(symbol=symbol):
                self.assertEqual(
                    self.call('callers', symbol=symbol),
                    [
                        f'{symbol}: 1 call. {UNTYPED}',
                        'api/pkg/store.py:18:23: in run: name = "😀"; store.load(1)',
                        'Note: ty has only these folders of the workspace: api, client. Files outside them can be '
                        'missing.',
                    ],
                )
        self.assertRefused('No load is defined in Missing', 'callers', symbol='Missing.load')

    def test_a_symbol_without_a_call_says_what_is_not_listed(self) -> None:
        self.assertRegex(self.call('callers', symbol='run')[0], f'finds no call of run .*{UNTYPED}$')

    def test_an_unknown_symbol_says_which_folders_ty_reads(self) -> None:
        self.assertRefused(
            r'knows no symbol nothing[^\n]*\nNote: ty has only these folders of the workspace: api, '
            r'client\. [^\n]*$',
            'references',
            symbol='nothing',
        )

    def test_another_ty_project_is_searched_from_a_use_in_it(self) -> None:
        write(self.p('client', 'ty.toml'), '[environment]\nextra-paths = ["../api"]\n')
        write(self.p('client', 'use.py'), 'from pkg.defs import target\ntarget(1)\n')
        self.assertNotIn('client/use.py:2:1: target(1)', self.call('references', symbol='target'))
        got = self.call('references', symbol='target', file='client/use.py', line=2)
        self.assertIn('client/use.py:2:1: target(1)', got)
        self.assertIn('one project only, here client. Others: api.', got[-1])

    def test_the_note_is_true_for_a_project_in_another_one_and_for_a_file_outside(self) -> None:
        for name in ('ws/ty.toml', 'ws/sub/ty.toml', 'ws/sub/a.py', 'out/b.py'):
            write(self.p(name), 'def f(): ...\nf()\n' if name.endswith('.py') else '')
        write(self.p('ws', 'use.py'), 'from sub.a import f\nf()\n')
        tools = Tools(self.p('ws'))
        self.addCleanup(tools.ty.stop)
        note = f'project only, here that of {self.p("out", "b.py")}. Others: {self.p("ws")}.'
        self.assertIn(note, tools.call('references', {'symbol': 'f', 'file': self.p('out', 'b.py'), 'line': 1}))
        got = tools.call('references', {'symbol': 'f', 'file': 'sub/a.py'})
        self.assertIn(f'here sub. Others: {self.p("ws")}.', got)
        got = tools.call('references', {'symbol': 'f', 'file': 'use.py', 'line': 2})
        self.assertIn('\nsub/a.py:2:1: f()\n', got)
        self.assertIn(f'here {self.p("ws")}. Others: sub.', got)

    def test_a_workspace_that_is_one_project_needs_no_note(self) -> None:
        tools = Tools(self.p('api'))
        self.addCleanup(tools.ty.stop)
        self.assertNotIn('Note', tools.call('references', {'symbol': 'target'}))
        self.assertNotIn('Note', tools.call('callers', {'symbol': 'target'}))

    def test_a_broken_configuration_is_named_in_each_answer(self) -> None:
        write(self.p('client', 'ty.toml'), '[environment]\npython-version = "nonsense"\n')
        problem = 'Note: ty reported an error since it started: Failed to load project for workspace .*client'
        self.assertRegex(self.call('diagnostics', file='client/main.py')[-1], problem)
        self.assertRefused('knows no symbol nothing[\\s\\S]*' + problem, 'references', symbol='nothing')

    def test_a_cut_line_is_marked(self) -> None:
        write(self.p('api', 'pkg', 'long.py'), f'def wide({", ".join(f"arg{i}: int" for i in range(30))}): ...\n')
        self.assertRegex(self.call('definition', symbol='wide')[1], r'^1\| def wide.{192} \[cut\]$')
        self.assertRegex(self.call('references', symbol='wide')[1], r'def wide.* \[cut\]$')

    def test_a_place_that_two_projects_have_is_listed_once(self) -> None:
        write(self.p('ty.toml'))
        for name in ('one', 'two'):
            write(self.p('api', 'pkg', f'{name}.py'), 'def twice() -> int: return 1\n')
        self.call('diagnostics', file='api/pkg/one.py')
        self.assertRefused('^2 definitions match twice', 'references', symbol='twice')

    def test_a_module_is_not_taken_for_the_first_name_in_it(self) -> None:
        write(self.p('api', 'pkg', 'first.py'), 'first = 1\n')
        write(self.p('api', 'pkg', 'mods.py'), 'from pkg import first\n')
        self.assertEqual(
            self.call('definition', symbol='pkg.first', file='api/pkg/mods.py', line=1)[0], 'api/pkg/first.py:1-1'
        )

    def test_a_use_is_found_by_file_and_line(self) -> None:
        self.assertEqual(
            self.call('definition', symbol='load', file='api/pkg/store.py', line=18)[:2],
            ['api/pkg/store.py:5-7', '5|     def load(self, key: int) -> int:'],
        )
        self.assertRefused('has no load', 'definition', symbol='load', file='api/pkg/store.py', line=1)
        self.assertRefused('has 20 lines', 'definition', symbol='load', file='api/pkg/store.py', line=99)

    def test_a_line_with_the_name_more_than_once(self) -> None:
        write(
            self.p('api', 'pkg', 'uses.py'),
            textwrap.dedent("""\
            from pkg.store import Other, Store


            def two(other: Other, store: Store):
                other.load(); store.load(1)
                print("load", store.load(2))  # load
                return dict(load=1)
            """),
        )
        use = {'file': 'api/pkg/uses.py', 'line': 5}
        self.assertRefused(
            r'more than one symbol. Pass column:\ncolumn 11: Other.load in api/pkg/store.py:11\n'
            r'column 25: Store.load in api/pkg/store.py:5$',
            'definition',
            symbol='load',
            **use,
        )
        for symbol, column in (('Store.load', None), ('store.load', None), ('load', 25), ('load', 28)):
            with self.subTest(symbol=symbol, column=column):
                place = use if column is None else {**use, 'column': column}
                self.assertEqual(self.call('definition', symbol=symbol, **place)[0], 'api/pkg/store.py:5-7')
        self.assertRefused('has no load at column 24', 'definition', symbol='load', column=24, **use)
        self.assertRefused('column needs line', 'definition', symbol='load', column=24)
        got = self.call('definition', symbol='load', file='api/pkg/uses.py', line=6)
        self.assertEqual(
            (got[0], got[-1]),
            (
                'api/pkg/store.py:5-7',
                'Note: line 6 of api/pkg/uses.py has load 3 times; this answer is for column 25: '
                'Store.load in api/pkg/store.py:5.',
            ),
        )

    def test_a_use_of_another_symbol_is_not_given_for_a_qualified_name(self) -> None:
        use = {'file': 'api/pkg/store.py', 'line': 19}
        self.assertRefused(
            r'load on line 19 of api/pkg/store.py is not Store.load[\s\S]*Other.load in',
            'callers',
            symbol='Store.load',
            **use,
        )
        self.assertIn('1 call', self.call('callers', symbol='Other.load', **use)[0])
        self.assertRefused(
            'ty does not resolve load on line 17', 'callers', symbol='Store.load', file='api/pkg/store.py', line=17
        )

    def test_a_qualified_name_in_a_comment_or_a_string_does_not_hide_the_use(self) -> None:
        write(
            self.p('api', 'pkg', 'said.py'),
            textwrap.dedent("""\
            from pkg.store import Other, Store


            def two(other: Other, store: Store):
                store.load(1)  # Store.load
                print("Store.load", other.load(), store.load(2))
                other.load()  # Store.load
            """),
        )
        for line in (5, 6):
            self.assertEqual(
                self.call('definition', symbol='Store.load', file='api/pkg/said.py', line=line)[0],
                'api/pkg/store.py:5-7',
            )
        self.assertRefused('is not Store.load', 'definition', symbol='Store.load', file='api/pkg/said.py', line=7)

    def test_a_call_reads_a_file_once(self) -> None:
        with unittest.mock.patch.object(tools, 'read_text', wraps=tools.read_text) as read:
            self.call('references', symbol='target', file='api/pkg/store.py', line=7)
        paths = [c.args[0] for c in read.call_args_list]
        self.assertEqual(sorted(paths), [self.p('api', 'pkg', 'defs.py'), self.p('api', 'pkg', 'store.py')])

    def test_a_class_between_two_names_is_not_skipped(self) -> None:
        write(self.p('api', 'pkg', 'outer.py'), 'class Store:\n    class Inner:\n        def load(self): ...\n')
        self.assertEqual(self.call('definition', symbol='Store.load')[0], 'api/pkg/store.py:5-7')
        self.assertEqual(self.call('definition', symbol='Store.Inner.load')[0], 'api/pkg/outer.py:3-3')
        with unittest.mock.patch.object(tools, 'MAX_CHECKED', 1):
            self.assertRefused('3 definitions can match Store.load', 'definition', symbol='Store.load')

    def test_hover_has_the_signature_and_the_docstring(self) -> None:
        text = '\n'.join(self.call('hover', symbol='Store.load'))
        self.assertIn('key: int', text)
        self.assertIn('Load one.', text)

    def test_a_form_feed_does_not_shift_lines(self) -> None:
        write(self.p('api', 'pkg', 'feed.py'), 'A = 1\n\x0c\ndef late():\n    return A\n')
        self.assertEqual(self.call('references', symbol='late')[1], 'api/pkg/feed.py:3:5: def late():')

    def test_diagnostics_of_a_file_that_no_call_opened_before(self) -> None:
        got = self.call('diagnostics', file='client/main.py')
        self.assertEqual(got[0], 'client/main.py: 1 diagnostic')
        self.assertRegex(got[1], r'^2:12: error\[[a-z-]+\] ')
        self.assertEqual(
            self.call('diagnostics', file=self.p('api', 'pkg', 'defs.py')), ['ty reports nothing for api/pkg/defs.py']
        )

    def test_hints_for_an_editor_are_left_out(self) -> None:
        self.assertEqual(self.call('diagnostics', file='api/pkg/hints.py'), ['ty reports nothing for api/pkg/hints.py'])

    def test_files_changed_between_calls_are_seen(self) -> None:
        self.assertIn('1 call.', self.call('callers', symbol='target')[0])
        write(self.p('api', 'pkg', 'new.py'), 'from pkg.defs import target\n\ntarget("x")\n')
        self.assertEqual(
            self.call('callers', symbol='target')[1], 'api/pkg/new.py:3:1: in the module body: target("x")'
        )
        self.assertEqual(self.call('diagnostics', file='api/pkg/new.py')[0], 'api/pkg/new.py: 1 diagnostic')
        write(self.p('api', 'pkg', 'new.py'), 'from pkg.defs import target\n\ntarget(12)\n')
        self.assertEqual(self.call('callers', symbol='target')[1], 'api/pkg/new.py:3:1: in the module body: target(12)')
        write(self.p('api', 'pkg', 'new.py'), 'x = 1\n')
        self.assertEqual(self.call('diagnostics', file='api/pkg/new.py'), ['ty reports nothing for api/pkg/new.py'])
        self.assertIn('1 call.', self.call('callers', symbol='target')[0])

    def test_files_moved_replaced_and_linked_between_calls_are_seen(self) -> None:
        use = 'from pkg.defs import target\n\ntarget(1)\n'
        package, new, linked = self.p('api', 'pkg'), self.p('api', 'pkg', 'new.py'), self.p('linked.txt')

        def files() -> list[str]:
            lines = self.call('callers', symbol='target')
            return [line.split(':')[0].removeprefix('api/pkg/') for line in lines if line.startswith('api/pkg/')]

        self.assertEqual(files(), ['store.py'])
        write(os.path.join(package, 'sub', 'deep.py'), use)
        self.assertEqual(files(), ['store.py', 'sub/deep.py'])
        os.rename(os.path.join(package, 'sub', 'deep.py'), new)
        self.assertEqual(files(), ['new.py', 'store.py'])
        write(self.p('replacement'), 'x = 1\n')
        os.replace(self.p('replacement'), new)
        self.assertEqual(files(), ['store.py'])
        write(linked, 'x = 1\n')
        os.symlink(linked, os.path.join(package, 'link.py'))
        self.assertEqual(files(), ['store.py'])
        write(linked, use)
        self.assertEqual(files(), ['link.py', 'store.py'])
        shutil.rmtree(package)
        self.assertRefused('no symbol', 'callers', symbol='target')

    def test_a_call_closes_what_it_opened(self) -> None:
        with unittest.mock.patch.object(self.tools.ty, 'send', wraps=self.tools.ty.send) as send:
            self.call('references', symbol='target')
            self.assertRefused('has no load', 'definition', symbol='load', file='api/pkg/store.py', line=1)
        methods = [c.args[0].get('method') for c in send.call_args_list]
        self.assertEqual([methods.count('textDocument/didOpen'), methods.count('textDocument/didClose')], [2, 2])

    def test_files_that_cannot_be_asked_about(self) -> None:
        write(self.p('notes.txt'), 'x')
        self.assertRefused('not a Python file', 'diagnostics', file='notes.txt')
        self.assertRefused('does not exist', 'diagnostics', file='api/none.py')

    def test_over_stdio_and_everything_ends_with_stdin(self) -> None:
        client = Client(self)
        client.initialize()
        client.send('notifications/initialized')
        call = {'name': 'references', 'arguments': {'symbol': 'target'}}
        legacy = client.ask('tools/call', call)['result']
        modern = client.ask('tools/call', {**call, '_meta': MODERN_META})['result']
        client.to.close()
        self.assertEqual(client.process.wait(timeout=40), 0)
        self.assertEqual(client.back.read(), b'')
        assert client.process.stderr is not None
        self.assertNotIn(b'without proper shutdown', client.process.stderr.read())
        self.assertIn('target: 3 places in 2 files', legacy['content'][0]['text'])
        self.assertEqual((modern['content'], modern['resultType']), (legacy['content'], 'complete'))

    def test_ty_survives_a_client_that_answers_one_configuration_item(self) -> None:
        with unittest.mock.patch.object(Ty, 'answer', staticmethod(lambda method, params: {'result': [{}]})):
            self.assertIn('3 places', self.call('references', symbol='target')[0])
