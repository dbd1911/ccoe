# eMASS metrics integration

The GitLab pipeline pulls eMASS dashboards on a schedule and publishes the
results as `data/manual/metrics.json`. Every page already loads that file
when it opens, so visitors always see the latest pull. Nothing in the browser
talks to eMASS, and no credential or eMASS data is ever stored in the GitHub
repository.

```
GitLab schedule (e.g. 6:30 AM + 12:30 PM ET)
  └─ emass_metrics job (scripts/emass/build_metrics.py)
       ├─ reads metrics history from the private data project
       ├─ calls eMASS (NPE certificate + API key)
       ├─ writes today's snapshot, saves history back
       └─ build/metrics.json ──► pages job copies it into the published site
```

If eMASS can't be reached, the last good numbers stay on the site with an
"eMASS refresh failed — showing data pulled …" badge. Otherwise the "As of"
lines read "eMASS data pulled <time>".

## What comes from eMASS and what stays manual

| Source | Fields |
|---|---|
| eMASS `system-status-details` | total systems, authorization status (Valid / Expired / Not Authorized), authorizations expiring in 0–180 days, systems by overall risk, NIPR workflows in queue and by stage (ISO/PM, ISSM, AO), per-system authorization end dates |
| eMASS `system-control-compliance-summary` | control compliance counts |
| eMASS `system-poam-details` | open POA&M items, overdue (1–89, 90+ days), due within 30/60/90 days, CAT I/II/III, overdue leaderboard, per-system open counts, monthly POA&M severity trend |
| Manual (data project) | SIPR workflows, assessment queue, workforce, 8140, performance, Cyber Task Orders |

Manual numbers are carried forward from the latest snapshot automatically.
To change one, edit the newest snapshot in the data project's `metrics.json`.
The next pull keeps your value.

Only totals, bucket counts and per-system name, end date and open count are
published. POA&M descriptions, IDs, POCs and other finding-level fields are
read to count items and never written out. To publish totals only, set
`publish.systemList` and `publish.overduePoamLeaderboard` to `false` in
`scripts/emass/mapping-config.json`.

## One-time setup

### 1. NPE certificate and API key
1. Request a **non-person entity (NPE) certificate** for the pipeline through
   your organization's PKI process. A personal CAC certificate can't be used
   by an unattended job.
2. Register the NPE certificate with eMASS (`POST [eMASS URL]/api/api-key`
   presenting the certificate) to get the API key, or have your eMASS
   sponsoring-organization team do it.
3. Ask eMASS support for your **org ID**, and confirm the key may read the
   **Dashboards** endpoints listed above. Read-only access is all this needs.
4. Export the certificate and private key as PEM files. The key may stay
   password-protected.
5. Get the **DoD root and intermediate CA bundle** (PEM). The job needs it to
   trust the eMASS server.

### 2. Private data project
1. Create a private GitLab project, for example `ccoe-metrics-data`, visible
   only to the people who maintain the metrics.
2. Add `metrics.json` to its default branch. Start from your real current
   metrics file, or from this repo's `data/manual/metrics.json` with the sample
   snapshots removed.
3. Create a **project access token** on that project with the `api` scope and
   the Developer role (Maintainer if the branch is protected). The job reads
   and commits `metrics.json` with it. Every pull appears in the project's
   history as an audit trail.

### 3. CI/CD variables (site project: Settings > CI/CD > Variables)

Mark every variable **Protected**. Mark the key, token and password **Masked**.

