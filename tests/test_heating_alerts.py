"""Heating alert contract: private configuration -> native Grafana rules."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from scraper.heating_alerts import load_config, render, main
from scraper import heating_alerts
from scraper.installation import ConfigurationError

ROOT = Path(__file__).resolve().parents[1]


class HeatingAlertConfigTests(unittest.TestCase):
    def test_start_profile_is_quiet_and_does_not_install_a_sender(self):
        bundle = render(load_config(ROOT / 'heating-alerts.example.json'))
        rules = {r['uid']: r for r in bundle['group']['rules']}
        self.assertEqual(set(rules), {'heating-blocked', 'heating-progress', 'heating-data', 'heating-room'})
        legacy = load_config(ROOT / 'heating-alerts.example.json')
        legacy.pop('room')
        self.assertEqual(len(render(legacy)['group']['rules']), 3)
        self.assertEqual(rules['heating-room']['annotations']['confirmation_window'], '15m')
        self.assertEqual(rules['heating-blocked']['annotations']['confirmation_window'], '45m')
        self.assertEqual(rules['heating-blocked']['for'], '0s')
        self.assertEqual(rules['heating-progress']['labels']['notification'], 'observe')
        self.assertEqual(rules['heating-blocked']['noDataState'], 'KeepLast')
        self.assertEqual(rules['heating-data']['execErrState'], 'Alerting')
        self.assertEqual(rules['heating-blocked']['annotations']['recovery_window'], '15m')
        self.assertEqual(rules['heating-blocked']['keep_firing_for'], '0s')
        self.assertEqual(bundle['notification_route']['repeat_interval'], '240m')
        self.assertNotIn('contactPoints', bundle)
        self.assertNotIn('secureSettings', json.dumps(bundle))

    def test_invalid_or_ambiguous_preferences_fail_without_echoing_private_values(self):
        base = load_config(ROOT / 'heating-alerts.example.json')
        invalid = []
        for path, value in [(('blocked', 'for_minutes'), True), (('blocked', 'trend_minutes'), 1),
                            (('blocked', 'min_deficit_c'), float('nan')), (('blocked', 'for_minutes'), 10**1000),
                            (('data', 'mode'), 'PRIVATE_VALUE'),
                            (('notification', 'repeat_minutes'), 241), (('version',), 99),
                            (('room', 'min_fall_c'), -0.5), (('room', 'trend_minutes'), 15),
                            (('unknown_PRIVATE_KEY',), 'PRIVATE_VALUE')]:
            c = deepcopy(base)
            if len(path) == 1: c[path[0]] = value
            else: c[path[0]][path[1]] = value
            invalid.append(c)
        for c in invalid:
            with self.assertRaises(ConfigurationError) as error:
                render(c)
            self.assertNotIn('PRIVATE', str(error.exception))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.json'
            path.write_text('{"version":1,"version":1}')
            with self.assertRaises(ConfigurationError): load_config(path)

    def test_invalid_reload_leaves_previous_rendering_intact_and_modes_are_explicit(self):
        config = load_config(ROOT / 'heating-alerts.example.json')
        config['blocked']['mode'] = 'disabled'
        self.assertTrue(render(config)['group']['rules'][0]['isPaused'])
        config['progress']['mode'] = 'notify'
        self.assertEqual(render(config)['group']['rules'][1]['labels']['notification'], 'telegram')
        original = Path.cwd()
        with tempfile.TemporaryDirectory() as d:
            try:
                os.chdir(d)
                path = Path('input.json')
                path.write_text(json.dumps(config))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(main(['render', '--config', str(path)]), 0)
                    output = Path('private/generated/alerting/heating.json')
                    before = output.read_bytes()
                    path.write_text('{"secretish-unknown": "PRIVATE_VALUE"}')
                    self.assertEqual(main(['render', '--config', str(path)]), 1)
                    self.assertEqual(output.read_bytes(), before)
                    self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            finally:
                os.chdir(original)


class HeatingNotificationPolicyTests(unittest.TestCase):
    def test_merge_is_narrow_idempotent_and_preserves_every_unrelated_route(self):
        config = load_config(ROOT / 'heating-alerts.example.json')
        existing = {'receiver': 'existing-default', 'group_by': ['alertname'], 'routes': [
            {'receiver': 'other-team', 'object_matchers': [['team', '=', 'fictional']],
             'routes': [{'receiver': 'another-team', 'object_matchers': [['severity', '=', 'critical']]}]}
        ]}
        original = deepcopy(existing)
        changed = heating_alerts.notification_policy(config, existing)
        self.assertEqual(existing, original)
        self.assertEqual(changed['receiver'], 'existing-default')
        self.assertEqual(changed['routes'][1:], existing['routes'])
        own = changed['routes'][0]
        self.assertEqual(set(map(tuple, own['object_matchers'])), {
            ('project', '=', 'smarthome'), ('system', '=', 'heating'), ('notification', '=', 'telegram')})
        self.assertEqual(own['repeat_interval'], '240m')
        self.assertEqual(heating_alerts.notification_policy(config, changed), changed)
        config['notification']['repeat_minutes'] = 480
        updated = heating_alerts.notification_policy(config, changed)
        self.assertEqual(updated['routes'][0]['repeat_interval'], '480m')
        self.assertEqual(updated['routes'][1:], existing['routes'])
        conflict = deepcopy(original)
        conflict['routes'].append({'receiver': 'heating-telegram', 'object_matchers': [['team', '=', 'other']]})
        with self.assertRaises(heating_alerts.ProvisioningError):
            heating_alerts.notification_policy(config, conflict)


def fictional_history(*, temperature=42, running=False, waiting=False, water=True, minutes=120):
    # Deliberately independent source names and five-minute observations. No private telemetry.
    fields = [
        ('heatpump.anlage.warmwasser.isttemperatur', '_celsius', temperature),
        ('heatpump.anlage.warmwasser.solltemperatur', '_celsius', 50),
        ('heatpump.anlage.raumtemperatur.isttemperatur_1', '_celsius', 21.5),
        ('heatpump.anlage.raumtemperatur.solltemperatur_1', '_celsius', 22.5),
        ('heatpump.waermepumpe.prozessdaten.istdrehzahl_verdichter', '_hertz', 35 if running else 0),
        ('heatpump.waermepumpe.prozessdaten.inverter_aufnahmeleistung', '_kW', 1.2 if running else 0),
        ('heatpump.status_waermepumpe.status_waermepumpe.reststillstandszeit', '_minutes', 8 if waiting else 0),
        ('heatpump.status_anlage.betriebsstatus.warmwasserbereitung', '', 1 if water else None),
    ]
    rows = {}
    def add(name, values):
        rows[name] = {'series': name, 'values': ' '.join(map(str, values))}
    for name, suffix, value in fields:
        raw = name.replace('.', '_') + suffix
        add(raw, [value if value is not None else '_' for _ in range(minutes + 1)])
        add('smarthome_measurement_present{metric=' + json.dumps(name) + '}',
            [int(value is not None)] * (minutes + 1))
        add('smarthome_measurement_last_success_seconds{metric=' + json.dumps(name) + '}',
            [(i // 5) * 300 for i in range(minutes + 1)])
        endpoint = name.split('.')[1]
        attrs = '{collector="isg",source=' + json.dumps(endpoint) + '}'
        add('smarthome_collection_last_success_seconds' + attrs, [(i // 5) * 300 for i in range(minutes + 1)])
        add('smarthome_collection_stale_after_seconds' + attrs, [900] * (minutes + 1))
    add('smarthome_measurement_contract_version', [2] * (minutes + 1))
    return list(rows.values())


def run_promtool(cases, rules=None):
    with tempfile.TemporaryDirectory(prefix='fictional-heating-alerts-') as d:
        root = Path(d)
        (root / 'rules.json').write_text(json.dumps({'groups': [{'name': 'fictional', 'interval': '1m', 'rules': rules or []}]}))
        test = {'rule_files': ['rules.json'], 'evaluation_interval': '1m', 'tests': cases}
        (root / 'tests.json').write_text(json.dumps(test))
        result = subprocess.run([os.environ['PROMTOOL_TEST_BINARY'], 'test', 'rules', str(root / 'tests.json')],
                                cwd=root, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)


@unittest.skipUnless(os.environ.get('PROMTOOL_TEST_BINARY'), 'set PROMTOOL_TEST_BINARY')
class HeatingAlertQueryTests(unittest.TestCase):
    def test_room_warning_requires_sustained_cold_and_cooling_not_slow_warming(self):
        config = load_config(ROOT / 'heating-alerts.example.json')
        config['room'] = {'mode': 'notify', 'for_minutes': 15, 'trend_minutes': 180,
                          'min_deficit_c': 1.0, 'min_fall_c': 0.5}
        rules = render(config)['group']['rules']
        room = next(r for r in rules if r['uid'] == 'heating-room')
        self.assertEqual(room['labels']['notification'], 'telegram')
        self.assertEqual(room['for'], '0s')
        cases = []
        for cooling in (True, False):
            data = fictional_history(minutes=240)
            for row in data:
                if row['series'] == 'heatpump_anlage_raumtemperatur_isttemperatur_1_celsius':
                    row['values'] = ' '.join(str(21.5 + (-1 if cooling else 1) * (i // 5) * .02)
                                            for i in range(241))
                if row['series'] == 'heatpump_anlage_raumtemperatur_solltemperatur_1_celsius':
                    row['values'] = '24+0x240'
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': room['data'][0]['model']['expr'], 'eval_time': f'{minute}m',
                 'exp_samples': [] if cooling and minute < 195 else [{'labels': '{}', 'value': int(cooling)}]}
                for minute in (179, 194, 195, 220)]})
        run_promtool(cases)

    def test_room_uses_live_target_and_restarts_the_window_after_a_target_change(self):
        rule = next(r for r in render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules']
                    if r['uid'] == 'heating-room')
        cases = []
        for mode, expected in (
            ('higher', {195: 1, 285: 1, 320: 1}),
            ('lower', {195: 0, 285: 0, 320: 1}),
            ('raised', {195: None, 284: None, 285: 1}),
            ('lowered', {195: None, 285: 0, 320: 1}),
        ):
            data = fictional_history(minutes=340)
            for row in data:
                if row['series'] == 'heatpump_anlage_raumtemperatur_isttemperatur_1_celsius':
                    row['values'] = ' '.join(str(22 - (i // 5) * .02) for i in range(341))
                if row['series'] == 'heatpump_anlage_raumtemperatur_solltemperatur_1_celsius':
                    row['values'] = ' '.join(str(
                        24 if mode == 'higher' or mode == 'raised' and i >= 90 or mode == 'lowered' and i < 90 else 22.5
                    ) for i in range(341))
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': rule['data'][0]['model']['expr'], 'eval_time': f'{minute}m',
                 'exp_samples': [] if value is None else [{'labels': '{}', 'value': value}]}
                for minute, value in expected.items()]})
        run_promtool(cases)

    def test_room_recent_warming_ends_the_symptom_before_the_old_cooling_leaves_the_long_window(self):
        rule = next(r for r in render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules']
                    if r['uid'] == 'heating-room')
        data = fictional_history(minutes=270)
        for row in data:
            if row['series'] == 'heatpump_anlage_raumtemperatur_isttemperatur_1_celsius':
                row['values'] = ' '.join(str(21.5 - (i // 5) * .03 if i < 200
                                            else 20.3 + ((i - 200) // 5) * .005) for i in range(271))
            if row['series'] == 'heatpump_anlage_raumtemperatur_solltemperatur_1_celsius':
                row['values'] = '24+0x270'
        run_promtool([{'interval': '1m', 'input_series': data, 'promql_expr_test': [
            {'expr': rule['data'][0]['model']['expr'], 'eval_time': f'{minute}m',
             'exp_samples': [] if value is None else [{'labels': '{}', 'value': value}]}
            for minute, value in {195: 1, 244: None, 245: 0}.items()]}])

    def test_room_data_gaps_cannot_complete_confirmation_or_recovery(self):
        room = next(r for r in render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules']
                    if r['uid'] == 'heating-room')
        cases = []
        for mode, expected in (
            ('confirmation', {195: None, 384: None, 385: 1}),
            ('recovery', {195: 1, 245: None, 284: None, 285: 0}),
        ):
            data = fictional_history(minutes=400)
            for row in data:
                if row['series'] == 'heatpump_anlage_raumtemperatur_isttemperatur_1_celsius':
                    row['values'] = ' '.join(str(21.5 - (i // 5) * .03 if mode == 'confirmation' or i < 200
                                                else 20.3 + ((i - 200) // 5) * .005) for i in range(401))
                if row['series'] == 'heatpump_anlage_raumtemperatur_solltemperatur_1_celsius':
                    row['values'] = '24+0x400'
                if row['series'] == 'smarthome_measurement_present{metric="heatpump.anlage.raumtemperatur.isttemperatur_1"}':
                    gap = range(185, 190) if mode == 'confirmation' else range(235, 240)
                    row['values'] = ' '.join('0' if i in gap else '1' for i in range(401))
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': room['data'][0]['model']['expr'], 'eval_time': f'{minute}m',
                 'exp_samples': [] if value is None else [{'labels': '{}', 'value': value}]}
                for minute, value in expected.items()]})
        run_promtool(cases)

    def test_enabled_room_monitoring_requires_valid_room_and_target_data(self):
        cases = []
        for mode in ('room_missing', 'target_missing', 'room_stale', 'room_duplicate', 'disabled'):
            config = load_config(ROOT / 'heating-alerts.example.json')
            if mode == 'disabled': config['room']['mode'] = 'disabled'
            rules = {r['uid']: r for r in render(config)['group']['rules']}
            data = fictional_history(minutes=240)
            for row in data:
                name = row['series']
                if (mode in ('room_missing', 'disabled') and name == 'smarthome_measurement_present{metric="heatpump.anlage.raumtemperatur.isttemperatur_1"}'
                        or mode == 'target_missing' and name == 'smarthome_measurement_present{metric="heatpump.anlage.raumtemperatur.solltemperatur_1"}'):
                    row['values'] = '0+0x240'
                if mode == 'room_stale' and name == 'smarthome_measurement_last_success_seconds{metric="heatpump.anlage.raumtemperatur.isttemperatur_1"}':
                    row['values'] = '0+0x240'
            if mode == 'room_duplicate':
                data.append({'series': 'heatpump_anlage_raumtemperatur_isttemperatur_1_celsius{job="another-fictional"}', 'values': '21.5+0x240'})
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': rules['heating-data']['data'][0]['model']['expr'], 'eval_time': '220m',
                 'exp_samples': [{'labels': '{}', 'value': 0 if mode == 'disabled' else 1}]},
                {'expr': rules['heating-room']['data'][0]['model']['expr'], 'eval_time': '220m', 'exp_samples': []},
            ]})
        run_promtool(cases)

    def test_explicit_stall_is_detected_but_pauses_running_and_satisfied_target_are_not(self):
        bundle = render(load_config(ROOT / 'heating-alerts.example.json'))
        expr = bundle['group']['rules'][0]['data'][0]['model']['expr']
        cases = []
        for args, expected in [({}, 1), ({'running': True}, 0), ({'waiting': True}, 0),
                               ({'temperature': 50}, 0), ({'water': False}, None)]:
            cases.append({'interval': '1m', 'input_series': fictional_history(**args), 'promql_expr_test': [
                {'expr': expr, 'eval_time': '65m', 'exp_samples': [] if expected is None else [{'labels': '{}', 'value': expected}]}]})
        run_promtool(cases)

    def test_bad_required_data_is_an_observability_warning_not_a_stall_or_recovery(self):
        rules = render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules']
        stall, health = (rules[i]['data'][0]['model']['expr'] for i in (0, 2))
        cases = []
        for mode in ('valid', 'optional_absent', 'missing', 'stale', 'duplicate', 'page_stale', 'no_samples'):
            data = fictional_history(water=mode != 'optional_absent')
            if mode == 'no_samples': data = []
            for row in data:
                if mode == 'missing' and row['series'] == 'smarthome_measurement_present{metric="heatpump.anlage.warmwasser.isttemperatur"}':
                    row['values'] = '0+0x120'
                if mode == 'stale' and row['series'] == 'smarthome_measurement_last_success_seconds{metric="heatpump.anlage.warmwasser.isttemperatur"}':
                    row['values'] = '0+0x120'
                if mode == 'page_stale' and row['series'] == 'smarthome_collection_last_success_seconds{collector="isg",source="status_anlage"}':
                    row['values'] = '0+0x120'
            if mode == 'duplicate':
                data.append({'series': 'heatpump_anlage_warmwasser_isttemperatur_celsius{job="another-fictional"}', 'values': '42+0x120'})
            okay = mode in ('valid', 'optional_absent')
            checks = [{'expr': health, 'eval_time': '20m', 'exp_samples': [{'labels': '{}', 'value': int(not okay)}]}]
            if not okay:
                checks.append({'expr': stall, 'eval_time': '20m', 'exp_samples': []})
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': checks})
        run_promtool(cases)

    def test_long_progress_warning_requires_a_complete_continuous_unsuccessful_charge(self):
        rules = render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules']
        slow = rules[1]['data'][0]['model']['expr']
        cases = []
        for mode, expected in [('flat', 1), ('warming', 0), ('recent_recovery', 0),
                               ('short_charge', None), ('gap', None), ('target_change', None)]:
            data = fictional_history(running=True)
            for row in data:
                name = row['series']
                if name == 'heatpump_anlage_warmwasser_isttemperatur_celsius':
                    if mode == 'warming': row['values'] = ' '.join(str(30 + (i // 5) * .5) for i in range(121))
                    if mode == 'recent_recovery': row['values'] = ' '.join(str(42 + max(0, i - 80) * .1) for i in range(121))
                if mode == 'short_charge' and name == 'smarthome_measurement_present{metric="heatpump.status_anlage.betriebsstatus.warmwasserbereitung"}':
                    row['values'] = '0+0x29 1+0x90'
                if mode == 'gap' and name == 'smarthome_measurement_present{metric="heatpump.anlage.warmwasser.isttemperatur"}':
                    row['values'] = '1+0x29 0 1+0x89'
                if mode == 'target_change' and name == 'heatpump_anlage_warmwasser_solltemperatur_celsius':
                    row['values'] = '49+0x89 50+0x30'
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': slow, 'eval_time': '110m', 'exp_samples': [] if expected is None else [{'labels': '{}', 'value': expected}]}]})
        run_promtool(cases)

    def test_sustained_stall_waits_and_a_brief_restart_does_not_send_an_early_recovery(self):
        rule = render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules'][0]
        expr = rule['data'][0]['model']['expr']
        cases = []
        for resume_at in (20, 70):
            data = fictional_history()
            for row in data:
                if row['series'] == 'heatpump_waermepumpe_prozessdaten_istdrehzahl_verdichter_hertz':
                    row['values'] = ' '.join('0' if i < resume_at else '35' for i in range(121))
            tests = []
            for minute in (59, 60, 69, 70, 84, 85):
                # Unknown/transition intentionally preserves Grafana's prior state.
                expected = 0 if resume_at == 20 or minute >= 85 else 1 if 60 <= minute < 70 else None
                tests.append({'eval_time': f'{minute}m', 'expr': expr,
                              'exp_samples': [] if expected is None else [{'labels': '{}', 'value': expected}]} )
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': tests})
        run_promtool(cases)

    def test_missing_observations_cannot_complete_confirmation_or_recovery(self):
        rules = render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules']
        expr = rules[0]['data'][0]['model']['expr']
        cases = []
        for mode, expected in [('confirmation', {60: None, 94: None, 95: 1}),
                               ('recovery', {69: 1, 85: None, 95: None, 96: 0})]:
            data = fictional_history()
            for row in data:
                if row['series'] == 'smarthome_measurement_present{metric="heatpump.anlage.warmwasser.isttemperatur"}':
                    missing = range(30, 35) if mode == 'confirmation' else range(78, 81)
                    row['values'] = ' '.join('0' if i in missing else '1' for i in range(121))
                if mode == 'recovery' and row['series'] == 'heatpump_waermepumpe_prozessdaten_istdrehzahl_verdichter_hertz':
                    row['values'] = ' '.join('0' if i < 70 else '35' for i in range(121))
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': expr, 'eval_time': f'{minute}m',
                 'exp_samples': [] if value is None else [{'labels': '{}', 'value': value}]}
                for minute, value in expected.items()]})
        run_promtool(cases)

    def test_short_data_dropout_does_not_turn_into_a_warning_while_recovering(self):
        expr = render(load_config(ROOT / 'heating-alerts.example.json'))['group']['rules'][2]['data'][0]['model']['expr']
        cases = []
        for duration in (1, 10):
            data = fictional_history()
            for row in data:
                if row['series'] == 'smarthome_measurement_present{metric="heatpump.anlage.warmwasser.isttemperatur"}':
                    row['values'] = ' '.join('0' if 30 <= i < 30 + duration else '1' for i in range(121))
            expected = {29: 0, 35: 1 if duration == 10 else None, 45: None, 55: 0}
            cases.append({'interval': '1m', 'input_series': data, 'promql_expr_test': [
                {'expr': expr, 'eval_time': f'{minute}m',
                 'exp_samples': [] if value is None else [{'labels': '{}', 'value': value}]}
                for minute, value in expected.items()]})
        run_promtool(cases)


if __name__ == '__main__':
    unittest.main()
