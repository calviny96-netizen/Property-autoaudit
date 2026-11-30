"""Authenticated Streamable HTTP tools backed by the same routes as the Property UI."""
import base64
import binascii
from asyncio import Event
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import Message
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from access import mcp_allowed
from db import connect


PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26')
MODERN_VERSION = '2026-07-28'
MCP_META = 'io.modelcontextprotocol/'
HTTP_METHODS = ('get', 'post', 'put', 'patch', 'delete')
BOOTSTRAP_PATHS = {'/auth/login', '/auth/register', '/auth/logout', '/auth/password/first'}
PUBLIC_PATH_PREFIXES = ('/mcp', '/oauth', '/.well-known')
CONTEXT_SELECTOR = {'type': 'string', 'minLength': 1, 'maxLength': 200}
FILE_LIFETIME = timedelta(hours=1)
FILE_CHUNK_BYTES = 128 * 1024
TOOL_PAGE_SIZE = 30

logger = logging.getLogger(__name__)


class ToolError(ValueError):
    pass


class InvalidToolCall(ValueError):
    pass


@dataclass(frozen=True)
class Operation:
    path: str
    method: str
    media_type: str | None
    tool: dict


def mcp_origin_allowed(request):
    origin = request.headers.get('origin')
    if origin is None:
        return True
    target = os.getenv('XM_MCP_PUBLIC_URL') or str(request.url)
    try:
        actual, expected = urlsplit(origin), urlsplit(target)
        return (
            actual.scheme in ('http', 'https')
            and actual.scheme == expected.scheme
            and actual.netloc.lower() == expected.netloc.lower()
            and actual.path in ('', '/')
            and not actual.query
            and not actual.fragment
            and actual.username is None
        )
    except ValueError:
        return False


def _max_request_bytes():
    return int(os.getenv('XM_MCP_REQUEST_BYTES', str(64 * 1024 * 1024)))


