"""Несколько роутеров: хранение настроек, миграция старого формата и выбор роутера для запроса."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.settings import Settings


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, 'settings.json')

    def tearDown(self):
        self.dir.cleanup()

    def stored(self):
        with open(self.path, encoding='utf-8') as f:
            return json.load(f)

    def test_migrates_single_router_settings(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump({'router_host': '10.0.0.1', 'router_login': 'root', 'router_password': 'b64:c2VjcmV0',
                       'default_interface': 'Wireguard0'}, f)
        s = Settings(self.path)
        self.assertEqual(len(s.public()['routers']), 1)
        self.assertEqual(s.get('router_host'), '10.0.0.1')
        self.assertEqual(s.get('router_password'), 'secret')
        self.assertEqual(s.get('default_interface'), 'Wireguard0')
        self.assertTrue(s.public()['has_password'])

    def test_routers_are_independent_and_switchable(self):
        s = Settings(self.path)
        home = s.save_router(None, name='Дом', router_host='192.168.1.1', router_password='one')
        dacha = s.save_router(None, name='Дача', router_host='192.168.2.1', router_password='two')
        self.assertEqual(s.active_id, dacha)
        s.update(home, default_interface='Wireguard1')
        s.select(home)
        self.assertEqual((s.get('router_host'), s.get('router_password'), s.get('default_interface')),
                         ('192.168.1.1', 'one', 'Wireguard1'))
        self.assertEqual(s.router(dacha)['default_interface'], '')

        reloaded = Settings(self.path)
        self.assertEqual(reloaded.active_id, home)
        self.assertEqual([r['name'] for r in reloaded.public()['routers']], ['Дом', 'Дача'])
        self.assertEqual(reloaded.router(dacha)['router_password'], 'two')
        self.assertNotIn('two', json.dumps(self.stored()), 'пароль не хранится открытым текстом')
        # Старая версия программы читает ключи активного роутера из корня файла.
        self.assertEqual(self.stored()['router_host'], '192.168.1.1')

    def test_delete_active_router_selects_another(self):
        s = Settings(self.path)
        first = s.save_router(None, router_host='a')
        second = s.save_router(None, router_host='b')
        s.delete_router(second)
        self.assertEqual(s.active_id, first)
        s.delete_router(first)
        self.assertEqual((s.active_id, s.public()['routers'], s.public()['has_password']), ('', [], False))
        with self.assertRaises(ValueError):
            s.select('missing')

    def test_windows_protection_failure_rolls_back(self):
        s = Settings(self.path)
        rid = s.save_router(name='Original')
        original = self.stored()
        with patch('services.settings.sys.platform', 'win32'), patch('services.settings._dpapi', side_effect=OSError()):
            with self.assertRaisesRegex(ValueError, 'защитить пароль'):
                s.save_router(rid, name='Changed', router_password='example')
            with self.assertRaises(ValueError):
                s.save_router(name='New', router_password='example')
        self.assertEqual(self.stored(), original)
        self.assertEqual(s.active_id, rid)
        self.assertEqual(s.get('name'), 'Original')
        self.assertFalse(s.get('router_password'))
        self.assertEqual(len(s.public()['routers']), 1)

    def test_ipv4_resolution_skips_aaaa(self):
        from services.dns_resolver import DNSResolver
        with patch('services.dns_resolver.dns.resolver.Resolver') as resolver:
            for ipv6, expected in [(False, ['A']), (True, ['A', 'AAAA'])]:
                resolve = resolver.return_value.resolve
                resolve.reset_mock()
                DNSResolver(ipv6=ipv6)._resolve_with_server('example.org', '1.1.1.1')
                self.assertEqual([call.args[1] for call in resolve.call_args_list], expected)

    def test_public_settings_have_no_passwords(self):
        s = Settings(self.path)
        s.save_router(None, router_host='a', router_password='secret')
        self.assertNotIn('secret', json.dumps(s.public()))


class RouterApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ['S4R_DATA_DIR'] = cls.dir.name
        import app
        cls.app = app
        app.settings = Settings(os.path.join(cls.dir.name, 'routers-test.json'))
        cls.client = app.app.test_client()

    @classmethod
    def tearDownClass(cls):
        os.chdir(Path(__file__).resolve().parents[1])
        cls.dir.cleanup()

    def put(self, **data):
        return self.client.put('/api/router/settings', json=data).get_json()

    def test_add_select_and_pin_router_per_request(self):
        first = self.put(name='Дом', router_host='10.0.0.1', router_password='p1')
        second = self.put(new=True, name='Дача', router_host='10.0.0.2', router_password='p2')
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(second['settings']['active_router'], second['id'])

        res = self.client.post('/api/routers/select', json={'id': first['id']}).get_json()
        self.assertEqual(res['settings']['active_router'], first['id'])
        with self.app.app.test_request_context(headers={'X-Router': second['id']}):
            self.assertEqual(self.app.router().base_url, 'http://10.0.0.2')
        with self.app.app.test_request_context(headers={'X-Router': 'unknown'}):
            with self.assertRaises(ValueError):
                self.app.router()
        with self.app.app.test_request_context():
            self.assertEqual(self.app.router().base_url, 'http://10.0.0.1')
        with self.app.app.test_request_context():
            self.app.remember_interface('Wireguard3')
        self.assertEqual(self.app.settings.router(first['id'])['default_interface'], 'Wireguard3')
        self.assertEqual(self.app.settings.router(second['id'])['default_interface'], '')

        deleted = self.client.post('/api/routers/delete', json={'id': first['id']}).get_json()
        self.assertEqual([r['id'] for r in deleted['settings']['routers']], [second['id']])
        self.assertEqual(deleted['settings']['active_router'], second['id'])

    def test_deleted_profile_never_uses_another_router(self):
        from unittest.mock import Mock, patch
        a = self.put(new=True, name='A')
        b = self.put(new=True, name='B')
        self.client.post('/api/routers/delete', json={'id': a['id']})
        client = Mock()
        with patch.dict(self.app._router_clients, {b['id']: client}):
            res = self.client.post('/api/router/dns-routes/delete',
                                   headers={'X-Router': a['id']}, json={'index': '1'})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(client.mock_calls)

    def test_bat_files_follow_site_id_even_when_domain_matches(self):
        from services.bat_generator import BatGenerator
        from services.database import Database
        with tempfile.TemporaryDirectory() as folder:
            db = Database(os.path.join(folder, 'sites.db'))
            generator = BatGenerator(folder)
            with patch.object(self.app, 'db', db), patch.object(self.app, 'bat_generator', generator):
                ids = [db.add_site('example.org', 'https://example.org/' + path, {ip}, set())
                       for path, ip in [('a', '1.1.1.1'), ('b', '8.8.8.8')]]
                def generate(chosen, merge=False):
                    res = self.client.post('/api/generate', json={'site_ids': chosen, 'merge_all': merge})
                    self.assertEqual(res.status_code, 200, res.json)
                    return res.json['files']
                def read(name):
                    with self.client.get('/api/bat-files/' + name) as response:
                        self.assertEqual(response.status_code, 200)
                        return response.get_data(as_text=True)
                files = generate([])
                self.assertEqual(len(set(files)), 2)
                first, second = [generate([i])[0] for i in ids]
                self.assertCountEqual(files, [first, second])
                self.assertIn('1.1.1.1', read(first))
                self.assertNotIn('8.8.8.8', read(first))
                self.assertIn('8.8.8.8', read(second))
                self.assertNotIn('1.1.1.1', read(second))
                merged, = generate([], True)
                self.assertIn('1.1.1.1', read(merged))
                self.assertIn('8.8.8.8', read(merged))
                db.update_site_ips(ids[0], {'9.9.9.9'}, set())
                self.assertIn('9.9.9.9', read(generate(ids[:1])[0]))
                self.assertEqual(self.client.delete('/api/sites', json={'site_ids': ids[:1]}).status_code, 200)
                self.assertFalse((Path(folder) / first).exists())
                self.assertIn('8.8.8.8', read(second))

    def test_real_parser_and_shared_domain_rules(self):
        self.assertEqual(len(self.client.post('/api/parse-entries', json={
            'text': 'пример.рф 1.1.1.0/24 1.1.1.0/25'}).json['valid']), 3)
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('cloudapp.azure.com', html)
        self.assertIn('cdn.cloudflare.net', html)

    def test_dns_routes_toggle_many(self):
        calls = []

        class FakeClient:
            def set_dns_routes_enabled(self, indices, enabled, expected_routes=None):
                calls.append((list(indices), enabled))
                return len(indices)

        original = self.app.router
        self.app.router = lambda: FakeClient()
        try:
            res = self.client.post('/api/router/dns-routes/toggle', json={'indices': ['1', '2'], 'enabled': False}).get_json()
            single = self.client.post('/api/router/dns-routes/toggle', json={'index': '3', 'enabled': True}).get_json()
        finally:
            self.app.router = original
        self.assertEqual(calls, [(['1', '2'], False), (['3'], True)])
        self.assertEqual(res['message'], 'Выключено правил: 2')
        self.assertEqual(single['message'], 'Правило включено')


if __name__ == '__main__':
    unittest.main()
