"""
Transfer - экспорт и импорт конфигурации маршрутизации между роутерами Keenetic.

Формат файла (JSON):
    {
      "app": "RouteDeck", "format": 1, "exported_at": "...",
      "source": {"model": "...", "release": "..."},
      "interfaces": [{"id": "Wireguard0", "title": "JHRouter"}],
      "groups": [{"title": "Telegram", "entries": [...],
                  "routes": [{"interface": "Wireguard0", "auto": true, "reject": false, "enabled": true}]}],
      "ip_routes": [{"destination": "91.108.4.0/22", "interface": "Wireguard0",
                     "gateway": "", "metric": null, "auto": true, "reject": false, "enabled": true, "comment": ""}]
    }

Интерфейсы в файле указаны по id исходного роутера; при импорте их
сопоставляют с интерфейсами целевого (interface_map), потому что названия
VPN-подключений на разных роутерах отличаются.

IP-маршруты группируются по описанию (comment): описание - это «чьи это адреса».

Режимы импорта:
    merge    - обычный импорт: новые списки создаются, в списки с тем же названием
               дописываются недостающие записи, недостающие правила добавляются.
               IP-маршрут, который уже есть на роутере, пропускается, но его описание
               обновляется по файлу. Ничего не удаляется;
    replace_all - замена выбранных разделов целиком. Сначала добавляем и проверяем
                  новые записи, затем убираем устаревшие. Маршрут по умолчанию
                  и служебные сети не изменяются.
"""

from collections import Counter
import hashlib
import ipaddress
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from services.keenetic import (
    DnsRoute, DomainGroup, KeeneticError, _delete_dns_command, _delete_ip_command,
    _dns_command, _ip_key, _route_signature, _wait_route_state,
    IpRoute, KeeneticClient, MAX_GROUP_ENTRIES, ip_route_command, is_routable, normalize_entry,
)

FORMAT_VERSION = 1
MODES = ('merge', 'replace_all')


def export_config(client: KeeneticClient, include_dns: bool = True, include_ip: bool = True,
                  app_name: str = 'RouteDeck', *, snapshot: bool = False) -> Dict[str, Any]:
    system = client.system_info()
    interfaces = client.interfaces()
    titles = {i['id']: i['description'] or i['id'] for i in interfaces}
    used = set()

    groups = []
    if include_dns:
        routes = client.dns_routes()
        for g in client.groups():
            g_routes = [r for r in routes if r.group == g.name]
            used.update(r.interface for r in g_routes)
            groups.append({
                'name': g.name, 'title': g.title,
                'entries': g.entries,
                'routes': [{'interface': r.interface, 'auto': r.auto,
                            'reject': r.reject, 'enabled': r.enabled} for r in g_routes],
            })

    ip_routes = []
    raw_routes = client.ip_routes() if include_ip else []
    for r in raw_routes:
        if r.destination == '0.0.0.0/0':
            continue
        if r.interface:
            used.add(r.interface)
        ip_routes.append({k: v for k, v in r.to_dict().items() if k != 'index'})

    return {
        'app': app_name,
        'format': FORMAT_VERSION,
        'exported_at': datetime.now().isoformat(timespec='seconds'),
        'source': system,
        'interfaces': [{'id': i, 'title': titles.get(i, i)} for i in sorted(used)],
        'groups': groups,
        'ip_routes': ip_routes,
        **({'ip_routes_snapshot': [r.to_dict() for r in raw_routes]} if snapshot else {}),
    }


def validate(data: Any) -> Dict[str, Any]:
    if (not isinstance(data, dict) or data.get('format') != FORMAT_VERSION
            or not isinstance(data.get('groups'), list)):
        raise ValueError('Это не файл экспорта RouteDeck (или он из несовместимой версии)')

    def rows(items):
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError('Повреждён список записей в файле')
        return items

    def flags(r):
        if any(key in r and not isinstance(r[key], bool) for key in ('enabled', 'reject', 'auto')):
            raise ValueError('Некорректные параметры маршрута')
        if not isinstance(r.get('interface', ''), str):
            raise ValueError('Некорректное подключение')

    for group in rows(data['groups']):
        if (not isinstance(group.get('title'), str) or not group['title'].strip()
                or not isinstance(group.get('entries'), list)
                or not all(isinstance(v, str) for v in group['entries'])):
            raise ValueError('Некорректный DNS-список в файле')
        for r in rows(group.get('routes', [])):
            flags(r)
    for r in rows(data.get('ip_routes', [])):
        flags(r)
        if not isinstance(r.get('comment', ''), str):
            raise ValueError('Некорректное описание IP-маршрута')
    for item in rows(data.get('interfaces', [])):
        if not isinstance(item.get('id'), str) or not isinstance(item.get('title', ''), str):
            raise ValueError('Некорректное подключение в файле')
    return data


