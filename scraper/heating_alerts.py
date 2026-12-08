"""Configurable heating alerts; rendering has no network or controller effects."""
import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from types import SimpleNamespace

from scraper.freshness_promql import freshness_state
from scraper.installation import ConfigurationError

FOLDER = 'smarthome-heating-alerts'
GROUP = 'heating'
DEFAULT_CONFIG = Path('private/heating-alerts.json')


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError('heating alerts: duplicate configuration field')
        result[key] = value
    return result


def _validate(config):
    def fields(obj, names, context):
        if not isinstance(obj, dict) or set(obj) != set(names):
            raise ConfigurationError(f'{context}: missing or unknown fields')
    def number(value, lower, upper, context, integer=False):
        if (type(value) not in ((int,) if integer else (int, float))
                or not lower <= value <= upper or not math.isfinite(value)):
            raise ConfigurationError(f'{context}: outside supported range or invalid type')
    optional = ('room',) if isinstance(config, dict) and 'room' in config else ()
    fields(config, ('version', 'blocked', 'progress', 'data', 'recovery_minutes', 'notification') + optional, 'heating alerts')
    if type(config['version']) is not int or config['version'] != 1:
        raise ConfigurationError('heating alerts.version: unsupported version')
    for key in ('blocked', 'progress', 'data') + optional:
        s = config[key]
        trend_key = 'min_fall_c' if key == 'room' else 'max_rise_c'
        names = ('mode', 'for_minutes') if key == 'data' else ('mode', 'for_minutes', 'trend_minutes', 'min_deficit_c', trend_key)
        fields(s, names, key)
        if s['mode'] not in ('notify', 'observe', 'disabled'):
            raise ConfigurationError(f'{key}.mode: use notify, observe or disabled')
        number(s['for_minutes'], 1, 360, f'{key}.for_minutes', True)
        if key != 'data':
            number(s['trend_minutes'], 30 if key == 'room' else 5, 360, f'{key}.trend_minutes', True)
            number(s['min_deficit_c'], .1, 30, f'{key}.min_deficit_c')
            number(s[trend_key], .1 if key == 'room' else 0, 10, f'{key}.{trend_key}')
    if config['progress']['trend_minutes'] < config['blocked']['trend_minutes']:
        raise ConfigurationError('progress.trend_minutes: must cover blocked.trend_minutes')
    number(config['recovery_minutes'], 1, 120, 'recovery_minutes', True)
    n = config['notification']
    fields(n, ('group_minutes', 'repeat_minutes'), 'notification')
    number(n['group_minutes'], 1, 1440, 'notification.group_minutes', True)
    number(n['repeat_minutes'], 15, 10080, 'notification.repeat_minutes', True)
    if n['repeat_minutes'] < n['group_minutes'] or n['repeat_minutes'] % n['group_minutes']:
        raise ConfigurationError('notification.repeat_minutes: must be a multiple of group_minutes')


def load_config(path=DEFAULT_CONFIG):
    try:
        config = json.loads(Path(path).read_text(), object_pairs_hook=_unique_pairs)
    except (OSError, ValueError) as exc:
        raise ConfigurationError('heating alerts: unable to read valid configuration') from exc
    _validate(config)
    return config


# Only these continuously reported fields are mandatory. Optional state omission
# must not become an OFF sample or a measurement-health failure.
SIGNALS = {
    'tank': ('anlage.warmwasser.isttemperatur', '_celsius'),
    'target': ('anlage.warmwasser.solltemperatur', '_celsius'),
    'hz': ('waermepumpe.prozessdaten.istdrehzahl_verdichter', '_hertz'),
    'power': ('waermepumpe.prozessdaten.inverter_aufnahmeleistung', '_kW'),
    'rest': ('status_waermepumpe.status_waermepumpe.reststillstandszeit', '_minutes'),
    'water': ('status_anlage.betriebsstatus.warmwasserbereitung', ''),
    'room': ('anlage.raumtemperatur.isttemperatur_1', '_celsius'),
    'room_target': ('anlage.raumtemperatur.solltemperatur_1', '_celsius'),
}


