"""Native rule provisioning against a disposable loopback Grafana only."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

import requests
from period_browser import grafana
from scraper import heating_alerts

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('GRAFANA_TEST_HOME'), 'set GRAFANA_TEST_HOME')
class HeatingAlertGrafanaTests(unittest.TestCase):
    def test_apply_is_idempotent_and_refuses_to_delete_an_unmanaged_rule(self):
        config = heating_alerts.load_config(ROOT / 'heating-alerts.example.json')
        with grafana([]) as (base, _), tempfile.TemporaryDirectory() as directory:
            client = requests.Session()
            client.trust_env = False
            client.auth = ('admin', 'fictional-test-only')
            previous = Path.cwd()
            try:
                os.chdir(directory)
                heating_alerts.apply(config, base, session=client)
                heating_alerts.apply(config, base, session=client)
                url = base + '/api/v1/provisioning/folder/smarthome-heating-alerts/rule-groups/heating'
                result = client.get(url, timeout=10)
                result.raise_for_status()
                group = result.json()
                self.assertEqual(len(group['rules']), 4)
                by_uid = {r['uid']: r for r in group['rules']}
                self.assertEqual(by_uid['heating-progress']['labels']['notification'], 'observe')
                self.assertEqual(by_uid['heating-blocked']['keep_firing_for'], '0s')
                self.assertEqual(by_uid['heating-blocked']['annotations']['recovery_window'], '15m')
                self.assertEqual(by_uid['heating-blocked']['noDataState'], 'KeepLast')
                extra = deepcopy(group['rules'][0])
                extra.pop('id', None)
                extra['uid'] = 'fictional-unmanaged-rule'
                extra['title'] = 'Fictional unmanaged rule'
                group['rules'].append(extra)
                changed = client.put(url, json=group, timeout=10)
                changed.raise_for_status()
                with self.assertRaises(heating_alerts.ProvisioningError):
                    heating_alerts.apply(config, base, session=client)
                self.assertEqual(len(client.get(url, timeout=10).json()['rules']), 5)
                self.assertTrue(list(Path('private/generated/alerting/backups').glob('*.json')))
            finally:
                os.chdir(previous)

    def test_telegram_route_is_repeatable_and_native_routing_excludes_other_labels(self):
        config = heating_alerts.load_config(ROOT / 'heating-alerts.example.json')
        with grafana([]) as (base, _), tempfile.TemporaryDirectory() as directory:
            client = requests.Session(); client.trust_env = False
            client.auth = ('admin', 'fictional-test-only')
            previous = Path.cwd()
            try:
                os.chdir(directory)
                policies = base + '/api/v1/provisioning/policies'
                contacts = base + '/api/v1/provisioning/contact-points'
                original = client.get(policies, timeout=10).json()
                with self.assertRaises(heating_alerts.ProvisioningError):
                    heating_alerts.apply_notification_policy(config, base, session=client)
                self.assertEqual(client.get(policies, timeout=10).json(), original)
                # No alerts exist while this fictional Telegram contact exists.
                cp = {'uid': 'heating-telegram', 'name': 'heating-telegram', 'type': 'telegram',
                      'disableResolveMessage': False,
                      'settings': {'bottoken': 'fictional-not-a-real-token', 'chatid': '1001'}}
                response = client.post(contacts, json=cp, timeout=10); response.raise_for_status()
                first = heating_alerts.apply_notification_policy(config, base, session=client)
                self.assertEqual(first['receiver'], original['receiver'])
                self.assertNotEqual(first.get('provenance'), 'api', 'Do not lock unrelated UI routing')
                self.assertEqual(heating_alerts.apply_notification_policy(config, base, session=client), first)
                self.assertEqual(len(list(Path('private/generated/alerting/backups').glob('policy-before-*'))), 1)
                config['notification']['repeat_minutes'] = 480
                heating_alerts.apply_notification_policy(config, base, session=client)
                self.assertEqual(client.get(policies, timeout=10).json()['routes'][0]['repeat_interval'], '8h')
                # Before injecting any alerts, replace the notifier with loopback-only
                # delivery. Routing by receiver name is unchanged; no Telegram API calls.
                cp['type'] = 'webhook'
                cp['settings'] = {'url': 'http://127.0.0.1:9/fictional-loopback-only'}
                response = client.put(contacts + '/heating-telegram', json=cp, timeout=10)
                response.raise_for_status()
                saved = client.get(contacts, timeout=10).json()
                self.assertEqual(next(c for c in saved if c['uid'] == 'heating-telegram')['type'], 'webhook')
                samples = {
                    'fictional-blocked': {'project': 'smarthome', 'system': 'heating', 'notification': 'telegram'},
                    'fictional-data': {'project': 'smarthome', 'system': 'heating', 'notification': 'telegram'},
                    'fictional-room': {'project': 'smarthome', 'system': 'heating', 'notification': 'telegram'},
                    'fictional-observe': {'project': 'smarthome', 'system': 'heating', 'notification': 'observe'},
                    'fictional-infrastructure': {'severity': 'warning'},
                    'fictional-other-system': {'project': 'smarthome', 'system': 'solar', 'notification': 'telegram'},
                }
                # Native rule evaluations, not a bypass around Grafana's alert pipeline.
                response = client.post(base + '/api/folders', json={
                    'uid': heating_alerts.FOLDER, 'title': 'Fictional routing tests'}, timeout=10)
                response.raise_for_status()
                group = heating_alerts.render(config)['group']
                prototype = deepcopy(group['rules'][0])
                group['interval'] = 10
                group['rules'] = []
                for name, labels in samples.items():
                    rule = deepcopy(prototype)
                    rule.update(uid=name, title=name, labels=labels, annotations={'summary': name})
                    rule['data'] = rule['data'][:2]
                    rule['data'][0] = {
                        'refId': 'A', 'datasourceUid': '__expr__', 'relativeTimeRange': {'from': 600, 'to': 0},
                        'model': {'refId': 'A', 'type': 'math', 'expression': '1'}}
                    group['rules'].append(rule)
                response = client.put(base + '/api/v1/provisioning/folder/' + heating_alerts.FOLDER
                                      + '/rule-groups/heating', json=group, timeout=10)
                response.raise_for_status()
                alerts = base + '/api/alertmanager/grafana/api/v2/alerts'
                # Native Alertmanager configuration is polled every 60s by default.
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    response = client.get(alerts, timeout=10); response.raise_for_status()
                    actual = {a['labels']['alertname']: {r['name'] for r in a['receivers']}
                              for a in response.json() if a['labels'].get('alertname') in samples}
                    if (len(actual) == len(samples)
                            and all(actual[name] == {'heating-telegram'} for name in ('fictional-blocked', 'fictional-data', 'fictional-room'))):
                        break
                    time.sleep(.2)
                self.assertEqual(set(actual), set(samples))
                for name in samples:
                    if name in ('fictional-blocked', 'fictional-data', 'fictional-room'):
                        self.assertEqual(actual[name], {'heating-telegram'},
                                         f'Fictional alerts: {response.json()}; policy: {client.get(policies, timeout=10).json()}')
                    else:
                        self.assertNotIn('heating-telegram', actual[name])
            finally:
                os.chdir(previous)

    def test_native_grafana_holds_a_firing_alert_on_unknown_data_and_delays_recovery(self):
        # Fake only the external Prometheus HTTP interface. The generated B
        # expression and real Grafana state manager are NOT mocked. PromQL itself
        # is evaluated independently by promtool in test_heating_alerts.py.
        state = {'mode': 'empty'}
        class PrometheusBoundary(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                self.do_GET()
            def do_GET(self):
                result = [] if state['mode'] == 'empty' else [
                    {'metric': {}, 'value': [time.time(), '1' if state['mode'] == 'one' else '0']}]
                body = json.dumps({'status': 'success', 'data': {'resultType': 'vector', 'result': result}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_): pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), PrometheusBoundary)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with grafana([], f'http://127.0.0.1:{server.server_port}') as (base, _):
                client = requests.Session(); client.trust_env = False
                client.auth = ('admin', 'fictional-test-only')
                c = heating_alerts.load_config(ROOT / 'heating-alerts.example.json')
                group = heating_alerts.render(c)['group']
                group['interval'] = 10
                group['rules'] = group['rules'][:1]
                rule = group['rules'][0]
                # Native timers must stay off. PromQL proves both durations;
                # KeepLast with native Pending/Recovering is unsafe on data gaps.
                self.assertEqual(rule['for'], '0s')
                self.assertEqual(rule['keep_firing_for'], '0s')
                rule['data'] = rule['data'][:2]
                rule['data'][0]['model']['expr'] = 'fictional_alert_input'
                rule['annotations'] = {'summary': 'Fictional heating alert'}
                r = client.post(base + '/api/folders', json={'uid': heating_alerts.FOLDER, 'title': 'Fictional heating'}, timeout=10)
                r.raise_for_status()
                r = client.put(base + '/api/v1/provisioning/folder/' + heating_alerts.FOLDER + '/rule-groups/heating', json=group, timeout=10)
                r.raise_for_status()
                def current():
                    r = client.get(base + '/api/prometheus/grafana/api/v1/rules', timeout=10)
                    r.raise_for_status()
                    matches = [rule for group in r.json()['data']['groups'] for rule in group['rules']
                               if rule.get('name') == 'Warmwasseranforderung ohne Wärmeerfolg']
                    return matches[0] if matches else {}
                def wait_for(expected, timeout=70):
                    until = time.monotonic() + timeout
                    while time.monotonic() < until:
                        value = current()
                        if value.get('state') == expected: return value
                        time.sleep(1)
                    self.fail(f'Grafana did not reach {expected}: {current()}')
                time.sleep(22)
                self.assertEqual(current().get('state'), 'inactive', 'Unknown data cannot start a new functional alarm')
                state['mode'] = 'one'  # Fully confirmed failure from the query contract.
                wait_for('firing')
                state['mode'] = 'empty'  # Missing data OR not-yet-confirmed recovery.
                time.sleep(25)
                self.assertEqual(current().get('state'), 'firing', 'Unknown or transitional data must not clear the alert')
                state['mode'] = 'zero'  # Only after the independently tested recovery window.
                wait_for('inactive')
        finally:
            server.shutdown(); server.server_close(); worker.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
