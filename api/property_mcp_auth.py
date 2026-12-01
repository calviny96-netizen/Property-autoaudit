"""OAuth authorization for Property MCP, backed by the existing browser session."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from html import escape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Form, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import activity
from auth import COOKIE_NAME, USER_COLUMNS, USER_FROM, USER_SQL, current_user
from db import connect

router = APIRouter(include_in_schema=False)
SCOPE = 'property:mcp'
ACCESS_SECONDS = 3600
CODE_SECONDS = 120
CONSENT_SECONDS = 600
AUTHORIZE_PATH = '/api/mcp/oauth/authorize'
VERIFIER = re.compile(r'[A-Za-z0-9._~-]{43,128}')
CHALLENGE = re.compile(r'[A-Za-z0-9_-]{43}')
NO_STORE = {'Cache-Control': 'no-store', 'Pragma': 'no-cache'}
PAGE_HEADERS = {
    **NO_STORE,
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
}


@dataclass(frozen=True)
class Settings:
    resource: str
    origin: str
    clients: dict[str, list[str]]

    @property
    def oauth(self):
        return self.resource + '/oauth'

    @property
    def resource_metadata(self):
        return self.origin + '/.well-known/oauth-protected-resource' + urlsplit(self.resource).path


def _redirect_allowed(uri):
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    if any(char.isspace() or ord(char) < 32 for char in uri) or '\\' in uri:
        return False
    try:
        parsed = urlsplit(uri)
        port = parsed.port
        return (
            bool(parsed.hostname) and re.fullmatch(r'[A-Za-z0-9._:\[\]-]+', parsed.netloc)
            and port != 0 and not parsed.fragment and parsed.username is None
            and (parsed.scheme == 'https' or (
                parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1', '::1', 'localhost'}
            ))
        )
    except ValueError:
        return False


def settings():
    resource = os.getenv('XM_MCP_PUBLIC_URL', '').strip().rstrip('/')
    if not resource:
        raise HTTPException(404, 'Property MCP is disabled.')
    try:
        parsed = urlsplit(resource)
        clients = json.loads(os.getenv('XM_MCP_CLIENTS', '').strip() or '{}')
        if (
            not _redirect_allowed(resource) or parsed.path != '/api/mcp' or parsed.query
            or not isinstance(clients, dict)
            or any(not client or len(client) > 160 or not isinstance(uris, list) or not uris
                   or any(not _redirect_allowed(uri) for uri in uris) for client, uris in clients.items())
        ):
            raise ValueError('Invalid Property MCP configuration')
    except ValueError as exc:
        raise HTTPException(503, 'Property MCP configuration is invalid.') from exc
    return Settings(resource, f'{parsed.scheme}://{parsed.netloc}', clients)


def _client_redirects(conn, config, client_id):
    if client_id in config.clients:
        return config.clients[client_id]
    if not re.fullmatch(r'xm_dcr_[A-Za-z0-9_-]{43}', client_id):
        return ()
    row = conn.execute(
        'SELECT redirect_uris FROM xm.mcp_oauth_clients WHERE client_id=%s AND resource=%s',
        (client_id, config.resource),
    ).fetchone()
    return row['redirect_uris'] if row else ()


def _registered_redirects(config, client_id):
    if client_id in config.clients:
        return config.clients[client_id]
    if not client_id:
        return ()
    with connect() as conn:
        return _client_redirects(conn, config, client_id)


def _registration_redirect_allowed(uri):
    if not _redirect_allowed(uri) or '#' in uri:
        return False
    reserved = {'code', 'error', 'error_description', 'error_uri', 'iss', 'state'}
    return not reserved.intersection(key for key, _ in parse_qsl(urlsplit(uri).query))


def _register_client(config, redirect_uris, name):
    client_id = 'xm_dcr_' + secrets.token_urlsafe(32)
    with connect() as conn:
        conn.execute(
            'INSERT INTO xm.mcp_oauth_clients(client_id,resource,redirect_uris) VALUES(%s,%s,%s)',
            (client_id, config.resource, redirect_uris),
        )
    issued = {
        'client_id': client_id, 'client_id_issued_at': int(time.time()), 'redirect_uris': redirect_uris,
        'token_endpoint_auth_method': 'none', 'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'], 'scope': SCOPE,
    }
    if name:
        issued['client_name'] = name
    return JSONResponse(issued, status_code=201, headers=NO_STORE)


@router.post('/mcp/oauth/register')
async def register_client(request: Request):
    config = settings()
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
        return _oauth_error('invalid_client_metadata')
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 32 * 1024:
            return JSONResponse({'error': 'invalid_client_metadata'}, status_code=413, headers=NO_STORE)
        body.extend(chunk)
    try:
        metadata = json.loads(body)
    except (ValueError, RecursionError):
        return _oauth_error('invalid_client_metadata')
    if not isinstance(metadata, dict):
        return _oauth_error('invalid_client_metadata')
    redirects = metadata.get('redirect_uris')
    if (not isinstance(redirects, list) or not 1 <= len(redirects) <= 10
            or any(not _registration_redirect_allowed(uri) for uri in redirects)):
        return _oauth_error('invalid_redirect_uri')
    grants = metadata.get('grant_types', ['authorization_code'])
    name = metadata.get('client_name', '')
    if (
        metadata.get('token_endpoint_auth_method', 'none') != 'none'
        or metadata.get('response_types', ['code']) != ['code']
        or not isinstance(grants, list) or 'authorization_code' not in grants
        or any(grant not in ('authorization_code', 'refresh_token') for grant in grants)
        or not isinstance(name, str) or len(name) > 160
        or metadata.get('scope', SCOPE) not in ('', SCOPE)
    ):
        return _oauth_error('invalid_client_metadata')
    return await run_in_threadpool(_register_client, config, list(dict.fromkeys(redirects)), name)


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _active(user):
    return bool(
        user and user.get('workspace_id') and not user['is_locked'] and not user['must_change_password']
        and (user['role'] == 'admin' or user['company_status'] == 'active')
    )


def _unauthorized(config, *, invalid=False):
    error = ', error="invalid_token"' if invalid else ''
    return HTTPException(401, 'Sign in to Property AutoAudit to use MCP.', headers={
        **NO_STORE,
        'WWW-Authenticate': f'Bearer resource_metadata="{config.resource_metadata}", scope="{SCOPE}"{error}',
    })


def authenticate(request: Request):
    config = settings()
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not token.startswith('xm_mcp_') or len(token) > 100:
        raise _unauthorized(config, invalid=bool(token))
    with connect() as conn:
        user = conn.execute(
            f"""SELECT {USER_COLUMNS}, g.id AS _mcp_grant_id, s.token_hash AS _mcp_session_hash, g.client_id
              {USER_FROM}
              JOIN xm.sessions s ON s.user_id = u.id
              JOIN xm.mcp_grants g ON g.session_id = s.id
              WHERE g.access_hash=%s AND g.resource=%s
                AND s.expires_at > now() AND g.access_expires_at > now()
            """,
            (_digest(token), config.resource),
        ).fetchone()
        if not _active(user) or not _client_redirects(conn, config, user.pop('client_id')):
            raise _unauthorized(config, invalid=True)
    return user


def disconnect(principal):
    with connect() as conn:
        result = conn.execute('DELETE FROM xm.mcp_grants WHERE id=%s', (principal['_mcp_grant_id'],))
        if result.rowcount:
            activity.record(conn, 'mcp_disconnected', company_id=principal['workspace_id'], user=principal)
        conn.commit()


@router.get('/.well-known/oauth-authorization-server')
def authorization_metadata():
    config = settings()
    return {
        'issuer': config.origin,
        'authorization_endpoint': config.oauth + '/authorize',
        'token_endpoint': config.oauth + '/token',
        'registration_endpoint': config.oauth + '/register',
        'revocation_endpoint': config.oauth + '/revoke',
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'token_endpoint_auth_methods_supported': ['none'],
        'revocation_endpoint_auth_methods_supported': ['none'],
        'code_challenge_methods_supported': ['S256'],
        'scopes_supported': [SCOPE],
        'authorization_response_iss_parameter_supported': True,
    }


@router.get('/.well-known/oauth-protected-resource')
@router.get('/.well-known/oauth-protected-resource/api/mcp')
@router.get('/.well-known/oauth-protected-resource/mcp')
def protected_resource_metadata():
    config = settings()
    return {'resource': config.resource, 'authorization_servers': [config.origin],
            'scopes_supported': [SCOPE], 'bearer_methods_supported': ['header']}


def _authorization_params(config, data):
    values = {key: data.get(key, '') for key in (
        'response_type', 'client_id', 'redirect_uri', 'scope', 'state', 'resource',
        'code_challenge', 'code_challenge_method',
    )}
    if (
        values['response_type'] != 'code'
        or not values['client_id'] or values['redirect_uri'] not in _registered_redirects(config, values['client_id'])
        or values['scope'] not in {'', SCOPE} or values['resource'] not in {'', config.resource}
        or len(values['state']) > 2048
        or values['code_challenge_method'] != 'S256' or not CHALLENGE.fullmatch(values['code_challenge'])
    ):
        raise HTTPException(400, 'Invalid Property MCP authorization request.', headers=NO_STORE)
    return values


def _page(content, redirect_uri=None):
    # Chromium checks form-action against the registered callback after the 303 as well.
    form_action = "'none'"
    if redirect_uri:
        callback = urlsplit(redirect_uri)
        form_action = f"'self' {callback.scheme}://{callback.netloc}"
    headers = {**PAGE_HEADERS, 'Content-Security-Policy': (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
        f'form-action {form_action}'
    )}
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Connect to Property AutoAudit</title><style>'
        'body{background:#fff;color:#13244b;font:1rem system-ui,sans-serif;margin:0}'
        'main{max-width:30rem;margin:12vh auto;padding:1.5rem}'
        'h1{line-height:1.15}p{line-height:1.55}a,button{font:inherit}'
        'form{display:flex;gap:.75rem;flex-wrap:wrap;margin-top:1.5rem}'
        'button,.primary{background:#1648a6;color:#fff;border:1px solid #1648a6;'
        'border-radius:.5rem;padding:.65rem 1rem;text-decoration:none;cursor:pointer}'
        'button[value=deny]{background:#fff;color:#1648a6}'
        '</style><main><h1>Connect to Property AutoAudit</h1>' + content + '</main></html>',
        headers=headers,
    )


def _consent_mac(cookie, values, expires):
    payload = json.dumps([values, expires], sort_keys=True).encode()
    return hmac.digest(cookie.encode(), payload, 'sha256').hex()


@router.get('/mcp/oauth/authorize', response_class=HTMLResponse)
def authorize(request: Request):
    config = settings()
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise HTTPException(400, 'OAuth parameters must appear once.', headers=NO_STORE)
    values = _authorization_params(config, request.query_params)
    user = current_user(request)
    if not _active(user):
        after_login = AUTHORIZE_PATH + '?' + urlencode(values)
        login_url = '/?' + urlencode({'mcp_authorize': after_login})
        return _page(f'<p>Sign in with your Property AutoAudit account.</p>'
                     f'<a class="primary" href="{escape(login_url)}">Sign in</a>')
    expires = int(time.time()) + CONSENT_SECONDS
    cookie = request.cookies[COOKIE_NAME]
    fields = {**values, 'expires': str(expires), 'csrf_token': _consent_mac(cookie, values, expires)}
    hidden = ''.join(f'<input type="hidden" name="{name}" value="{escape(value)}">' for name, value in fields.items())
    return _page(
        f'<p>The client with callback <strong>{escape(values["redirect_uri"])}</strong> is requesting access as '
        f'<strong>{escape(user["email"])}</strong>. It can read and make changes using your account permissions.</p>'
        f'<form method="post" action="{AUTHORIZE_PATH}">{hidden}'
        '<button name="decision" value="allow">Allow access</button>'
        '<button name="decision" value="deny">Deny</button></form>',
        redirect_uri=values['redirect_uri'],
    )


def _callback(config, values, **params):
    redirect = urlsplit(values['redirect_uri'])
    query = [*parse_qsl(redirect.query, keep_blank_values=True), *params.items(), ('iss', config.origin)]
    if values['state']:
        query.append(('state', values['state']))
    url = urlunsplit(redirect._replace(query=urlencode(query)))
    return RedirectResponse(url, status_code=303, headers={**NO_STORE, 'Referrer-Policy': 'no-referrer'})


@router.post('/mcp/oauth/authorize')
def authorize_decision(
    request: Request,
    response_type: str = Form(),
    client_id: str = Form(),
    redirect_uri: str = Form(),
    code_challenge: str = Form(),
    code_challenge_method: str = Form(),
    expires: int = Form(),
    csrf_token: str = Form(),
    decision: str = Form(),
    scope: str = Form(''),
    state: str = Form(''),
    resource: str = Form(''),
):
    config = settings()
    values = _authorization_params(config, {
        'response_type': response_type, 'client_id': client_id, 'redirect_uri': redirect_uri,
        'code_challenge': code_challenge, 'code_challenge_method': code_challenge_method,
        'scope': scope, 'state': state, 'resource': resource,
    })
    cookie = request.cookies.get(COOKIE_NAME, '')
    now = int(time.time())
    if (
        not cookie or not now <= expires <= now + CONSENT_SECONDS
        or not re.fullmatch('[a-f0-9]{64}', csrf_token)
        or not hmac.compare_digest(csrf_token, _consent_mac(cookie, values, expires))
        or decision not in {'allow', 'deny'}
    ):
        raise HTTPException(400, 'Authorization page expired. Start the connection again.', headers=NO_STORE)
    if not _active(current_user(request)):
        raise _unauthorized(config)
    if decision == 'deny':
        return _callback(config, values, error='access_denied')
    code = secrets.token_urlsafe(32)
    with connect() as conn:
        conn.execute('DELETE FROM xm.mcp_authorization_codes WHERE expires_at <= now()')
        created = conn.execute(
            """INSERT INTO xm.mcp_authorization_codes(code_hash, session_id, client_id, redirect_uri, resource, challenge, expires_at)
               SELECT %s,s.id,%s,%s,%s,%s,now() + make_interval(secs => %s)
               FROM xm.sessions s WHERE s.token_hash=%s AND s.expires_at > now()""",
            (_digest(code), client_id, redirect_uri, config.resource, code_challenge, CODE_SECONDS, _digest(cookie)),
        )
        if created.rowcount != 1:
            raise _unauthorized(config)
        conn.commit()
    return _callback(config, values, code=code)


def _oauth_error(error):
    return JSONResponse({'error': error}, status_code=400, headers=NO_STORE)


def _exchange_code(conn, config, client_id, code, verifier, redirect_uri):
    if len(code) > 100 or not VERIFIER.fullmatch(verifier):
        return None
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    return conn.execute(
        """DELETE FROM xm.mcp_authorization_codes c USING xm.sessions s
           WHERE c.session_id=s.id AND s.expires_at > now() AND c.expires_at > now()
             AND c.code_hash=%s AND c.client_id=%s AND c.resource=%s AND c.redirect_uri=%s
             AND c.challenge=%s RETURNING s.id AS session_id, s.user_id""",
        (_digest(code), client_id, config.resource, redirect_uri, challenge),
    ).fetchone()


def _exchange_refresh(conn, config, client_id, token):
    if not token.startswith('xm_refresh_') or len(token) > 100:
        return None
    return conn.execute(
        """SELECT g.id, g.session_id, s.user_id FROM xm.mcp_grants g JOIN xm.sessions s ON s.id=g.session_id
           WHERE g.refresh_hash=%s AND g.client_id=%s AND g.resource=%s AND s.expires_at > now()
           FOR UPDATE OF g""",
        (_digest(token), client_id, config.resource),
    ).fetchone()


@router.post('/mcp/oauth/token')
def token_exchange(
    grant_type: str = Form(),
    client_id: str = Form(''),
    code: str = Form(''),
    code_verifier: str = Form(''),
    redirect_uri: str = Form(''),
    refresh_token: str = Form(''),
    resource: str = Form(''),
    scope: str = Form(''),
):
    config = settings()
    if resource not in {'', config.resource}:
        return _oauth_error('invalid_target')
    if scope not in {'', SCOPE}:
        return _oauth_error('invalid_scope')
    if grant_type not in {'authorization_code', 'refresh_token'}:
        return _oauth_error('unsupported_grant_type')
    with connect() as conn:
        redirects = _client_redirects(conn, config, client_id)
        if not redirects:
            return _oauth_error('invalid_client')
        if grant_type == 'authorization_code':
            if redirect_uri not in redirects:
                return _oauth_error('invalid_grant')
            grant = _exchange_code(conn, config, client_id, code, code_verifier, redirect_uri)
        else:
            grant = _exchange_refresh(conn, config, client_id, refresh_token)
        if not grant:
            return _oauth_error('invalid_grant')
        user = conn.execute(USER_SQL + ' WHERE u.id=%s', (grant['user_id'],)).fetchone()
        if not _active(user):
            return _oauth_error('invalid_grant')
        access = 'xm_mcp_' + secrets.token_urlsafe(32)
        refresh = 'xm_refresh_' + secrets.token_urlsafe(32)
        if grant_type == 'authorization_code':
            conn.execute(
                """INSERT INTO xm.mcp_grants(id,session_id,client_id,resource,access_hash,refresh_hash,access_expires_at)
                   VALUES(%s,%s,%s,%s,%s,%s,now() + make_interval(secs => %s))""",
                (uuid.uuid4(), grant['session_id'], client_id, config.resource, _digest(access), _digest(refresh), ACCESS_SECONDS),
            )
            activity.record(conn, 'mcp_connected', company_id=user['workspace_id'], user=user, detail={'client_id': client_id})
        else:
            conn.execute(
                """UPDATE xm.mcp_grants SET access_hash=%s, refresh_hash=%s,
                   access_expires_at=now() + make_interval(secs => %s) WHERE id=%s""",
                (_digest(access), _digest(refresh), ACCESS_SECONDS, grant['id']),
            )
        conn.commit()
    return JSONResponse({'access_token': access, 'refresh_token': refresh, 'token_type': 'Bearer',
                         'scope': SCOPE, 'expires_in': ACCESS_SECONDS}, headers=NO_STORE)


@router.post('/mcp/oauth/revoke')
def revoke(token: str = Form(), client_id: str = Form('')):
    config = settings()
    if not _registered_redirects(config, client_id):
        return _oauth_error('invalid_client')
    if len(token) <= 100:
        digest = _digest(token)
        with connect() as conn:
            revoked = conn.execute(
                """DELETE FROM xm.mcp_grants g USING xm.sessions s WHERE g.session_id=s.id
                   AND g.client_id=%s AND g.resource=%s AND (g.access_hash=%s OR g.refresh_hash=%s)
                   RETURNING s.user_id""",
                (client_id, config.resource, digest, digest),
            ).fetchone()
            if revoked:
                user = conn.execute(USER_SQL + ' WHERE u.id=%s', (revoked['user_id'],)).fetchone()
                activity.record(conn, 'mcp_disconnected', company_id=user and user['workspace_id'], user=user,
                                detail={'client_id': client_id})
            conn.commit()
    return Response(status_code=200, headers=NO_STORE)