def _value(key, shift=0):
    name, unit = SIGNALS[key]
    name = 'heatpump.' + name
    source = SimpleNamespace(name=name, prom_name=name.replace('.', '_') + unit,
                             endpoint=name.split('.')[1], collector='isg', kind='diagnostic')
    values, checks = freshness_state(source, shift=shift)
    raw = source.prom_name + (f' offset {shift}s' if shift else '')
    checks.append(f'(time() - {shift} - sum(timestamp({raw})) < 180)')
    if key in ('hz', 'power', 'rest'):
        checks.append(f'({values["value"]} >= 0)')
    return '(' + values['value'] + ' and on() ' + ' and on() '.join(checks) + ')'


def _history(key, minutes):
    return f'({_value(key)})[{minutes}m:1m]'


def _complete(key, minutes):
    return f'(count_over_time({_history(key, minutes)}) == on() count_over_time((vector(1))[{minutes}m:1m]))'


def _trend(settings, temperature='tank', target='target'):
    minutes = settings['trend_minutes']
    # Endpoint difference, never extrapolate gauge deltas across missing input.
    gain = f'({_value(temperature)} - {_value(temperature, minutes * 60)})'
    checks = [_complete(temperature, minutes), _complete(target, minutes),
              f'(changes({_history(target, minutes)}) == 0)',
              f'({_value(target)} == {_value(target, minutes * 60)})']
    return '(' + gain + ' and on() ' + ' and on() '.join(checks) + ')'


def _blocked(settings):
    base = (f'(({_value("target")} - {_value("tank")}) >= bool {settings["min_deficit_c"]}) * '
            f'({_value("hz")} == bool 0) * ({_value("power")} == bool 0) * '
            f'({_value("rest")} == bool 0)')
    candidate = f'({base}) * ({_trend(settings)} <= bool {settings["max_rise_c"]})'
    # Unknown optional demand is not OFF. Return a known zero only where an
    # independent valid measurement disproves the particular interruption.
    return (f'(({candidate}) * ({_value("water")} == 1)) '
            f'or (({candidate}) == 0) or (({base}) == 0)')


def _progress(settings, recent):
    minutes = settings['trend_minutes']
    deficit = f'(({_value("target")} - {_value("tank")}) >= bool {settings["min_deficit_c"]})'
    short = f'({_trend(recent)} <= bool {recent["max_rise_c"]})'
    long = f'({_trend(settings)} <= bool {settings["max_rise_c"]})'
    demand = f'(min_over_time({_history("water", minutes)}) == bool 1) and on() {_complete("water", minutes)}'
    # Recent renewed warming is sufficient to stop this symptom even when the
    # long lookback still contains a shower or a historical collection gap.
    return (f'(({deficit}) * ({short}) * ({long}) * ({demand})) '
            f'or (({deficit}) == 0) or (({short}) == 0) or (({long}) == 0)')


def _room(settings):
    minutes = settings['trend_minutes']
    below = f'(({_value("room_target")} - {_value("room")}) >= bool {settings["min_deficit_c"]})'
    # Both ends of the full cold window count. The trend independently requires
    # complete room/target observations and an unchanged, measured target.
    cold = f'(min_over_time(({below})[{minutes + 1}m:1m]) == bool 1)'
    cooling = f'({_trend(settings, "room", "room_target")} <= bool {-settings["min_fall_c"]})'
    recent = _trend({'trend_minutes': 30}, 'room', 'room_target')
    # Renewed measured warming can end this symptom without waiting for older
    # cooling to leave the long window. Missing data cannot provide this zero.
    return (f'(({below}) * ({cold}) * ({cooling}) * (({recent}) <= bool 0)) '
            f'or (({below}) == 0) or ((({recent}) > 0) * 0)')


def _status_page_live():
    labels = '{collector="isg",source="status_anlage"}'
    age = 'smarthome_collection_last_success_seconds' + labels
    limit = 'smarthome_collection_stale_after_seconds' + labels
    return (f'(count({age}) == 1) and on() (count({limit}) == 1) '
            f'and on() (sum({limit}) > 0) and on() (sum({limit}) <= 86400) '
            f'and on() (time() - sum({age}) >= 0) '
            f'and on() (time() - sum({age}) < sum({limit})) '
            f'and on() (time() - sum(timestamp({age})) < 180) '
            f'and on() (abs(sum(timestamp({age})) - sum(timestamp({limit}))) <= 2)')