def _schema_node(value, schemas, definitions):
    if isinstance(value, list):
        return [_schema_node(part, schemas, definitions) for part in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, part in value.items():
        if key == '$ref' and part.startswith('#/components/schemas/'):
            name = part.removeprefix('#/components/schemas/')
            if name not in definitions:
                definitions[name] = {}
                definitions[name] = _schema_node(schemas[name], schemas, definitions)
            result[key] = '#/$defs/' + name
        else:
            result[key] = _schema_node(part, schemas, definitions)
    return result


def _object_schema(properties, required=()):
    result = {'type': 'object', 'properties': properties, 'additionalProperties': False}
    if required:
        result['required'] = list(required)
    return result


def _multipart_schema(schema, schemas):
    if '$ref' in schema:
        schema = schemas[schema['$ref'].removeprefix('#/components/schemas/')]
    properties = {}
    for name, field in schema.get('properties', {}).items():
        if field.get('format') == 'binary':
            properties[name] = _object_schema({
                'filename': {'type': 'string', 'description': 'Original file basename, including extension.'},
                'data_base64': {'type': 'string', 'contentEncoding': 'base64'},
                'mime_type': {'type': 'string', 'default': 'application/octet-stream'},
            }, ('filename', 'data_base64'))
        else:
            properties[name] = field
    return _object_schema(properties, schema.get('required', []))


def _confirmation_description(method, path):
    if method == 'DELETE' and path in {
        '/location-index/clusters/{cluster_id}', '/stock/tracked/item',
        '/ai/keys/{key_id}', '/integration/keys/{key_id}', '/preferences/match/basket',
    }:
        return 'Requires confirmation before removal.'
    return {
        ('POST', '/admin/deploy'): 'Requires confirmation before deploying.',
        ('POST', '/entities/status'): 'Setting status to deleted requires confirmation.',
        ('POST', '/admin/companies/{company_id}/status'): 'Setting status to inactive or rejected requires confirmation.',
        ('POST', '/admin/companies/{company_id}/copy-knowledge'): 'Replacing the target knowledge requires confirmation.',
        ('POST', '/reprocess'): 'Reprocessing with an explicit from date requires confirmation.',
    }.get((method, path))


def _operation(path, method, operation, schemas):
    definitions = {}
    properties, required = {}, []
    for location in ('path', 'query'):
        parameters = [param for param in operation.get('parameters', []) if param['in'] == location]
        if not parameters:
            continue
        fields = {}
        mandatory = []
        for param in parameters:
            fields[param['name']] = _schema_node(param['schema'], schemas, definitions)
            if param.get('description'):
                fields[param['name']]['description'] = param['description']
            if param.get('required'):
                mandatory.append(param['name'])
        properties[location] = _object_schema(fields, mandatory)
        if mandatory:
            required.append(location)

    media_type = None
    body = operation.get('requestBody', {})
    if body:
        media_type, content = next(iter(body['content'].items()))
        body_schema = content['schema']
        if media_type == 'multipart/form-data':
            body_schema = _multipart_schema(body_schema, schemas)
        properties['body'] = _schema_node(body_schema, schemas, definitions)
        if body.get('required'):
            required.append('body')
    properties['company_id'] = {
        **CONTEXT_SELECTOR, 'description': 'Workspace company. Defaults to your company. Platform admins can select another company.',
    }
    properties['workspace_user_id'] = {
        **CONTEXT_SELECTOR, 'description': 'Optional workspace account UUID. Platform admins can select an account as in the web UI.',
    }
    summary = operation.get('summary') or f'{method} {path}'
    description = f'{summary}. ({method} {path})'
    if operation.get('description'):
        description += ' ' + operation['description']
    confirmation = _confirmation_description(method, path)
    if confirmation:
        description += ' ' + confirmation + ' Call without a token first, present the action for confirmation, then repeat with the returned token.'
        properties['confirmation_token'] = {'type': 'string'}
    schema = _object_schema(properties, required)
    if definitions:
        schema['$defs'] = definitions
    route_name = re.sub(r'[^a-zA-Z0-9]+', '_', path).strip('_').lower()
    name = f'property_{method.lower()}_{route_name}'
    return Operation(path, method, media_type, {
        'name': name,
        'title': summary,
        'description': description,
        'inputSchema': schema,
        'annotations': {
            'readOnlyHint': method == 'GET' and path != '/export/all/{token}/download',
        },
    })


@lru_cache
def tool_catalog(app):
    spec = app.openapi()
    schemas = spec.get('components', {}).get('schemas', {})
    catalog = {}
    for path, methods in spec['paths'].items():
        if path in BOOTSTRAP_PATHS or path.startswith(PUBLIC_PATH_PREFIXES):
            continue
        for method in HTTP_METHODS:
            if method in methods:
                operation = _operation(path, method.upper(), methods[method], schemas)
                name = operation.tool['name']
                if name in catalog:
                    raise RuntimeError(f'Duplicate MCP tool name: {name}')
                catalog[name] = operation
    return catalog


READ_FILE_TOOL = {
    'name': 'property_read_file',
    'title': 'Read an exported file',
    'description': 'Read one base64-encoded chunk from a file returned by another tool. Use next_offset to continue.',
    'inputSchema': _object_schema({
        'file_id': {'type': 'string', 'format': 'uuid'},
        'offset': {'type': 'integer', 'minimum': 0, 'default': 0},
    }, ('file_id',)),
    'annotations': {'readOnlyHint': True, 'openWorldHint': False},
}
DISCONNECT_TOOL = {
    'name': 'property_disconnect',
    'title': 'Disconnect Property AutoAudit',
    'description': 'Revoke this client connection. The client must log in again to use Property tools.',
    'inputSchema': _object_schema({}),
    'annotations': {'destructiveHint': True, 'openWorldHint': False},
}


def _check_shape(value, schema):
    if not isinstance(value, dict):
        raise ToolError('Expected an object.')
    unknown = value.keys() - schema.get('properties', {}).keys()
    missing = set(schema.get('required', ())) - value.keys()
    if unknown or missing:
        raise ToolError(f'Unexpected fields: {", ".join(sorted(unknown)) or "none"}. '
                        f'Missing fields: {", ".join(sorted(missing)) or "none"}.')


def _path_value(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ToolError('Path arguments must be strings or integers.')
    value = str(value)
    if value in ('', '.', '..') or len(value) > 256 or re.search(r'[/\\{}\x00-\x1f\x7f]', value):
        raise ToolError('Invalid path argument.')
    return value


def _parameter_text(value):
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ToolError('Query and form values must be strings, numbers or booleans.')


def _selector(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', value):
        raise ToolError('Invalid company or workspace account identifier.')
    return value


def _multipart_payload(body, schema):
    _check_shape(body, schema)
    boundary = secrets.token_hex(24)
    parts = []
    for name, value in body.items():
        if value is None:
            continue
        heading = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
        if isinstance(value, dict):
            _check_shape(value, schema['properties'][name])
            filename = value['filename']
            mime_type = value.get('mime_type', 'application/octet-stream')
            if not isinstance(filename, str) or filename in ('', '.', '..') or len(filename) > 255 or re.search(r'[/\\\"\x00-\x1f\x7f]', filename):
                raise ToolError('Provide a valid file basename including the extension.')
            if not isinstance(mime_type, str) or not re.fullmatch(r'[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+', mime_type):
                raise ToolError('Invalid file MIME type.')
            try:
                data = base64.b64decode(value['data_base64'], validate=True)
            except (ValueError, TypeError, binascii.Error) as error:
                raise ToolError('Invalid base64 file content.') from error
            heading += f'; filename="{filename}"\r\nContent-Type: {mime_type}'
        else:
            data = _parameter_text(value).encode('utf-8')
        parts.extend((f'{heading}\r\n\r\n'.encode(), data, b'\r\n'))
    parts.append(f'--{boundary}--\r\n'.encode())
    return f'multipart/form-data; boundary={boundary}', b''.join(parts)


def _prepare_call(operation, arguments):
    schema = operation.tool['inputSchema']
    _check_shape(arguments, schema)
    path, raw_path = operation.path, operation.path
    for location in ('path', 'query'):
        if location in arguments:
            _check_shape(arguments[location], schema['properties'][location])
    for key, value in arguments.get('path', {}).items():
        value = _path_value(value)
        path = path.replace('{' + key + '}', value)
        raw_path = raw_path.replace('{' + key + '}', quote(value, safe=''))
    query = []
    for key, value in arguments.get('query', {}).items():
        values = value if isinstance(value, list) else [value]
        query.extend((key, _parameter_text(item)) for item in values if item is not None)

    headers = [(b'accept', b'application/json, */*')]
    for key, header in (('company_id', b'x-xm-company-id'), ('workspace_user_id', b'x-xm-user-id')):
        if key in arguments:
            headers.append((header, _selector(arguments[key]).encode('ascii')))
    body = b''
    if 'body' in arguments:
        if operation.media_type == 'multipart/form-data':
            media_type, body = _multipart_payload(arguments['body'], schema['properties']['body'])
        else:
            media_type, body = operation.media_type, json.dumps(arguments['body'], ensure_ascii=False).encode()
        headers.extend(((b'content-type', media_type.encode()), (b'content-length', str(len(body)).encode())))
    return path, raw_path.encode(), urlencode(query).encode(), headers, body


def _confirmation_needed(operation, arguments):
    if not _confirmation_description(operation.method, operation.path):
        return False
    body = arguments.get('body')
    fields = body if isinstance(body, dict) else {}
    if operation.path == '/entities/status':
        return fields.get('status') == 'deleted'
    if operation.path.endswith('/{company_id}/status'):
        return fields.get('status') in ('inactive', 'rejected')
    if operation.path.endswith('/{company_id}/copy-knowledge'):
        return fields.get('mode') == 'replace'
    if operation.path == '/reprocess':
        return bool(fields.get('from'))
    return True


def _confirm(operation, principal, arguments):
    token = arguments.get('confirmation_token')
    payload = {key: value for key, value in arguments.items() if key != 'confirmation_token'}
    digest_input = [operation.tool['name'], principal.get('workspace_id'), payload]
    digest = hashlib.sha256(json.dumps(digest_input, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    with connect() as conn:
        if token is None:
            token = secrets.token_urlsafe(32)
            conn.execute('DELETE FROM xm.mcp_confirmations WHERE expires_at <= now()')
            conn.execute('''INSERT INTO xm.mcp_confirmations(token_hash, user_id, grant_id, action_hash, expires_at)
                VALUES (%s, %s, %s, %s, now() + interval '5 minutes')''', (
                hashlib.sha256(token.encode()).hexdigest(), principal['id'], principal['_mcp_grant_id'], digest))
            return {'confirmation_required': True, 'confirmation_token': token,
                    'expires_in': 300, 'action': operation.tool['title']}
        if not isinstance(token, str) or len(token) > 200:
            raise ToolError('Invalid confirmation token.')
        confirmed = conn.execute('''DELETE FROM xm.mcp_confirmations WHERE token_hash=%s AND user_id=%s
            AND grant_id=%s AND action_hash=%s AND expires_at > now() RETURNING 1''', (
            hashlib.sha256(token.encode()).hexdigest(), principal['id'], principal['_mcp_grant_id'], digest)).fetchone()
        if not confirmed:
            raise ToolError('Confirmation expired, was already used, or belongs to a different action.')
        return None


def _artifact_dir():
    return Path(os.getenv('XM_MCP_ARTIFACT_DIR', '/data/mcp-artifacts'))


def cleanup_mcp_files():
    """Discard expired and incomplete files from the MCP spool."""
    root = _artifact_dir()
    # A downloader that passed authorization just before expiry still needs time to open the file.
    cutoff = time.time() - FILE_LIFETIME.total_seconds() - 60
    for path in root.glob('xm-mcp-*'):
        if not re.fullmatch(r'xm-mcp-[0-9a-f-]{36}\.(?:bin|json|tmp|json\.tmp)', path.name):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue


def _download_filename(disposition):
    if disposition:
        header = Message()
        header['content-disposition'] = disposition
        name = header.get_filename()
        if name:
            return re.sub(r'[\x00-\x1f\x7f]', '_', name.replace('\\', '/').rsplit('/', 1)[-1]) or 'export'
    return 'export'


def _artifact_metadata(request, principal, operation, arguments, path, headers, file_id):
    resource = os.getenv('XM_MCP_PUBLIC_URL', str(request.url).split('?', 1)[0]).rstrip('/')
    return {
        'file_id': str(file_id),
        'filename': _download_filename(headers.get('content-disposition')),
        'mime_type': headers.get('content-type', 'application/octet-stream'),
        'download_url': f'{resource}/files/{file_id}',
        'expires_at': (datetime.now(timezone.utc) + FILE_LIFETIME).isoformat(),
        'user_id': str(principal['id']),
        'grant_id': str(principal['_mcp_grant_id']),
        'home_company': principal.get('workspace_id'),
        'company_id': arguments.get('company_id'),
        'workspace_user_id': arguments.get('workspace_user_id'),
        'method': operation.method,
        'path': path,
    }


def _resolve_artifact(principal, file_id):
    try:
        file_id = UUID(str(file_id))
        root = _artifact_dir()
        metadata = json.loads((root / f'xm-mcp-{file_id}.json').read_text())
        data_path = root / f'xm-mcp-{file_id}.bin'
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, 'File not found or expired.') from None
    if (
        metadata['user_id'] != str(principal['id'])
        or metadata['grant_id'] != str(principal['_mcp_grant_id'])
        or metadata['home_company'] != principal.get('workspace_id')
        or datetime.fromisoformat(metadata['expires_at']) <= datetime.now(timezone.utc)
        or not data_path.is_file()
    ):
        raise HTTPException(404, 'File not found or expired.')
    if (
        not mcp_allowed(principal, metadata['method'], metadata['path'])
        or principal['role'] != 'admin' and (
            metadata['company_id'] not in (None, principal['workspace_id'])
            or metadata['workspace_user_id'] not in (None, str(principal['id']))
        )
    ):
        raise HTTPException(403, 'Your account no longer has access to this file.')
    return data_path, metadata


def mcp_file_response(request: Request, principal, file_id):
    if not mcp_origin_allowed(request):
        raise HTTPException(403, 'Invalid Origin.')
    path, metadata = _resolve_artifact(principal, file_id)
    return FileResponse(path, media_type=metadata['mime_type'], filename=metadata['filename'], headers={
        'Cache-Control': 'private, no-store', 'Vary': 'Authorization', 'X-Content-Type-Options': 'nosniff',
    })


def _read_file(principal, arguments):
    _check_shape(arguments, READ_FILE_TOOL['inputSchema'])
    data_path, metadata = _resolve_artifact(principal, arguments['file_id'])
    offset = arguments.get('offset', 0)
    if type(offset) is not int or not 0 <= offset <= metadata['size_bytes']:
        raise ToolError('File offset is out of range.')
    try:
        with data_path.open('rb') as stream:
            stream.seek(offset)
            content = stream.read(FILE_CHUNK_BYTES)
    except FileNotFoundError:
        raise HTTPException(404, 'File not found or expired.') from None
    next_offset = offset + len(content)
    return {
        'file_id': metadata['file_id'], 'filename': metadata['filename'], 'mime_type': metadata['mime_type'],
        'size_bytes': metadata['size_bytes'], 'offset': offset,
        'next_offset': next_offset if next_offset < metadata['size_bytes'] else None,
        'data_base64': base64.b64encode(content).decode('ascii'),
    }


async def _dispatch(request, principal, operation, arguments, prepared):
    path, raw_path, query, headers, body = prepared
    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
        'http_version': '1.1', 'scheme': request.url.scheme,
        'method': operation.method, 'path': path, 'raw_path': raw_path,
        'root_path': '', 'query_string': query, 'headers': headers,
        'client': request.scope.get('client'), 'server': request.scope.get('server'),
        'state': {'xm_user': principal, 'xm_mcp_dispatch': True},
    }

    # The child ASGI app shares the existing authentication/authorization middleware.
    # It receives a principal from scope state only, never through HTTP headers.
    complete = Event()
    received = False
    status = 500
    content = bytearray()
    artifact, artifact_file, artifact_temp = None, None, None

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {'type': 'http.request', 'body': body, 'more_body': False}
        await complete.wait()
        return {'type': 'http.disconnect'}

    async def send(message):
        nonlocal status, artifact, artifact_file, artifact_temp
        if message['type'] == 'http.response.start':
            status = message['status']
            response_headers = {key.decode('latin1'): value.decode('latin1') for key, value in message['headers']}
            mime = response_headers.get('content-type', '').split(';', 1)[0]
            if status < 300 and ('content-disposition' in response_headers or mime in {
                'application/octet-stream', 'application/pdf', 'application/zip', 'text/csv',
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            }):
                file_id = uuid4()
                artifact = _artifact_metadata(request, principal, operation, arguments, path, response_headers, file_id)
                _artifact_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
                artifact_temp = _artifact_dir() / f'xm-mcp-{file_id}.tmp'
                artifact_file = artifact_temp.open('xb')
        elif message['type'] == 'http.response.body':
            part = message.get('body', b'')
            if artifact_file is not None:
                await run_in_threadpool(artifact_file.write, part)
            else:
                if len(content) + len(part) > _max_request_bytes():
                    raise ToolError('The response exceeds the MCP JSON limit. Narrow the request with filters or pagination.')
                content.extend(part)
            if not message.get('more_body'):
                complete.set()

    try:
        await request.app(scope, receive, send)
        if artifact_file is not None:
            artifact['size_bytes'] = artifact_file.tell()
            artifact_file.close()
            artifact_temp.replace(artifact_temp.with_suffix('.bin'))
            metadata_temp = artifact_temp.with_suffix('.json.tmp')
            try:
                metadata_temp.write_text(json.dumps(artifact))
                metadata_temp.replace(artifact_temp.with_suffix('.json'))
            except OSError:
                artifact_temp.with_suffix('.bin').unlink(missing_ok=True)
                raise
            return status, {key: artifact[key] for key in (
                'file_id', 'filename', 'mime_type', 'size_bytes', 'download_url', 'expires_at',
            )}
        try:
            data = json.loads(content)
        except ValueError:
            data = content.decode('utf-8', errors='replace') if content else None
        if status == 422 and isinstance(data, dict) and isinstance(data.get('detail'), list):
            # FastAPI validation details can echo inputs such as an invalid password or API key.
            data['detail'] = [
                {key: value for key, value in entry.items() if key != 'input'} if isinstance(entry, dict) else entry
                for entry in data['detail']
            ]
        return status, data
    finally:
        if artifact_file is not None:
            artifact_file.close()
            artifact_temp.unlink(missing_ok=True)


def _tool_result(status, data):
    structured = {'status': status, 'data': data}
    return {
        'structuredContent': structured,
        'content': [{'type': 'text', 'text': json.dumps(structured, ensure_ascii=False)}],
        'isError': status >= 400,
    }


async def _call_tool(request, principal, catalog, params):
    name, arguments = params.get('name'), params.get('arguments', {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise InvalidToolCall('Provide a tool name and an object of arguments.')
    if name == READ_FILE_TOOL['name']:
        return _tool_result(200, await run_in_threadpool(_read_file, principal, arguments))
    if name == DISCONNECT_TOOL['name']:
        from property_mcp_auth import disconnect
        _check_shape(arguments, DISCONNECT_TOOL['inputSchema'])
        await run_in_threadpool(disconnect, principal)
        return _tool_result(200, {'disconnected': True})
    operation = catalog.get(name)
    if operation is None:
        raise InvalidToolCall('Unknown tool.')
    if not mcp_allowed(principal, operation.method, operation.path):
        raise HTTPException(403, 'Your account does not have access to this action.')
    prepared = _prepare_call(operation, arguments)
    if _confirmation_needed(operation, arguments):
        confirmation = await run_in_threadpool(_confirm, operation, principal, arguments)
        if confirmation:
            return _tool_result(200, confirmation)
    status, data = await _dispatch(request, principal, operation, arguments, prepared)
    return _tool_result(status, data)


def _rpc_response(request_id, *, result=None, error=None, error_data=None, status_code=200):
    message = {'jsonrpc': '2.0', 'id': request_id}
    if error:
        message['error'] = {'code': error[0], 'message': error[1]}
        if error_data is not None:
            message['error']['data'] = error_data
    else:
        message['result'] = result
    return JSONResponse(message, status_code=status_code, headers={'Cache-Control': 'no-store'})


def _tool_page(principal, catalog, cursor):
    tools = [READ_FILE_TOOL, DISCONNECT_TOOL]
    tools.extend(
        operation.tool for operation in catalog.values()
        if mcp_allowed(principal, operation.method, operation.path)
    )
    tools.sort(key=lambda tool: tool['name'])
    if cursor is None:
        offset = 0
    elif isinstance(cursor, str) and re.fullmatch(r'[0-9]{1,8}', cursor) and int(cursor) < len(tools):
        offset = int(cursor)
    else:
        raise ToolError('Invalid tools cursor.')
    next_offset = offset + TOOL_PAGE_SIZE
    page = {'tools': tools[offset:next_offset]}
    if next_offset < len(tools):
        page['nextCursor'] = str(next_offset)
    return page


def _header_name(value):
    if value is None or not re.fullmatch(r'[\x21-\x7e](?:[\x20-\x7e\t]*[\x21-\x7e])?', value):
        return None
    if value.startswith('=?base64?') and value.endswith('?='):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode('utf-8')
        except (ValueError, binascii.Error):
            return None
    return value


def _modern_headers_match(headers, params, metadata, method):
    if headers.get('mcp-protocol-version') != metadata.get(MCP_META + 'protocolVersion'):
        return False
    if not headers.get('mcp-protocol-version') or headers.get('mcp-method') != method:
        return False
    name_fields = {'tools/call': 'name', 'resources/read': 'uri', 'prompts/get': 'name'}
    name_field = name_fields.get(method)
    if name_field:
        name = params.get(name_field)
        return isinstance(name, str) and _header_name(headers.get('mcp-name')) == name
    return True


def _server_info(request):
    return {'name': 'property-autoaudit', 'version': request.app.version}


def _instructions():
    return 'Use company_id to scope an action when switching companies. Operations follow the signed-in Property account permissions.'


async def handle_mcp(request: Request, principal):
    if not mcp_origin_allowed(request):
        return _rpc_response(None, error=(-32600, 'Invalid Origin.'), status_code=403)
    if request.method != 'POST':
        return Response(status_code=405, headers={'Allow': 'POST', 'Cache-Control': 'no-store'})
    incoming = bytearray()
    try:
        async for chunk in request.stream():
            if len(incoming) + len(chunk) > _max_request_bytes():
                return _rpc_response(None, error=(-32600, 'Request exceeds the MCP request limit.'), status_code=413)
            incoming.extend(chunk)
        message = json.loads(incoming.decode('utf-8'), parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        return _rpc_response(None, error=(-32700, 'Invalid JSON.'), status_code=400)

    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return _rpc_response(None, error=(-32600, 'Expected a JSON-RPC 2.0 message.'), status_code=400)
    method = message.get('method')
    is_request = 'id' in message
    request_id = message.get('id')
    if is_request and type(request_id) not in (str, int):
        return _rpc_response(None, error=(-32600, 'JSON-RPC id must be a string or integer.'), status_code=400)
    if method is None and is_request and ('result' in message or 'error' in message):
        return Response(status_code=202)
    if not isinstance(method, str):
        return _rpc_response(request_id, error=(-32600, 'JSON-RPC method must be a string.'), status_code=400)
    params = message.get('params', {})
    if not isinstance(params, dict):
        return _rpc_response(request_id, error=(-32602, 'Expected an object of params.'), status_code=400)
    if not is_request:
        return Response(status_code=202)

    protocol = request.headers.get('mcp-protocol-version')
    raw_metadata = params.get('_meta')
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    requested_version = metadata.get(MCP_META + 'protocolVersion')
    modern = protocol == MODERN_VERSION or requested_version is not None
    if modern:
        if not _modern_headers_match(request.headers, params, metadata, method):
            return _rpc_response(request_id, error=(-32020, 'MCP header mismatch.'), status_code=400)
    if protocol and protocol not in (*PROTOCOL_VERSIONS, MODERN_VERSION):
        return _rpc_response(request_id, error=(-32022, 'Unsupported MCP protocol version.'),
                             error_data={'supported': [MODERN_VERSION, *PROTOCOL_VERSIONS], 'requested': protocol},
                             status_code=400)
    if modern and not isinstance(metadata.get(MCP_META + 'clientCapabilities'), dict):
        return _rpc_response(request_id, error=(-32602, 'Missing client capabilities metadata.'), status_code=400)

    if method == 'server/discover' and modern:
        result = {
            'supportedVersions': [MODERN_VERSION, *PROTOCOL_VERSIONS],
            'capabilities': {'tools': {}},
            'instructions': _instructions(),
        }
    elif method == 'initialize' and not modern:
        version = params.get('protocolVersion')
        result = {
            'protocolVersion': version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            'serverInfo': _server_info(request),
            'capabilities': {'tools': {'listChanged': False}},
            'instructions': _instructions(),
        }
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        try:
            result = _tool_page(principal, tool_catalog(request.app), params.get('cursor'))
        except ToolError as error:
            return _rpc_response(request_id, error=(-32602, str(error)))
    elif method == 'tools/call':
        try:
            result = await _call_tool(request, principal, tool_catalog(request.app), params)
        except InvalidToolCall as error:
            return _rpc_response(request_id, error=(-32602, str(error)))
        except ToolError as error:
            result = _tool_result(400, {'detail': str(error)})
        except HTTPException as error:
            result = _tool_result(error.status_code, {'detail': error.detail})
        except Exception:
            logger.exception('Property MCP tool execution failed')
            result = _tool_result(500, {'detail': 'Property could not complete this action.'})
    else:
        return _rpc_response(request_id, error=(-32601, 'Method not found.'), status_code=404 if modern else 200)
    if modern:
        result['resultType'] = 'complete'
        result['_meta'] = {MCP_META + 'serverInfo': _server_info(request)}
    return _rpc_response(request_id, result=result)


def _invalid_number(value):
    raise ValueError(f'Invalid JSON number: {value}')
