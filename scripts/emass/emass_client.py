"""Read-only eMASS REST API client (Python standard library only).

eMASS authenticates every call with BOTH a PKI client certificate (mutual TLS)
and an API key sent in the ``api-key`` header. The certificate for an
unattended pipeline should be a non-person entity (NPE) certificate.

Secrets are never logged: error messages name the endpoint and HTTP status
only.
"""
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


class EmassError(Exception):
    """Any failure talking to eMASS."""


class EmassClient:
    def __init__(self, base_url, api_key, cert_file, key_file=None, key_password=None,
                 ca_file=None, timeout=120, retries=2, user_uid=None):
        if not base_url or not api_key or not cert_file:
            raise EmassError('eMASS base URL, API key and client certificate are all required')
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.user_uid = user_uid
        self.timeout = timeout
        self.retries = retries
        try:
            ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
            ctx.load_cert_chain(cert_file, key_file or None, key_password or None)
        except (OSError, ssl.SSLError) as exc:
            raise EmassError('Could not load the client certificate or CA bundle: %s' % type(exc).__name__) from None
        self._ctx = ctx

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(
            base_url=env.get('EMASS_BASE_URL'),
            api_key=env.get('EMASS_API_KEY'),
            cert_file=env.get('EMASS_CERT_FILE'),
            key_file=env.get('EMASS_KEY_FILE'),
            key_password=env.get('EMASS_KEY_PASSWORD'),
            ca_file=env.get('EMASS_CA_BUNDLE'),
            timeout=int(env.get('EMASS_TIMEOUT_SECONDS') or 120),
            user_uid=env.get('EMASS_USER_UID'),
        )

    def _get(self, path, params=None):
        url = self.base_url + path + ('?' + urllib.parse.urlencode(params) if params else '')
        headers = {'api-key': self.api_key, 'Accept': 'application/json'}
        if self.user_uid:
            headers['user-uid'] = self.user_uid
        last = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, headers=headers, method='GET')
            try:
                with urllib.request.urlopen(req, context=self._ctx, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode('utf-8'))
            except urllib.error.HTTPError as exc:
                last = 'HTTP %s' % exc.code
                hint = {401: ' (API key / certificate pairing rejected)',
                        403: ' (certificate not trusted or endpoint not permitted for this key)',
                        404: ' (endpoint not enabled on this eMASS instance)'}.get(exc.code, '')
                if exc.code < 500 and exc.code != 429:
                    raise EmassError('%s returned %s%s' % (path, last, hint)) from None
            except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as exc:
                reason = getattr(exc, 'reason', exc)
                if isinstance(reason, ssl.SSLCertVerificationError):
                    raise EmassError('%s: eMASS server certificate not trusted. Point EMASS_CA_BUNDLE at the '
                                     'DoD root + intermediate CA bundle' % path) from None
                last = type(reason).__name__
            except ValueError:
                raise EmassError('%s returned a response that is not JSON' % path) from None
            if attempt < self.retries:
                time.sleep(5 * (attempt + 1))
        raise EmassError('%s failed after %d attempts (%s)' % (path, self.retries + 1, last))

    def test_connection(self):
        return self._get('/api')

    def dashboard(self, name, org_id, exclude_inherited=False, page_size=20000):
        """Return every row of an org-level dashboard export, following pagination."""
        rows, page = [], 0
        while True:
            body = self._get('/api/dashboards/' + name, {
                'orgId': org_id, 'excludeinherited': str(bool(exclude_inherited)).lower(),
                'pageIndex': page, 'pageSize': page_size})
            data = body.get('data') if isinstance(body, dict) else None
            if not isinstance(data, list):
                raise EmassError('Dashboard %s returned no data list' % name)
            rows.extend(data)
            pages = (body.get('pagination') or {}).get('totalPages') or 1
            page += 1
            if page >= pages or not data:
                return rows


class FixtureClient:
    """Reads saved dashboard responses from a folder (tests and offline previews)."""

    def __init__(self, folder):
        self.folder = folder

    def test_connection(self):
        return {'meta': {'code': 200}, 'data': {'success': True, 'fixtures': self.folder}}

    def dashboard(self, name, org_id=None, exclude_inherited=False, page_size=20000):
        path = os.path.join(self.folder, name + '.json')
        try:
            with open(path, encoding='utf-8') as fh:
                body = json.load(fh)
        except FileNotFoundError:
            raise EmassError('No fixture for dashboard %s' % name) from None
        return body['data'] if isinstance(body, dict) else body