def _data_health(config):
    required = ('tank', 'target', 'hz', 'power', 'rest')
    if config.get('room', {}).get('mode', 'disabled') != 'disabled':
        required += ('room', 'room_target')
    available = ' and on() '.join(_value(k) for k in required)
    available += ' and on() (' + _status_page_live() + ')'
    # These are explicit availability booleans, NOT missing measurements filled with 0.
    return f'(vector(1) unless on() ({available})) or vector(0)'


def _confirmed(expression, minutes, value):
    # Include both ends of a full duration on the one-minute evaluation grid.
    samples = f'({expression})[{minutes + 1}m:1m]'
    extreme = 'min_over_time' if value else 'max_over_time'
    return (f'(({expression}) == {value}) '
            f'and on() ({extreme}({samples}) == {value}) '
            f'and on() (count_over_time({samples}) == on() '
            f'count_over_time((vector(1))[{minutes + 1}m:1m]))')


def _decision(expression, settings, recovery_minutes):
    # Only confirmed 1/0 leave this module; transition/unknown stays absent.
    # Native Grafana pending/recovering + KeepLast can advance on missing data.
    # Avoid those states entirely: prove both durations in the query itself.
    return (f'({_confirmed(expression, settings["for_minutes"], 1)}) or '
            f'({_confirmed(expression, recovery_minutes, 0)})')


