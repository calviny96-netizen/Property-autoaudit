"""Exercise the browser login, OAuth, and MCP against an isolated Property database."""
import base64
import hashlib
from html.parser import HTMLParser
import json
import os
import secrets
import urllib.error
import urllib.request
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

from harness import ServerTestCase

RESOURCE = 'https://property.example.test/api/mcp'
REDIRECT = 'http://127.0.0.1:14550/callback'
CLIENT_ID = 'property-test'


class ConsentFields(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'input' and attributes.get('type') == 'hidden':
            self.fields[attributes['name']] = attributes['value']


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class PropertyMcpAuthTests(ServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        config = patch.dict(os.environ, {
            'XM_MCP_PUBLIC_URL': RESOURCE,
            'XM_MCP_CLIENTS': json.dumps({CLIENT_ID: [REDIRECT]}),
            'XM_MCP_ARTIFACT_DIR': cls.temp.name,
        })
        config.start()
        cls.patches.append(config)

    def request(self, client, path, *, data=None, token=None, status=200, origin=None):
        headers = {}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if origin:
            headers['Origin'] = origin
        if isinstance(data, dict):
            headers['Content-Type'] = 'application/json'
            data = json.dumps(data).encode()
        elif isinstance(data, bytes):
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            response = client.open(req, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            payload = response.read()
            self.assertEqual(response.status, status, (path, payload[:700]))
            if response.headers.get('Content-Type', '').startswith('application/json'):
                payload = json.loads(payload)
            return payload, response.headers

    def authorization_request(self, **overrides):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        return verifier, {
            'client_id': CLIENT_ID, 'response_type': 'code', 'redirect_uri': REDIRECT,
            'code_challenge_method': 'S256', 'code_challenge': challenge, 'state': 'state123',
            'resource': RESOURCE, **overrides,
        }

    def authorize_code(self, browser, **overrides):
        verifier, params = self.authorization_request(**overrides)
        html, page_headers = self.request(browser, '/mcp/oauth/authorize?' + urlencode(params))
        self.assertIn("form-action 'self' http://127.0.0.1:14550", page_headers['Content-Security-Policy'])
        fields = ConsentFields(html.decode()).fields
        self.assertIn('csrf_token', fields)
        self.request(browser, '/mcp/oauth/authorize', data=urlencode(
            {**fields, 'decision': 'allow', 'csrf_token': '0' * 64}).encode(), status=400)
        jar = next(handler.cookiejar for handler in browser.handlers if isinstance(handler, urllib.request.HTTPCookieProcessor))
        consent = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect())
        _, headers = self.request(consent, '/mcp/oauth/authorize', data=urlencode(
            {**fields, 'decision': 'allow'}).encode(), status=303)
        result = parse_qs(urlsplit(headers['Location']).query)
        self.assertEqual(result['state'], [params['state']])
        self.assertEqual(result['iss'], ['https://property.example.test'])
        return {
            'grant_type': 'authorization_code', 'code': result['code'][0], 'client_id': params['client_id'],
            'code_verifier': verifier, 'redirect_uri': params['redirect_uri'], 'resource': RESOURCE,
        }

    def exchange(self, form, status=200):
        return self.request(urllib.request.build_opener(), '/mcp/oauth/token',
                            data=urlencode(form).encode(), status=status)[0]

    def rpc(self, token, method, **params):
        return self.request(urllib.request.build_opener(), '/mcp', token=token, data={
            'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
        })[0]['result']

    def tool(self, token, name, arguments=None, status=200):
        result = self.rpc(token, 'tools/call', name=name, arguments=arguments or {})
        self.assertEqual(result['structuredContent']['status'], status, result)
        return result['structuredContent']['data']

    def tools(self, token):
        names, cursor = set(), None
        while True:
            page = self.rpc(token, 'tools/list', **({'cursor': cursor} if cursor else {}))
            names.update(tool['name'] for tool in page['tools'])
            cursor = page.get('nextCursor')
            if not cursor:
                return names

    def test_dynamic_public_client_without_manual_configuration(self):
        _, _, browser = self.make_company('MCP DCR')
        anonymous = urllib.request.build_opener()
        with patch.dict(os.environ, {'XM_MCP_CLIENTS': ''}):
            metadata, _ = self.request(anonymous, '/.well-known/oauth-authorization-server')
            self.assertEqual(metadata['registration_endpoint'], RESOURCE + '/oauth/register')
            register = '/mcp/oauth/register'
            for redirect in ('http://example.test/callback', 'https://example.test/callback#bad',
                             'https://example.test/callback?code=existing'):
                error, _ = self.request(anonymous, register, data={'redirect_uris': [redirect]}, status=400)
                self.assertEqual(error['error'], 'invalid_redirect_uri')
            client, _ = self.request(anonymous, register, data={
                'client_name': 'Property test client', 'redirect_uris': [REDIRECT],
                'token_endpoint_auth_method': 'none',
                'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'],
            }, status=201)
            self.assertNotIn('client_secret', client)
            client_id = client['client_id']
            _, params = self.authorization_request(client_id=client_id, redirect_uri=REDIRECT + '/wrong')
            self.request(browser, '/mcp/oauth/authorize?' + urlencode(params), status=400)
            _, params = self.authorization_request(client_id=client_id, code_challenge_method='plain')
            self.request(browser, '/mcp/oauth/authorize?' + urlencode(params), status=400)
            form = self.authorize_code(browser, client_id=client_id)
            self.assertEqual(self.exchange({**form, 'code_verifier': 'x' * 43}, 400)['error'], 'invalid_grant')
            tokens = self.exchange(form)
            result = self.tool(tokens['access_token'], 'property_get_auth_me')
            self.assertEqual(result['role'], 'company_admin')
            self.tool(tokens['access_token'], 'property_get_company_settings',
                      {'company_id': 'another-company'}, status=403)
            renewed = self.exchange({'client_id': client_id, 'grant_type': 'refresh_token',
                                     'refresh_token': tokens['refresh_token']})
            self.call(browser, '/auth/logout', method='POST', status=204)
            self.request(anonymous, '/mcp', token=renewed['access_token'], data={}, status=401)

    def test_login_pkce_rotation_and_logout(self):
        _, _, browser = self.make_company('MCP Login')
        _, headers = self.request(browser, '/mcp', data={}, status=401)
        self.assertIn('resource_metadata=', headers['WWW-Authenticate'])
        protected, _ = self.request(browser, '/.well-known/oauth-protected-resource/api/mcp')
        self.assertEqual(protected['resource'], RESOURCE)
        server, _ = self.request(browser, '/.well-known/oauth-authorization-server')
        self.assertEqual(server['code_challenge_methods_supported'], ['S256'])
        self.assertEqual(server['token_endpoint'], RESOURCE + '/oauth/token')

        anonymous = urllib.request.build_opener()
        _, params = self.authorization_request()
        page, _ = self.request(anonymous, '/mcp/oauth/authorize?' + urlencode(params))
        self.assertIn(b'mcp_authorize=', page)
        self.request(anonymous, '/mcp/oauth/authorize?' + urlencode(
            {**params, 'redirect_uri': 'https://unknown.example.test/callback'}), status=400)
        self.request(anonymous, '/mcp', data={}, origin='https://unknown.example.test', status=403)

        form = self.authorize_code(browser)
        self.assertEqual(self.exchange({**form, 'resource': 'https://unknown.example.test/mcp'}, 400)['error'], 'invalid_target')
        self.assertEqual(self.exchange({**form, 'code_verifier': 'x' * 43}, 400)['error'], 'invalid_grant')
        issued = self.exchange(form)
        self.assertEqual(self.exchange(form, 400)['error'], 'invalid_grant')
        self.assertEqual(self.rpc(issued['access_token'], 'initialize', protocolVersion='2025-11-25')['protocolVersion'],
                         '2025-11-25')
        self.assertEqual(self.tool(issued['access_token'], 'property_get_auth_me')['role'], 'company_admin')

        refresh_form = {'client_id': CLIENT_ID, 'grant_type': 'refresh_token', 'refresh_token': issued['refresh_token']}
        renewed = self.exchange(refresh_form)
        self.assertEqual(self.exchange(refresh_form, 400)['error'], 'invalid_grant')
        self.request(browser, '/mcp', data={}, token=issued['access_token'], status=401)
        extra = self.exchange(self.authorize_code(browser))
        self.request(anonymous, '/mcp/oauth/revoke', data=urlencode({
            'client_id': CLIENT_ID, 'token': extra['refresh_token'],
        }).encode())
        self.request(browser, '/mcp', data={}, token=extra['access_token'], status=401)
        self.assertEqual(self.tool(renewed['access_token'], 'property_get_auth_me')['role'], 'company_admin')
        self.call(browser, '/auth/logout', method='POST', status=204)
        self.request(browser, '/mcp', data={}, token=renewed['access_token'], status=401)

    def test_live_grants_company_settings_and_export(self):
        company, _, browser = self.make_company('MCP A')
        other, _, other_browser = self.make_company('MCP B')
        member, member_browser = self.make_member(browser)
        token = self.exchange(self.authorize_code(member_browser))['access_token']
        admin_token = self.exchange(self.authorize_code(browser))['access_token']
        other_token = self.exchange(self.authorize_code(other_browser))['access_token']
        workspace = {'company_id': company['company_id']}
        self.assertIn('property_get_stock_export', self.tools(token))
        self.assertNotIn('property_post_admin_deploy', self.tools(token))
        self.tool(token, 'property_get_company_settings', {'company_id': other['company_id']}, status=403)
        self.tool(token, 'property_put_company_settings', {**workspace, 'body': {'company_name': 'Unauthorized'}}, status=403)
        self.tool(admin_token, 'property_put_company_settings', {**workspace, 'body': {'company_name': 'Updated through MCP'}})
        self.assertEqual(self.call(browser, '/company/settings')['company_name'], 'Updated through MCP')
        self.assertEqual(self.tool(other_token, 'property_get_company_settings')['company_name'], 'Isolation MCP B')

        job = self.tool(admin_token, 'property_post_integration_exports', {
            **workspace, 'body': {'request_id': str(uuid.uuid4())},
        }, status=202)
        job_path = {'path': {'job_id': job['job_id']}}
        self.assertEqual(self.tool(admin_token, 'property_get_integration_exports_job_id', job_path)['status'], 'queued')
        self.tool(token, 'property_get_integration_exports_job_id', job_path, status=403)
        self.tool(other_token, 'property_get_integration_exports_job_id', job_path, status=404)

        export = self.tool(token, 'property_get_stock_export', workspace)
        download = '/mcp/files/' + export['file_id']
        self.request(browser, download, token=other_token, status=404)
        file, _ = self.request(browser, download, token=token)
        self.assertTrue(file.startswith(b'PK'))
        chunk = self.tool(token, 'property_read_file', {'file_id': export['file_id']})
        self.assertEqual(base64.b64decode(chunk['data_base64']), file)

        self.call(browser, '/team/users/' + member['id'], 'PUT',
                  {'email': member['email'], 'display_name': 'Updated', 'features': ['home']})
        self.tool(token, 'property_get_stock_export', workspace, status=403)
        self.request(browser, download, token=token, status=403)
        self.assertNotIn('property_get_stock_export', self.tools(token))

        self.tool(other_token, 'property_disconnect')
        self.request(other_browser, '/mcp', data={}, token=other_token, status=401)
        self.assertEqual(self.call(other_browser, '/auth/me')['role'], 'company_admin')

    def test_confirmation_is_one_time_and_bound_to_exact_action(self):
        _, _, browser = self.make_company('MCP Confirmation')
        token = self.exchange(self.authorize_code(browser))['access_token']
        key = self.call(browser, '/integration/keys', 'POST', {'name': 'Test MCP confirmation'}, status=201)
        name = 'property_delete_integration_keys_key_id'
        params = {'path': {'key_id': key['id']}}
        preview = self.tool(token, name, params)
        self.assertTrue(preview['confirmation_required'])
        self.assertIsNone(self.call(browser, '/integration/keys')['keys'][0]['revoked_at'])
        confirmation = {'confirmation_token': preview['confirmation_token']}
        self.tool(token, name, {'path': {'key_id': str(uuid.uuid4())}, **confirmation}, status=400)
        self.tool(token, name, {**params, **confirmation})
        self.assertIsNotNone(self.call(browser, '/integration/keys')['keys'][0]['revoked_at'])
        self.tool(token, name, {**params, **confirmation}, status=400)

    def test_delegated_team_cannot_expand_own_grants_or_reset_stronger_account(self):
        _, _, browser = self.make_company('MCP Team')
        member, member_browser = self.make_member(browser)
        stronger, _ = self.make_member(browser, label='Stronger')
        self.call(browser, '/team/users/' + member['id'], 'PUT',
                  {'email': member['email'], 'display_name': 'Delegate', 'features': ['team']})
        token = self.exchange(self.authorize_code(member_browser))['access_token']
        tool = 'property_put_team_users_user_id'
        self.tool(token, tool, {'path': {'user_id': member['id']},
                                'body': {'email': member['email'], 'display_name': 'Delegate', 'features': ['team', 'jev']}}, status=403)
        self.tool(token, tool, {'path': {'user_id': stronger['id']},
                                'body': {'email': stronger['email'], 'display_name': 'Stronger', 'password': 'cannot-reset'}}, status=403)
