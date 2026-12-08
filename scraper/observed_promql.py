"""Opt-in observed-subperiod headlines over existing accepted interval facts.

This does not change source freshness, recording rules, or complete-calendar
queries. Coverage is the intersection of the inputs used by a headline, not a
comparison of their aggregate durations. No energy is extrapolated or zero-filled.
"""
from dataclasses import dataclass
import json

from scraper.period_promql import PeriodQueries, _spans
from scraper.periods import SOURCES


class _ObservedWindow(PeriodQueries):
    """Reuse interval integration, clipping each input to common accepted bounds."""

    def __init__(self, dependencies, *, start, end, window):
        self.dependencies = tuple(sorted(dependencies))
        self.start, self.end, self.window, self.at = start, end, window, ''
        self.first = f'max without(metric) ({self.select("start_seconds")})'
        self.last = f'min without(metric) ({self.select("end_seconds")})'
        fields = ['start_seconds', 'end_seconds', 'rate']
        power = any(SOURCES[key].kind not in ('counter', 'soc') for key in self.dependencies)
        if power:
            fields += ['left', 'zero_seconds', 'shape']
        all_fields = self.select('((start|end|zero)_seconds|left|rate|shape)' if power else '((start|end)_seconds|rate)')
        # Every field actually used by integration must be finite, unique and
        # from the same recording evaluation. Unused right/threshold fields do
        # not establish observation coverage and need not be scanned.
        unique = f'count by(__name__,metric,provenance) ({all_fields} < Inf > -Inf) == 1'
        whole = f'count by(metric,provenance) ({unique}) == {len(fields)}'
        # timestamp() must receive a RAW selector: applying label_replace first
        # would return evaluation time, disguising old lookback fields as fresh.
        # Label each field only AFTER extracting its original sample timestamp.
        stamps = ' or '.join(f'label_replace(timestamp({self.select(field)}), "field", "{i}", "", "")'
                             for i, field in enumerate(fields))
        aligned = f'stddev by(metric,provenance) ({stamps}) == 0'
        settled = f'count without(metric) (({whole}) and ({aligned})) == {len(self.dependencies)}'
        fresh = f'min without(metric) (timestamp({self.select("end_seconds")})) > time() - 60'
        self.duration = f'clamp_min(clamp_max({self.last}, {end}) - clamp_min({self.first}, {start}), 0)'
        # A surviving amount now proves positive covered time, including when
        # its observed energy is genuinely zero. Do not rescan coverage merely
        # to qualify every value a second time.
        self.mask = f'({settled}) and ({fresh}) and ({self.duration} > 0)'

    def select(self, field):
        return ('{__name__=~"smarthome_(period|legacy)_v1_' + field + '",metric=~'
                + json.dumps('|'.join(self.dependencies)) + '}')

    def _bounds(self, key, low=None, high=None):
        if len(self.dependencies) == 1:
            return super()._bounds(key, low, high)
        # Restore the source's metric label for its existing linear integral.
        # Same-provenance intersections avoid double counting at legacy cutoffs;
        # unmatched transition slivers stay missing, never assumed aligned.
        a = f'label_replace(clamp_min({self.first}, {self.start}), "metric", "{key}", "", "")'
        b = f'label_replace(clamp_max({self.last}, {self.end}), "metric", "{key}", "", "")'
        if low is not None:
            a = f'clamp_min({a}, {low})'
        if high is not None:
            b = f'clamp_max({b}, {high})'
        return self._record(key, 'start_seconds'), self._record(key, 'end_seconds'), a, b

    def integral(self, key, low=None, high=None):
        return f'sum without(metric) ({self._piece(key, SOURCES[key], low, high)})'

    def _sum(self, expression):
        return f'sum(sum_over_time((({expression}) and ({self.mask}))[{self.window}:60s]))'

    def context(self):
        covered = self._sum(self.duration)
        legacy = self._sum(f'({self.duration}) and (group without(metric) ({self.select("end_seconds")[:-1]},provenance="legacy_estimate"}}))')
        return {
            'coverage': covered,
            'missing_seconds': f'clamp_min(vector({self.end} - {self.start}) - (({covered}) or on() vector(0)), 0)',
            'complete': f'({covered} >= bool ({self.end} - {self.start} - 0.001))',
            # This flag alone does not assert that any observations exist.
            'legacy_used': f'(({legacy} or on() vector(0)) > bool 0)',
            'telemetry_status': f'(1 + (({legacy} or on() vector(0)) > bool 0)) and ({covered} > 0)',
            'observed_until': f'max(max_over_time(((clamp_max({self.last}, {self.end})) and ({self.mask}) and ({self.duration} > 0))[{self.window}:60s]))',
        }


@dataclass(frozen=True)
class _Recipe:
    # Each term is (coefficient, source key, optional tariff kind).
    terms: tuple
    denominator: tuple = ()
    factor: float = 1
    signed: bool = False