def render(config):
    """Return native Grafana provisioning payloads without installing or sending."""
    _validate(config)
    rules = []
    definitions = [('blocked', 'Warmwasseranforderung ohne Wärmeerfolg'),
                   ('progress', 'Warmwasserladung ohne Fortschritt'),
                   ('data', 'Heizungsüberwachung eingeschränkt')]
    if 'room' in config:
        definitions.append(('room', 'Raum zu kühl und weiter abkühlend'))
    for key, title in definitions:
        settings = config[key]
        descriptions = {
            'blocked': (f'Warmwasseranforderung, mindestens {settings.get("min_deficit_c", 0):g} °C unter Soll, '
                        f'Verdichter und Inverter melden null, Stillstandszeit abgelaufen. '
                        f'Kein ausreichender Temperaturanstieg; Bedingung seit {settings["for_minutes"]} Minuten bestätigt. '
                        'Das ist ein Betriebsverdacht, kein nachgewiesener Bauteildefekt.'),
            'progress': (f'Anhaltend gemeldete Warmwasserladung ohne ausreichenden Fortschritt im '
                         f'{settings.get("trend_minutes", 0)}-Minuten-Fenster und auch im kürzeren aktuellen Fenster. '
                         'Wasserentnahme und Wärmeverteilung können den Verlauf beeinflussen. '
                         'Beobachtungsmodus sendet keine Telegram-Nachricht.'),
            'room': (f'Raum seit mindestens {settings.get("trend_minutes", 0)} Minuten durchgehend mindestens '
                     f'{settings.get("min_deficit_c", 0):g} °C unter dem unveränderten, ausgelesenen Raumsoll. '
                     f'Im selben Fenster mindestens {settings.get("min_fall_c", 0):g} °C weiterer Temperaturverlust; '
                     f'Muster zusätzlich seit {settings["for_minutes"]} Minuten bestätigt. '
                     'Hinweis auf ausbleibende Raumwärme, keine Bauteildiagnose. '
                     'Langsames Aufwärmen allein löst diese Regel nicht aus.'),
            'data': ('Pflichtmesswerte oder Erfassungsmetadaten fehlen, sind veraltet oder nicht eindeutig. '
                     'Der Zustand der Heizung ist dadurch nicht zuverlässig beurteilbar. '
                     'Fehlende optionale Betriebsstatuszeilen allein lösen diese Regel nicht aus.'),
        }
        annotations = {'summary': title, 'description': descriptions[key],
                       '__dashboardUid__': 'heatpump-diagnostics', '__panelId__': '12',
                       'confirmation_window': f'{settings["for_minutes"]}m',
                       'recovery_window': f'{config["recovery_minutes"]}m',
                       'recovery': ('Diese Regel ist nicht mehr ausgelöst. Das bestätigt nur das Ende des '
                                    'überwachten Musters, nicht automatisch die vollständige Heizungsfunktion.')}
        if key == 'room':
            annotations['measurements'] = ('Raum {{ printf "%.1f" $values.T.Value }} °C / '
                                          'aktuelles Soll {{ printf "%.1f" $values.S.Value }} °C.')
        elif key != 'data':
            annotations['measurements'] = ('Warmwasser {{ printf "%.1f" $values.T.Value }} °C / '
                                          'Ziel {{ printf "%.1f" $values.S.Value }} °C; '
                                          'Verdichter {{ printf "%.0f" $values.H.Value }} Hz.')
        rules.append({
            'uid': 'heating-' + key, 'orgID': 1, 'folderUID': FOLDER,
            'ruleGroup': GROUP, 'title': title, 'condition': 'B',
            'for': '0s',
            'keep_firing_for': '0s',
            'noDataState': 'KeepLast',
            'execErrState': 'Alerting' if key == 'data' else 'KeepLast',
            'isPaused': settings['mode'] == 'disabled',
            'labels': {'project': 'smarthome', 'system': 'heating', 'severity': 'warning',
                       'notification': 'telegram' if settings['mode'] == 'notify' else 'observe'},
            'annotations': annotations,
            'data': [
                {'refId': 'A', 'datasourceUid': 'prometheus',
                 'relativeTimeRange': {'from': 600, 'to': 0},
                 'model': {'refId': 'A', 'expr': _decision(
                     _blocked(settings) if key == 'blocked' else _data_health(config) if key == 'data'
                     else _room(settings) if key == 'room' else _progress(settings, config['blocked']),
                     settings, config['recovery_minutes']), 'instant': True, 'range': False}},
                {'refId': 'B', 'datasourceUid': '__expr__',
                 'relativeTimeRange': {'from': 0, 'to': 0},
                 'model': {'refId': 'B', 'type': 'threshold', 'expression': 'A',
                           'conditions': [{'type': 'query', 'evaluator': {'type': 'gt', 'params': [0]},
                                           'operator': {'type': 'and'}, 'query': {'params': ['A']},
                                           'reducer': {'type': 'last', 'params': []}}]}},
            ],
        })
        if key != 'data':
            signals = [('T', 'room'), ('S', 'room_target')] if key == 'room' else [('T', 'tank'), ('S', 'target'), ('H', 'hz')]
            for ref, signal in signals:
                rules[-1]['data'].append({
                    'refId': ref, 'datasourceUid': 'prometheus',
                    'relativeTimeRange': {'from': 600, 'to': 0},
                    'model': {'refId': ref, 'expr': _value(signal), 'instant': True, 'range': False},
                })
    return {'group': {'title': GROUP, 'folderUid': FOLDER, 'interval': 60, 'rules': rules},
            'notification_route': {
                'receiver': 'heating-telegram', 'group_by': ['system'], 'group_wait': '1m',
                'group_interval': f'{config["notification"]["group_minutes"]}m',
                'repeat_interval': f'{config["notification"]["repeat_minutes"]}m',
                'object_matchers': [['project', '=', 'smarthome'], ['system', '=', 'heating'],
                                    ['notification', '=', 'telegram']],
                'continue': False,
            }}


class ProvisioningError(Exception):
    """Safe user-facing error; never include response bodies or credentials."""


def notification_policy(config, existing):
    """Merge only the explicitly notifying heating scope; never discard siblings.

    This is a pure plan. Existing defaults and unrelated nested routes stay intact.
    Ambiguous use of the receiver or our scope requires human reconciliation.
    """
    desired = render(config)['notification_route']
    scope = sorted(desired['object_matchers'])
    if not isinstance(existing, dict) or not existing.get('receiver'):
        raise ProvisioningError('notification policy has no valid default receiver')
    result = deepcopy(existing)
    found = []
    def visit(route, depth):
        same_scope = sorted(route.get('object_matchers', [])) == scope
        if route.get('receiver') == desired['receiver'] or same_scope:
            if (not same_scope or route.get('receiver') != desired['receiver']
                    or depth != 1 or route.get('routes')
                    or any(route.get(k) for k in ('match', 'match_re', 'matchers'))):
                raise ProvisioningError('notification receiver or scope has an unmanaged route; refusing to overwrite it')
            found.append(route)
        for child in route.get('routes', []):
            visit(child, depth + 1)
    visit(result, 0)
    if len(found) > 1:
        raise ProvisioningError('notification policy has duplicate heating routes')
    if found:
        found[0].update(desired)
        # Our explicit scope must precede broad defaults; other routes keep order.
        result['routes'].remove(found[0])
        result['routes'].insert(0, found[0])
    else:
        result.setdefault('routes', []).insert(0, desired)
    return result


