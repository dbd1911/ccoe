"""Turn eMASS org-level dashboard rows into the site's aggregate metrics.

Only totals and bucket counts leave this module. POA&M descriptions, IDs,
POCs and other finding-level fields are read to count items and are never
copied into the output.

Dashboards used (all read-only, org-level):
  system-status-details             systems, authorization status, ATD, risk, PAC location
  system-control-compliance-summary control compliance counts per system
  system-poam-details               POA&M items (status, due dates, severities)
"""
import datetime as dt
import re
from collections import Counter

DASHBOARDS = ('system-status-details', 'system-control-compliance-summary', 'system-poam-details')

EXPIRING_BUCKETS = [('0-60', 0, 60), ('61-90', 61, 90), ('91-120', 91, 120), ('121-150', 121, 150), ('151-180', 151, 180)]
EXPIRING_POAM_BUCKETS = [('0-30', 0, 30), ('31-60', 31, 60), ('61-90', 61, 90)]
RISK_LEVELS = ['Unassigned', 'Very Low', 'Low', 'Moderate', 'High', 'Very High']
AUTH_BUCKETS = ['Not Authorized', 'Valid', 'Expired']
COMPLIANCE_FIELDS = {'Compliant': 'Compliant Controls', 'Non-Compliant': 'Non-Compliant Controls',
                     'Not Applicable': 'Not Applicable Controls', 'Unassessed': 'Unassessed Controls'}


def norm(v):
    return re.sub(r'\s+', ' ', str(v if v is not None else '')).strip().casefold()


def blank(v):
    return norm(v) in ('', '-', 'n/a', 'null', 'none')


class Matcher:
    """Maps free-text eMASS values to buckets using the editable config lists."""

    def __init__(self, table, unmapped, label):
        self.table, self.unmapped, self.label = table, unmapped, label

    def match(self, value):
        v = norm(value)
        for bucket, entries in self.table.items():
            if bucket.startswith('_') and bucket != '_excludeFromCounts':
                continue
            for entry in entries:
                e = norm(entry)
                acronym = re.search(r'\(([^)]+)\)\s*$', e)
                if v == e or (acronym and v == acronym.group(1)):
                    return bucket
        self.unmapped[self.label][str(value).strip()] += 1
        return None

    def match_prefix(self, value):
        """Like match, but also accepts values such as 'ISSM - Review' that start with an entry."""
        v = norm(value)
        best = None
        for bucket, entries in self.table.items():
            for entry in entries:
                e = norm(entry)
                if v == e or re.match(re.escape(e) + r'(\b|$)', v):
                    if best is None or len(e) > best[1]:
                        best = (bucket, len(e))
        if best:
            return best[0]
        self.unmapped[self.label][str(value).strip()] += 1
        return None


def to_int(v):
    if v is None:
        return None
    s = str(v).strip().replace(',', '').rstrip('%')
    if re.fullmatch(r'-?\d+(\.\d+)?', s):
        return int(float(s))
    return None


def to_date(v, tz):
    """eMASS dashboards send dates as Unix-epoch seconds in strings; accept common text forms too."""
    if blank(v):
        return None
    s = str(v).strip()
    if re.fullmatch(r'\d{9,13}', s):
        n = int(s)
        if n > 10 ** 11:
            n //= 1000
        return dt.datetime.fromtimestamp(n, tz).date()
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%d-%b-%Y', '%b %d, %Y', '%Y-%m-%dT%H:%M:%S'):
        try:
            return dt.datetime.strptime(s[:19] if 'T' in s else s, fmt).date()
        except ValueError:
            continue
    return None


def bucket_days(days, buckets):
    for name, lo, hi in buckets:
        if lo <= days <= hi:
            return name
    return None