| Variable | Type | Value |
|---|---|---|
| `EMASS_BASE_URL` | Variable | eMASS API base URL, e.g. `https://<your eMASS host>` |
| `EMASS_API_KEY` | Variable (masked) | API key from step 1 |
| `EMASS_ORG_ID` | Variable | org ID from eMASS support |
| `EMASS_CERT_FILE` | **File** | NPE certificate (PEM) |
| `EMASS_KEY_FILE` | **File** | NPE private key (PEM) |
| `EMASS_KEY_PASSWORD` | Variable (masked) | key password, if it has one |
| `EMASS_CA_BUNDLE` | **File** | DoD root + intermediate CAs (PEM) |
| `METRICS_DATA_PROJECT` | Variable | data project path, e.g. `group/ccoe-metrics-data` |
| `METRICS_DATA_TOKEN` | Variable (masked) | project access token from step 2 |
| `METRICS_DATA_FILE` | Variable (optional) | default `metrics.json` |
| `METRICS_DATA_BRANCH` | Variable (optional) | default `main` |
| `EMASS_EXCLUDE_INHERITED` | Variable (optional) | `true` to pass `excludeinherited=true` to the dashboards |
| `EMASS_PYTHON_IMAGE` | Variable (optional) | Python image from your internal registry, if `python:3.12-alpine` isn't reachable |

The eMASS job stays switched off until `EMASS_BASE_URL` and
`METRICS_DATA_PROJECT` exist. It runs only on the default branch.

If the runner uses a web proxy (`HTTPS_PROXY`), add the eMASS host to
`NO_PROXY`.

### 4. Test the connection
CI/CD > Pipelines > latest `main` pipeline > play **emass_check**. It prints
"Connected to eMASS" and a row count for each dashboard, and writes nothing.

### 5. First real pull
Run a pipeline on `main` (CI/CD > Pipelines > Run pipeline). In the
`emass_metrics` log, review:

* **Systems read / counted / excluded:** Guest registrations and
  Decommissioned systems are excluded.
* **Unmapped values:** any authorization status, risk, PAC location or
  severity text the mapping doesn't recognize. Add each one to the right list
  in `scripts/emass/mapping-config.json` (commit on GitHub; it mirrors over).

Compare the published numbers with the eMASS home-page dashboards before
turning on the schedule.

### 6. Schedule
CI/CD > Schedules > New schedule:
* Interval pattern: `30 6,12 * * 1-5` (6:30 AM and 12:30 PM, weekdays). Use
  `0 */6 * * *` for every 6 hours.
* Cron timezone: `America/New_York`
* Target branch: `main`

## How counts are calculated

* **Valid / Expired / Not Authorized:** from Authorization Status using the
  lists in `mapping-config.json`.
* **Expiring authorizations:** Valid systems only, using "Days to ATD" (or
  the ATD date), bucketed 0–60 … 151–180 days.
* **Workflows in queue (NIPR):** systems whose "Location in PAC" is not blank,
  "Not Yet Initiated" or "Complete". By stage, they're counted when the
  location matches ISO/PM, ISSM or AO. Other stages, such as SCA, count in
  the queue only and appear under Unmapped values.
* **Open POA&M:** items with status "Ongoing". The due date is the Extension
  Date if set, otherwise the Scheduled Completion Date. Overdue means the due
  date has passed (Eastern time).
* **Trend:** each pull records open POA&M items by Severity for the current
  month (Very Low is counted with Low), so the chart builds month by month
  from the existing history.
* **History:** one snapshot per day. A second pull the same day updates it.
  Snapshots older than 35 days thin out to one per week.

## Troubleshooting

| Log message | Meaning |
|---|---|
| `HTTP 401 (API key / certificate pairing rejected)` | The API key isn't registered to this certificate |
| `HTTP 403 (certificate not trusted…)` | eMASS doesn't trust the NPE certificate, or the key lacks Dashboards access |
| `HTTP 404 (endpoint not enabled…)` | That dashboard isn't available on your eMASS instance |
| `server certificate not trusted` | `EMASS_CA_BUNDLE` is missing or lacks the DoD CAs |
| `EMASS_ORG_ID is not set` | Add the variable |
| `Could not read/save the metrics history` | Check `METRICS_DATA_PROJECT` and the token's scope and role |

Run the tests from the site root:
`python3 -m unittest discover -s tests -p 'test_*.py'`. They use fake
dashboard data in `tests/fixtures/emass/`.
