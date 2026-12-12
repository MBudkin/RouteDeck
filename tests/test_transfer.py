"""Offline tests for importing an exported configuration onto a router."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[i]) for i in (0, 1)]
from test_route_moves import Router, signatures

from services import transfer
from services.keenetic import MAX_GROUP_ENTRIES, DnsRoute, DomainGroup, IpRoute, KeeneticError


class FakeRouter:
    def __init__(self, groups=(), routes=(), ip_routes=()):
        self._groups, self._routes, self._ip = list(groups), list(routes), list(ip_routes)

    def interfaces(self):
        return [{'id': 'Wireguard0', 'description': 'VPN'}, {'id': 'Wireguard1', 'description': 'VPN 2'}]

    def groups(self):
        return [DomainGroup(g.name, g.description, list(g.entries)) for g in self._groups]

    def dns_routes(self):
        return list(self._routes)

    def ip_routes(self):
        return [IpRoute(**r.to_dict()) for r in self._ip]


def export(groups=(), ip_routes=()):
    return {'app': 'RouteDeck', 'format': 1, 'interfaces': [{'id': 'wg', 'title': 'VPN'}],
            'groups': list(groups), 'ip_routes': list(ip_routes)}


def ip(destination, comment='', interface='wg'):
    return {'destination': destination, 'interface': interface, 'auto': True,
            'reject': False, 'enabled': True, 'comment': comment, 'metric': None, 'gateway': ''}


class ImportTests(unittest.TestCase):
    def plan(self, router, data, mode='merge'):
        return transfer.plan_import(router, data, mode, {'wg': 'Wireguard0'})

    def test_existing_ip_is_skipped_but_description_updated(self):
        router = FakeRouter(ip_routes=[
            IpRoute('1', '1.1.1.0/24', 'Wireguard0', comment='Старое'),
            IpRoute('2', '2.2.2.2/32', 'Wireguard0', comment='Discord'),
            IpRoute('3', '3.3.3.3/32', 'Wireguard1'),
        ])
        plan = self.plan(router, export(ip_routes=[
            ip('1.1.1.0/24', 'Discord'), ip('2.2.2.2/32', 'Discord'),
            ip('3.3.3.3/32', 'Discord'), ip('4.4.4.4/32', 'Discord')]))
        s = plan['summary']
        self.assertEqual((s['ip_added'], s['ip_existing'], s['ip_updated'], s['ip_removed']), (1, 3, 2, 0))
        self.assertEqual(s['ip_other_interface'], 1)
        routes = [c['ip']['route'] for c in plan['commands']]
        self.assertFalse(any(r.get('no') for r in routes), 'обычный импорт ничего не удаляет')
        self.assertEqual(sum(1 for r in routes if r.get('comment') == 'Discord'), 3)

    def test_lists_are_extended_without_removing_entries(self):
        router = FakeRouter(groups=[DomainGroup('domain-list0', 'Telegram', ['a.com', 'b.com'])],
                            routes=[DnsRoute('r0', 'domain-list0', 'Wireguard0', auto=True)])
        plan = self.plan(router, export(groups=[
            {'title': 'Telegram', 'entries': ['b.com', 'c.com'],
             'routes': [{'interface': 'wg', 'auto': True, 'reject': False, 'enabled': True}]},
            {'title': 'Новый', 'entries': ['d.com'], 'routes': []}]))
        s = plan['summary']
        self.assertEqual((s['lists_updated'], s['lists_created'], s['entries_added'], s['entries_existing']), (1, 1, 2, 1))
        self.assertEqual(s['rules_added'], 0, 'правило через то же подключение уже есть')
        self.assertIn({'object-group': {'fqdn': {'domain-list0': {'include': [{'address': 'c.com'}]}}}}, plan['commands'])
        self.assertFalse(any('no' in str(c) for c in plan['commands']))

    def test_full_list_continues_in_next_list(self):
        full = [f'site{i}.com' for i in range(MAX_GROUP_ENTRIES)]
        router = FakeRouter(groups=[DomainGroup('domain-list0', 'Big', full)])
        plan = self.plan(router, export(groups=[{'title': 'Big', 'entries': full + ['extra.com'], 'routes': []}]))
        s = plan['summary']
        self.assertEqual((s['lists_created'], s['entries_added'], s['entries_existing']), (1, 1, MAX_GROUP_ENTRIES))
        created = plan['commands'][0]['object-group']['fqdn']['domain-list1']
        self.assertEqual(created['description'], 'Big (2)')

    def test_replace_all_preserves_default_and_stages_new_routes_first(self):
        router = FakeRouter(groups=[DomainGroup('domain-list0', 'Old', ['a.com'])],
                            routes=[DnsRoute('r0', 'domain-list0', 'Wireguard0')],
                            ip_routes=[IpRoute('1', '0.0.0.0/0', 'ISP'), IpRoute('2', '1.1.1.1/32', 'Wireguard0')])
        plan = self.plan(router, export(groups=[{'title': 'New', 'entries': ['b.com'], 'routes': []}],
                                        ip_routes=[ip('8.8.8.8/32')]), mode='replace_all')
        s = plan['summary']
        self.assertEqual((s['lists_removed'], s['rules_removed'], s['ip_removed'], s['ip_added']), (1, 1, 1, 1))

        self.assertTrue('object-group' in plan['commands'][0])
        self.assertFalse(any('no' in str(c) for c in plan['add']))

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            self.plan(FakeRouter(), export(), mode='replace')


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.routes = [IpRoute('1', '8.8.8.8/32', gateway='192.168.1.2'),
                       IpRoute('2', '1.1.1.1/32', 'old', metric=20, auto=True, reject=True),
                       IpRoute('3', '1.1.1.1/32', 'new', metric=50, enabled=False)]
        self.file = transfer.export_config(Router(self.routes), include_dns=False)
        self.router = Router([IpRoute('0', '0.0.0.0/0', 'other'), IpRoute('4', '9.9.9.9/32', 'other')])
        self.router.available.append('')
        self.mapping = {'old': 'old', 'new': 'new'}

    def plan(self, **kw):
        return transfer.plan_import(self.router, self.file, 'replace_all', self.mapping, **kw)

    def test_merge_restores_all_paths_for_new_addresses(self):
        plan = transfer.plan_import(self.router, self.file, 'merge', self.mapping)
        self.assertEqual(plan['summary']['ip_added'], 3)
        initial = self.router.ip_routes()
        transfer.apply_import(self.router, plan)
        self.assertEqual(signatures(self.router.ip), signatures(initial + self.routes))
        self.assertFalse(transfer.plan_import(self.router, self.file, 'merge', self.mapping)['commands'])

    def test_merge_matches_comments_by_gateway_and_metric(self):
        router = Router([IpRoute('1', '8.8.8.8/32', gateway='192.168.1.1', comment='Do not change'),
                         IpRoute('2', '8.8.8.8/32', gateway='192.168.1.2', comment='Before')])
        router.available.append('')
        self.file['ip_routes'] = [{**self.file['ip_routes'][0], 'comment': 'After'}]
        plan = transfer.plan_import(router, self.file, 'merge', self.mapping)
        transfer.apply_import(router, plan)
        self.assertEqual({r.gateway: r.comment for r in router.ip},
                         {'192.168.1.1': 'Do not change', '192.168.1.2': 'After'})

    def test_merge_rechecks_state_after_backup(self):
        plan = transfer.plan_import(self.router, self.file, 'merge', self.mapping)
        self.router.ip[1].comment = 'new name'
        with self.assertRaises(KeeneticError):
            transfer.apply_import(self.router, plan)
        self.assertFalse(self.router.writes)

    def test_missing_dns_metadata_cannot_clear_rules(self):
        self.file['groups'] = [{'title': 'Missing', 'entries': ['example.org']}]
        with self.assertRaisesRegex(ValueError, 'правилах DNS'):
            self.plan(include_ip=False)

    def test_gateway_two_interfaces_metrics_and_disabled_roundtrip(self):
        self.assertEqual(len(self.file['ip_routes']), 3)
        self.router.reindex = True
        default = self.router.ip[0]
        transfer.apply_import(self.router, self.plan())
        self.assertEqual(signatures(self.router.ip), signatures([default] + self.routes))
        self.assertEqual(len(self.router.writes), 2)
        self.assertFalse(self.plan()['commands'])

    def test_empty_or_partial_selection_never_clears(self):
        for args in [dict(include_ip=False), dict(ip_comments=['missing']), dict(ip_destinations=[])]:
            with self.assertRaises(ValueError):
                self.plan(**args)
        self.mapping.pop('new')
        with self.assertRaisesRegex(ValueError, 'подключение'):
            self.plan()
        self.assertFalse(self.router.writes)

    def test_old_export_requires_merge_or_full_snapshot(self):
        old = [{'destination': '1.1.1.1/32', 'interface': 'old', 'comment': 'Legacy'}]
        self.file['ip_routes'] = old
        with self.assertRaisesRegex(ValueError, 'старом экспорте'):
            self.plan()
        self.assertTrue(transfer.plan_import(self.router, self.file, 'merge', self.mapping)['commands'])
        self.file['ip_routes_snapshot'] = [r.to_dict() for r in self.routes + [self.router.ip[0]]]
        transfer.apply_import(self.router, self.plan())
        self.assertEqual(signatures(self.router.ip), signatures([self.router.ip[0]] + self.routes))

    def test_www_is_preserved_in_merge(self):
        data = export([{'title': 'Pages', 'entries': ['www.example.org']}])
        plan = transfer.plan_import(self.router, data, 'merge', {})
        self.assertIn('www.example.org', str(plan['commands']))

    def test_changes_after_preview_stop_before_write(self):
        plan = self.plan()
        self.router.ip[1].comment = 'edited elsewhere'
        self.assertNotEqual(transfer.preview_id(plan, 'a'), transfer.preview_id(self.plan(), 'a'))
        with self.assertRaises(KeeneticError):
            transfer.apply_import(self.router, plan)
        self.assertFalse(self.router.writes)

    @patch('services.keenetic.ROUTE_READBACK_TIMEOUT', 0)
    def test_partial_apply_no_deletes(self):
        for flag in ['drop_destinations', 'reject_destinations']:
            with self.subTest(flag=flag):
                setattr(self.router, flag, {'1.1.1.1/32'})
                with self.assertRaises(KeeneticError):
                    transfer.apply_import(self.router, self.plan())
                self.assertIn('9.9.9.9/32', [r.destination for r in self.router.ip])
                setattr(self.router, flag, set())

    def test_invalid_replacement_data_rejected(self):
        for prop, bad in [('destination', '1.1.1.1/55'), ('metric', -1), ('enabled', 'false'),
                          ('gateway', 'not-an-ip'), ('destination', '192.168.1.0/24')]:
            with self.subTest(prop=prop), patch.dict(self.file['ip_routes'][0], {prop: bad}):
                with self.assertRaises(ValueError):
                    self.plan()

    def test_ip_only_leaves_dns_and_default_untouched(self):
        self.router.dns = [DnsRoute('d', 'group', 'old')]
        plan = self.plan(group_titles=[])
        self.assertEqual(plan['summary']['lists_removed'], 0)
        self.assertTrue(all('ip' in c for c in plan['commands']))

    def test_combined_swap_waits_for_dns_and_ip_preserves_flags_and_is_idempotent(self):
        self.router.dns = [DnsRoute('d', 'group', 'old')]
        self.file['groups'] = [{'title': 'Work', 'entries': ['www.example.org', '1.1.1.0/24'],
                                'routes': [{'interface': 'new', 'enabled': False, 'reject': True}]}]
        transfer.apply_import(self.router, self.plan())
        self.assertEqual(self.router.groups()[0].entries, ['www.example.org', '1.1.1.0/24'])
        self.assertEqual(len(self.router.groups()), 1)
        self.assertEqual(len(self.router.dns), 1)
        self.assertFalse(self.router.dns[0].enabled)
        self.assertTrue(self.router.dns[0].reject)
        self.assertEqual(len(self.router.ip), 4)
        self.assertFalse(self.plan()['commands'])

    @patch('services.keenetic.ROUTE_READBACK_TIMEOUT', 0)
    def test_bad_dns_readback_blocks_both_cleanup_steps(self):
        self.router.dns = [DnsRoute('d', 'group', 'old')]
        self.file['groups'] = [{'title': 'Work', 'entries': ['www.example.org'],
                                'routes': [{'interface': 'new', 'enabled': False}]}]
        self.router.ignore_dns_once = True
        with self.assertRaises(KeeneticError):
            transfer.apply_import(self.router, self.plan())
        self.assertEqual(len(self.router.writes), 1)
        self.assertIn('group', [g.name for g in self.router.groups()])
        self.assertIn('9.9.9.9/32', [r.destination for r in self.router.ip])

    def test_dns_only_preserves_www_and_existing_ip(self):
        self.file['groups'] = [{'title': 'Work', 'entries': ['www.example.org'],
                                'routes': [{'interface': 'old', 'enabled': False}]}]
        plan = self.plan(include_ip=False)
        self.assertIn('www.example.org', str(plan['add']))
        self.assertTrue(plan['add'][1]['dns-proxy']['route']['disable'])
        self.assertEqual(plan['summary']['ip_removed'], 0)


if __name__ == '__main__':
    unittest.main()
