#!/usr/bin/env python3
"""Build the site's metrics.json from eMASS (runs in the GitLab pipeline).

  1. Load the metrics history (all snapshots, including the hand-entered
     numbers eMASS does not have) from the private GitLab data project, or
     from a local file with --history.
  2. Pull the org-level eMASS dashboards and boil them down to totals.
  3. Write today's snapshot: eMASS fields are replaced, every other field is
     carried forward from the latest snapshot. A morning and an afternoon pull
     on the same day update the same snapshot.
  4. Save the history back (only after a successful pull) and write the file
     the site publishes.

If eMASS cannot be reached, the last good history is published unchanged
with a "stale" marker, so the site keeps showing numbers and says how old
they are. Pass --strict to make that a pipeline failure instead.

Examples
  Offline preview with example data:
    python3 scripts/emass/build_metrics.py --fixtures tests/fixtures/emass \
        --history data/manual/metrics.json --no-save --out /tmp/metrics.json
  First connection test once the NPE certificate is registered:
    python3 scripts/emass/build_metrics.py --check
  Pipeline (variables described in docs/EMASS-INTEGRATION.md):
    python3 scripts/emass/build_metrics.py --gitlab --out build/metrics.json
"""
import argparse
import copy
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from emass_client import EmassClient, EmassError, FixtureClient  # noqa: E402
import mapping  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, 'mapping-config.json')

# Field lists mirror the validators in assets/js/metrics.js and enterprise-metrics.js.
ENT_BUCKETS = {
    'workflowsInQueue': {'NIPR', 'SIPR'}, 'workflowsByStage': {'ISO/PM', 'ISSM', 'AO'},
    'authorizationStatus': {'Not Authorized', 'Valid', 'Expired'},
    'expiringAuthorizations': {'0-60', '61-90', '91-120', '121-150', '151-180'},
    'systemsByOverallRisk': {'Unassigned', 'Very Low', 'Low', 'Moderate', 'High', 'Very High'},
    'controlCompliance': {'Compliant', 'Non-Compliant', 'Not Applicable', 'Unassessed'},
    'expiredPoams': {'1-89', '>=90'}, 'expiringPoams': {'0-30', '31-60', '61-90'},
}
TREND_KEYS = {'month', 'Low', 'Moderate', 'High', 'Very High'}
SNAPSHOT_KEYS = {'reportingDate', 'portfolio', 'poam', 'workforce', 'systems', 'enterprise', 'cyberTaskOrders', 'performance'}
EMPTY_SNAPSHOT = {
    'portfolio': {'activeSystems': None, 'currentAuthorizations': None, 'expiredAuthorizations': None,
                  'assessmentQueue': None, 'highRiskSystems': None, 'authorizationDatesComplete': False},
    'poam': {'totalOpen': None, 'overdue': None, 'dueWithin30Days': None, 'systemCountsComplete': False,
             'bySeverity': {'CAT I': None, 'CAT II': None, 'CAT III': None}},
    'workforce': {'systemsPerIsso': None, 'systemsPerIssoTarget': None, 'assessorSaturationPercent': None,
                  'qualified8140Percent': None, 'firstPassAcceptancePercent': None, 'dcwfCodedPercent': None,
                  'inGraceWindow': None, 'inGraceWindowWithIdp': None, 'activeIdps': None},
    'systems': [],
}


def eastern_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo('America/New_York')
    except Exception:  # minimal images may ship without tz data
        return dt.timezone(dt.timedelta(hours=-5), 'ET')


# ---------------------------------------------------------------- storage
class FileStore:
    def __init__(self, path):
        self.path = path

    def load(self):
        with open(self.path, encoding='utf-8') as fh:
            return json.load(fh)

    def save(self, data, message):
        with open(self.path, 'w', encoding='utf-8') as fh:
            fh.write(dump(data))