def _recipe(key, installation):
    def terms(*sources, price=None):
        return tuple((1, source, price) for source in sources)
    if key in SOURCES:
        return _Recipe(terms(key), signed=key == 'soc')
    if key == 'self_sufficiency':
        return _Recipe(((1, 'household', None), (-1, 'grid_import', None)), terms('household'), 100)
    if key == 'specific_yield':
        return _Recipe(terms('pv'), factor=1/float(installation.panel_kwp))
    if key == 'battery_inventory_change':
        return _Recipe(terms('soc'), factor=float(installation.usable_battery_kwh)/100, signed=True)
    if key.startswith('heatpump_') and key.removeprefix('heatpump_') in ('electricity', 'heat', 'aux_heat'):
        quantity = key.removeprefix('heatpump_')
        return _Recipe(terms('heating_'+quantity, 'water_'+quantity))
    if key in ('heating_ratio', 'water_ratio', 'heatpump_ratio'):
        purposes = ('heating', 'water') if key == 'heatpump_ratio' else (key.split('_')[0],)
        return _Recipe(terms(*(p+'_heat' for p in purposes)), terms(*(p+'_electricity' for p in purposes)))
    prices = {
        'import_cost': terms('grid_import', price='import'),
        'export_revenue': terms('grid_export', price='export'),
        'household_grid_baseline': terms('household', price='import'),
        'avoided_cost': ((1, 'household', 'import'), (-1, 'grid_import', 'import')),
        'solar_battery_benefit': ((1, 'household', 'import'), (-1, 'grid_import', 'import'), (1, 'grid_export', 'export')),
        'net_grid_cost': ((1, 'grid_import', 'import'), (-1, 'grid_export', 'export')),
        'heating_reference_cost': terms('heating_electricity', price='import'),
        'water_reference_cost': terms('water_electricity', price='import'),
        'heatpump_reference_cost': terms('heating_electricity', 'water_electricity', price='import'),
    }
    if key in prices:
        return _Recipe(prices[key], signed=key == 'net_grid_cost')
    raise ValueError('observed: unsupported metric')


class ObservedQueries:
    """Lazy, price-private native targets; strict PeriodQueries stays unchanged."""

    def __init__(self, installation, *, start='(${__from} / 1000)', end='(${__to} / 1000)', window='${__range_s}s'):
        self.installation = installation
        self.bounds = dict(start=start, end=end, window=window)
        self._cache = {}

    def fields(self, key):
        if key not in self._cache:
            recipe = _recipe(key, self.installation)
            dependencies = {source for _, source, _ in recipe.terms + recipe.denominator}
            q = _ObservedWindow(dependencies, **self.bounds)
            context = q.context()
            kinds = sorted({kind for _, _, kind in recipe.terms if kind is not None})
            spans = {kind: _spans(getattr(self.installation, kind+'_tariffs'), self.installation)
                     for kind in kinds}
            def amount(terms):
                pieces = []
                for coefficient, source, kind in terms:
                    if kind is None:
                        pieces.append(f'({q.integral(source)}) * {coefficient}')
                    else:
                        pieces.extend(f'({q.integral(source, low, high)}) * {coefficient * rate}'
                                      for low, high, rate, _ in spans[kind])
                return q._sum(' + '.join('('+p+')' for p in pieces))
            value = amount(recipe.terms)
            if recipe.denominator:
                denominator = amount(recipe.denominator)
                # Denominators are nonnegative accepted consumption/counter
                # energy. Zero divides to NaN/Inf, rejected by the finite gate;
                # evaluating this expensive integral twice adds no protection.
                value = f'({value}) / ({denominator})'
            value = f'({value}) * {recipe.factor}'
            if not recipe.signed:
                value = f'({value}) >= 0'
            context['metrics'] = f'({value}) < Inf > -Inf'
            if key == 'solar_battery_benefit':
                # Export revenue must not conceal an inconsistent negative
                # avoided-purchase component on these same common intervals.
                context['metrics'] += f' and (({amount(recipe.terms[:2])}) >= 0)'
            if kinds:
                # Preserve dated pricing and its independent confidence. Unknown
                # pre-tariff selections are not silently priced as free energy.
                known = f'vector({q.start}) >= {max(s[0][0] for s in spans.values())}'
                provisional = [f'((vector({q.end}) > bool {low}) * (vector({q.start}) < bool {high}))'
                               if high is not None else f'(vector({q.end}) > bool {low})'
                               for s in spans.values() for low, high, _, status in s if status == 'provisional']
                context['price_status'] = f'(1 + clamp_max(({" + ".join(provisional)}), 1)) and ({known})'
                context['metrics'] += f' and ({known})'
            self._cache[key] = context
        return self._cache[key]

    def target(self, key, *, ref_id='A', field='metrics'):
        expression = self.fields(key)[field]
        if field == 'observed_until':
            expression = f'({expression}) * 1000'
        return {'refId': ref_id, 'expr': expression, 'instant': True, 'range': False,
                'editorMode': 'code', 'legendFormat': key, 'format': 'time_series',
                'datasource': {'type': 'prometheus', 'uid': 'prometheus'}}