def _policy_key(policy):
    """Normalize Grafana's duration spelling and omitted false defaults only."""
    result = deepcopy(policy)
    result.pop('provenance', None)
    for key in ('group_wait', 'group_interval', 'repeat_interval'):
        if key in result:
            value = result[key]
            if not isinstance(value, str) or not re.fullmatch(r'(?:\d+[smhdwy])+', value):
                raise ProvisioningError('notification policy duration could not be verified')
            units = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800, 'y': 31536000}
            result[key] = sum(int(n) * units[u] for n, u in re.findall(r'(\d+)([smhdwy])', value))
    result['continue'] = result.get('continue', False)
    if 'object_matchers' in result:
        result['object_matchers'] = sorted(result['object_matchers'])
    result['routes'] = [_policy_key(r) for r in result.get('routes', [])]
    return result


def apply_notification_policy(config, base, *, session=None):
    """Explicitly enable/update heating delivery to an already tested contact.

    This does NOT create contacts, handle tokens, change rules, or send test alerts.
    The API replaces a whole policy tree, so merge, back up and recheck before PUT.
    Grafana has no conditional update here: serialize policy administration.
    """
    import requests
    client = session or requests.Session()
    if session is None:
        client.trust_env = False
        if os.environ.get('GRAFANA_TOKEN'):
            client.headers['Authorization'] = 'Bearer ' + os.environ['GRAFANA_TOKEN']
    def request(method, path, payload=None, headers=None):
        try:
            response = client.request(method, base.rstrip('/') + path, json=payload, headers=headers, timeout=30)
            if not response.ok:
                raise ProvisioningError(f'Grafana notification request failed (HTTP {response.status_code}); no response body printed')
            return response.json()
        except (requests.RequestException, ValueError):
            raise ProvisioningError('Grafana notification request failed; do not retry an uncertain update blindly') from None
    _validate(config)
    contacts = request('GET', '/api/v1/provisioning/contact-points')
    matches = [c for c in contacts if c.get('name') == 'heating-telegram']
    if len(matches) != 1 or matches[0].get('type') != 'telegram':
        raise ProvisioningError('exactly one preconfigured heating-telegram integration of type telegram is required')
    if matches[0].get('disableResolveMessage', False):
        raise ProvisioningError('heating-telegram must allow recovery notifications')
    path = '/api/v1/provisioning/policies'
    before = request('GET', path)
    if before.get('provenance') not in (None, '', 'none', 'api'):
        raise ProvisioningError('notification policy is externally provisioned; refusing to replace its management mode')
    desired = notification_policy(config, before)
    if _policy_key(before) == _policy_key(desired):
        return before
    _private_write(Path('private/generated/alerting/backups') / f'policy-before-{time.time_ns()}.json', before)
    if request('GET', path) != before:
        raise ProvisioningError('notification policy changed concurrently; nothing applied')
    # Do not lock previously UI-editable unrelated routes through API provenance.
    headers = {'X-Disable-Provenance': 'true'} if before.get('provenance') != 'api' else None
    request('PUT', path, desired, headers=headers)
    actual = request('GET', path)
    if _policy_key(actual) != _policy_key(desired):
        raise ProvisioningError('notification policy read-back differs; inspect saved backup before further changes')
    return actual


def _private_write(path, data):
    path = Path(path)
    root = Path('private').absolute()
    if root.is_symlink() or not path.absolute().is_relative_to(root):
        raise ProvisioningError('alert output must stay under private/')
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ProvisioningError('alert output symlinks are not permitted')
    if not path.resolve().is_relative_to(root.resolve()):
        raise ProvisioningError('alert output must stay under private/')
    root.mkdir(mode=0o700, exist_ok=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
        staging = Path(handle.name)
        try:
            handle.write(payload)
            handle.close()
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)


