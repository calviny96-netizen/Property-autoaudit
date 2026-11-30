"""API documentation authorization through real Property login sessions."""
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import urljoin
from unittest.mock import patch

from db import connect
from harness import ServerTestCase


DOC_PATHS = ('/docs', '/redoc', '/docs/oauth2-redirect', '/openapi.json')


class ApiDocsAccessTests(ServerTestCase):
    def get(self, client, path, *, status=200, headers=None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            response = client.open(request, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            self.assertEqual(response.status, status, (path, body[:250]))
            return body, response.headers

    def test_docs_and_schema_require_platform_admin_session(self):
        _, _, company_admin = self.make_company('API documentation')
        _, member = self.make_member(company_admin)
        admin = self.call(self.admin, '/auth/me')
        anonymous = urllib.request.build_opener()
        service_key = 'xm_internal_docs-regression-test'
        with patch.dict(os.environ, {'XM_INTERNAL_API_KEY': service_key}):
            for path in DOC_PATHS:
                with self.subTest(path=path):
                    self.get(anonymous, path, status=401)
                    self.get(anonymous, path, status=401, headers={'Authorization': 'Bearer ' + service_key})
                    self.get(company_admin, path, status=403)
                    self.get(member, path, status=403, headers={
                        'X-XM-User-Id': admin['id'],
                        'X-XM-Company-Id': admin['workspace_id'],
                    })
                    _, headers = self.get(self.admin, path)
                    self.assertIn('no-store', headers['Cache-Control'])

    def test_docs_use_the_proxy_prefix_and_describe_current_ai_review(self):
        swagger, _ = self.get(self.admin, '/docs')
        redoc, _ = self.get(self.admin, '/redoc')
        pattern = rb"""url:\s*["']([^"']+)["']"""
        schema_url = re.search(pattern, swagger)
        self.assertIsNotNone(schema_url)
        published = 'https://property.example.test/api/'
        self.assertEqual(urljoin(published + 'docs', schema_url[1].decode()), published + 'openapi.json')
        redoc_url = re.search(rb"""spec-url=["']([^"']+)["']""", redoc)
        self.assertIsNotNone(redoc_url)
        self.assertEqual(urljoin(published + 'redoc', redoc_url[1].decode()), published + 'openapi.json')

        raw, headers = self.get(self.admin, '/openapi.json')
        self.assertTrue(headers['Content-Type'].startswith('application/json'))
        schema = json.loads(raw)
        self.assertEqual(urljoin(published + 'openapi.json', schema['servers'][0]['url']), published)
        paths = schema['paths']
        self.assertIn('get', paths['/matches'])
        self.assertIn('get', paths['/ai/review-runs/{run_id}/results'])
        self.assertIn('put', paths['/ai/reviews/{review_id}/override'])
        self.assertIn('post', paths['/ai/external-batches'])
        self.assertIn('get', paths['/ai/external-batches/{batch_id}/download'])
        self.assertIn('post', paths['/ai/external-batches/{batch_id}/results'])
        details = ' '.join((
            schema['info'].get('description', ''),
            paths['/matches']['get'].get('description', ''),
            paths['/ai/reviews/{review_id}/override']['put'].get('description', ''),
        )).lower()
        self.assertIn('200', details)
        self.assertIn('/ai/external-batches', details)

    def test_existing_superadmin_session_is_denied_when_account_is_locked(self):
        try:
            with connect() as conn:
                conn.execute('UPDATE xm.users SET is_locked=true WHERE email=%s', (self.ADMIN_EMAIL,))
            self.get(self.admin, '/docs', status=403)
            self.get(self.admin, '/openapi.json', status=403)
        finally:
            with connect() as conn:
                conn.execute('UPDATE xm.users SET is_locked=false WHERE email=%s', (self.ADMIN_EMAIL,))