def derive(rows, config, report_date, tz):
    """Return (derived_fields, report). derived_fields only holds what eMASS supplies."""
    unmapped = {k: Counter() for k in ('Authorization Status', 'Overall Risk Score', 'Location in PAC',
                                        'POA&M Raw Severity', 'POA&M Severity')}
    auth = Matcher(config['authorizationStatus'], unmapped, 'Authorization Status')
    risk = Matcher(config['overallRisk'], unmapped, 'Overall Risk Score')
    stage = Matcher(config['workflow']['stages'], unmapped, 'Location in PAC')
    raw_sev = Matcher(config['poam']['rawSeverity'], unmapped, 'POA&M Raw Severity')
    trend_sev = Matcher(config['poam']['trendSeverity'], unmapped, 'POA&M Severity')
    excluded_types = {norm(t) for t in config.get('excludeRegistrationTypes', [])}
    not_in_wf = {norm(t) for t in config['workflow']['notInWorkflow']}
    open_statuses = {norm(s) for s in config['poam']['openStatuses']}
    report = {'systemsRead': 0, 'systemsCounted': 0, 'excluded': Counter(), 'unmapped': unmapped,
              'poamItemsRead': 0, 'openPoamItems': 0, 'openPoamWithoutDueDate': 0, 'atdMissing': 0}

    # ---- systems -------------------------------------------------------
    systems = {}
    for r in rows['system-status-details']:
        report['systemsRead'] += 1
        sid = str(r.get('System ID', '')).strip()
        if not sid:
            report['excluded']['missing System ID'] += 1
            continue
        if norm(r.get('Registration Type')) in excluded_types:
            report['excluded']['registration type ' + str(r.get('Registration Type')).strip()] += 1
            continue
        bucket = auth.match(r.get('Authorization Status'))
        if bucket == '_excludeFromCounts':
            report['excluded']['status ' + str(r.get('Authorization Status')).strip()] += 1
            continue
        systems[sid] = (r, bucket)
    report['systemsCounted'] = len(systems)

    auth_counts = {b: 0 for b in AUTH_BUCKETS}
    risk_counts = {b: 0 for b in RISK_LEVELS}
    expiring = {b[0]: 0 for b in EXPIRING_BUCKETS}
    stages = {b: 0 for b in config['workflow']['stages']}
    in_queue = 0
    ato_dates = {}
    for sid, (r, bucket) in systems.items():
        if bucket in auth_counts:
            auth_counts[bucket] += 1
        level = 'Unassigned' if blank(r.get('Overall Risk Score')) else (risk.match(r.get('Overall Risk Score')) or 'Unassigned')
        risk_counts[level] += 1
        if bucket == 'Valid':
            days = to_int(r.get('Days to ATD'))
            if days is None:
                atd = to_date(r.get('ATD'), tz)
                days = (atd - report_date).days if atd else None
            if days is None:
                report['atdMissing'] += 1
            else:
                ato_dates[sid] = (report_date + dt.timedelta(days=days)).isoformat()
                b = bucket_days(days, EXPIRING_BUCKETS)
                if b:
                    expiring[b] += 1
        loc = r.get('Location in PAC')
        if norm(loc) not in not_in_wf:
            in_queue += 1
            s = stage.match_prefix(loc)
            if s:
                stages[s] += 1

    # ---- control compliance -------------------------------------------
    compliance = {k: 0 for k in COMPLIANCE_FIELDS}
    for r in rows['system-control-compliance-summary']:
        if str(r.get('System ID', '')).strip() in systems:
            for k, field in COMPLIANCE_FIELDS.items():
                compliance[k] += to_int(r.get(field)) or 0

    # ---- POA&M items ----------------------------------------------------
    total_open = overdue = 0
    expired = {'1-89': 0, '>=90': 0}
    expiring_poams = {b[0]: 0 for b in EXPIRING_POAM_BUCKETS}
    by_cat = {k: 0 for k in config['poam']['rawSeverity']}
    by_level = {k: 0 for k in config['poam']['trendSeverity']}
    overdue_by_system = Counter()
    open_by_system = Counter()
    for r in rows['system-poam-details']:
        report['poamItemsRead'] += 1
        sid = str(r.get('System ID', '')).strip()
        if sid not in systems or norm(r.get('POA&M Item Status')) not in open_statuses:
            continue
        total_open += 1
        open_by_system[sid] += 1
        cat = raw_sev.match(r.get('Raw Severity')) if not blank(r.get('Raw Severity')) else None
        if cat:
            by_cat[cat] += 1
        lvl = trend_sev.match(r.get('Severity')) if not blank(r.get('Severity')) else None
        if lvl:
            by_level[lvl] += 1
        due = to_date(r.get('Extension Date'), tz) or to_date(r.get('Scheduled Completion Date'), tz)
        if not due:
            report['openPoamWithoutDueDate'] += 1
            continue
        days = (due - report_date).days
        if days < 0:
            overdue += 1
            expired['1-89' if -days <= 89 else '>=90'] += 1
            overdue_by_system[sid] += 1
        else:
            b = bucket_days(days, EXPIRING_POAM_BUCKETS)
            if b:
                expiring_poams[b] += 1
    report['openPoamItems'] = total_open

    enterprise = {
        'totalSystems': len(systems),
        'workflowsInQueue': {config['workflow']['network']: in_queue},
        'workflowsByStage': stages,
        'authorizationStatus': auth_counts,
        'expiringAuthorizations': expiring,
        'systemsByOverallRisk': risk_counts,
        'controlCompliance': compliance,
        'expiredPoams': expired,
        'expiringPoams': expiring_poams,
    }
    pub = config.get('publish', {})
    name_field = pub.get('leaderboardNameField', 'System Acronym')
    display, seen = {}, Counter()
    for sid in sorted(systems, key=lambda x: (len(x), x)):
        r = systems[sid][0]
        name = str(r.get(name_field) or r.get('System Name') or 'System ' + sid).strip()
        seen[name] += 1
        display[sid] = name if seen[name] == 1 else '%s (ID %s)' % (name, sid)
    if pub.get('overduePoamLeaderboard'):
        board = [{'system': display[sid], 'overdue': n} for sid, n in overdue_by_system.most_common()]
        enterprise['overduePoamLeaderboard'] = board[:int(pub.get('leaderboardSize', 10))]

    derived = {
        'enterprise': enterprise,
        'trendPoint': {'month': report_date.strftime('%Y-%m'), **by_level},
        'portfolio': {
            'activeSystems': len(systems),
            'currentAuthorizations': auth_counts['Valid'],
            'expiredAuthorizations': auth_counts['Expired'],
            'highRiskSystems': risk_counts['High'] + risk_counts['Very High'],
        },
        'poam': {'totalOpen': total_open, 'overdue': overdue, 'dueWithin30Days': expiring_poams['0-30'],
                 'bySeverity': by_cat},
    }
    if pub.get('systemList'):
        derived['systems'] = [{'name': display[sid], 'atoExpiration': ato_dates.get(sid), 'openPoam': open_by_system[sid]}
                              for sid in sorted(systems, key=lambda x: display[x].casefold())]
    return derived, report
