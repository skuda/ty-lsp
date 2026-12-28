import io
import json
import os
import sys
import threading
import tomllib
import unittest.mock
from typing import override

from mcp_support import MODERN_META, Client
from support import PLUGIN, Tree
from ty_lsp.mcp.server import SERVER, Server
from ty_lsp.mcp.session import Cancelled
from ty_lsp.mcp.tools import Tools


class TestProtocol(Tree):
    """None of these messages starts ty."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.tools = Tools(self.root)
        self.client = Client(self, self.tools)

    def test_initialize_gives_a_known_revision_back_and_else_the_newest_legacy_one(self) -> None:
        for asked, expected in (
            ('2024-11-05', '2024-11-05'),
            ('2025-06-18', '2025-06-18'),
            ('1999-01-01', '2025-11-25'),
        ):
            with self.subTest(asked=asked):
                result = self.client.initialize(asked)
                self.assertEqual((result['protocolVersion'], result['capabilities']), (expected, {'tools': {}}))

    def test_discover_and_list_of_the_modern_revision(self) -> None:
        result = self.client.ask('server/discover', {'_meta': MODERN_META})['result']
        self.assertEqual((result['resultType'], result['supportedVersions']), ('complete', ['2026-07-28']))
        result = self.client.ask('tools/list', {'_meta': MODERN_META})['result']
        self.assertEqual((result['resultType'], result['cacheScope']), ('complete', 'public'))
        self.assertGreater(result['ttlMs'], 0)

    def test_unknown_revision_and_incomplete_meta_are_refused(self) -> None:
        version, capabilities = MODERN_META
        error = self.client.ask('tools/list', {'_meta': {**MODERN_META, version: '2030-01-01'}})['error']
        self.assertEqual(error['code'], -32022)
        self.assertEqual(error['data'], {'supported': ['2026-07-28'], 'requested': '2030-01-01'})
        self.client.initialize()
        for method, meta in (
            ('tools/list', {version: '2026-07-28'}),
            ('tools/list', {capabilities: {}}),
            ('tools/list', {capabilities: None}),
            ('tools/list', {version: None}),
            ('tools/list', {**MODERN_META, version: [1]}),
            ('tools/list', {**MODERN_META, capabilities: 'all'}),
            ('server/discover', {}),
        ):
            with self.subTest(method=method, meta=meta):
                self.assertEqual(self.client.ask(method, {'_meta': meta})['error']['code'], -32602)

    def test_a_request_without_a_revision_needs_an_initialize_before_it(self) -> None:
        self.assertEqual(self.client.ask('ping')['result'], {})
        self.assertEqual(self.client.ask('tools/list')['error']['code'], -32602)
        self.client.initialize()
        self.assertEqual(len(self.client.ask('tools/list')['result']['tools']), 5)
        self.assertEqual(self.client.ask('resources/list')['error']['code'], -32601)

    def test_the_version_is_that_of_the_plugin(self) -> None:
        with open(os.path.join(PLUGIN, '.claude-plugin', 'plugin.json')) as f:
            self.assertEqual(json.load(f)['version'], SERVER['version'])
        with open(os.path.join(PLUGIN, '..', '..', 'pyproject.toml'), 'rb') as f:
            self.assertEqual(tomllib.load(f)['project']['version'], SERVER['version'])

    def test_every_tool_is_marked_read_only(self) -> None:
        tools = self.client.ask('tools/list', {'_meta': MODERN_META})['result']['tools']
        self.assertEqual([t['name'] for t in tools], ['callers', 'definition', 'diagnostics', 'hover', 'references'])
        for t in tools:
            self.assertTrue(t['annotations']['readOnlyHint'])
            self.assertTrue(callable(getattr(self.tools, t['name'])))

    def test_an_unexpected_failure_is_an_answer_and_not_the_end_of_the_server(self) -> None:
        self.client.initialize()
        with (
            unittest.mock.patch.object(self.tools, 'call', side_effect=KeyError('range')),
            unittest.mock.patch.object(sys, 'stderr', new_callable=io.StringIO) as err,
        ):
            error = self.client.ask('tools/call', {'name': 'hover', 'arguments': {'symbol': 'x'}})['error']
        self.assertEqual(error['code'], -32603)
        self.assertIn("KeyError: 'range'", error['message'])
        self.assertIn('Traceback', err.getvalue())
        self.assertEqual(self.client.ask('tools/call', {'name': 'hover'})['result']['isError'], True)

    def test_an_unexpected_failure_is_an_answer_also_when_nobody_reads_our_stderr(self) -> None:
        self.client.initialize()
        closed = unittest.mock.Mock(**{'write.side_effect': BrokenPipeError})
        for stderr in (closed, None):
            with (
                self.subTest(stderr=stderr),
                unittest.mock.patch.object(sys, 'stderr', stderr),
                unittest.mock.patch.object(self.tools, 'call', side_effect=KeyError('range')),
            ):
                answer = self.client.ask('tools/call', {'name': 'hover', 'arguments': {'symbol': 'x'}})
                self.assertEqual(answer['error']['code'], -32603)
        self.assertEqual(self.client.ask('tools/call', {'name': 'hover'})['result']['isError'], True)

    def test_a_cancellation_with_a_value_that_is_no_id_ends_no_call(self) -> None:
        server = Server(self.tools, io.BytesIO(), io.BytesIO())
        server.running = {'id': 1, 'method': 'tools/call', 'params': {}}
        server.calls.append((server.running, 0))
        for value in (True, 1.0, None, [1]):
            server.cancel(value)
        self.assertEqual((self.tools.ty.cancelled.is_set(), len(server.calls)), (False, 1))

    def test_a_malformed_message_gets_an_error_and_the_next_one_an_answer(self) -> None:
        self.client.initialize()
        for line, code, request_id in (
            ('{oops', -32700, None),
            ('[' * 100000, -32700, None),
            ('5', -32600, None),
            ('[]', -32600, None),
            ('{"id": 1}', -32600, None),
            ('{"id": null, "method": "ping"}', -32600, None),
            ('{"id": [1], "method": "ping"}', -32600, None),
            ('{"id": true, "method": "ping"}', -32600, None),
            ('{"id": 7, "method": "tools/list", "params": [1]}', -32602, 7),
            ('{"id": 7, "method": "tools/list", "params": {"_meta": [1]}}', -32602, 7),
            ('{"id": 7, "method": "tools/call", "params": {"name": []}}', -32602, 7),
        ):
            with self.subTest(line=line[:60]):
                self.client.raw(line.encode())
                answer = self.client.answer()
                self.assertEqual((answer['error']['code'], answer['id']), (code, request_id))
                self.assertEqual(self.client.ask('ping')['result'], {})

    def test_a_notification_gets_no_answer(self) -> None:
        for method, params in (
            ('notifications/initialized', None),
            ('notifications/cancelled', {'requestId': 9}),
            ('notifications/cancelled', None),
            ('notifications/cancelled', [2]),
        ):
            self.client.send(method, params)
        self.assertEqual(self.client.ask('ping')['result'], {})

    def test_wrong_calls(self) -> None:
        self.client.initialize()
        self.assertEqual(self.client.ask('tools/call', {'name': 'edit', 'arguments': {}})['error']['code'], -32602)
        for arguments, message in (
            (None, 'symbol is missing'),
            ({}, 'symbol is missing'),
            ([], 'arguments must be an object'),
            ({'symbol': 1}, 'symbol must be a string'),
            ({'symbol': 'x', 'line': '3'}, 'line must be a whole number from 1'),
            ({'symbol': 'x', 'line': True}, 'line must be a whole number from 1'),
            ({'symbol': 'x', 'row': 3}, 'there is no argument row'),
        ):
            with self.subTest(arguments=arguments):
                result = self.client.ask('tools/call', {'name': 'hover', 'arguments': arguments})['result']
                self.assertEqual((result['isError'], result['content'][0]['text']), (True, message))
        self.assertIsNone(self.tools.ty.server)

    def test_messages_during_a_call(self) -> None:
        """The first call runs until it is cancelled. A ping is answered then, and no cancelled call is."""
        self.client.initialize()
        began, made = threading.Event(), []

        def call(name: str, arguments: dict[str, str | int], received: float) -> str:
            made.append(arguments['symbol'])
            began.set()
            if arguments['symbol'] == 'slow':
                self.assertTrue(self.tools.ty.cancelled.wait(20))
                raise Cancelled
            return 'done'

        with unittest.mock.patch.object(self.tools, 'call', side_effect=call):
            for request_id, symbol in ((2, 'slow'), (3, 'dropped'), (4, 'last')):
                self.client.send('tools/call', {'name': 'hover', 'arguments': {'symbol': symbol}}, id=request_id)
            self.assertTrue(began.wait(20))
            self.assertEqual(self.client.ask('ping')['id'], 1)
            for request_id in (3, 2):
                self.client.send('notifications/cancelled', {'requestId': request_id})
            answer = self.client.answer()
        self.assertEqual((answer['id'], answer['result']['content'][0]['text']), (4, 'done'))
        self.assertEqual(made, ['slow', 'last'])
