"""Observed-subperiod headlines: real Prometheus, fictional accepted intervals."""
from datetime import datetime, timezone
import json
import math
import os
import unittest

from energy_fixtures import EnergyFixture
from scraper.provision import render_dashboard
from test_home_solar import substitute, template


@unittest.skipUnless(os.environ.get('PROMETHEUS_TEST_BINARY'), 'set PROMETHEUS_TEST_BINARY')
class ObservedHeadlineTests(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enterContext(EnergyFixture())
        self.start = datetime(2025, 7, 1, tzinfo=timezone.utc).timestamp()

    def panel(self, key, seconds=180):
        dashboard = render_dashboard({
            'uid': 'fictional-observed', 'periodHeadlinePolicy': 'observed',
            'panels': [{'id': 1, 'type': 'stat',
                        'targets': [{'refId': 'A', 'periodMetric': key, 'periodQualification': True}],
                        'fieldConfig': {'defaults': {'noValue': 'Unavailable'}, 'overrides': []},
                        'options': {}}]}, self.fixture.installation)
        variables = {'__from': int(self.start*1000), '__to': int((self.start+seconds)*1000), '__range_s': seconds}
        panel = dashboard['panels'][0]
        return panel, {t['refId']: self.fixture.query(substitute(t['expr'], variables), self.start+seconds)
                       for t in panel['targets']}

    def test_partial_energy_keeps_observed_subtotal_not_extrapolated_total(self):
        self.fixture.push_intervals(self.start, 3, rates={'household': 1000}, missing=('household', 2))
        panel, results = self.panel('household')
        self.assertEqual(len(results['A']), 1)
        self.assertAlmostEqual(float(results['A'][0]['value'][1]), 1/30)
        self.assertEqual(results['A'][0]['metric']['coverage'], 'Partial')
        self.assertEqual(float(results['A_missing'][0]['value'][1]), 60)
        self.assertTrue(any(o['matcher'].get('options') == 'A_missing'
                            for o in panel['fieldConfig']['overrides']))

    def test_self_sufficiency_uses_common_intervals_not_equal_coverage_totals(self):
        # Both inputs cover four minutes, but different ones. The high-demand
        # third minute has no matching import observation and must be excluded.
        self.fixture.push_intervals(self.start, 1, rates={'household': 1000})
        self.fixture.push_intervals(self.start+120, 1, rates={'household': 4000})
        self.fixture.push_intervals(self.start+180, 2, rates={'household': 1000})
        self.fixture.push_intervals(self.start, 5, rates={'grid_import': .4/3600}, missing=('grid_import', 3))
        _, results = self.panel('self_sufficiency', 300)
        self.assertAlmostEqual(float(results['A'][0]['value'][1]), 60)
        self.assertEqual(results['A'][0]['metric']['coverage'], 'Partial')

    def test_common_bounds_clip_to_actual_overlap(self):
        # Both facts arrive at 120s; their source intervals overlap for only 30s.
        self.fixture.push_intervals(self.start, 1, rates={'household': 1000}, receipt_delay=60)
        self.fixture.push_intervals(self.start+30, 1, rates={'grid_import': .4/3600}, receipt_delay=30)
        _, results = self.panel('self_sufficiency', 120)
        self.assertAlmostEqual(float(results['A'][0]['value'][1]), 60)
        self.assertEqual(float(results['A_missing'][0]['value'][1]), 90)

    def test_incomplete_interval_fields_are_not_counted_as_covered(self):
        self.fixture.push_intervals(self.start, 3, rates={'household': 1000}, omit_field='rate')
        _, results = self.panel('household')
        self.assertTrue(math.isnan(float(results['A'][0]['value'][1])))
        self.assertEqual(float(results['A_missing'][0]['value'][1]), 180)

    def test_lookback_cannot_supply_a_missing_field_from_an_older_fact(self):
        self.fixture.push_intervals(self.start, 1, rates={'household': 1000})
        self.fixture.push_intervals(self.start+60, 1, rates={'household': 1000}, omit_field='rate')
        _, results = self.panel('household', 120)
        self.assertAlmostEqual(float(results['A'][0]['value'][1]), 1/60)
        self.assertEqual(float(results['A_missing'][0]['value'][1]), 60)

    def test_zero_demand_ratio_is_unavailable_but_observed_zero_energy_is_valid(self):
        self.fixture.push_intervals(self.start, 3, rates={'household': 0, 'grid_import': 0})
        _, energy = self.panel('household')
        self.assertEqual(float(energy['A'][0]['value'][1]), 0)
        _, ratio = self.panel('self_sufficiency')
        self.assertTrue(math.isnan(float(ratio['A'][0]['value'][1])))
        self.assertEqual(float(ratio['A_missing'][0]['value'][1]), 0)

    def test_derived_cards_use_observed_energy_and_dated_prices(self):
        rates = {'household': 1000, 'pv': 1500, 'grid_import': .4/3600,
                 'grid_export': .2/3600, 'battery_charge': 300, 'battery_discharge': 300,
                 'soc': -.01/60, 'heating_electricity': .1/3600, 'water_electricity': .05/3600,
                 'heating_heat': .3/3600, 'water_heat': .15/3600}
        self.fixture.push_intervals(self.start, 3, rates=rates, missing=('household', 2))
        # July import is .24; the expired export price carries forward at .075.
        # Benefit uses two COMMON minutes, while standalone imports cover three.
        expected = {'specific_yield': .075/8.4, 'battery_inventory_change': -.00345,
                    'heatpump_electricity': .0075, 'heatpump_ratio': 3,
                    'import_cost': .0048, 'export_revenue': .00075,
                    'avoided_cost': .0048, 'solar_battery_benefit': .0053,
                    'net_grid_cost': .00405, 'heatpump_reference_cost': .0018}
        for key, value in expected.items():
            with self.subTest(metric=key):
                _, results = self.panel(key)
                self.assertAlmostEqual(float(results['A'][0]['value'][1]), value)
                self.assertEqual(float(results['A_missing'][0]['value'][1]),
                                 60 if key in ('avoided_cost', 'solar_battery_benefit') else 0)

    def test_export_revenue_cannot_hide_a_negative_avoided_purchase_balance(self):
        self.fixture.push_intervals(self.start, 3, rates={
            'household': 1000, 'grid_import': 2/3600, 'grid_export': 4/3600})
        _, results = self.panel('solar_battery_benefit')
        self.assertTrue(math.isnan(float(results['A'][0]['value'][1])))
        self.assertEqual(float(results['A_missing'][0]['value'][1]), 0)

    @unittest.skipUnless(os.environ.get('GRAFANA_TEST_HOME') and os.environ.get('CHROMIUM_TEST_BINARY'),
                         'set Grafana and Chromium binaries for observed-card browser acceptance')
    def test_partial_card_displays_value_qualification_and_missing_time(self):
        from period_browser import grafana
        from playwright.sync_api import sync_playwright, expect
        self.fixture.push_intervals(self.start, 3, rates={'household': 1000}, missing=('household', 2))
        dashboard = render_dashboard(template('home.json'), self.fixture.installation)
        with grafana([dashboard], self.fixture.base) as (base, _), sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ['CHROMIUM_TEST_BINARY'], headless=True)
            try:
                page = browser.new_page(viewport={'width': 1440, 'height': 1000})
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base+'/') else route.abort())
                url = base + f'/d/home-energy?from={int(self.start*1000)}&to={int((self.start+180)*1000)}'
                page.goto(url+'&viewPanel=1', wait_until='networkidle', timeout=120000)
                expect(page.locator('body')).to_contain_text('33.33 Wh', timeout=60000)
                expect(page.locator('body')).to_contain_text('Partial · Validated')
                expect(page.locator('body')).to_contain_text('Missing time')
                expect(page.locator('body')).to_contain_text('1.0 min')
                # No ratio denominator/history: context cannot replace the missing value.
                page.goto(url+'&viewPanel=3', wait_until='networkidle', timeout=120000)
                expect(page.locator('body')).to_contain_text('Unavailable', timeout=60000)
                expect(page.locator('body')).to_contain_text('Missing time')
                page.set_viewport_size({'width': 390, 'height': 844})
                page.goto(url+'&viewPanel=1', wait_until='networkidle', timeout=120000)
                expect(page.locator('body')).to_contain_text('Partial · Validated', timeout=60000)
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 410)
            finally:
                browser.close()

    def test_no_history_is_unavailable_not_zero_and_reports_missing_duration(self):
        _, results = self.panel('household')
        self.assertTrue(math.isnan(float(results['A'][0]['value'][1])))
        self.assertEqual(results['A'][0]['metric']['coverage'], 'Unavailable')
        self.assertEqual(float(results['A_missing'][0]['value'][1]), 180)


if __name__ == '__main__':
    unittest.main()
