"""Regression scenarios for route loss. No requests reach a real router."""
import copy
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from services import keenetic

from services.keenetic import (KeeneticClient, KeeneticError, KeeneticWriteUncertainError,
                              IpRoute, DnsRoute, DomainGroup, _ip_key, _route_signature)


class Clock:
    def __init__(self): self.now = 0.0
    def monotonic(self): return self.now
    def sleep(self, delay): self.now += delay


class VirtualTimeTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.timer_patch = patch.object(keenetic, 'time', self.clock)
        self.timer_patch.start()
        self.addCleanup(self.timer_patch.stop)


class Router(KeeneticClient):
    """RCI executes the remainder of a batch even after a rejected command."""
    def __init__(self, ip=(), dns=()):
        super().__init__('router.invalid', 'test', '')
        self.ip = copy.deepcopy(list(ip))
        self.dns = copy.deepcopy(list(dns))
        self.lists = [DomainGroup('group', 'Sites', ['example.org'])]
        self.available = ['old', 'new', 'other']
        self.writes = []
        self.counter = 10000
        self.reject_destinations = set()
        self.drop_destinations = set()
        self.reindex = False
        self.rewrite = False
        self.timeout_add = False
        self.fail_readback = False
        self.reject_dns_once = False
        self.ignore_dns_once = False
        self.before_write = None
        self.read_error = False

    def interfaces(self):
        return [{'id': i, 'description': i, 'up': i != 'new', 'tunnel': True} for i in self.available]

    def system_info(self):
        return {'model': 'Test', 'release': '5.0'}

    def groups(self):
        return copy.deepcopy(self.lists)

    def ip_routes(self):
        if self.read_error:
            self.read_error = False
            raise KeeneticError('Readback unavailable')
        return copy.deepcopy(self.ip)

    def dns_routes(self):
        return copy.deepcopy(self.dns)

    def write(self, commands, save=True):
        with self._lock:
            if self.before_write:
                self.before_write()
            self.writes.append((copy.deepcopy(commands), save))
            error = None
            added = False
            for command in commands:
                if 'object-group' in command:
                    group = command['object-group']['fqdn']
                    if group.get('no'):
                        self.lists = [g for g in self.lists if g.name != group['name']]
                    else:
                        name, values = next(iter(group.items()))
                        self.lists.append(DomainGroup(name, values['description'],
                                                      [v['address'] for v in values['include']]))
                    continue
                kind = 'ip' if 'ip' in command else 'dns-proxy'
                data = command[kind]['route']
                rows = self.ip if kind == 'ip' else self.dns
                if data.get('no'):
                    if 'index' in data:
                        rows[:] = [r for r in rows if r.index != data['index']]
                    elif kind == 'ip':
                        key = _ip_key(self.parse_ip(data))
                        rows[:] = [r for r in rows if _ip_key(r) != key]
                    else:
                        rows[:] = [r for r in rows if (r.group, r.interface) != (data['group'], data['interface'])]
                    continue
                added = True
                if kind == 'ip':
                    route = self.parse_ip(data)
                    if route.destination in self.reject_destinations or route.interface not in self.available:
                        error = KeeneticError('Rejected route')
                        continue  # RCI does NOT roll back or stop the batch.
                    if route.destination in self.drop_destinations:
                        continue
                    old = next((r for r in rows if _ip_key(r) == _ip_key(route)), None)
                    if old is None and self.rewrite:
                        old = next((r for r in rows if r.destination == route.destination), None)
                else:
                    route = DnsRoute('', data['group'], data.get('interface', ''),
                                     data.get('auto', False), data.get('reject', False), not data.get('disable', False))
                    if self.reject_dns_once:
                        self.reject_dns_once = False
                        error = KeeneticError('Rejected DNS options')
                        continue
                    if self.ignore_dns_once:
                        self.ignore_dns_once = False
                        route.reject = not route.reject
                    old = next((r for r in rows if (r.group, r.interface) == (route.group, route.interface)), None)
                if old is not None:
                    route.index = old.index
                    rows.remove(old)
                else:
                    self.counter += 1
                    route.index = str(self.counter)
                rows.append(route)
                if self.reindex:
                    for r in rows:
                        self.counter += 1
                        r.index = str(self.counter)
            if added and self.fail_readback:
                self.read_error = True
            if added and self.timeout_add:
                raise KeeneticWriteUncertainError('Write timed out')
            if error:
                raise error
            return {}

    @staticmethod
    def parse_ip(data):
        import ipaddress
        destination = '0.0.0.0/0' if data.get('default') else data.get('host', '') + '/32' if data.get('host') else str(
            ipaddress.ip_network(f"{data['network']}/{data['mask']}", strict=False))
        return IpRoute('', destination, data.get('interface', ''), data.get('gateway', ''),
                       data.get('auto', False), data.get('reject', False), not data.get('disable', False),
                       data.get('comment', ''), data.get('metric'))


