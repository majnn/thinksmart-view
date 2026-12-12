"""Offline client contracts for a NetEase-only music service."""
import __future__
import ast
import json
import re
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from aiohttp import web

DEVICE = Path(__file__).resolve().parents[1]
CLIENT = DEVICE / 'xiaozhi-client/thinksmart_client'


class MusicClientContract(unittest.IsolatedAsyncioTestCase):
    def test_voice_favorite_accepts_netease_and_rejects_legacy_ids(self):
        path = CLIENT / 'bridge.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        chosen = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == '_call_music_fav_or_status')
        favorite = mock.Mock(return_value='{"ok":true}')
        status = mock.Mock(side_effect=[
            b'{"track":{"mid":"ncm:12345","title":"Synthetic"}}',
            b'{"track":{"mid":"LEGACYID0","title":"Synthetic"}}',
        ])
        scope = {'json': json, 're': re, '_call_qqmusic_api': favorite, '_open_local_bytes': status}
        exec(compile(ast.Module(body=[chosen], type_ignores=[]), str(path), 'exec'), scope)
        handler = scope['_call_music_fav_or_status']
        self.assertTrue(json.loads(handler('fav'))['ok'])
        favorite.assert_called_once_with('/api/music/fav', {'mid': 'ncm:12345', 'on': True})
        self.assertFalse(json.loads(handler('unfav'))['ok'])
        self.assertEqual(favorite.call_count, 1)

    async def test_settings_use_only_netease_login_without_returning_identity(self):
        path = CLIENT / 'settings_api.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        tree.body = [node for node in tree.body if not (
            isinstance(node, ast.ImportFrom) and node.level
        )]
        module = ModuleType('ts_settings_contract')
        module.__file__ = str(path)
        exec(compile(tree, str(path), 'exec', flags=__future__.annotations.compiler_flag), vars(module))
        for profile, expected in [({}, False), ({'userId': 7, 'nickname': 'SYNTHETIC NAME'}, True)]:
            with self.subTest(logged_in=expected):
                app = web.Application()
                session = mock.Mock()
                status = {'nas_supported': False, 'user_profile': {'userId': 99, 'isVip': True},
                          'netease_profile': profile}
                def get(url, **kwargs):
                    ctx = mock.MagicMock()
                    ctx.__aenter__.return_value = SimpleNamespace(
                        status=200, headers={}, json=mock.AsyncMock(return_value=status if '/status?' in url else {}),
                    )
                    return ctx
                session.get.side_effect = get
                app['_ts_get_http_session'] = lambda: session
                module.register(app, mock.Mock(), lambda *_: True)
                route = next(r for r in app.router.routes()
                             if r.resource.canonical == '/api/settings' and r.method == 'GET')
                result = await route.handler(SimpleNamespace(app=app, headers={}, query={'part': 'music'}))
                data = json.loads(result.body)['music']
                self.assertEqual(data['provider'], 'netease')
                self.assertEqual(data['logged_in'], expected)
                self.assertEqual(data['netease_logged_in'], expected)
                self.assertNotIn('vip', data)
                self.assertNotIn('SYNTHETIC NAME', result.body.decode())