class GitLabFileStore:
    """Reads/writes one JSON file in a private GitLab project through the REST API (no git needed)."""

    def __init__(self, api_url, project, path, branch, token):
        if not (api_url and project and token):
            raise SystemExit('METRICS_DATA_PROJECT and METRICS_DATA_TOKEN must be set for --gitlab')
        self.base = '%s/projects/%s/repository/files/%s' % (
            api_url.rstrip('/'), urllib.parse.quote(str(project), safe=''), urllib.parse.quote(path, safe=''))
        self.branch, self.token = branch, token

    def _call(self, method, url, body=None):
        req = urllib.request.Request(url, method=method, headers={'PRIVATE-TOKEN': self.token, 'Content-Type': 'application/json'},
                                     data=json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode('utf-8')

    def load(self):
        try:
            return json.loads(self._call('GET', self.base + '/raw?ref=' + urllib.parse.quote(self.branch)))
        except urllib.error.HTTPError as exc:
            raise SystemExit('Could not read the metrics history from the data project (HTTP %s)' % exc.code) from None

    def save(self, data, message):
        try:
            self._call('PUT', self.base, {'branch': self.branch, 'content': dump(data), 'commit_message': message})
        except urllib.error.HTTPError as exc:
            raise SystemExit('Could not save the metrics history to the data project (HTTP %s)' % exc.code) from None


def dump(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


# ---------------------------------------------------------------- merge
def merge(history, derived, report_date, config):
    out = copy.deepcopy(history)
    snaps = out.setdefault('snapshots', [])
    day = report_date.isoformat()
    today = next((s for s in snaps if s.get('reportingDate') == day), None)
    if today is None:
        latest = max(snaps, key=lambda s: s.get('reportingDate', '')) if snaps else None
        today = copy.deepcopy(latest) if latest else copy.deepcopy(EMPTY_SNAPSHOT)
        today['reportingDate'] = day
        snaps.append(today)
    for k, v in copy.deepcopy(EMPTY_SNAPSHOT).items():
        today.setdefault(k, v)

    today['portfolio'].update(derived['portfolio'])
    today['poam'].update(derived['poam'])
    # Never carry an older per-system list forward: either eMASS supplies it or it is left empty.
    rows = derived.get('systems', [])
    today['systems'] = rows
    complete = bool(rows) and len(rows) == derived['portfolio']['activeSystems']
    today['poam']['systemCountsComplete'] = complete
    today['portfolio']['authorizationDatesComplete'] = complete and all(r['atoExpiration'] for r in rows)

    ent = today.setdefault('enterprise', {})
    new = derived['enterprise']
    for k, v in new.items():
        if k == 'workflowsInQueue':  # keep hand-entered networks (e.g. SIPR) eMASS on this side cannot see
            ent[k] = {**(ent.get(k) or {}), **v}
        else:
            ent[k] = v
    if 'overduePoamLeaderboard' not in new:
        ent.pop('overduePoamLeaderboard', None)

    point = derived['trendPoint']
    trend = [r for r in ent.get('vulnerabilityTrend', []) if r.get('month') != point['month']] + [point]
    trend.sort(key=lambda r: r['month'])
    ent['vulnerabilityTrend'] = trend[-int(config['history']['trendMonths']):]

    out['snapshots'] = prune(snaps, report_date, int(config['history']['keepDailyDays']))
    out.pop('sampleData', None)
    return out


def prune(snaps, report_date, keep_daily_days):
    """Keep every snapshot from the last N days; older ones thin out to the last one of each week."""
    cutoff = (report_date - dt.timedelta(days=keep_daily_days)).isoformat()
    recent = [s for s in snaps if s['reportingDate'] >= cutoff]
    weekly = {}
    for s in sorted((s for s in snaps if s['reportingDate'] < cutoff), key=lambda s: s['reportingDate']):
        y, w, _ = dt.date.fromisoformat(s['reportingDate']).isocalendar()
        weekly[(y, w)] = s
    return sorted(list(weekly.values()) + recent, key=lambda s: s['reportingDate'])


# ---------------------------------------------------------------- checks
def check_structure(data):
    """Light Python twin of the site validators so a bad mapping never reaches the page."""
    if data.get('schemaVersion') != 1 or not isinstance(data.get('snapshots'), list):
        raise ValueError('schemaVersion must be 1 with a snapshots list')
    dates = [s.get('reportingDate') for s in data['snapshots']]
    if len(set(dates)) != len(dates):
        raise ValueError('duplicate reporting dates')

    def counts(obj, where):
        for k, v in obj.items():
            if isinstance(v, dict):
                counts(v, where + '.' + k)
            elif isinstance(v, bool) or k in ('system', 'month'):
                continue
            elif v is not None and not (isinstance(v, (int, float)) and v >= 0):
                raise ValueError('%s.%s must be a nonnegative number or null' % (where, k))

    for s in data['snapshots']:
        extra = set(s) - SNAPSHOT_KEYS
        if extra:
            raise ValueError('unsupported snapshot field(s): %s' % ', '.join(sorted(extra)))
        e = s.get('enterprise') or {}
        for k, allowed in ENT_BUCKETS.items():
            extra = set(e.get(k) or {}) - allowed
            if extra:
                raise ValueError('enterprise.%s has unsupported bucket(s): %s' % (k, ', '.join(sorted(extra))))
        for r in e.get('vulnerabilityTrend') or []:
            if set(r) - TREND_KEYS:
                raise ValueError('vulnerabilityTrend has unsupported field(s)')
        counts({k: v for k, v in e.items() if not isinstance(v, list)}, 'enterprise')
        p = s['poam']
        if p.get('totalOpen') is not None and (p.get('overdue') or 0) + (p.get('dueWithin30Days') or 0) > p['totalOpen']:
            raise ValueError('overdue + due within 30 days exceeds open POA&M items')


def summarize(report):
    lines = ['Systems read: %d, counted: %d' % (report['systemsRead'], report['systemsCounted'])]
    for why, n in sorted(report['excluded'].items()):
        lines.append('  excluded (%s): %d' % (why, n))
    lines.append('POA&M items read: %d, open: %d, open without a due date: %d' % (
        report['poamItemsRead'], report['openPoamItems'], report['openPoamWithoutDueDate']))
    if report['atdMissing']:
        lines.append('Authorized systems with no ATD/termination date: %d' % report['atdMissing'])
    gaps = {k: v for k, v in report['unmapped'].items() if v}
    if gaps:
        lines.append('Unmapped values (add them to scripts/emass/mapping-config.json):')
        for field, values in gaps.items():
            for value, n in values.most_common():
                lines.append('  %s: "%s" x%d' % (field, value, n))
    return '\n'.join(lines)


# ---------------------------------------------------------------- main
def pull(client, org_id, exclude_inherited):
    return {name: client.dashboard(name, org_id, exclude_inherited) for name in mapping.DASHBOARDS}


def run(args, env=None, now=None):
    env = os.environ if env is None else env
    tz = eastern_tz()
    now = now or dt.datetime.now(dt.timezone.utc)
    report_date = now.astimezone(tz).date()
    with open(args.config, encoding='utf-8') as fh:
        config = json.load(fh)

    if args.gitlab:
        store = GitLabFileStore(env.get('CI_API_V4_URL'), env.get('METRICS_DATA_PROJECT'),
                                env.get('METRICS_DATA_FILE') or 'metrics.json',
                                env.get('METRICS_DATA_BRANCH') or 'main', env.get('METRICS_DATA_TOKEN'))
    else:
        store = FileStore(args.history)
    history = store.load()
    check_structure(history)

    org_id = env.get('EMASS_ORG_ID') or ('1' if args.fixtures else None)
    previous_source = history.get('source') or {}
    try:
        if not org_id:
            raise EmassError('EMASS_ORG_ID is not set')
        client = FixtureClient(args.fixtures) if args.fixtures else EmassClient.from_env(env)
        rows = pull(client, org_id, (env.get('EMASS_EXCLUDE_INHERITED') or '').lower() == 'true')
        derived, report = mapping.derive(rows, config, report_date, tz)
        out = merge(history, derived, report_date, config)
        out['source'] = {'system': 'eMASS', 'status': 'ok', 'pulledAt': now.isoformat(timespec='seconds'),
                         'lastSuccessAt': now.isoformat(timespec='seconds')}
        check_structure(out)
        print(summarize(report))
        ok = True
    except (EmassError, KeyError, ValueError) as exc:
        print('eMASS pull failed: %s' % exc, file=sys.stderr)
        out = copy.deepcopy(history)
        out['source'] = {'system': 'eMASS', 'status': 'stale', 'pulledAt': now.isoformat(timespec='seconds'),
                         'lastSuccessAt': previous_source.get('lastSuccessAt')}
        ok = False

    if ok and not args.no_save:
        store.save(out, 'eMASS metrics pull %s' % now.astimezone(tz).strftime('%Y-%m-%d %H:%M %Z'))
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, 'w', encoding='utf-8') as fh:
            fh.write(dump(out))
        print('Wrote %s (%s)' % (args.out, out['source']['status']))
    return 0 if ok or not args.strict else 1


def check(args):
    """Connection test: confirms certificate + key work and shows row counts. Writes nothing."""
    org_id = os.environ.get('EMASS_ORG_ID') or ('1' if args.fixtures else None)
    try:
        if not org_id:
            raise EmassError('EMASS_ORG_ID is not set')
        client = FixtureClient(args.fixtures) if args.fixtures else EmassClient.from_env()
        client.test_connection()
        print('Connected to eMASS.')
        for name in mapping.DASHBOARDS:
            print('  %-36s %d rows' % (name, len(client.dashboard(name, org_id))))
    except EmassError as exc:
        print('Check failed: %s' % exc, file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group()
    src.add_argument('--gitlab', action='store_true', help='read/write history in the private GitLab data project')
    src.add_argument('--history', help='read/write history in this local file')
    ap.add_argument('--out', help='where to write the metrics.json the site publishes')
    ap.add_argument('--fixtures', help='read dashboards from saved JSON files instead of eMASS')
    ap.add_argument('--config', default=DEFAULT_CONFIG)
    ap.add_argument('--no-save', action='store_true', help='do not write the history back')
    ap.add_argument('--strict', action='store_true', help='exit 1 when eMASS cannot be reached')
    ap.add_argument('--check', action='store_true', help='connection test only')
    args = ap.parse_args(argv)
    if args.check:
        return check(args)
    if not (args.gitlab or args.history):
        ap.error('choose --gitlab or --history')
    return run(args)


if __name__ == '__main__':
    sys.exit(main())