def _ip_from_file(row, destination, interface):
    gateway = row.get('gateway') or ''
    if gateway:
        if not isinstance(gateway, str):
            raise ValueError('Некорректный шлюз IP-маршрута')
        gateway = str(ipaddress.IPv4Address(gateway))
    metric = row.get('metric')
    if metric is not None:
        if isinstance(metric, bool) or not str(metric).isascii() or not str(metric).isdecimal():
            raise ValueError('Некорректная метрика IP-маршрута')
    return IpRoute('', destination, interface, gateway, row.get('auto', True),
                   row.get('reject', False), row.get('enabled', True),
                   row.get('comment', ''), metric)


def _group_key(g):
    return g.name, g.title, tuple(sorted(g.entries))


def _state(client, dns, ip):
    return (client.groups() if dns else [], client.dns_routes() if dns else [],
            client.ip_routes() if ip else [])


def _signature(state):
    groups, rules, routes = state
    return (Counter(map(_group_key, groups)), Counter(map(_route_signature, rules)),
            Counter(map(_route_signature, routes)))


def _replacement_plan(client, data, iface_map, group_titles, include_ip, ip_comments,
                      ip_destinations, summary):
    # Замена касается только целиком выбранных разделов. Пустой выбор не означает удаление.
    groups = data['groups']
    rows = data.get('ip_routes', [])
    dns = bool(groups) and group_titles != []
    ip = bool(rows) and include_ip
    if dns and any('routes' not in group for group in groups):
        raise ValueError('В файле нет сведений о правилах DNS. Для замены нужен полный экспорт.')
    if ip and any('metric' not in row or 'gateway' not in row for row in rows):
        raise ValueError('В старом экспорте нет полных параметров IP. Выберите «Дополнить», '
                         'снимок из резервной копии или новый экспорт.')
    if not (dns or ip):
        raise ValueError('Выберите хотя бы один непустой раздел для замены')
    if ((dns and group_titles is not None and Counter(group_titles) != Counter(g['title'] for g in groups))
            or (ip and ip_comments is not None and {c.strip().casefold() for c in ip_comments}
                != {r.get('comment', '').strip().casefold() for r in rows})
            or (ip and ip_destinations is not None)):
        raise ValueError('Для замены выберите раздел целиком. Для отдельных групп используйте дополнение.')

    old_groups, old_rules, old_ip = original = _state(client, dns, ip)
    add, remove = [], []
    wanted_groups, wanted_rules, wanted_ip = [], [], []
    staged_groups, staged_rules = list(old_groups), list(old_rules)
    used = {g.name for g in old_groups}
    if any(r.group not in used for r in old_rules):
        raise ValueError('На роутере есть правила без списка. Замена остановлена.')

    def mapped(r):
        dst = iface_map.get(r.get('interface'))
        if not dst:
            raise ValueError('Для замены укажите подключение для каждого правила')
        return dst

    def bindings(rules):
        return sorted((r.interface, r.enabled, r.auto, r.reject) for r in rules)

    for item in groups if dns else []:
        entries = item['entries']
        if (len(entries) > MAX_GROUP_ENTRIES or len(set(entries)) != len(entries)
                or any(not normalize_entry(v) or any(c.isspace() for c in v) for v in entries)):
            raise ValueError('Список содержит повторы, неверные записи или превышает лимит. Замена остановлена.')
        rules = [DnsRoute('', '', mapped(r), r.get('auto', True), r.get('reject', False),
                          r.get('enabled', True)) for r in item.get('routes', [])]
        if len(set(r.interface for r in rules)) != len(rules):
            raise ValueError('Несколько правил списка направлены на одно подключение')
        match = next((g for g in old_groups if g not in wanted_groups and g.title == item['title']
                      and sorted(g.entries) == sorted(entries)
                      and bindings([r for r in old_rules if r.group == g.name]) == bindings(rules)), None)
        if match:
            wanted_groups.append(match)
            wanted_rules.extend(r for r in old_rules if r.group == match.name)
            summary['entries_existing'] += len(entries)
            continue
        n = 0
        while f'domain-list{n}' in used:
            n += 1
        name = f'domain-list{n}'
        used.add(name)
        group = DomainGroup(name, item['title'], entries)
        wanted_groups.append(group)
        staged_groups.append(group)
        add.append({'object-group': {'fqdn': {name: {
            'description': group.title, 'include': [{'address': v} for v in entries]}}}})
        summary['lists_created'] += 1
        summary['entries_added'] += len(entries)
        for rule in rules:
            rule.group = name
            wanted_rules.append(rule)
            staged_rules.append(rule)
            add.append(_dns_command(rule))
            summary['rules_added'] += 1

    obsolete = {g.name for g in old_groups if g not in wanted_groups}
    for r in old_rules:
        if r.group in obsolete:
            remove.append(_delete_dns_command(r))
            summary['rules_removed'] += 1
    for name in sorted(obsolete):
        remove.append({'object-group': {'fqdn': {'name': name, 'no': True}}})
        summary['lists_removed'] += 1

    # Одинаковое назначение на двух туннелях — два самостоятельных маршрута.
    managed = [r for r in old_ip if r.destination != '0.0.0.0/0' and is_routable(r.destination)]
    existing = {_ip_key(r): r for r in managed}
    if len(existing) != len(managed):
        raise ValueError('Сначала разберите совпадающие IP-маршруты на роутере')
    wanted_ip.extend(r for r in old_ip if r not in managed)
    staged_ip = list(wanted_ip)
    targets = set()
    for row in rows if ip else []:
        net = ipaddress.IPv4Network(str(row.get('destination')))
        if net.prefixlen == 0:
            raise ValueError('Маршрут по умолчанию нельзя заменять')
        iface = mapped(row) if row.get('interface') else ''
        route = _ip_from_file(row, str(net), iface)
        if not iface and not route.gateway:
            raise ValueError('В файле есть маршрут без шлюза и подключения')
        if not is_routable(net):
            if not any(_route_signature(route) == _route_signature(r) for r in staged_ip):
                raise ValueError('Локальные маршруты различаются. Автоматическая замена остановлена.')
            continue
        key = _ip_key(route)
        if key in targets:
            raise ValueError('После сопоставления подключений совпадают IP-маршруты. Проверьте выбор.')
        targets.add(key)
        staged_ip.append(route)
        wanted_ip.append(route)
        if key not in existing:
            summary['ip_added'] += 1
        elif _route_signature(existing[key]) != _route_signature(route):
            summary['ip_updated'] += 1
        else:
            summary['ip_existing'] += 1
            continue
        add.append(ip_route_command(route))
    if ip and not targets:
        raise ValueError('В файле нет IP-маршрутов, которыми можно заменить текущие')
    for key, route in existing.items():
        if key not in targets:
            staged_ip.append(route)
            remove.append(_delete_ip_command(route))
            summary['ip_removed'] += 1
    if any(r.gateway for r in wanted_ip if _ip_key(r) in targets):
        summary['warnings'].append('Адреса шлюзов сохраняются из файла. Проверьте их для этого роутера.')
    summary['warnings'].append('Замена разделов целиком — ' + ', '.join(
        name for name, active in [('DNS-списки', dns), ('IP-маршруты', ip)] if active))
    return {'commands': add + remove, 'summary': summary, 'sections': (dns, ip),
            'add': add, 'remove': remove, 'before': _signature(original),
            'staged': _signature((staged_groups, staged_rules, staged_ip)),
            'final': _signature((wanted_groups, wanted_rules, wanted_ip))}