def apply(config, base, *, session=None):
    """Replace only this owned group. Save rollback first; never configure delivery.

    Authentication is supplied through a requests Session or GRAFANA_TOKEN.
    Existing unrelated rules, notification routes, senders and dashboards stay intact.
    """
    import requests
    bundle = render(config)
    client = session or requests.Session()
    if session is None:
        client.trust_env = False
        if os.environ.get('GRAFANA_TOKEN'):
            client.headers['Authorization'] = 'Bearer ' + os.environ['GRAFANA_TOKEN']
    base = base.rstrip('/')
    group_path = f'/api/v1/provisioning/folder/{FOLDER}/rule-groups/{GROUP}'
    expected = {r['uid'] for r in bundle['group']['rules']}
    def request(method, path, *, missing=False, payload=None):
        try:
            r = client.request(method, base + path, json=payload, timeout=30)
            if missing and r.status_code == 404:
                return None
            if not r.ok:
                raise ProvisioningError(f'Grafana request failed (HTTP {r.status_code}); no credentials or response body printed')
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            raise ProvisioningError('Grafana request failed; check connectivity and permissions') from exc
    existing = request('GET', group_path, missing=True)
    if existing is not None and not {r['uid'] for r in existing['rules']} <= expected:
        raise ProvisioningError('heating group contains unmanaged rules; refusing to replace it')
    all_rules = request('GET', '/api/v1/provisioning/alert-rules')
    for rule in all_rules:
        if rule['uid'] in expected and (rule['folderUID'] != FOLDER or rule['ruleGroup'] != GROUP):
            raise ProvisioningError('heating rule UID is owned by a different group')
    _private_write(Path('private/generated/alerting/backups') / f'before-{time.time_ns()}.json',
                   {'group': existing})
    if request('GET', f'/api/folders/{FOLDER}', missing=True) is None:
        request('POST', '/api/folders', payload={'uid': FOLDER, 'title': 'Heizungsüberwachung'})
    request('PUT', group_path, payload=bundle['group'])
    actual = request('GET', group_path)
    by_uid = {r['uid']: r for r in actual['rules']}
    if set(by_uid) != expected:
        raise ProvisioningError('Grafana read-back did not contain exactly the expected heating rules; rollback retained')
    for desired in bundle['group']['rules']:
        saved = by_uid[desired['uid']]
        for field in ('for', 'keep_firing_for', 'noDataState', 'execErrState', 'labels', 'isPaused'):
            if saved.get(field) != desired[field]:
                raise ProvisioningError('Grafana read-back differs from requested settings; rollback retained')
        if saved['data'][0]['model']['expr'] != desired['data'][0]['model']['expr']:
            raise ProvisioningError('Grafana read-back differs from requested query; rollback retained')
    _private_write(Path('private/generated/alerting/heating.json'), bundle)
    return actual


def main(argv=None):
    parser = argparse.ArgumentParser(description='Heating rules and a separate, explicit Telegram routing action')
    parser.add_argument('command', choices=('validate', 'render', 'apply', 'route-telegram'))
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--grafana-url', help='Required for apply and route-telegram; routing enables automatic delivery')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command in ('apply', 'route-telegram'):
            if not args.grafana_url:
                raise ProvisioningError(f'{args.command} requires --grafana-url')
            operation = apply if args.command == 'apply' else apply_notification_policy
            operation(config, args.grafana_url)
        elif args.command == 'render':
            _private_write(Path('private/generated/alerting/heating.json'), render(config))
    except (ConfigurationError, ProvisioningError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print('heating alerts: unable to write private output', file=sys.stderr)
        return 1
    print('Heating alert configuration valid' if args.command == 'validate' else
          'Heating alerts applied; notification delivery unchanged' if args.command == 'apply' else
          'Heating Telegram routing enabled; rule conditions and other routes unchanged' if args.command == 'route-telegram' else
          'Heating alerts rendered privately; nothing applied or sent')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
