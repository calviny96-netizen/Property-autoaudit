import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, File, Query, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from property_mcp import (FILE_CHUNK_BYTES, MCP_META, MODERN_VERSION, cleanup_mcp_files,
                          handle_mcp, mcp_file_response)


class PropertyMCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.files = Path(self.directory.name)
        config = patch.dict(os.environ, {
            'XM_MCP_PUBLIC_URL': 'https://property.test/api/mcp',
            'XM_MCP_ARTIFACT_DIR': str(self.files / 'spool'),
        })
        config.start()
        self.addCleanup(config.stop)
        self.principal = {'id': uuid4(), 'workspace_id': 'a', 'role': 'company_admin',
                          '_mcp_grant_id': uuid4()}
        self.app = app = FastAPI()

        @app.api_route('/mcp', methods=['GET', 'POST'], include_in_schema=False)
        async def mcp(request: Request):
            return await handle_mcp(request, self.principal)

        @app.get('/mcp/files/{file_id}', include_in_schema=False)
        def mcp_file(request: Request, file_id: str):
            return mcp_file_response(request, self.principal, file_id)

        @app.get('/company/settings')
        def existing(request: Request, group_keys: list[str] = Query()):
            return {'user': str(request.state.xm_user['id']), 'keys': group_keys,
                    'company': request.headers['x-xm-company-id'],
                    'from_mcp': request.state.xm_mcp_dispatch,
                    'has_external_auth': 'authorization' in request.headers}

        @app.post('/stock/tracked/parse')
        async def upload(file: UploadFile = File()):
            return {'name': file.filename, 'text': (await file.read()).decode()}

        @app.get('/export/all/{token}/download')
        def download(token: str):
            path = self.files / 'one-time.pdf'
            return FileResponse(path, media_type='application/pdf', filename='café.pdf',
                                background=BackgroundTask(path.unlink))

        @app.get('/admin/companies')
        def admin_only():
            return []

    async def request(self, method='POST', path='/mcp', *, json_body=None, headers=None):
        trace = []
        received = False

        async def receive():
            nonlocal received
            if received:
                return {'type': 'http.disconnect'}
            received = True
            return {'type': 'http.request', 'body': json.dumps(json_body).encode() if json_body else b''}

        async def send(message):
            trace.append(message)

        await self.app({
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'method': method, 'path': path,
            'scheme': 'https', 'server': ('property.test', 443), 'client': ('127.0.0.1', 1234),
            'headers': [(key.lower().encode(), val.encode()) for key, val in (headers or {}).items()],
            'query_string': b'',
        }, receive, send)
        return trace[0]['status'], b''.join(part.get('body', b'') for part in trace[1:])

    async def rpc(self, method, params=None, *, modern=False, headers=None):
        request_headers = dict(headers or {})
        params = dict(params or {})
        if modern:
            params['_meta'] = {
                MCP_META + 'protocolVersion': MODERN_VERSION,
                MCP_META + 'clientCapabilities': {},
            }
            request_headers.setdefault('MCP-Protocol-Version', MODERN_VERSION)
            request_headers.setdefault('Mcp-Method', method)
            if method == 'tools/call':
                request_headers.setdefault('Mcp-Name', params['name'])
        status, content = await self.request(json_body={
            'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
        }, headers=request_headers)
        return status, json.loads(content)

    async def call(self, name, arguments=None, **kwargs):
        status, response = await self.rpc('tools/call', {'name': name, 'arguments': arguments or {}}, **kwargs)
        self.assertEqual(status, 200)
        return response['result']['structuredContent']

    async def test_legacy_and_modern_discovery_role_and_header_validation(self):
        status, legacy = await self.rpc('initialize', {'protocolVersion': '2025-06-18'})
        self.assertEqual(status, 200)
        self.assertEqual(legacy['result']['protocolVersion'], '2025-06-18')
        status, modern = await self.rpc('server/discover', modern=True)
        self.assertEqual(status, 200)
        self.assertEqual(modern['result']['resultType'], 'complete')
        self.assertIn(MODERN_VERSION, modern['result']['supportedVersions'])
        _, listed = await self.rpc('tools/list', modern=True)
        tools = {tool['name']: tool for tool in listed['result']['tools']}
        self.assertIn('property_get_company_settings', tools)
        self.assertNotIn('property_get_admin_companies', tools)
        self.assertFalse(tools['property_get_export_all_token_download']['annotations']['readOnlyHint'])
        status, result = await self.rpc('tools/list', modern=True, headers={'Mcp-Method': 'tools/call'})
        self.assertEqual(status, 400)
        self.assertEqual(result['error']['code'], -32020)
        status, _ = await self.rpc('ping', headers={'Origin': 'https://other.test'})
        self.assertEqual(status, 403)
        status, _ = await self.request('GET')
        self.assertEqual(status, 405)

    async def test_internal_call_forwards_structured_arguments_without_external_credentials(self):
        result = await self.call('property_get_company_settings', {
            'query': {'group_keys': ['Surabaya', 'Jakarta & Bogor']}, 'company_id': 'a',
        }, modern=True, headers={'Authorization': 'Bearer outside-token', 'X-XM-Company-Id': 'b'})
        self.assertEqual(result, {'status': 200, 'data': {
            'user': str(self.principal['id']), 'company': 'a', 'keys': ['Surabaya', 'Jakarta & Bogor'],
            'from_mcp': True, 'has_external_auth': False,
        }})
        self.assertEqual((await self.call('property_get_admin_companies'))['status'], 403)

    async def test_multipart_file_has_native_shape(self):
        _, listed = await self.rpc('tools/list')
        tool = next(tool for tool in listed['result']['tools'] if tool['name'] == 'property_post_stock_tracked_parse')
        self.assertEqual(tool['inputSchema']['properties']['body']['required'], ['file'])
        result = await self.call(tool['name'], {'body': {'file': {
            'filename': 'watchlist.csv', 'data_base64': 'MDgxMjM0', 'mime_type': 'text/csv',
        }}})
        self.assertEqual(result, {'status': 200, 'data': {'name': 'watchlist.csv', 'text': '081234'}})

    async def test_one_time_export_can_be_read_in_chunks_or_directly_by_same_grant(self):
        pdf = b'%PDF ' + b'a' * FILE_CHUNK_BYTES
        source = self.files / 'one-time.pdf'
        source.write_bytes(pdf)
        result = await self.call('property_get_export_all_token_download', {'path': {'token': 'one'}})
        self.assertEqual(result['status'], 200)
        self.assertFalse(source.exists())
        artifact = result['data']
        self.assertEqual(artifact['filename'], 'café.pdf')
        self.assertEqual(artifact['size_bytes'], len(pdf))
        first = (await self.call('property_read_file', {'file_id': artifact['file_id']}))['data']
        rest = (await self.call('property_read_file', {
            'file_id': artifact['file_id'], 'offset': first['next_offset'],
        }))['data']
        self.assertEqual(base64.b64decode(first['data_base64']) + base64.b64decode(rest['data_base64']), pdf)
        direct = '/mcp/files/' + artifact['file_id']
        self.assertEqual(await self.request('GET', direct), (200, pdf))
        with patch.dict(self.principal, {'_mcp_grant_id': uuid4()}):
            self.assertEqual((await self.request('GET', direct))[0], 404)
        with patch.dict(self.principal, {'role': 'user', 'features': []}):
            self.assertEqual((await self.request('GET', direct))[0], 403)

    def test_artifact_cleanup_uses_retention_window(self):
        spool = self.files / 'spool'
        spool.mkdir()
        expired = spool / f'xm-mcp-{uuid4()}.tmp'
        retained = spool / f'xm-mcp-{uuid4()}.bin'
        unrelated = spool / 'old.json'
        expired.touch()
        retained.touch()
        unrelated.touch()
        before_expiry = time.time() - 7200
        os.utime(expired, (before_expiry, before_expiry))
        os.utime(unrelated, (before_expiry, before_expiry))
        cleanup_mcp_files()
        self.assertFalse(expired.exists())
        self.assertTrue(retained.exists())
        self.assertTrue(unrelated.exists())