def preview_id(plan, router_id):
    # Учитываем и старые записи, даже если на экране не меняется число удалений.
    before = [sorted(map(repr, items.elements())) for items in plan.get('before', ())]
    raw = json.dumps([router_id, before, plan['commands'], plan['summary']], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def plan_import(client: KeeneticClient, data: Dict[str, Any], mode: str,
                interface_map: Dict[str, str], group_titles: Optional[List[str]] = None,
                include_ip: bool = True, ip_comments: Optional[List[str]] = None,
                ip_destinations: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Строит пакет команд RCI для импорта и сводку изменений.
    interface_map: {id интерфейса в файле: id на этом роутере или '' (не создавать правила)}.
    group_titles: какие списки из файла импортировать (None - все).
    """
    if isinstance(data, dict) and 'ip_routes_snapshot' in data:
        snapshot = data['ip_routes_snapshot']
        if not isinstance(snapshot, list) or not all(isinstance(row, dict) for row in snapshot):
            raise ValueError('Повреждён снимок IP-маршрутов')
        data = {**data, 'ip_routes': [row for row in snapshot if row.get('destination') != '0.0.0.0/0']}
    validate(data)
    if mode not in MODES:
        raise ValueError('Неизвестный режим импорта')

    valid_ifaces = {i['id'] for i in client.interfaces()}
    iface_map = {src: dst for src, dst in (interface_map or {}).items() if dst in valid_ifaces}

    summary = {'lists_created': 0, 'lists_updated': 0, 'lists_removed': 0,
               'entries_added': 0, 'rules_added': 0, 'rules_removed': 0,
               'ip_added': 0, 'ip_removed': 0, 'ip_updated': 0, 'ip_skipped_local': 0,
               'entries_existing': 0, 'ip_existing': 0, 'ip_other_interface': 0,
               'skipped_entries': 0, 'warnings': []}
    if mode == 'replace_all':
        return _replacement_plan(client, data, iface_map, group_titles, include_ip,
                                 ip_comments, ip_destinations, summary)

    current_groups, current_rules, current_ip = _state(client, True, include_ip)
    before = _signature((current_groups, current_rules, current_ip))
    body: List[Dict[str, Any]] = []
    used_names = {g.name for g in current_groups}
    by_title = {g.title.casefold(): g for g in current_groups}
    routes_by_group: Dict[str, list] = {}
    for r in current_rules:
        routes_by_group.setdefault(r.group, []).append(r)

    def new_name() -> str:
        n = 0
        while f'domain-list{n}' in used_names:
            n += 1
        used_names.add(f'domain-list{n}')
        return f'domain-list{n}'

    wanted = None if group_titles is None else {t.casefold() for t in group_titles}

    skipped_bindings = 0
    for item in data.get('groups', []):
        title = str(item.get('title') or '').strip()
        if not title or (wanted is not None and title.casefold() not in wanted):
            continue
        entries = []
        for raw in item.get('entries', []):
            e = normalize_entry(raw)
            if e and raw.lower().startswith('www.') and raw.lower()[4:] == e:
                e = 'www.' + e
            if e and e not in entries:
                entries.append(e)
            elif not e:
                summary['skipped_entries'] += 1

        routes = []
        for r in item.get('routes', []):
            dst = iface_map.get(r.get('interface'))
            if not dst:
                skipped_bindings += 1
            if dst:
                routes.append({'interface': dst, 'auto': bool(r.get('auto', True)),
                               'reject': bool(r.get('reject', False)),
                               'enabled': bool(r.get('enabled', True))})

        # Список с тем же названием и его продолжения «Название (2)», «Название (3)»...
        family = []
        while True:
            chunk_title = title if not family else f'{title} ({len(family) + 1})'
            group = by_title.get(chunk_title.casefold())
            if not group:
                break
            family.append(group)
        existing_entries = {e for g in family for e in g.entries}
        new_entries = [e for e in entries if e not in existing_entries]
        summary['entries_existing'] += len(entries) - len(new_entries)

        # Новые записи дописываются в существующие списки до лимита, остальное - в новые.
        targets = []
        for group in family:
            room = max(0, MAX_GROUP_ENTRIES - len(group.entries))
            added, new_entries = new_entries[:room], new_entries[room:]
            if added:
                body.append({'object-group': {'fqdn': {group.name: {
                    'include': [{'address': e} for e in added]}}}})
                summary['lists_updated'] += 1
                summary['entries_added'] += len(added)
            targets.append(group.name)
        created = 0
        while new_entries or not targets:
            chunk, new_entries = new_entries[:MAX_GROUP_ENTRIES], new_entries[MAX_GROUP_ENTRIES:]
            n = len(targets)
            name = new_name()
            body.append({'object-group': {'fqdn': {name: {
                'description': title if n == 0 else f'{title} ({n + 1})',
                'include': [{'address': e} for e in chunk]}}}})
            summary['lists_created'] += 1
            summary['entries_added'] += len(chunk)
            targets.append(name)
            created += 1
        if len(targets) > 1 and created:
            summary['warnings'].append(
                f'«{title}»: больше {MAX_GROUP_ENTRIES} записей — разбит на {len(targets)} списка')

        for name in targets:
            old_routes = routes_by_group.get(name, [])
            for r in routes:
                if any(o.interface == r['interface'] for o in old_routes):
                    continue
                cmd = {'group': name, 'interface': r['interface'], 'auto': r['auto'], 'reject': r['reject']}
                if not r['enabled']:
                    cmd['disable'] = True
                body.append({'dns-proxy': {'route': cmd}})
                summary['rules_added'] += 1

    if include_ip:
        # Отбор: группы (по описанию) и/или конкретные адреса.
        comments_filter = None if ip_comments is None else {c.strip().casefold() for c in ip_comments}
        dest_filter = None if ip_destinations is None else set(ip_destinations)
        imported = []
        for r in data.get('ip_routes', []):
            comment = str(r.get('comment') or '').strip()
            try:
                net = ipaddress.ip_network(str(r.get('destination')), strict=False)
            except ValueError:
                continue
            if net.version != 4 or net.prefixlen == 0:
                continue
            if not is_routable(net):
                summary['ip_skipped_local'] += 1
                continue
            if comments_filter is not None and comment.casefold() not in comments_filter:
                continue
            if dest_filter is not None and str(net) not in dest_filter:
                continue
            dst = iface_map.get(r.get('interface'))
            if dst or (not r.get('interface') and r.get('gateway')):
                imported.append((r, str(net), comment, dst or ''))
            else:
                skipped_bindings += 1

        # Отдельно учитываем уже настроенные адреса и варианты, пришедшие из файла.
        # На новом адресе возможны несколько путей с разными шлюзами и метриками.
        by_destination = {}
        for route in current_ip:
            by_destination.setdefault(route.destination, []).append(route)
        counts = Counter(dest for _, dest, _, _ in imported)
        planned = {}
        ambiguous = 0
        for row, dest, comment, dst in imported:
            route = _ip_from_file(row, dest, dst)
            key = _ip_key(route)
            if key in planned:
                if planned[key] != route:
                    raise ValueError('Параметры маршрутов совпадают не полностью. Проверьте подключения в файле.')
                continue
            planned[key] = route
            same = by_destination.get(dest)
            if not same:
                body.append(ip_route_command(route))
                summary['ip_added'] += 1
                continue

            # Не меняем путь уже настроенного адреса. Описание обновляем только
            # при точном соответствии либо при однозначном сопоставлении 1 к 1.
            summary['ip_existing'] += 1
            matches = [c for c in same if _ip_key(c) == key]
            if not any(c.interface == dst for c in same):
                summary['ip_other_interface'] += 1
            if len(matches) == 1:
                existing = matches[0]
            elif len(same) == counts[dest] == 1:
                existing = same[0]
            else:
                ambiguous += 1
                continue
            if comment and existing.comment != comment and existing.index:
                body.append(ip_route_command(existing, comment=comment))
                summary['ip_updated'] += 1

        if ambiguous:
            summary['warnings'].append(
                f'Уже есть другие пути к тому же адресу. Пропущено вариантов без точного совпадения: {ambiguous}')
        if summary['ip_other_interface']:
            summary['warnings'].append(
                f'{summary["ip_other_interface"]} IP уже направлены через другое подключение — оставлены как есть')
        if summary['ip_skipped_local']:
            summary['warnings'].append(
                f'{summary["ip_skipped_local"]} локальных адресов пропущено: '
                'маршрут к ним через туннель нарушил бы доступ к домашней сети')

    if skipped_bindings:
        summary['warnings'].append(f'Без выбранного подключения будет пропущено правил и маршрутов: {skipped_bindings}')
    return {'commands': body, 'summary': summary, 'before': before, 'include_ip': include_ip}


def apply_import(client: KeeneticClient, plan: Dict[str, Any]) -> None:
    if 'sections' not in plan:
        if plan['commands']:
            if _signature(_state(client, True, plan['include_ip'])) != plan['before']:
                raise KeeneticError('Конфигурация изменилась. Повторите предпросмотр.')
            client.write(plan['commands'])
        return

    def read():
        return _signature(_state(client, *plan['sections']))

    if read() != plan['before']:
        raise KeeneticError('Конфигурация изменилась. Повторите предпросмотр.')
    if plan['add']:
        client.write(plan['add'])
        _wait_route_state(read, lambda current: current == plan['staged'],
                          'Новые настройки не подтверждены. Команды удаления не отправлены.')
    if plan['remove']:
        if read() != plan['staged']:
            raise KeeneticError('Конфигурация изменилась во время импорта. Удаление остановлено.')
        client.write(plan['remove'])
        _wait_route_state(read, lambda current: current == plan['final'],
                          'Роутер не подтвердил результат замены. Проверьте настройки и резервную копию.')
