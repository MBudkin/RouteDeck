"""Offline tests for merging DNS lists on the router."""
import unittest
from unittest.mock import patch

from services.keenetic import MAX_GROUP_ENTRIES, DnsRoute, DomainGroup, KeeneticClient, KeeneticError


class FakeRouter(KeeneticClient):

    def __init__(self, groups, routes):
        super().__init__('router.invalid', 'test', '')
        self._groups = {g.name: g for g in groups}
        self._routes = list(routes)
        self.added, self.deleted = [], []

    def groups(self):
        return list(self._groups.values())

    def dns_routes(self):
        return list(self._routes)

    def write(self, commands, save=True):
        for command in commands:
            if 'object-group' in command:
                data = command['object-group']['fqdn']
                if data.get('no'):
                    self.deleted.append(data['name'])
                    del self._groups[data['name']]
                else:
                    name, body = next(iter(data.items()))
                    group = self._groups[name]
                    group.description = body.get('description', group.description)
                    group.entries.extend(r['address'] for r in body.get('include', []))
            else:
                r = command['dns-proxy']['route']
                if r.get('no'):
                    self._routes = [old for old in self._routes
                                    if (old.group, old.interface) != (r['group'], r['interface'])]
                else:
                    self.added.append((r['group'], r['interface'], r['auto'], r['reject']))
                    if not getattr(self, 'ignore', False):
                        self._routes.append(DnsRoute('new', *self.added[-1], enabled=not r.get('disable')))


def route(index, group, interface, reject=False):
    return DnsRoute(index=index, group=group, interface=interface, auto=True, reject=reject, enabled=True)


class MergeTests(unittest.TestCase):
    def test_entries_union_rules_moved_sources_deleted(self):
        router = FakeRouter(
            [DomainGroup('domain-list0', 'AI', ['openai.com', 'claude.ai']),
             DomainGroup('domain-list1', 'Claude', ['claude.ai', 'anthropic.com']),
             DomainGroup('domain-list2', 'Chat', ['chatgpt.com'])],
            [route('1', 'domain-list0', 'Wireguard0'), route('2', 'domain-list1', 'Wireguard0'),
             route('3', 'domain-list2', 'Wireguard1', reject=True)])
        result = router.merge_groups('domain-list0', ['domain-list1', 'domain-list2', 'domain-list0'], 'Нейросети')
        self.assertEqual(result['group'].entries, ['openai.com', 'claude.ai', 'anthropic.com', 'chatgpt.com'])
        self.assertEqual(result['group'].description, 'Нейросети')
        self.assertEqual(router.added, [('domain-list0', 'Wireguard1', True, True)])
        self.assertEqual(router.deleted, ['domain-list1', 'domain-list2'])
        self.assertEqual(result['rules_moved'], 1)

    def test_disabled_rule_survives_merge(self):
        r = FakeRouter([DomainGroup('a', 'A'), DomainGroup('b', 'B')],
                       [DnsRoute('1', 'b', 'wg', True, True, False)])
        r.merge_groups('a', ['b'])
        self.assertEqual(r.dns_routes(), [DnsRoute('new', 'a', 'wg', True, True, False)])

    def test_conflicting_flags_do_not_change_lists(self):
        r = FakeRouter([DomainGroup('a', 'A'), DomainGroup('b', 'B', ['b.org'])],
                       [DnsRoute('1', 'a', 'wg'), DnsRoute('2', 'b', 'wg', reject=True)])
        with self.assertRaises(KeeneticError):
            r.merge_groups('a', ['b'])
        self.assertFalse(r.deleted or r.added or r.get_group('a').entries)

    @patch('services.keenetic.ROUTE_READBACK_TIMEOUT', 0)
    def test_source_kept_on_unconfirmed_write(self):
        r = FakeRouter([DomainGroup('a', 'A'), DomainGroup('b', 'B')],
                       [DnsRoute('1', 'b', 'wg')])
        r.ignore = True
        with self.assertRaises(KeeneticError):
            r.merge_groups('a', ['b'])
        self.assertFalse(r.deleted)

    def test_over_limit_changes_nothing(self):
        half = MAX_GROUP_ENTRIES // 2 + 1
        router = FakeRouter([DomainGroup('a', 'A', [f'a{i}.com' for i in range(half)]),
                             DomainGroup('b', 'B', [f'b{i}.com' for i in range(half)])], [])
        with self.assertRaisesRegex(ValueError, 'не больше'):
            router.merge_groups('a', ['b'])
        self.assertEqual((router.deleted, len(router.groups()[0].entries)), ([], half))

    def test_needs_two_existing_lists(self):
        router = FakeRouter([DomainGroup('a', 'A', [])], [])
        with self.assertRaisesRegex(ValueError, 'два списка'):
            router.merge_groups('a', ['a'])
        with self.assertRaisesRegex(ValueError, 'не найден'):
            router.merge_groups('a', ['missing'])


if __name__ == '__main__':
    unittest.main()
