"""Tests for the eMASS metrics builder. Run from the site root:

    python3 -m unittest discover -s tests -p 'test_*.py'

Uses the FAKE dashboard data in tests/fixtures/emass (no network, no real systems).
"""
import copy
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts', 'emass'))
import build_metrics as b  # noqa: E402
import mapping  # noqa: E402
from emass_client import EmassClient, EmassError, FixtureClient  # noqa: E402

FIXTURES = os.path.join(ROOT, 'tests', 'fixtures', 'emass')
NOW = dt.datetime(2026, 12, 18, 17, 30, tzinfo=dt.timezone.utc)  # 12:30 PM Eastern
REPORT_DATE = dt.date(2026, 12, 18)


def config():
    with open(b.DEFAULT_CONFIG, encoding='utf-8') as fh:
        return json.load(fh)


def history():
    with open(os.path.join(ROOT, 'data', 'manual', 'metrics.json'), encoding='utf-8') as fh:
        return json.load(fh)


class Args:
    def __init__(self, hist, out, fixtures=FIXTURES, strict=False, no_save=False):
        self.config, self.gitlab, self.history, self.out = b.DEFAULT_CONFIG, False, hist, out
        self.fixtures, self.strict, self.no_save = fixtures, strict, no_save


class MappingTest(unittest.TestCase):
    def setUp(self):
        client = FixtureClient(FIXTURES)
        rows = {n: client.dashboard(n) for n in mapping.DASHBOARDS}
        self.d, self.report = mapping.derive(rows, config(), REPORT_DATE, b.eastern_tz())
        self.e = self.d['enterprise']

    def test_systems_and_authorizations(self):
        self.assertEqual(self.e['totalSystems'], 7)  # Guest and Decommissioned excluded
        self.assertEqual(self.e['authorizationStatus'], {'Not Authorized': 1, 'Valid': 4, 'Expired': 1})
        self.assertEqual(self.e['expiringAuthorizations'], {'0-60': 1, '61-90': 1, '91-120': 0, '121-150': 1, '151-180': 0})
        self.assertEqual(self.e['systemsByOverallRisk'],
                         {'Unassigned': 1, 'Very Low': 1, 'Low': 1, 'Moderate': 2, 'High': 1, 'Very High': 1})
        self.assertEqual(self.d['portfolio']['highRiskSystems'], 2)

    def test_workflows(self):
        self.assertEqual(self.e['workflowsInQueue'], {'NIPR': 4})
        self.assertEqual(self.e['workflowsByStage'], {'ISO/PM': 1, 'ISSM': 1, 'AO': 1})

    def test_controls_exclude_other_systems(self):
        self.assertEqual(self.e['controlCompliance'], {'Compliant': 150, 'Non-Compliant': 15, 'Not Applicable': 30, 'Unassessed': 35})

    def test_poam_aging_and_severity(self):
        self.assertEqual(self.d['poam'], {'totalOpen': 8, 'overdue': 3, 'dueWithin30Days': 1,
                                          'bySeverity': {'CAT I': 2, 'CAT II': 3, 'CAT III': 2}})
        self.assertEqual(self.e['expiredPoams'], {'1-89': 2, '>=90': 1})
        self.assertEqual(self.e['expiringPoams'], {'0-30': 1, '31-60': 1, '61-90': 1})  # extension date wins
        self.assertEqual(self.d['trendPoint'], {'month': '2026-12', 'Low': 2, 'Moderate': 2, 'High': 2, 'Very High': 1})
        self.assertEqual(self.e['overduePoamLeaderboard'], [{'system': 'SAMPLE-ALPHA', 'overdue': 2}, {'system': 'SAMPLE-DELTA', 'overdue': 1}])

    def test_unmapped_values_are_reported(self):
        self.assertEqual(dict(self.report['unmapped']['Authorization Status']), {'Some New Status': 1})
        self.assertEqual(dict(self.report['unmapped']['Location in PAC']), {'SCA-V': 1})
        self.assertIn('Unmapped values', b.summarize(self.report))

    def test_publish_switches(self):
        cfg = config()
        cfg['publish']['overduePoamLeaderboard'] = False
        cfg['publish']['systemList'] = False
        client = FixtureClient(FIXTURES)
        d, _ = mapping.derive({n: client.dashboard(n) for n in mapping.DASHBOARDS}, cfg, REPORT_DATE, b.eastern_tz())
        self.assertNotIn('overduePoamLeaderboard', d['enterprise'])
        self.assertNotIn('systems', d)

    def test_matcher(self):
        m = mapping.Matcher(config()['authorizationStatus'], {'x': mapping.Counter()}, 'x')
        self.assertEqual(m.match('  authorization to operate   (ATO) '), 'Valid')
        self.assertEqual(m.match('ATO'), 'Valid')
        self.assertEqual(m.match('DATO'), 'Not Authorized')
        self.assertIsNone(m.match('Something else'))

    def test_dates(self):
        tz = b.eastern_tz()
        self.assertEqual(mapping.to_date('1798218000', tz), dt.date(2026, 12, 25))
        self.assertEqual(mapping.to_date('1798218000000', tz), dt.date(2026, 12, 25))
        self.assertEqual(mapping.to_date('12/25/2026', tz), dt.date(2026, 12, 25))
        self.assertIsNone(mapping.to_date('-', tz))


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.hist = os.path.join(self.tmp, 'history.json')
        self.out = os.path.join(self.tmp, 'out.json')
        shutil.copy(os.path.join(ROOT, 'data', 'manual', 'metrics.json'), self.hist)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def load(self, path):
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)

    def test_end_to_end_output_passes_site_validators(self):
        self.assertEqual(b.run(Args(self.hist, self.out), env={}, now=NOW), 0)
        out = self.load(self.out)
        self.assertEqual(out['source']['status'], 'ok')
        self.assertNotIn('sampleData', out)
        snap = out['snapshots'][-1]
        self.assertEqual(snap['reportingDate'], '2026-12-18')
        self.assertTrue(snap['poam']['systemCountsComplete'])
        if shutil.which('node'):
            js = ("const d=require(process.argv[1]);require('./assets/js/metrics.js').validate(d);"
                  "require('./assets/js/enterprise-metrics.js').validate(d);")
            subprocess.run(['node', '-e', js, self.out], cwd=ROOT, check=True)

    def test_no_finding_level_text_is_published(self):
        b.run(Args(self.hist, self.out), env={}, now=NOW)
        with open(self.out, encoding='utf-8') as fh:
            text = fh.read()
        for leaked in ('must never be published', 'Example, Person', '9001', 'GUEST-SYSTEM', 'RETIRED-SYSTEM'):
            self.assertNotIn(leaked, text)

    def test_manual_fields_carry_forward_and_same_day_pull_replaces(self):
        before = self.load(self.hist)
        latest = max(before['snapshots'], key=lambda s: s['reportingDate'])
        b.run(Args(self.hist, self.out), env={}, now=NOW)
        b.run(Args(self.hist, self.out), env={}, now=NOW + dt.timedelta(hours=1))
        out = self.load(self.out)
        dates = [s['reportingDate'] for s in out['snapshots']]
        self.assertEqual(dates.count('2026-12-18'), 1)
        snap = out['snapshots'][-1]
        self.assertEqual(snap['workforce'], latest['workforce'])
        self.assertEqual(snap.get('cyberTaskOrders'), latest.get('cyberTaskOrders'))
        self.assertEqual(snap['enterprise']['workflowsInQueue']['SIPR'], latest['enterprise']['workflowsInQueue']['SIPR'])
        self.assertEqual(snap['enterprise']['workflowsInQueue']['NIPR'], 4)
        self.assertEqual(snap['enterprise']['vulnerabilityTrend'][-1]['month'], '2026-12')

    def test_failed_pull_publishes_last_good_data_marked_stale(self):
        b.run(Args(self.hist, self.out), env={}, now=NOW)
        good = self.load(self.hist)
        rc = b.run(Args(self.hist, self.out, fixtures=os.path.join(self.tmp, 'missing')), env={},
                   now=NOW + dt.timedelta(hours=18))
        self.assertEqual(rc, 0)
        out = self.load(self.out)
        self.assertEqual(out['source']['status'], 'stale')
        self.assertEqual(out['source']['lastSuccessAt'], good['source']['lastSuccessAt'])
        self.assertEqual(out['snapshots'], good['snapshots'])
        self.assertEqual(self.load(self.hist), good)  # history not overwritten by a failed pull
        self.assertEqual(b.run(Args(self.hist, self.out, fixtures=os.path.join(self.tmp, 'missing'), strict=True),
                               env={}, now=NOW), 1)

    def test_missing_org_id_is_a_stale_pull_not_a_crash(self):
        rc = b.run(Args(self.hist, self.out, fixtures=None), env={}, now=NOW)
        self.assertEqual(rc, 0)
        self.assertEqual(self.load(self.out)['source']['status'], 'stale')

    def test_prune_keeps_recent_daily_and_weekly_history(self):
        snaps = [{'reportingDate': (REPORT_DATE - dt.timedelta(days=i)).isoformat()} for i in range(120)]
        kept = b.prune(snaps, REPORT_DATE, 35)
        recent = [s for s in kept if s['reportingDate'] >= (REPORT_DATE - dt.timedelta(days=35)).isoformat()]
        self.assertEqual(len(recent), 36)
        older = [s['reportingDate'] for s in kept if s not in recent]
        weeks = [dt.date.fromisoformat(d).isocalendar()[:2] for d in older]
        self.assertEqual(len(weeks), len(set(weeks)))
        self.assertLess(len(kept), 60)

    def test_structure_check_rejects_unknown_buckets(self):
        data = history()
        bad = copy.deepcopy(data)
        bad['snapshots'][-1]['enterprise'] = {'workflowsByStage': {'SCA': 3}}
        with self.assertRaises(ValueError):
            b.check_structure(bad)
        b.check_structure(data)


class ClientTest(unittest.TestCase):
    def test_requires_certificate_and_key(self):
        with self.assertRaises(EmassError):
            EmassClient('https://emass.example.mil', 'key', None)
        with self.assertRaises(EmassError):
            EmassClient.from_env({'EMASS_BASE_URL': 'https://emass.example.mil', 'EMASS_API_KEY': 'k',
                                  'EMASS_CERT_FILE': '/nonexistent/cert.pem'})

    def test_gitlab_store_url_is_encoded(self):
        s = b.GitLabFileStore('https://gitlab.example.mil/api/v4', 'cyber/ccoe-metrics-data', 'metrics.json', 'main', 't')
        self.assertEqual(s.base, 'https://gitlab.example.mil/api/v4/projects/cyber%2Fccoe-metrics-data/repository/files/metrics.json')


if __name__ == '__main__':
    unittest.main()