def ip(index='1', destination='8.8.8.8/32', interface='old', **kwargs):
    options = {'auto': True, 'comment': 'Selected'}
    options.update(kwargs)
    return IpRoute(index, destination, interface, **options)


def signatures(routes):
    return {_route_signature(r) for r in routes}


class MoveTests(VirtualTimeTests):
    def test_only_checked_noncontiguous_routes_move(self):
        router = Router([ip(), ip('2', '1.1.1.0/24'), ip('3', '9.9.9.9/32')])
        untouched = _route_signature(router.ip[1])
        selected = [router.ip[0].to_dict(), router.ip[2].to_dict()]
        self.assertEqual(router.move_ip_routes(['1', '3'], 'new', selected), 2)
        self.assertEqual(len(router.ip), 3)
        self.assertIn(untouched, signatures(router.ip))
        self.assertEqual({r.destination for r in router.ip if r.interface == 'new'}, {'8.8.8.8/32', '9.9.9.9/32'})
        self.assertFalse(any('index' in c['ip']['route'] for c in router.writes[-1][0]))
        self.assertFalse(any(c['ip']['route'].get('no') for c in router.writes[0][0]))

    def test_large_group_preserves_every_address(self):
        routes = [ip(str(i), f'11.{i // 256}.{i % 256}.0/24') for i in range(1400)]
        router = Router(routes)
        self.assertEqual(router.move_ip_routes([r.index for r in routes], 'new'), 1400)
        self.assertEqual({r.destination for r in routes}, {r.destination for r in router.ip})
        self.assertTrue(all(r.interface == 'new' for r in router.ip))

    def test_deleted_source_tunnel_can_be_replaced(self):
        router = Router([ip()]); router.available.remove('old')
        router.move_ip_routes(['1'], 'new')
        self.assertEqual([(r.destination, r.interface) for r in router.ip], [('8.8.8.8/32', 'new')])

    def test_deleted_target_blocks_before_any_write(self):
        router = Router([ip()]); router.available.remove('new')
        with self.assertRaisesRegex(KeeneticError, 'подключение'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(router.writes, [])

    def test_disconnected_target_is_valid_and_flags_survive(self):
        route = ip(reject=True, enabled=False, gateway='192.0.2.1', metric=7)
        router = Router([route]); router.move_ip_routes(['1'], 'new')
        result = router.ip[0]
        self.assertEqual((result.auto, result.reject, result.enabled, result.comment, result.gateway, result.metric),
                         (True, True, False, 'Selected', '', 7))

    def test_same_target_is_noop(self):
        router = Router([ip(interface='new')])
        self.assertEqual(router.move_ip_routes(['1'], 'new'), 0)
        self.assertEqual(router.writes, [])

    def test_existing_identical_target_is_kept(self):
        router = Router([ip(), ip('2', interface='new')]); router.move_ip_routes(['1'], 'new')
        self.assertEqual([r.index for r in router.ip], ['2'])
        self.assertTrue(all(c['ip']['route'].get('no') for c in router.writes[0][0]))

    def test_conflicting_target_does_not_erase_group(self):
        router = Router([ip(), ip('2', interface='new', reject=True)])
        before = signatures(router.ip)
        with self.assertRaisesRegex(KeeneticError, 'другим'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(signatures(router.ip), before)
        self.assertFalse(router.writes)

    def test_rejected_addition_cannot_delete_any_source(self):
        router = Router([ip(), ip('2', '1.1.1.1/32')])
        router.reject_destinations.add('1.1.1.1/32')
        before = signatures(router.ip)
        with self.assertRaises(KeeneticError):
            router.move_ip_routes(['1', '2'], 'new')
        self.assertTrue(before <= signatures(router.ip))
        self.assertFalse(any(c['ip']['route'].get('no') for batch, _ in router.writes for c in batch))

    def test_silent_ignored_addition_blocks_deletion(self):
        router = Router([ip()]); router.drop_destinations.add('8.8.8.8/32')
        with self.assertRaisesRegex(KeeneticError, 'не подтвердил'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(router.ip[0].interface, 'old')
        self.assertEqual(len(router.writes), 1)

    def test_timeout_never_replays_or_deletes(self):
        router = Router([ip()]); router.timeout_add = True
        with self.assertRaises(KeeneticWriteUncertainError):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(len(router.writes), 1)
        self.assertTrue(any(r.interface == 'old' for r in router.ip))

    def test_failed_readback_blocks_deletion(self):
        router = Router([ip()]); router.fail_readback = True
        with self.assertRaises(KeeneticError):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(len(router.writes), 1)
        self.assertTrue(any(r.interface == 'old' for r in router.ip))

    def test_router_reusing_index_does_not_delete_replacement(self):
        router = Router([ip()]); router.rewrite = True
        router.move_ip_routes(['1'], 'new')
        self.assertEqual([(r.index, r.interface) for r in router.ip], [('1', 'new')])
        self.assertEqual(router.writes[-1][0], [])

    def test_router_reindexing_does_not_affect_deletion(self):
        router = Router([ip(), ip('2', '1.1.1.1/32')]); router.reindex = True
        router.move_ip_routes(['1', '2'], 'new')
        self.assertEqual(len(router.ip), 2)
        self.assertTrue(all(r.interface == 'new' for r in router.ip))

    def test_stale_selection_is_rejected_before_writing(self):
        for changed in ('missing', 'interface', 'comment', 'enabled'):
            with self.subTest(changed=changed):
                router = Router([ip()]); snapshot = router.ip[0].to_dict()
                if changed == 'missing': router.ip.clear()
                else: setattr(router.ip[0], changed, {'interface': 'other', 'comment': 'Changed', 'enabled': False}[changed])
                with self.assertRaisesRegex(KeeneticError, 'изменил'):
                    router.move_ip_routes(['1'], 'new', [snapshot])
                self.assertEqual(router.writes, [])

    def test_unselected_coincident_route_blocks_broad_deletion(self):
        router = Router([ip(), ip('2', comment='Another group')])
        with self.assertRaisesRegex(KeeneticError, 'других группах'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(len(router.ip), 2)
        self.assertEqual(router.writes, [])

    def test_source_changed_after_add_is_not_deleted(self):
        router = Router([ip()]); original_reader = router.ip_routes
        def read():
            if router.writes:
                next(r for r in router.ip if r.interface == 'old').comment = 'Changed on router'
            return original_reader()
        router.ip_routes = read
        with self.assertRaisesRegex(KeeneticError, 'изменились во время'):
            router.move_ip_routes(['1'], 'new')
        self.assertTrue(any(r.interface == 'old' for r in router.ip))
        self.assertEqual(len(router.writes), 1)

    def test_target_removed_after_add_stops_source_deletion(self):
        router = Router([ip()]); original_reader = router.ip_routes
        def read():
            if router.writes and 'new' in router.available:
                router.available.remove('new')
            return original_reader()
        router.ip_routes = read
        with self.assertRaisesRegex(KeeneticError, 'подключение'):
            router.move_ip_routes(['1'], 'new')
        self.assertTrue(any(r.interface == 'old' for r in router.ip))
        self.assertEqual(len(router.writes), 1)

    def test_concurrent_move_cannot_use_intermediate_table(self):
        router = Router([ip()]); entered = threading.Event(); release = threading.Event(); errors = []
        def block():
            if not entered.is_set():
                entered.set(); release.wait(3)
        router.before_write = block
        def move(target):
            try: router.move_ip_routes(['1'], target)
            except KeeneticError as e: errors.append(e)
        one = threading.Thread(target=move, args=('new',)); one.start()
        self.assertTrue(entered.wait(3))
        two = threading.Thread(target=move, args=('other',)); two.start()
        self.assertTrue(two.is_alive())
        release.set(); one.join(3); two.join(3)
        self.assertFalse(one.is_alive() or two.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertEqual([r.interface for r in router.ip], ['new'])


class DnsTests(VirtualTimeTests):
    def route(self, **kwargs):
        return DnsRoute('dns1', 'group', 'old', **kwargs)

    def test_move_preserves_exclusive_auto_and_disabled(self):
        router = Router(dns=[self.route(auto=True, reject=True, enabled=False)])
        router.reindex = True
        router.move_dns_routes(['dns1'], 'new')
        self.assertEqual(len(router.dns), 1)
        self.assertEqual((router.dns[0].interface, router.dns[0].auto, router.dns[0].reject, router.dns[0].enabled),
                         ('new', True, True, False))

    def test_rejected_move_keeps_original(self):
        router = Router(dns=[self.route()]); router.reject_dns_once = True
        before = signatures(router.dns)
        with self.assertRaises(KeeneticError): router.move_dns_routes(['dns1'], 'new')
        self.assertEqual(signatures(router.dns), before)

    def test_unselected_duplicate_rule_blocks_before_write(self):
        router = Router(dns=[self.route(), DnsRoute('dns2', 'group', 'old', reject=True)])
        with self.assertRaisesRegex(KeeneticError, 'совпадающие'):
            router.move_dns_routes(['dns1'], 'new')
        self.assertEqual(len(router.dns), 2)
        self.assertEqual(router.writes, [])

    def test_options_are_applied_and_read_back(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                router = Router(dns=[self.route(enabled=enabled)])
                actual = router.update_dns_route('dns1', auto=True, reject=True)
                self.assertEqual((actual.auto, actual.reject, actual.enabled), (True, True, enabled))
                self.assertNotEqual(actual.index, 'dns1')
                self.assertTrue(router.writes[-1][1])

    def test_rejected_options_restore_original_flags(self):
        router = Router(dns=[self.route(auto=False, reject=False, enabled=False)])
        before = signatures(router.dns); router.reject_dns_once = True
        with self.assertRaisesRegex(KeeneticError, 'Исходное'):
            router.update_dns_route('dns1', auto=True, reject=True)
        self.assertEqual(signatures(router.dns), before)

    def test_ignored_flags_are_not_reported_as_success(self):
        router = Router(dns=[self.route()]); before = signatures(router.dns)
        router.ignore_dns_once = True
        with self.assertRaisesRegex(KeeneticError, 'не подтвердил'):
            router.update_dns_route('dns1', auto=True, reject=True)
        self.assertEqual(signatures(router.dns), before)

    def test_options_do_not_remove_unselected_duplicate(self):
        router = Router(dns=[self.route(), DnsRoute('dns2', 'group', 'old', reject=True)])
        with self.assertRaisesRegex(KeeneticError, 'совпадающие'):
            router.update_dns_route('dns1', auto=True, reject=True)
        self.assertEqual(len(router.dns), 2)
        self.assertEqual(router.writes, [])

    def test_stale_options_write_nothing(self):
        router = Router(dns=[self.route()]); expected = router.dns[0].to_dict(); router.dns[0].reject = True
        with self.assertRaises(KeeneticError): router.update_dns_route('dns1', True, True, expected)
        self.assertEqual(router.writes, [])

    def test_timeout_does_not_blindly_recreate_rule(self):
        router = Router(dns=[self.route()]); router.timeout_add = True
        with self.assertRaises(KeeneticWriteUncertainError): router.update_dns_route('dns1', True, True)
        self.assertEqual(len(router.writes), 1)


class LaggingRouter(Router):
    """The real router returns the previous configuration for several seconds."""
    def __init__(self, clock, ip=(), dns=(), lag=6):
        super().__init__(ip, dns)
        self.clock, self.lag = clock, lag
        self.visible_at = 0
        self.visible_ip, self.visible_dns = copy.deepcopy(self.ip), copy.deepcopy(self.dns)
        self.write_times = []
        self.freeze = False
        self.lose_targets_on_delete = False

    def write(self, commands, save=True):
        self.write_times.append(self.clock.monotonic())
        try:
            return super().write(commands, save)
        finally:
            if self.lose_targets_on_delete and any(c.get('ip', {}).get('route', {}).get('no') for c in commands):
                self.ip = [r for r in self.ip if r.interface != 'new']
            self.visible_at = self.clock.monotonic() + self.lag

    def refresh(self):
        if not self.freeze and self.clock.monotonic() >= self.visible_at:
            self.visible_ip, self.visible_dns = copy.deepcopy(self.ip), copy.deepcopy(self.dns)

    def ip_routes(self):
        self.refresh()
        return copy.deepcopy(self.visible_ip)

    def dns_routes(self):
        self.refresh()
        return copy.deepcopy(self.visible_dns)


class VisibilityTests(VirtualTimeTests):
    def test_ip_waits_for_addition_and_deletion_without_replaying_writes(self):
        router = LaggingRouter(self.clock, [ip()])
        self.assertEqual(router.move_ip_routes(['1'], 'new'), 1)
        self.assertEqual([r.interface for r in router.ip_routes()], ['new'])
        self.assertEqual(router.write_times, [0, 6])
        self.assertEqual(self.clock.now, 12)
        self.assertEqual(len(router.writes), 2)

    def test_dns_waits_for_addition_and_deletion(self):
        router = LaggingRouter(self.clock, dns=[DnsRoute('d', 'group', 'old', True, True, False)])
        self.assertEqual(router.move_dns_routes(['d'], 'new'), 1)
        self.assertEqual([(r.interface, r.reject, r.enabled) for r in router.dns_routes()], [('new', True, False)])
        self.assertEqual(router.write_times, [0, 6])
        self.assertEqual(self.clock.now, 12)

    def test_existing_target_still_waits_for_source_removal(self):
        router = LaggingRouter(self.clock, [ip(), ip('2', interface='new')])
        router.move_ip_routes(['1'], 'new')
        self.assertEqual([r.index for r in router.ip_routes()], ['2'])
        self.assertEqual(len(router.writes), 1)
        self.assertEqual(self.clock.now, 6)

    def test_exclusive_options_wait_for_actual_flags(self):
        router = LaggingRouter(self.clock, dns=[DnsRoute('d', 'group', 'old', False, False, False)])
        actual = router.update_dns_route('d', True, True)
        self.assertEqual((actual.auto, actual.reject, actual.enabled), (True, True, False))
        self.assertEqual(self.clock.now, 6)
        self.assertEqual(len(router.writes), 2)

    def test_ignored_exclusive_flag_still_fails_and_preserves_original(self):
        original = DnsRoute('d', 'group', 'old')
        router = LaggingRouter(self.clock, dns=[original]); router.ignore_dns_once = True
        with self.assertRaisesRegex(KeeneticError, 'не подтвердил'):
            router.update_dns_route('d', True, True)
        self.assertEqual(signatures(router.dns_routes()), signatures([original]))
        self.assertEqual(len(router.writes), 2)
        self.assertEqual(router.write_times, [0, keenetic.ROUTE_READBACK_TIMEOUT])
        self.assertGreaterEqual(self.clock.now, keenetic.ROUTE_READBACK_TIMEOUT + 6)

    def test_never_visible_target_times_out_without_source_deletion(self):
        router = LaggingRouter(self.clock, [ip()]); router.freeze = True
        with self.assertRaisesRegex(KeeneticError, 'Исходные маршруты не удалялись'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(len(router.writes), 1)
        self.assertTrue(any(r.interface == 'old' for r in router.ip))
        self.assertEqual(self.clock.now, keenetic.ROUTE_READBACK_TIMEOUT)

    def test_target_loss_after_delete_cannot_be_reported_as_success(self):
        router = LaggingRouter(self.clock, [ip()]); router.lose_targets_on_delete = True
        with self.assertRaisesRegex(KeeneticError, 'завершение переноса'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(len(router.writes), 2)

    def test_never_visible_deletion_times_out_without_replaying_delete(self):
        router = LaggingRouter(self.clock, [ip(), ip('2', interface='new')]); router.freeze = True
        with self.assertRaisesRegex(KeeneticError, 'завершение переноса'):
            router.move_ip_routes(['1'], 'new')
        self.assertEqual(len(router.writes), 1)
        self.assertEqual([r.interface for r in router.ip], ['new'])


class SingleDnsInterfaceTests(VirtualTimeTests):
    def test_group_replacement_removes_all_previous_interfaces(self):
        dns = [DnsRoute('a', 'group', 'old', True, True),
               DnsRoute('b', 'group', 'other', True, True),
               DnsRoute('keep', 'group', 'new', True, True),
               DnsRoute('untouched', 'another', 'old')]
        router = Router(dns=dns)
        router.move_dns_routes(['a', 'b', 'keep'], 'new', [r.to_dict() for r in dns[:3]], True)
        self.assertEqual([(r.index, r.interface) for r in router.dns if r.group == 'group'], [('keep', 'new')])
        self.assertEqual(router.dns[-1].index, 'untouched')
        self.assertEqual(len(router.writes), 1)

    def test_partial_group_selection_is_rejected_before_writing(self):
        router = Router(dns=[DnsRoute('a', 'group', 'old'), DnsRoute('b', 'group', 'other')])
        with self.assertRaisesRegex(KeeneticError, 'все его правила'):
            router.move_dns_routes(['a'], 'new', single_interface=True)
        self.assertEqual(router.writes, [])

    def test_unexpected_binding_during_move_stops_source_deletion(self):
        router = Router(dns=[DnsRoute('a', 'group', 'old')])
        router.before_write = lambda: router.dns.append(DnsRoute('foreign', 'group', 'other')) if not router.writes else None
        with self.assertRaisesRegex(KeeneticError, 'изменились во время'):
            router.move_dns_routes(['a'], 'new', single_interface=True)
        self.assertTrue(any(r.index == 'a' for r in router.dns))
        self.assertEqual(len(router.writes), 1)

    def test_new_binding_during_delete_is_not_reported_as_single_rule(self):
        router = Router(dns=[DnsRoute('a', 'group', 'old'), DnsRoute('target', 'group', 'new')])
        router.before_write = lambda: router.dns.append(DnsRoute('foreign', 'group', 'other')) if not router.writes else None
        with self.assertRaisesRegex(KeeneticError, 'завершение переноса'):
            router.move_dns_routes(['a', 'target'], 'new', single_interface=True)
        self.assertEqual(len(router.writes), 1)
        self.assertTrue(any(r.index == 'foreign' for r in router.dns))

    def test_duplicate_target_is_not_reported_as_single_rule(self):
        router = Router(dns=[DnsRoute('a', 'group', 'old'), DnsRoute('b', 'group', 'new'), DnsRoute('c', 'group', 'new')])
        with self.assertRaisesRegex(KeeneticError, 'несколько правил'):
            router.move_dns_routes(['a', 'b', 'c'], 'new', single_interface=True)
        self.assertEqual(router.writes, [])

    def test_old_duplicate_binding_is_deleted_once(self):
        router = Router(dns=[DnsRoute('a', 'group', 'old'), DnsRoute('b', 'group', 'old')])
        router.move_dns_routes(['a', 'b'], 'new', single_interface=True)
        self.assertEqual(len(router.dns), 1)
        self.assertEqual(len(router.writes[-1][0]), 1)

class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ['S4R_DATA_DIR'] = cls.dir.name
        import app
        cls.module = app
        cls.client = app.app.test_client()

    @classmethod
    def tearDownClass(cls):
        os.chdir(Path(__file__).resolve().parents[1]); cls.dir.cleanup()

    def setUp(self):
        self.data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.router = Router([ip()], [DnsRoute('dns1', 'group', 'old')])
        self.patches = [patch.object(self.module, 'router', return_value=self.router),
                        patch.object(self.module, 'DATA_DIR', self.data.name),
                        patch.object(self.module, 'remember_interface')]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        self.data.cleanup()

    def post(self, url, **data):
        return self.client.post(url, json=data)

    def test_rename_sends_no_entries(self):
        with patch.object(self.router, 'write') as write:
            res = self.client.put('/api/router/groups/group', json={'title': 'New'})
            self.assertEqual(res.status_code, 200)
            write.assert_called_once_with([{'object-group': {'fqdn': {'group': {'description': 'New'}}}}])

    def test_stale_dns_edit_and_competing_append(self):
        path = '/api/router/groups/group'
        res = self.client.put(path, json={'entries': [], 'expected_title': 'Sites', 'expected_entries': []})
        self.assertEqual(res.status_code, 400)
        groups = [DomainGroup('group', 'Sites', ['a.org']), DomainGroup('group', 'Sites', ['a.org', 'b.org'])]
        with patch.object(self.router, 'get_group', side_effect=groups):
            res = self.post(path + '/entries', entries='c.org')
        self.assertEqual(res.status_code, 502)
        self.assertFalse(self.router.writes)

    def test_delete_stale_selection_and_changed_cover(self):
        path = '/api/router/ip-routes/delete'
        row = self.router.ip[0].to_dict()
        self.router.ip[0].destination = '1.1.1.1/32'
        self.assertEqual(self.post(path, indices=['1'], expected_routes=[row]).status_code, 502)
        current = self.router.ip[0].to_dict()
        self.router.ip.append(ip('2', '1.1.1.0/24'))
        self.assertEqual(self.post(path, indices=['1'], expected_routes=[current],
                                   expected_table=[current]).status_code, 502)
        self.assertFalse(self.router.writes)
        self.assertEqual(self.post(path, indices=['1'], expected_routes=[current]).status_code, 200)

    def test_stale_indices_cannot_change_flags_name_or_dns_rule(self):
        ip_row = self.router.ip[0].to_dict()
        dns_row = self.router.dns[0].to_dict()
        self.router.ip[0].metric = 99
        self.router.dns[0].group = 'other'
        for path, data in [
            ('ip-routes/toggle', dict(indices=['1'], enabled=False, expected_routes=[ip_row])),
            ('ip-routes/comment', dict(indices=['1'], comment='New', expected_routes=[ip_row])),
            ('dns-routes/toggle', dict(index='dns1', enabled=True, expected_routes=[dns_row])),
            ('dns-routes/delete', dict(index='dns1', expected_routes=[dns_row])),
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.post('/api/router/' + path, **data).status_code, 502)
        self.assertFalse(self.router.writes)

    def test_import_needs_current_preview_and_backup(self):
        path = '/api/router/import'
        data = dict(mode='replace_all', groups=[], interface_map={'wg': 'new'},
                    data={'format': 1, 'groups': [], 'ip_routes': [
                        {'destination': '1.1.1.1/32', 'interface': 'wg', 'metric': None, 'gateway': ''}]})
        preview = self.post(path + '/preview', **data).get_json()
        self.assertEqual(self.post(path, **data).status_code, 400)
        self.router.ip[0].comment = 'new name'
        self.assertEqual(self.post(path, preview_id=preview['preview_id'], **data).status_code, 400)
        self.assertFalse(self.router.writes)
        data['preview_id'] = self.post(path + '/preview', **data).get_json()['preview_id']
        res = self.post(path, **data)
        self.assertEqual(res.status_code, 200, res.json)
        self.assertTrue(Path(res.json['backup']).exists())

    def test_backup_exists_before_first_move_command(self):
        import json
        observed = []
        def before():
            files = list(Path(self.data.name).glob('backups/*.json'))
            self.assertEqual(len(files), 1)
            data = json.loads(files[0].read_text('utf-8'))
            observed.append(data['ip_routes'][0]['interface'])
            self.assertEqual(data['ip_routes_snapshot'][0]['index'], '1')
        self.router.before_write = before
        result = self.post('/api/router/ip-routes/move', indices=['1'], interface='new',
                           expected_routes=[self.router.ip[0].to_dict()])
        self.assertEqual(result.status_code, 200)
        self.assertTrue(Path(result.get_json()['backup']).exists())
        self.assertEqual(observed, ['old', 'old'])

    def test_backup_failure_aborts_without_changes(self):
        with patch.object(self.module, 'backup_router_change', side_effect=OSError('Disk full')):
            result = self.post('/api/router/ip-routes/move', indices=['1'], interface='new')
        self.assertEqual(result.status_code, 500)
        self.assertEqual(self.router.writes, [])

    def test_unified_move_validates_ip_before_moving_dns(self):
        result = self.post('/api/router/move', groups=['group'], ip_indices=['missing'], interface='new')
        self.assertEqual(result.status_code, 502)
        self.assertEqual(self.router.writes, [])
        self.assertEqual(self.router.dns[0].interface, 'old')

    def test_unified_move_preserves_checked_dns_and_ip(self):
        result = self.post('/api/router/move', groups=['group'], ip_indices=['1'], interface='new',
                           expected_dns_routes=[self.router.dns[0].to_dict()],
                           expected_ip_routes=[self.router.ip[0].to_dict()])
        self.assertEqual(result.status_code, 200)
        self.assertEqual((result.get_json()['dns'], result.get_json()['ip']), (1, 1))
        self.assertEqual((self.router.dns[0].interface, self.router.ip[0].interface), ('new', 'new'))

    def test_unified_single_interface_replaces_whole_selected_group(self):
        self.router.dns = [DnsRoute('a', 'group', 'old'), DnsRoute('b', 'group', 'other'),
                           DnsRoute('keep', 'group', 'new'), DnsRoute('other-list', 'another', 'old')]
        before_ip = signatures(self.router.ip)
        snapshots = [r.to_dict() for r in self.router.dns if r.group == 'group']
        result = self.post('/api/router/move', groups=['group'], ip_indices=[], interface='new',
                           **{'from': 'old', 'single_dns_interface': True, 'expected_dns_routes': snapshots,
                              'expected_ip_routes': []})
        self.assertEqual(result.status_code, 200)
        self.assertEqual((result.get_json()['dns'], result.get_json()['dns_groups']), (2, 1))
        self.assertEqual([(r.index, r.interface) for r in self.router.dns if r.group == 'group'], [('keep', 'new')])
        self.assertTrue(any(r.index == 'other-list' for r in self.router.dns))
        self.assertEqual(signatures(self.router.ip), before_ip)

    def test_dns_options_backup_contains_original_flags(self):
        import json
        result = self.post('/api/router/dns-routes/update', index='dns1', auto=True, reject=True,
                           expected_route=self.router.dns[0].to_dict())
        self.assertEqual(result.status_code, 200)
        data = result.get_json()
        self.assertTrue(data['route']['reject'])
        backup = json.loads(Path(data['backup']).read_text('utf-8'))
        self.assertFalse(backup['groups'][0]['routes'][0]['reject'])

    def test_rejected_add_reports_error_with_sources_and_backup_intact(self):
        self.router.reject_destinations.add('8.8.8.8/32')
        result = self.post('/api/router/ip-routes/move', indices=['1'], interface='new')
        self.assertEqual(result.status_code, 502)
        self.assertEqual(self.router.ip[0].interface, 'old')
        self.assertEqual(len(list(Path(self.data.name).glob('backups/*.json'))), 1)


if __name__ == '__main__':
    unittest.main()
