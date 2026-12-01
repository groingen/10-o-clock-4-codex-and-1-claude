import tempfile
import unittest
from pathlib import Path

from server.db import connect, init_db
from server.metrics import baseline_for, cents, cost_bridge, days_in_month, summary


class CalculationTest(unittest.TestCase):
    def bridge(self, q0, p0, q1, p1):
        def observation(q, p):
            return {'usage': q, 'rate': p, 'cents': cents(q, p) if p is not None else None}
        return cost_bridge(observation(q1, p1), observation(q0, p0))

    def test_cost_bridge_example(self):
        # 1000 kWh * 7 RUB -> 1350 kWh * 8 RUB; volume first.
        bridge = self.bridge(1000000, 70000, 1350000, 80000)
        self.assertEqual(bridge['volume_cents'], 245000)
        self.assertEqual(bridge['tariff_cents'], 135000)
        self.assertEqual(bridge['delta_cents'], 380000)
        self.assertEqual(bridge['rounding_cents'], 0)

    def test_tariff_only_is_not_volume_growth(self):
        bridge = self.bridge(1000000, 70000, 1000000, 80000)
        self.assertEqual(bridge['volume_cents'], 0)
        self.assertEqual(bridge['tariff_cents'], 100000)

    def test_bridge_reconciles_signed_small_and_zero_values(self):
        for q0, p0, q1, p1 in [(1, 50000, 3, 25000), (1350000, 80000, 1000000, 70000),
                               (0, 70000, 1000, 0), (1000, 0, 0, 70000)]:
            with self.subTest(values=(q0, p0, q1, p1)):
                b = self.bridge(q0, p0, q1, p1)
                self.assertEqual(b['delta_cents'], sum(b[k] for k in ('volume_cents', 'tariff_cents', 'rounding_cents')))
                self.assertLessEqual(abs(b['rounding_cents']), 1)
        self.assertIsNone(self.bridge(1000, None, 1000, 70000))

    def baseline(self, quantities, month):
        return baseline_for(lambda site, rid, key: {'usage': quantities.get(key)}, {}, 1, month)

    def test_leap_year_baseline(self):
        b = self.baseline({'2024-02': 29000}, '2025-02')
        self.assertEqual(b['value'], 28000)
        self.assertEqual(b['samples'], [{'month': '2024-02', 'usage': 29000, 'days': 29}])

    def test_recent_median_uses_daily_rates(self):
        b = self.baseline({'2026-01': 31000, '2026-02': 28000, '2026-03': 31000}, '2026-04')
        self.assertEqual(b['value'], 30000)
        self.assertEqual(b['confidence'], 'low')
        self.assertIsNone(self.baseline({'2026-03': 31000}, '2026-04'))


class SummaryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'test.db'
        init_db(path, with_demo=False)
        self.db = connect(path)
        self.addCleanup(self.db.close)
        self.db.executemany('INSERT INTO sites(id,code,name,region,city,address,area,floors,hours,responsible,type_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                            [(sid, str(sid), str(sid), 'R', 'C', 'A', 100, 1, '9-18', 'X', 5) for sid in (1, 2)])
        self.db.execute("INSERT INTO tariffs VALUES ('R',1,'2024-01',70000)")
        self.sites = list(self.db.execute('SELECT * FROM sites'))
        self.resources = list(self.db.execute("SELECT * FROM catalog WHERE kind='resource'"))

    def readings(self, sid, month, quantity):
        from server.db import shift_month
        self.db.execute('INSERT OR REPLACE INTO readings VALUES (?,1,?,0,NULL)', (sid, shift_month(month, -1)))
        self.db.execute('INSERT OR REPLACE INTO readings VALUES (?,1,?,?,NULL)', (sid, month, quantity))

    def report(self, month='2026-10', sites=None):
        return summary(self.db, self.sites if sites is None else sites, self.resources, month, 1)

    def test_increase_is_diagnostic_not_savings(self):
        self.readings(1, '2025-10', 1000000)
        self.readings(1, '2026-10', 1350000)
        alert = self.report()['alerts'][0]
        self.assertEqual(alert['difference_cents'], 245000)
        self.assertEqual(alert['status'], 'investigate')
        self.assertEqual(alert['month'], '2026-10')
        self.assertIn('weather', alert['missing_data'])
        self.assertIn('attendance', alert['missing_data'])
        for key in ('savings_cents', 'payback_months', 'verified_savings_cents'):
            self.assertIsNone(alert['recommendation'][key])
        self.assertEqual(alert['id'], alert['recommendation']['overlap_group'])
        self.assertEqual(len({a['id'] for a in self.report()['alerts']}), len(self.report()['alerts']))

    def test_drop_is_not_claimed_as_savings(self):
        self.readings(1, '2025-10', 1000000)
        self.readings(1, '2026-10', 0)
        alert = self.report()['alerts'][0]
        self.assertEqual((alert['kind'], alert['percent'], alert['excess']), ('decrease', -100, 0))
        self.assertEqual(alert['difference_cents'], -700000)
        self.assertIsNone(alert['cents'])

    def test_growth_from_zero_has_no_infinite_percentage(self):
        self.readings(1, '2025-10', 0)
        self.readings(1, '2026-10', 1000)
        alert = self.report()['alerts'][0]
        self.assertEqual(alert['kind'], 'increase')
        self.assertIsNone(alert['percent'])

    def test_missing_tariff_and_visitors_stay_unknown(self):
        self.readings(1, '2025-10', 1000)
        self.readings(1, '2026-10', 2000)
        self.db.execute('DELETE FROM tariffs')
        self.db.execute("INSERT INTO attendance VALUES (1,'2026-10',0)")
        result = self.report()
        self.assertIsNone(result['rows'][0]['per_visitor'])
        self.assertIsNone(result['rows'][0]['cost_bridge'])
        self.assertIsNone(result['alerts'][0]['difference_cents'])
        self.assertIn('tariff', result['alerts'][0]['missing_data'])

    def test_chart_fixed_cohort_and_scope(self):
        for sid in (1, 2):
            for i, month in enumerate(['2026-04', '2026-05', '2026-06', '2026-07', '2026-08', '2026-09', '2026-10']):
                self.db.execute('INSERT INTO readings VALUES (?,1,?,?,NULL)', (sid, month, i * 1000))
        self.db.execute("DELETE FROM readings WHERE site_id=2 AND month='2026-09'")
        report = self.report()
        self.assertEqual(report['series_cohort_count'], 1)
        self.assertEqual([v['value'] for v in report['series']], [1000] * 6)
        self.assertEqual([v['count'] for v in report['series']], [1] * 6)
        self.assertEqual(report['series'][0]['available_count'], 2)
        self.assertEqual(report['covered'], 1)
        limited = self.report(sites=[self.sites[1]])
        self.assertEqual(limited['series_cohort_count'], 0)
        self.assertTrue(all(v['value'] is None for v in limited['series']))
        self.assertTrue(all(a['site']['id'] == 2 for a in limited['alerts']))

    def test_month_duration_does_not_change_daily_metric(self):
        for month, value in [('2026-01', 0), ('2026-02', 28000), ('2026-03', 59000)]:
            self.db.execute('INSERT INTO readings VALUES (1,1,?,?,NULL)', (month, value))
        report = self.report('2026-03')
        row = report['rows'][0]
        self.assertAlmostEqual(row['daily_change'], 0)
        self.assertAlmostEqual(report['daily_change'], 0)
        self.assertGreater(row['change'], 10)
        self.assertAlmostEqual(row['per_area'], .31)
