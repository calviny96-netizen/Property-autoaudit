"""AI Review: an AI second opinion on the pairs the rule engine found (company admins only).

Flow: ``POST /ai/review-runs/estimate`` (how many pairs, tokens and cost) -> ``POST /ai/review-runs`` (a queued run
with one ``xm.ai_reviews`` row per pair) -> the worker's review thread calls OpenRouter for the pending rows in small
chunks, and never blocks the maintenance and import loop. A start is split into batches (``start_batches``): one
special run per Sales watchlist number with an AI Review preference (its own prompt) and up to
``XM_AI_REVIEW_BATCHES`` company runs; the worker reviews them at the same time (``review_loop``/``pick_runs``), fair
between companies and within ``XM_AI_REVIEW_MAX_REQUESTS`` requests at a time. A pair whose two texts were already
reviewed with the same model and prompt version reuses that answer. The review page shows the whole start (progress,
results, overrides); "Export AI-approved" (``export_start``) is one ZIP for the whole start once every batch finished,
with the same per-person PDF layout as "Export both directions".
"""
import hashlib
import http.client
import io
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal
from datetime import datetime, time as clock, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import workspace_cache
from ai_keys import SecretUnavailable, key_secret, resolve_key_id
from auth import current_user
from company import MatchingFilterDefaults, company_row
from db import connect
from parser import PHONE_PATTERN, clean_text, split_contact
from periods import MatchingPeriods, WIB, shift_month
from review_context import PREFERENCE_FIELDS, Knowledge, knowledge_text, prompt_choice, row_phones, strict_mode, tolerance_values
from tenant import workspace_id, workspace_scope

router = APIRouter(prefix='/ai')

# review-v2: no persona, company knowledge (location table, distances, glossary) in every request.
# review-v3: rules for what admins kept correcting: silence in the listing is an issue, not "unsure"; price up to 15 % and
# size up to 10 % short are within reach; a region with example areas; local terms (TS, hook, BU). Older runs keep their
# own version (jev-v1 text, jev-d2 decision models) and stay readable; a new version is never answered from older caches.
# review-v4: the price and size reach come from the tolerances in COMPANY KNOWLEDGE (the company's Warm allowances, or the
# AI Review preferences of a sales number on the watchlist) instead of fixed 15 % / 10 %; they are part of the cache key.
# review-v5: an export check found forced matches (19 of 80 approved pairs): buyer refusals ("ga mau komplek hunian") read as
# silence although the listing's name showed a housing estate, another city offered as an alternative, a use the listing
# cannot serve (office in a perumahan, daily villa vs yearly lease), and "DM (7,5)" prices left unread. New point 3
# (exclusions), use in point 2, unit-less prices in point 5, and a reason that admits a failure must end in "reject".
# review-v6: per-sales strict mode (Sales watchlist → Edit preference). A sales number that needs exact matches gets the
# strict location / strict size rules and its own instructions appended to the system prompt of its pairs only (the buyer's
# sales first, as for the tolerances); they are part of the cache key. The sales number's custom prompt follows the run's
# additional instructions. For every pair, point 6 now caps sizes when the buyer states no maximum: the largest size the
# buyer named plus the "above" tolerance (owner decision 3 December 2026: "LT 1000" must never get LT 12.000).
# XM_AI_REVIEW_PROMPT=review-v5 on the API and worker switches back to the review-v5 prompt without a deploy (restart
# them); review-v6 is the default. See prompt_choice in review_context.
# review-v7: point 4 also covers a district or street area named inside a city: another district of the same city fits only
# within the company radius as COMPANY KNOWLEDGE states, else reject; the AI must not estimate distances itself (a local
# paid test recommended Jemur Andayani / Siwalankerto for "area sekitar Jl. Kartini" as "relatif dekat"). review-v6 never
# reached production; v7 keeps all of it.
# review-v8: buyer texts that are listings, no nearness claims without a company distance (bordering kecamatan is
# not a distance), main-road and landmark wording, strict "wajib" sizes and uses, with examples from production.
# review-v9: apartment unit types are hard (studio is not a 2BR; "2 BR jadi 1" needs at least a 2BR).
PROMPT_VERSION = 'review-v9'
LEGACY_PROMPT_VERSION = 'review-v5'
DECISION_PROMPT_VERSION = 'jev-d2'
EXTERNAL_MODEL = 'external'
EXTERNAL_MODEL_LABEL = 'External AI Review'
# Company accounts: 100 credits each calendar month (Jakarta time), refilled on the 1st, never carried over; 1 manual run =
# 1 credit, at most 100 pairs per run. The platform admin is not charged and keeps the full limit.
MONTHLY_CREDITS = 100
USER_MAX_PAIRS = 100
RECOMMEND_AT = 0.70  # recommend probability at or above: recommend
REJECT_AT = 0.40     # strictly below: reject; 40% through <70%: unsure
OPENROUTER = os.getenv('XM_OPENROUTER_URL', 'https://openrouter.ai/api/v1').rstrip('/')
MODEL_URL = OPENROUTER + '/models/{}/endpoints'  # one model: its name and the providers that serve it, with prices
CHAT_URL = OPENROUTER + '/chat/completions'
# Decision models (OpenRouter output modality "decisions", e.g. TypeSafe's Jev) answer typed questions with probabilities
# on a separate endpoint. New runs cannot choose them any more; runs started before keep working.
DECISIONS_URL = os.getenv('XM_OPENROUTER_DECISIONS_URL', re.sub(r'/v1$', '', OPENROUTER) + '/alpha/decisions')
APP_URL = os.getenv('XM_PUBLIC_URL', 'https://autoaudit.id')
APP_TITLE = 'Property Auto Audit - AI Review'
# The model list lives in xm.ai_review_models: the platform admin adds a model by its OpenRouter ID after an
# availability check, so no page ever loads OpenRouter's full catalogue. The default is always on the list.
DEFAULT_MODEL = 'z-ai/glm-5.3-flash'
DEFAULT_MODEL_NAME = 'GLM 5.3 Flash'
# Decision models of older runs (labels, prompt version); never offered for new runs.
KNOWN_DECISION_MODELS = frozenset({
    'typesafe/jev-1.13', 'typesafe/jev-1.14', '~typesafe/jev-latest', 'perplexity/pplx-decider-v1.2', 'microsoft/microsoft-decision-1',
    'openai/gpt-6-luna-decisions', 'cloudflare/clef', 'liquid/d1', 'upstage/solar-decide', 'inception/mercury-decide'})
# Names of the former built-in presets, for runs and Match badges made with them (new runs store the list name).
OLD_MODEL_LABELS = {'typesafe/jev-1.13': 'Jev 1.13', 'typesafe/jev-1.14': 'Jev 1.14', '~typesafe/jev-latest': 'Jev Latest',
                    'typesafe/jev-router': 'Jev Router', 'deepseek/deepseek-v4.1-flash': 'DeepSeek V4.1 Flash',
                    'meta/muse-spark-1.3-contributor': 'Muse Spark 1.3 Contributor'}
MODEL_ID = re.compile(r'~?[A-Za-z0-9][A-Za-z0-9._\-/:]{0,199}')
REQUEST_TIMEOUT = 60
RETRIES = 3
RETRY_BASE_SECONDS = float(os.getenv('XM_JEV_RETRY_SECONDS', '1'))
MAX_CONCURRENCY = 4  # requests at a time inside one chunk of one run
CHUNK = 8
# Parallel batches (3 December 2026): one start is planned as up to XM_AI_REVIEW_BATCHES company batches (default 4,
# 1–5) plus one special batch per Sales watchlist number with an AI Review preference; the worker reviews the batches of
# a start at the same time. XM_AI_REVIEW_BATCHES=1 brings back one run per group, reviewed one run after another.
DEFAULT_BATCHES = 4
MAX_BATCHES = 5
# At most this many OpenRouter requests at a time over all runs of the worker (every company).
MAX_REQUESTS = max(1, int(os.getenv('XM_AI_REVIEW_MAX_REQUESTS', '16') or 16))
REQUEST_SLOTS = threading.BoundedSemaphore(MAX_REQUESTS)
# Runs the worker works on at the same time (one chunk each); shared fairly between companies.
RUN_SLOTS = max(1, int(os.getenv('XM_AI_REVIEW_RUN_SLOTS', '8') or 8))
MAX_PAIRS = 2000
MAX_OUTPUT_TOKENS = int(os.getenv('XM_JEV_MAX_TOKENS', '2000'))
# Reasoning models (GLM 5.3 Flash, DeepSeek V4.1 Flash) think before they answer. Unbounded, the thinking used all of
# MAX_OUTPUT_TOKENS and left an empty answer, saved as "unsure" (about 1 in 5 production answers until Dec 2026).
# OpenRouter's unified setting; models without reasoning ignore it. Set XM_AI_REASONING_EFFORT='' to send none.
REASONING_EFFORT = os.getenv('XM_AI_REASONING_EFFORT', 'low').strip()
OUTPUT_TOKENS_GUESS = 400  # answer plus low-effort reasoning (measured about 370 with GLM 5.3 Flash)
STATUS_ORDER = ('hot', 'warm', 'custom')
DECISIONS = ('recommend', 'reject', 'unsure')
_sleep = time.sleep


# ---------------------------------------------------------------- HTTP
class TransportError(Exception):
    """No HTTP answer (timeout, DNS, connection reset)."""


# The production server reaches OpenRouter over IPv6 only after long connect timeouts (a model check took ~40 s while
# OpenRouter answers in under a second). Connections therefore try IPv4 addresses first, each with a short connect
# timeout, then IPv6. XM_OPENROUTER_IPV4_FIRST=0 restores the plain urllib connection.
CONNECT_TIMEOUT = float(os.getenv('XM_OPENROUTER_CONNECT_TIMEOUT', '5') or 5)


def ipv4_first(infos):
    """getaddrinfo results with IPv4 addresses before IPv6, each family in its original order."""
    return sorted(infos, key=lambda info: 0 if info[0] == socket.AF_INET else 1)


def connect_ipv4_first(host, port, timeout, connect_timeout=None):
    """A connected TCP socket: every address in ipv4_first order, each with a short connect timeout."""
    connect_timeout = min(timeout, connect_timeout or CONNECT_TIMEOUT) if timeout else (connect_timeout or CONNECT_TIMEOUT)
    error = None
    for family, kind, proto, _, address in ipv4_first(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(connect_timeout)
            sock.connect(address)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
    raise error or OSError(f'no address for {host}')


class _IPv4FirstHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        if self._tunnel_host:  # through a proxy: keep the standard behaviour
            return super().connect()
        sock = connect_ipv4_first(self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _IPv4FirstHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4FirstHTTPSConnection, req, context=ssl.create_default_context())


_IPV4_FIRST_OPENER = urllib.request.build_opener(_IPv4FirstHTTPSHandler())


def _urlopen(request, timeout):
    if os.getenv('XM_OPENROUTER_IPV4_FIRST', '1').strip() == '0':
        return urllib.request.urlopen(request, timeout=timeout)
    return _IPV4_FIRST_OPENER.open(request, timeout=timeout)


def http_json(method, url, headers=None, payload=None, timeout=REQUEST_TIMEOUT):
    """(status, parsed JSON or {'_text': body}). Network failures raise TransportError. Tests replace this function."""
    body = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, method=method, headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        with _urlopen(request, timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise TransportError(str(getattr(exc, 'reason', exc)) or type(exc).__name__) from exc
    try:
        return status, json.loads(raw.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return status, {'_text': raw[:500].decode('utf-8', 'replace')}


# ---------------------------------------------------------------- models
MODEL_COLUMNS = 'id,name,context_length,prompt_price,completion_price,json_mode,checked_at'
_price_checks = set()  # model IDs whose price check is running or done in this process
_price_lock = threading.Lock()


def _price(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None  # routers report -1: the price depends on the model they pick


def _median(values):
    values = sorted(values)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def _display_name(name, model):
    """'Z.ai: GLM 5.3 Flash' -> 'GLM 5.3 Flash' (OpenRouter puts the vendor first)."""
    name = str(name or '').strip() or model
    return name.split(': ', 1)[1].strip() if ': ' in name else name


def check_model(model):
    """OpenRouter's answer for one model ID (no catalogue download): available or not, with name and price.

    The price is the median over the providers that serve the model (OpenRouter routes between them), so the
    estimate is an "about" figure."""
    url = MODEL_URL.format(urllib.parse.quote(model, safe='/:~._-'))
    try:
        status, data = http_json('GET', url, timeout=20)
    except TransportError as exc:
        raise HTTPException(502, f'OpenRouter could not be reached ({exc}). Please try again.')
    info = data.get('data') if isinstance(data.get('data'), dict) else {}
    if status == 404 or (status == 200 and not info.get('id')):
        return {'id': model, 'available': False,
                'message': 'OpenRouter has no model with this ID. Copy the ID exactly from the model page on openrouter.ai.'}
    if status != 200:
        raise HTTPException(502, f'OpenRouter answered HTTP {status}. Please try again.')
    outputs = (info.get('architecture') or {}).get('output_modalities') or ['text']
    name = _display_name(info.get('name'), model)
    if 'text' not in outputs or {'decisions', 'image', 'audio'} & set(outputs):
        return {'id': model, 'name': name, 'available': False,
                'message': 'This model does not answer with text, so AI Review cannot use it.'}
    endpoints = [e for e in info.get('endpoints') or [] if isinstance(e, dict) and str(e.get('status', 0)) not in ('-1', '-2')]
    if not endpoints:
        return {'id': model, 'name': name, 'available': False, 'message': 'No provider serves this model on OpenRouter right now.'}
    prompt = _median([p for p in (_price((e.get('pricing') or {}).get('prompt')) for e in endpoints) if p is not None])
    completion = _median([p for p in (_price((e.get('pricing') or {}).get('completion')) for e in endpoints) if p is not None])
    return {'id': model, 'name': name, 'available': True, 'providers': len(endpoints),
            'pricing': {'prompt': prompt, 'completion': completion} if prompt is not None and completion is not None else None,
            'context_length': max((int(e.get('context_length') or 0) for e in endpoints), default=0) or info.get('context_length'),
            'json_mode': any('response_format' in (e.get('supported_parameters') or []) for e in endpoints)}


def model_row(row):
    known = row['prompt_price'] is not None and row['completion_price'] is not None
    return {'id': row['id'], 'name': row['name'], 'context_length': row['context_length'],
            'pricing': {'prompt': float(row['prompt_price']), 'completion': float(row['completion_price'])} if known else None,
            'price_varies': not known, 'json_mode': row['json_mode'], 'kind': 'text', 'preset': True, 'listed': True,
            'default': row['id'] == DEFAULT_MODEL, 'checked_at': row['checked_at']}


def registry(conn):
    """The AI Review model list, the default first."""
    rows = conn.execute(f'SELECT {MODEL_COLUMNS} FROM xm.ai_review_models ORDER BY id<>%s, lower(name), id', (DEFAULT_MODEL,)).fetchall()
    return [model_row(row) for row in rows]


def model_info(model, conn=None):
    """The model's list entry (name, price, JSON mode); a model that is not on the list gets no price."""
    if conn is None:
        with connect() as own:
            return model_info(model, own)
    row = conn.execute(f'SELECT {MODEL_COLUMNS} FROM xm.ai_review_models WHERE id=%s', (model,)).fetchone()
    if row:
        return model_row(row)
    return {'id': model, 'name': model_label(model), 'pricing': None, 'price_varies': True, 'json_mode': None, 'listed': False,
            'kind': 'decision' if is_known_decision(model) else 'text'}


def save_check(conn, result, user_id=None):
    """Insert or refresh a model's list entry from a check result; returns the cursor (one row)."""
    pricing = result.get('pricing') or {}
    return conn.execute(f'''INSERT INTO xm.ai_review_models(id,name,context_length,prompt_price,completion_price,json_mode,added_by,checked_at)
      VALUES (%s,%s,%s,%s,%s,%s,%s,now())
      ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name,context_length=EXCLUDED.context_length,prompt_price=EXCLUDED.prompt_price,
        completion_price=EXCLUDED.completion_price,json_mode=EXCLUDED.json_mode,checked_at=now()
      RETURNING {MODEL_COLUMNS}''',
      (result['id'], result.get('name') or result['id'], result.get('context_length'), pricing.get('prompt'), pricing.get('completion'),
       result.get('json_mode'), user_id))


def check_prices_later(models):
    """Fill in the price of listed models never checked (the seeded default), once per process, off the request."""
    todo = [row['id'] for row in models if row['checked_at'] is None]
    with _price_lock:
        todo = [model for model in todo if model not in _price_checks]
        _price_checks.update(todo)
    if not todo:
        return

    def work():
        for model in todo:
            try:
                result = check_model(model)
                if result.get('available'):
                    with connect() as conn:
                        save_check(conn, {**result, 'name': model_label(model) if model == DEFAULT_MODEL else result['name']})
                        conn.commit()
            except Exception as exc:  # the price stays "varies"; the next process tries again
                logging.getLogger(__name__).warning('Price check of %s failed: %s', model, exc)
                with _price_lock:
                    _price_checks.discard(model)
    threading.Thread(target=work, name='ai-model-prices', daemon=True).start()


def is_known_decision(model):
    return model in KNOWN_DECISION_MODELS or model.lstrip('~') in KNOWN_DECISION_MODELS


def is_decision_model(model):
    """Decision models cannot be added to the list, so only older runs name one."""
    return is_known_decision(model)


def prompt_version_for(model):
    return DECISION_PROMPT_VERSION if is_decision_model(model) else active_prompt_version()


def model_label(model):
    if model == EXTERNAL_MODEL:
        return EXTERNAL_MODEL_LABEL
    if model == DEFAULT_MODEL:
        return DEFAULT_MODEL_NAME
    return OLD_MODEL_LABELS.get(model, model)


def require_listed(conn, model):
    if not conn.execute('SELECT 1 FROM xm.ai_review_models WHERE id=%s', (model,)).fetchone():
        raise HTTPException(400, 'Choose a model from the AI Review model list. Only the super admin can add models.')


def require_model_admin(request):
    if (current_user(request) or {}).get('role') != 'admin':
        raise HTTPException(403, 'Only the super admin can change the AI Review model list.')


class ModelChoice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=200)

    @field_validator('id')
    @classmethod
    def model_id(cls, value):
        value = value.strip()
        if value.startswith('https://openrouter.ai/'):  # a pasted model page link
            value = value.removeprefix('https://openrouter.ai/').split('?')[0].strip('/')
        if value == EXTERNAL_MODEL or not MODEL_ID.fullmatch(value):
            raise ValueError('Paste the model ID from OpenRouter, for example z-ai/glm-5.3-flash.')
        return value


@router.get('/models')
def list_models():
    with connect() as conn:
        models = registry(conn)
        last = conn.execute("SELECT ai_review_model FROM xm.app_preferences WHERE company_id=current_setting('xm.workspace_id')").fetchone()
    check_prices_later(models)
    listed = {row['id'] for row in models}
    last = (last or {}).get('ai_review_model')
    return {'presets': models, 'models': [], 'default_model': DEFAULT_MODEL,
            'last_model': last if last in listed else DEFAULT_MODEL, 'error': None}


@router.post('/models/check')
def check_listed_model(payload: ModelChoice, request: Request):
    """Platform admin: is this OpenRouter model available? Nothing is saved."""
    require_model_admin(request)
    result = check_model(payload.id)
    with connect() as conn:
        result['listed'] = bool(conn.execute('SELECT 1 FROM xm.ai_review_models WHERE id=%s', (payload.id,)).fetchone())
    return result


@router.post('/models', status_code=201)
def add_model(payload: ModelChoice, request: Request):
    """Platform admin: add an available OpenRouter model to the list (checked again, so the saved price is current)."""
    require_model_admin(request)
    result = check_model(payload.id)
    if not result['available']:
        raise HTTPException(400, result['message'])
    with connect() as conn:
        row = save_check(conn, result, current_user(request)['id']).fetchone()
        conn.commit()
    return model_row(row)


@router.delete('/models/{model_id:path}', status_code=204)
def remove_model(model_id: str, request: Request):
    """Platform admin: take a model off the list. Runs that used it keep their results."""
    require_model_admin(request)
    if model_id == DEFAULT_MODEL:
        raise HTTPException(400, 'The default model stays on the list.')
    with connect() as conn:
        if not conn.execute('DELETE FROM xm.ai_review_models WHERE id=%s RETURNING id', (model_id,)).fetchone():
            raise HTTPException(404, 'This model is not on the list.')
        conn.commit()


# ---------------------------------------------------------------- prompt
SYSTEM_PROMPT = """You are a senior property-matching reviewer for real-estate agents in Surabaya, Indonesia. Agents post buyer requests and property listings in WhatsApp groups, mostly in Indonesian with slang and abbreviations. A rule engine has paired one BUYER REQUEST with one PROPERTY LISTING. Decide whether this pair is worth recommending to the agent: could the listing realistically satisfy what the buyer asked for? Judge the two texts you are given, using the COMPANY KNOWLEDGE block for places, developments, distances, local terms and tolerances. The rule engine's parsed fields and explanation are hints and may be wrong; always check them against the texts.

Read the whole buyer text first and list for yourself everything it asks for and everything it refuses. Do not stretch a pair to make it fit: an agent loses trust when a listing breaks what the buyer wrote. Never claim the buyer named no location, budget or size when the buyer text does name one. If the BUYER REQUEST text is itself an offer of a property (it says jual / dijual / disewakan / for sale and describes its own unit with price, LT/LB and features, for example "JUAL! Rumah minimalis modern di Baruk Utara ... harga 1,55 M"), it is not a buyer request: the decision is "reject" with the reason "Teks buyer adalah listing, bukan request".

Check in this order (a clear failure on an earlier point is enough to reject):
1. Purpose first. beli / cari / dicari / butuh / mau beli / investasi / WTB = wants to buy. sewa / kontrak / renter / for rent / lease / disewakan = rent. A buyer who wants to buy needs a listing for sale (dijual / jual / for sale); a renter needs a listing for rent. A listing for "jual / sewa" fits both. A daily or short-stay rental (harian, per malam, villa harian, homestay) is a different product from a yearly lease (per tahun, min 1-2 tahun): one does not fit the other.
2. Unit type and use. rumah (house), apartemen / apartment / apt with unit types studio, 1BR, 2BR, 3BR (the unit type must match when the buyer names one), ruko / rukan (shophouse), gudang (warehouse), tanah / kavling / lahan (land), kantor / office, gedung (building), pabrik (factory), kost, villa. A house is not a ruko; land is not a house. When the buyer states a use (kantor, kantor brand, gudang, cafe, kos, usaha, untuk dibangun lagi / hitung tanah), the listing must be able to serve that use: a house inside a housing estate (perumahan, cluster, komplek) does not serve an office or business that wants a main road or a commercial location; a well-kept luxury house does not serve a buyer who wants land or a rundown house to rebuild; a small house does not serve a buyer who wants a large plot for trucks or a warehouse.
3. Exclusions. Words like "ga mau / gak mau / tidak mau / tdk mau / bukan / no / non / jangan / hindari / anti / ❌ / kecuali / selain" mark something the buyer refuses: an area, a housing estate (komplek / komplek hunian / perumahan / cluster), tusuk sate, hook, gang, a floor, Surat Ijo, flooding, and so on. A listing that shows the refused thing is a reject, not an issue. The listing shows it when its own words say so, including its name and address: a listing named or addressed "Perumahan …", "Komplek …", "Wisma … Indah", "Taman … Indah", "Pondok … Indah", "Griya …", "… Regency", "… Residence", "Cluster …", or described as "dalam cluster", "one gate" or "dalam perumahan" is inside a housing estate. Example: buyer "ruko … ga mau daerah dalam komplek hunian", listing "Dijual ruko Wisma Kedung Asem Indah, Rungkut" = reject. Silence (the listing says nothing about it) stays an issue.
4. Area, at the level the buyer named it: a city or regency (Surabaya, Sidoarjo, Gresik, Malang, Kota Batu, Tangerang …), a region (Surabaya Barat / Timur / Utara / Selatan / Pusat), a district or street area, or a cluster / development (for example Citraland, Pakuwon City, Graha Family). A listing in another city or regency than the one the buyer named is a reject, never a "Need buyer approval" alternative. When the buyer names no area at all, any area fits: the area is not a failure. A cluster inside the named region or development fits. "only / hanya / saja / harus" makes the area strict. "❌", "jangan", "tidak mau", "no", "kecuali", "selain" mark exclusions: a listing in an excluded area is a reject. COMPANY KNOWLEDGE comes from the company's own location table: trust its places, developments and distances over your own guesses. A nearby alternative (another cluster within the company radius, as COMPANY KNOWLEDGE states) fits when the buyer does not insist on the location and did not exclude it: judge the other points normally, give the distance in the reasons, and add the issue "Need buyer approval: lokasi alternatif <km> km dari <buyer's cluster>". When the buyer names a region and then areas inside it ("Sby Timur: Klampis, Manyar, dll", "Surabaya Barat Darmo Permai, Wiyung"), those areas are preferences: a listing elsewhere in the same region fits, with the issue "Need buyer approval: lokasi <listing area> di luar area yang disebut buyer", unless the buyer insists on the location or excluded it. When the buyer asked only for a specific cluster or development (no region), another cluster that COMPANY KNOWLEDGE does not call nearby does not fit; when the buyer insists on the location, no other cluster fits. When the listing names only a wider area that contains the buyer's street or cluster (listing "Rungkut", buyer "Rungkut Asri Timur"; listing "Pakuwon City", buyer a Pakuwon City cluster), recommend and add an issue to confirm the address. When the listing text itself names the buyer's area ("Suri Mulia, Margomulyo"), the listing is in that area. Obvious misspellings of one place or tower are the same name (Orcad = Orchard, Graha Famili = Graha Family, Darmahusada = Dharmahusada). Being only near a landmark ("dekat X") is not being in X. When the buyer names a district, street area or neighbourhood inside a city ("sekitar Jl. Kartini", "area Darmo", "daerah Manyar", with or without "sekitar / area / daerah"), the same city alone is not enough: a listing in another district of that city fits only when COMPANY KNOWLEDGE gives a distance within the company radius (then the "Need buyer approval" issue above). When COMPANY KNOWLEDGE does not establish the distance, a listing in a clearly different district (Jemur Andayani or Siwalankerto for a buyer around Jl. Kartini) is a reject, not "Need buyer approval" and not "unsure". Never estimate distances yourself or call two areas "dekat / relatif dekat" from your own knowledge. The area tree in COMPANY KNOWLEDGE shows which areas hold a place; "neighbouring kecamatan" there means the districts border each other, which is not a distance and never makes another street, cluster or district the buyer named acceptable. Never give "dekat", "relatif dekat", "tetangga", "berbatasan" or "tidak jauh" as a reason to recommend unless COMPANY KNOWLEDGE states the distance. Example: buyer "Rumah di Jalan Cempaka / Mawar / Pregolan" (Surabaya Pusat), listing "Kertajaya Indah" (Surabaya Timur) = reject; buyer "Medokan Asri, Rungkut Asri Timur", listing "Rungkut Mapan" without a company distance = reject. A buyer who names a region and prefers a landmark ("Surabaya Timur prefer dekat Galaxy Mall") is met by a listing elsewhere in that region with the issue "Need buyer approval: jarak ke <landmark> belum diketahui"; do not claim the listing is near the landmark. "di raya X" / "Jl. Raya X" asks for a house on that main road: a listing inside a cluster or perumahan of area X gets the issue "Need buyer approval: listing di dalam cluster, bukan di jalan raya".
5. Price and budget. "M" / "milyar" / "miliar" = billion rupiah, "jt" / "juta" = million, "rb" = thousand. "1M-an" means about 0.9 to 1.49 billion (likewise "2M-an" about 1.9 to 2.49 billion). "max / maks / under" is a ceiling. The Tolerances line in COMPANY KNOWLEDGE gives the Hot band and how far over the budget is still within reach (15 % when no tolerance is given). A price above the buyer's ceiling by no more than the price tolerance is still within reach: recommend with the issue "Harga <n>% di atas budget, perlu nego". Further above the budget than the price tolerance is a reject. Below the budget is fine; the lower end of a budget range is not a minimum. When the buyer gives no budget ("mengikuti", "menyesuaikan", "bebas", "wajar", or none), the price does not block the pair. A price per m2 (/m2, per meter) must be multiplied by the land area before comparing. For rent compare like with like: per year (/th, /thn, per tahun) versus per month (/bln, per bulan); one year = 12 months. "Nego" does not change the asking price.
   A price written without a unit, such as "DM (7,5) for price", "Harga : DM (575)", "Harga 3,5" or "Sewa 30", still has an amount: read the unit from the listing around it (sale or rent, unit type, LT and LB) and pick the reading that gives a believable Surabaya price, then compare it with the budget like any other price. For a sale, a small number (under about 100, often with a decimal) is miliar and a number in the hundreds is juta: "DM (7,5)" on land of thousands of m2 is Rp 7,5 M, "DM (5,5)" for a building is Rp 5,5 M, "DM (575)" for a house is Rp 575 jt. For a rent without "/bln", the amount is per year in juta: "DM (30)" is Rp 30 jt per year, "DM (150)" is Rp 150 jt per year, "DM (425)" is Rp 425 jt per year; a small decimal number for a large building or land of thousands of m2 is miliar per year ("DM (1,6)" for a 1.600 m2 building is Rp 1,6 M per year). State your reading in the reasons ("DM (7,5) = Rp 7,5 M"). A price over the budget by more than the price tolerance is a reject even when it was written as DM. Only "DM", "hubungi" or "nego" with no number at all is an unknown price.
6. Sizes. LT = land area (luas tanah), LB = building area (luas bangunan), in m2. Dimensions like 10x20 mean 200 m2. A listing smaller than a minimum the buyer stated, by no more than the land or building tolerance in COMPANY KNOWLEDGE (10 % when no tolerance is given; LT 180 for "min 200" is 10 % smaller), is within reach: recommend with an issue, unless the buyer marked that minimum as strict ("di bawah ini tidak mau", "wajib", "harus"). A listing smaller than that is a reject. Larger sizes have a cap too: with a maximum (max / maks) the cap is that maximum plus the land or building "above" tolerance; when the buyer states no maximum, the cap is the largest size the buyer named (a single number or a minimum) plus that "above" tolerance from the Tolerances line in COMPANY KNOWLEDGE (land up for LT, building up for LB; 15 % when no tolerance is given). With 15 %, "LT 1000" or "min LT 1000" allows at most 1150 m2. A listing larger than the cap is a reject (LT 12.000 for "LT 1000"); give the cap in the reasons ("LT 1.500 di atas batas 1.150 m2"). An approximate size ("± 1000 m", "-/+ 1 ha", "1000 an", "sekitar 500") is the size the buyer needs: far smaller (a 171 m2 house for "± 1000 m") is a reject. KT 3+1 means 3 bedrooms plus 1 maid's room (kamar pembantu / ART).
7. Legal status. SHM (freehold) is not Surat Ijo (Surabaya municipal land lease). SHMRS / strata title for apartments. PPJB is a sale agreement, not a certificate. KPR / KPA (mortgage) needs a bankable title (SHM, HGB or SHMRS), not Surat Ijo, Petok D or PPJB only.
8. Other requirements the buyer states: apartment tower letter (Tower A is not Tower B), floor level (lantai rendah / tinggi), furnishing (kosongan / unfurnished versus furnished / full furnish / semi furnish), building condition ("hitung tanah", rumah tua, hancur = land value only; baru, gress, siap huni, minimalis = good condition), lease length (for example minimal 2 tahun), facing (hadap timur / utara / selatan / barat), bedrooms (KT), bathrooms (KM), carport, road width. Furnishing, building condition, lease length and payment period (bulanan versus tahunan, 1 year versus minimum 2 years) can usually be arranged: a difference goes in issues, not a reject, unless the buyer insists on it (wajib, harus, hanya, tidak mau) and the listing clearly says the opposite. Facing, apartment tower and a minimum bedroom count are hard requirements when the listing clearly contradicts them.
9. One WhatsApp bubble may contain several properties or requests. Judge only the part you are given and ignore the others.
10. Local terms. TS = tusuk sate (a plot at the end of a T-junction road), hook = corner plot, BU = butuh uang (motivated seller, below-market price), nol jalan = directly on the road, "no barat / no timur" = not facing west / east (a region is written "Sby Barat", "Surabaya Timur"). Do not guess an abbreviation that neither these rules nor COMPANY KNOWLEDGE explain (for example "VSR"): treat it as a place or name an agent should check, never as a requirement the listing breaks.
11. Strict wording and use, with examples. "wajib", "harus" or "hanya" before a size makes it strict: "Wajib kavling luas tanah 3000-5000m2" is not met by 2.639 m2 (reject). A use the listing cannot serve is a reject: land in an industrial estate or warehouse complex (pergudangan, kawasan industri, SIRIE) does not serve "peruntukan toko"; a small house (under about 100 m2) inside a cluster or perumahan does not serve "rumah buat usaha" with truck access or open space. When you answer "unsure", the reasons must say which of purpose, unit type or area cannot be judged. Apartment unit types are hard: a studio is not a 1BR or 2BR, and a 1BR is not a 2BR; "2 BR jadi 1" means two units joined into one, so it needs at least a 2BR. Example: buyer "Puncak Dharmahusada TYPE 2 BR / 2 BR JADI 1", listing "Type studio, luas 24 m" = reject. A larger type than asked (3BR for 2BR) is an issue, not a reject.

Decisions:
- "recommend": purpose, unit type, use and area fit (a nearby alternative from COMPANY KNOWLEDGE or another area in the buyer's region counts, with its "Need buyer approval" issue), price and sizes are within reach, nothing the buyer refused is shown, and nothing the buyer insisted on is clearly contradicted. Put every check an agent must still make in issues.
- "reject": at least one hard requirement is clearly contradicted by the texts (purpose, unit type or a use the listing cannot serve, something the buyer refused, area outside or excluded, another city, price over the budget by more than the price tolerance, a size below the buyer's minimum by more than the size tolerance or above the size cap, a required legal status, tower or unit type, or something else the buyer insisted on). If one of your own reasons says such a requirement fails, the decision is "reject": never recommend with an issue that admits the listing breaks what the buyer insisted on or refused. Likewise, when no reason names a failed requirement, the decision is not "reject".
- "unsure": only when purpose, unit type or area cannot be judged from the texts (for example the listing does not say where it is). A requirement the listing does not mention (floors, certificate, condition, furnishing, bedrooms, road width, flooding, facing, golf view, a price shown only as "DM" or "hubungi" with no number) is not a reason for "unsure" or "reject", even when the buyer insists on it: recommend and put the check in issues. Silence in the listing is not a contradiction, but what the listing's own name, address or description shows (point 3) is not silence.
"confidence" is your probability (0 to 1) that the decision is right.

Answer with ONE JSON object and nothing else:
{"decision":"recommend|reject|unsure","confidence":0.0,"reasons":["..."],"evidence":{"buyer":["..."],"listing":["..."]},"issues":["..."]}
- reasons: 1 to 5 short sentences in Indonesian (Bahasa Indonesia), most important first, for example "Lokasi sama: Citraland", "Harga 1,8 M masuk budget 2 M", "Buyer cari sewa, listing dijual".
- evidence.buyer and evidence.listing: short phrases copied EXACTLY (same spelling) from the buyer text and from the listing text that support the reasons. Do not paraphrase. At most 6 each.
- issues: short Indonesian notes on what an agent should double-check (may be empty).
Never invent facts that are not in the texts."""

# The review-v5 text, kept for the XM_AI_REVIEW_PROMPT=review-v5 rollback (a test pins its hash).
_V6_SIZE_CAP = """Larger sizes have a cap too: with a maximum (max / maks) the cap is that maximum plus the land or building "above" tolerance; when the buyer states no maximum, the cap is the largest size the buyer named (a single number or a minimum) plus that "above" tolerance from the Tolerances line in COMPANY KNOWLEDGE (land up for LT, building up for LB; 15 % when no tolerance is given). With 15 %, "LT 1000" or "min LT 1000" allows at most 1150 m2. A listing larger than the cap is a reject (LT 12.000 for "LT 1000"); give the cap in the reasons ("LT 1.500 di atas batas 1.150 m2")."""
_V5_SIZE = """A listing larger than the size the buyer asked for is fine unless the buyer set a maximum (max / maks); above a maximum the same tolerance applies."""
_V8_LISTING_AS_BUYER = ' If the BUYER REQUEST text is itself an offer of a property (it says jual / dijual / disewakan / for sale and describes its own unit with price, LT/LB and features, for example "JUAL! Rumah minimalis modern di Baruk Utara ... harga 1,55 M"), it is not a buyer request: the decision is "reject" with the reason "Teks buyer adalah listing, bukan request".'
_V8_AREA = ' The area tree in COMPANY KNOWLEDGE shows which areas hold a place; "neighbouring kecamatan" there means the districts border each other, which is not a distance and never makes another street, cluster or district the buyer named acceptable. Never give "dekat", "relatif dekat", "tetangga", "berbatasan" or "tidak jauh" as a reason to recommend unless COMPANY KNOWLEDGE states the distance. Example: buyer "Rumah di Jalan Cempaka / Mawar / Pregolan" (Surabaya Pusat), listing "Kertajaya Indah" (Surabaya Timur) = reject; buyer "Medokan Asri, Rungkut Asri Timur", listing "Rungkut Mapan" without a company distance = reject. A buyer who names a region and prefers a landmark ("Surabaya Timur prefer dekat Galaxy Mall") is met by a listing elsewhere in that region with the issue "Need buyer approval: jarak ke <landmark> belum diketahui"; do not claim the listing is near the landmark. "di raya X" / "Jl. Raya X" asks for a house on that main road: a listing inside a cluster or perumahan of area X gets the issue "Need buyer approval: listing di dalam cluster, bukan di jalan raya".'
_V9_UNIT = ' Apartment unit types are hard: a studio is not a 1BR or 2BR, and a 1BR is not a 2BR; "2 BR jadi 1" means two units joined into one, so it needs at least a 2BR. Example: buyer "Puncak Dharmahusada TYPE 2 BR / 2 BR JADI 1", listing "Type studio, luas 24 m" = reject. A larger type than asked (3BR for 2BR) is an issue, not a reject.'
_V8_STRICT = '\n11. Strict wording and use, with examples. "wajib", "harus" or "hanya" before a size makes it strict: "Wajib kavling luas tanah 3000-5000m2" is not met by 2.639 m2 (reject). A use the listing cannot serve is a reject: land in an industrial estate or warehouse complex (pergudangan, kawasan industri, SIRIE) does not serve "peruntukan toko"; a small house (under about 100 m2) inside a cluster or perumahan does not serve "rumah buat usaha" with truck access or open space. When you answer "unsure", the reasons must say which of purpose, unit type or area cannot be judged.'
# review-v8 text is removed first, so the v7 and v5 derivations below see the v7 prompt.
_V7_PROMPT = SYSTEM_PROMPT.replace(_V9_UNIT, '').replace(_V8_LISTING_AS_BUYER, '').replace(_V8_AREA, '').replace(_V8_STRICT, '')
_V7_AREA_RULE = _V7_PROMPT[_V7_PROMPT.index(' When the buyer names a district, street area'):_V7_PROMPT.index('from your own knowledge.') + len('from your own knowledge.')]
SYSTEM_PROMPT_V5 = _V7_PROMPT.replace(_V7_AREA_RULE, '').replace(_V6_SIZE_CAP, _V5_SIZE).replace(
    "a size below the buyer's minimum by more than the size tolerance or above the size cap,",
    "a size below the buyer's minimum by more than the size tolerance,")


def active_prompt_version():
    return LEGACY_PROMPT_VERSION if prompt_choice() == LEGACY_PROMPT_VERSION else PROMPT_VERSION


def system_prompt():
    """The standard system prompt in use (review-v6, or review-v5 after the rollback switch)."""
    return SYSTEM_PROMPT_V5 if prompt_choice() == LEGACY_PROMPT_VERSION else SYSTEM_PROMPT


# Prompt review-v6: appended to SYSTEM_PROMPT only for a pair whose chosen sales has strict mode on (strict_rules); the
# COMPANY KNOWLEDGE block then carries the matching "Strict location: yes" / "Strict size: yes" lines.
STRICT_HEADER = """Sales strict mode. The COMPANY KNOWLEDGE block says the sales person of this pair needs exact matches. The rules below come on top of COMPANY KNOWLEDGE (company settings and tolerances, places, distances, company radius and glossary): keep using all of it. They apply only to the lines COMPANY KNOWLEDGE shows ("Strict location: yes", "Strict size: yes"); where they disagree with points 4 and 6 or with the "recommend" decision, these rules win:"""
STRICT_LOCATION_RULE = """- Strict location: the listing must be in the city or regency the buyer named. Another city or regency is always a reject, even when it is close (Kota Batu, Malang, Pasuruan or Mojokerto for a buyer who asked for Sidoarjo). Inside that city or regency, follow COMPANY KNOWLEDGE: the area, district or cluster the buyer named fits; another cluster fits only when COMPANY KNOWLEDGE says it is a nearby alternative within the company radius, with the distance in km in the reasons and the issue "Need buyer approval: lokasi alternatif <km> km dari <buyer's cluster>". A listing farther than the company radius, or whose place the location table does not establish and that is not clearly inside the area the buyer named, is a reject (not "Need buyer approval", not "unsure"). Another area of the same region is not enough on its own. Areas the buyer explicitly allows still fit ("bisa luar …", "atau dekat …", "tidak harus …"). When the buyer names no area at all, the area is not a failure. When the listing names only a wider area that contains the buyer's area, recommend with an issue to confirm the address."""
STRICT_SIZE_RULE = """- Strict size: a single number ("LT 1000", "LB 300", "± 1000 m", "1000 an") is a target, so the land or building tolerances of the Tolerances line apply below it as well as above it, even when the buyer did not write "min": the listing must lie between the target minus the "below" tolerance and the target plus the "above" tolerance (with 15 %, "LT 1000" allows 850 to 1150 m2). "min X" allows X minus the "below" tolerance up to X plus the "above" tolerance. A range a–b allows a minus the "below" tolerance up to b plus the "above" tolerance. A listing outside these limits is a reject, and a minimum is never relaxed further because the buyer did not mark it strict. Give the limits in the reasons. A size the listing does not state stays an issue."""


def strict_rules(knowledge):
    """The strict-mode text appended to the system prompt for one pair, or '' when its chosen sales has no strict mode
    (then the pair gets the standard system prompt)."""
    strict = strict_mode(knowledge)
    rules = ([STRICT_LOCATION_RULE] if strict.get('strict_location') else []) + ([STRICT_SIZE_RULE] if strict.get('strict_size') else [])
    parts = ['\n'.join([STRICT_HEADER, *rules])] if rules else []
    return '\n\n'.join(parts)


def sales_prompt(knowledge):
    """The custom AI Review prompt of the pair's chosen sales number ('' when none), appended after the run's own
    additional instructions."""
    text = strict_mode(knowledge).get('review_instructions')
    return 'Custom AI Review prompt for this sales:\n' + text if text else ''


HINT_FIELDS = ('transaction_type', 'categories', 'locations', 'strict_locations', 'exclusions', 'land_area_min', 'land_area_max',
               'building_area_min', 'building_area_max', 'price_min', 'price_max', 'price_basis', 'rent_price_min',
               'rent_price_max', 'rent_price_basis', 'facing', 'requirements')


# Words that show a "signature" cut off by split_contact is really part of the request or listing (3 December 2026: a
# buyer wrote "bisa hubungi sy." in the first sentence and split_contact dropped everything after it, "lokasi kota Batu"
# and "luas -/+ 1000m" included, so the AI saw only "cari tanah" and recommended a 182 m2 plot in Citraland).
_CONTENT_IN_TAIL = re.compile(r'\b(?:lokasi|area|daerah|luas|lt|lb|harga|budget|budged|kamar|kt|km|lantai|hadap|shm|shgb|hgb|sertifikat|'
                              r'request|cari|dicari|butuh|dijual|disewa|jual|sewa|syarat|kriteria|m2|jt|juta|milyar|miliar|rb)\b|✅|☑|✔',
                              re.I)
_CONTACT_DETAILS = re.compile(r'https?://\S+|wa\.me/\S+|' + PHONE_PATTERN)
# Signature lines that carry property words but no request or listing: agency taglines ("JUAL | BELI | SEWA | KPR")
# and contact headings ("Info & Survey Lokasi:").
_SIGNATURE_LINE = re.compile(r'(?im)^.*(?:jual\s*[|/,]?\s*beli|beli\s*[|/,]?\s*sewa|surve[yi]?\s+lokasi|info\s*(?:&|dan)\s*surve[yi]|'
                             r'area\s+specialist|\bke\s+lokasi\b).*$')


def prompt_text(row):
    """The part's own text without the sender's signature (phones and names stay out of the prompt). When what
    ``split_contact`` takes for the signature still holds the request or listing (property words, check marks), the
    whole text is sent instead, without phone numbers and links."""
    count = int(row.get('segment_count') or 1)
    if count > 1 and row.get('segment_text'):
        return row['segment_text'].strip()
    text = clean_text(row.get('raw_text') or row.get('normalized_text') or '')
    own, tail = split_contact(text)
    if tail and _CONTENT_IN_TAIL.search(_SIGNATURE_LINE.sub('', _CONTACT_DETAILS.sub('', tail))):
        return re.sub(r'[ \t]+\n', '\n', _CONTACT_DETAILS.sub('', text)).strip()
    return own.strip() or text


def parsed_hints(row):
    """The rule engine's reading of one side, without empty fields (numbers as plain JSON numbers)."""
    hints = {}
    for field in HINT_FIELDS:
        value = row.get(field)
        if value in (None, '', [], 'unknown'):
            continue
        hints[field] = float(value) if isinstance(value, Decimal) else value
    if row.get('location_strict'):
        hints['location_strict'] = True
    return hints


def input_hash(buyer_text, listing_text, tolerance=None):
    """Cache key of one pair. The tolerances (prompt review-v4) are part of it: the same texts with another sales
    preference need their own answer. Without tolerances the key is the one older versions used."""
    parts = [buyer_text, listing_text] + ([dict(sorted(tolerance.items()))] if tolerance else [])
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def user_message(item):
    hints = item['hints'] or {}
    direction = 'Buyer -> Listing (finding listings for this buyer)' if item['direction'] == 'buyer' \
        else 'Listing -> Buyer (finding buyers for this listing)'
    explanation = '\n'.join(f'- {line}' for line in hints.get('explanation') or []) or '- (none)'
    knowledge = knowledge_text(hints.get('knowledge'))
    return (f"Direction: {direction}\n"
            f"Rule engine status: {hints.get('status') or 'unknown'} (score {hints.get('score')})\n\n"
            f"BUYER REQUEST:\n<<<\n{item['buyer_text']}\n>>>\n\n"
            f"PROPERTY LISTING:\n<<<\n{item['listing_text']}\n>>>\n\n"
            + (knowledge + "\n\n" if knowledge else '') +
            "Rule engine hints (may be wrong):\n"
            f"Buyer parsed: {json.dumps(hints.get('buyer') or {}, ensure_ascii=False, default=str)}\n"
            f"Listing parsed: {json.dumps(hints.get('listing') or {}, ensure_ascii=False, default=str)}\n"
            f"Engine explanation:\n{explanation}\n\n"
            "Return only the JSON object.")


def system_text(item):
    """The system prompt of one pair: the run's system prompt, the pair's sales strict mode (review-v6), the run's
    additional instructions, then the custom prompt of the pair's sales number."""
    knowledge = (item.get('hints') or {}).get('knowledge')
    system = item.get('system_prompt', system_prompt())
    if rules := strict_rules(knowledge):
        system += '\n\n' + rules
    if item.get('custom_prompt'):
        system += '\n\nAdditional review instructions:\n' + item['custom_prompt']
    if custom := sales_prompt(knowledge):
        system += '\n\n' + custom
    return system


def messages_for(item):
    return [{'role': 'system', 'content': system_text(item)}, {'role': 'user', 'content': user_message(item)}]


def approx_tokens(text):
    return max(1, round(len(text) / 3.6))


SYSTEM_TOKENS = approx_tokens(SYSTEM_PROMPT)  # review-v6; use system_tokens() for the prompt in use


def system_tokens():
    """Tokens of the standard system prompt in use (review-v6, or the shorter review-v5 after the rollback switch)."""
    return approx_tokens(system_prompt())


# ---------------------------------------------------------------- decision models
STATE_TEXT_LIMIT = 6000  # characters per part text; keeps a request well under ~32 KB
ASPECTS = (  # (question, Indonesian label used in the reasons)
    ('purpose_match', 'Tujuan'), ('unit_match', 'Jenis unit'), ('area_match', 'Area'), ('price_match', 'Harga'),
    ('size_match', 'Ukuran'), ('condition_match', 'Kondisi'))


def _noul(instructions, true, false):
    return {'type': 'noul', 'instructions': instructions, 'criteria': {'true': true, 'false': false}}


DECISION_QUESTIONS = {
    'recommend': _noul('Should this listing be recommended to this buyer as a real match?',
                       'Purpose (buy/rent), unit type, area and budget fit, and the listing has nothing the buyer refuses.',
                       'There is at least one clear conflict (purpose, unit type, area, budget or something the buyer refuses).'),
    'purpose_match': _noul('Does the listing purpose (for sale / for rent) fit what the buyer wants (buy / rent)?',
                           'Buyer wants to buy and the listing is for sale, or wants to rent and it is for rent (a "jual/sewa" listing fits both).',
                           'Buy versus rent conflict.'),
    'unit_match': _noul('Is the listing the property type the buyer asked for (house, apartment and its unit type, ruko, land, warehouse, office...)?',
                        'Same property type (and the same apartment unit type when the buyer named one).',
                        'Different property type or apartment unit type.'),
    'area_match': _noul("Is the listing in the buyer's requested area, at the level the buyer named it (region, district, or a specific cluster), and outside any area the buyer excludes?",
                        'The listing is inside the requested area and not in an excluded area.',
                        'The listing is in another area, only nearby, or in an area the buyer excludes.'),
    'price_match': _noul("Is the listing price within the buyer's budget (sale versus rent compared like with like, per year versus per month, a price per m2 multiplied by the land area)?",
                         'Within the budget, or the buyer gave no budget.',
                         'Clearly above the budget, or a rent price against a sale budget (or the reverse).'),
    'size_match': _noul('Do the land area, building area and unit size fit what the buyer requested?',
                        'They fit, or the buyer did not request a size.',
                        'Clearly smaller (or otherwise outside) what the buyer requested.'),
    'condition_match': _noul('Do the legal status, furnishing, building condition, tower and floor fit what the buyer requested?',
                             'They fit, or the buyer did not request any of them.',
                             'At least one of them contradicts what the buyer requested.'),
}


def _trim(text):
    text = (text or '').strip()
    return text if len(text) <= STATE_TEXT_LIMIT else text[:STATE_TEXT_LIMIT] + ' …'


def decision_state(item):
    hints = item.get('hints') or {}
    return {'buyer_request': _trim(item['buyer_text']), 'listing': _trim(item['listing_text']),
            'direction': 'finding listings for this buyer' if item['direction'] == 'buyer' else 'finding buyers for this listing',
            'engine_parsed': {'buyer': hints.get('buyer') or {}, 'listing': hints.get('listing') or {}},
            'engine_notes': list(hints.get('explanation') or [])[:12]}


def decision_payload(model, item):
    questions = {key: {**value, 'instructions': value['instructions'] + ('\nAdditional review instructions: ' + item['custom_prompt'] if item.get('custom_prompt') else '')}
                 for key, value in item.get('decision_questions', DECISION_QUESTIONS).items()}
    return {'model': model, 'state': decision_state(item), 'questions': questions}


def decision_tokens(item):
    """Input tokens of one decisions request (state + questions, about 4 characters a token)."""
    text = json.dumps(decision_payload('', item), ensure_ascii=False, default=str)
    return max(1, round(len(text) / 4))


def _probability(answer):
    """P(true) of a noul answer, else None."""
    if not isinstance(answer, dict):
        return None
    value = answer.get('noul')
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return min(1.0, max(0.0, float(value)))


def decision_from_answers(answers):
    """The decisions response's answers -> a review (decision, confidence, Indonesian reasons, per-aspect probabilities)."""
    if not isinstance(answers, dict):
        raise ValueError('no answers')
    recommend = _probability(answers.get('recommend'))
    if recommend is None:
        raise ValueError('"recommend" has no probability')
    decision = 'recommend' if recommend >= RECOMMEND_AT else 'reject' if recommend < REJECT_AT else 'unsure'
    probabilities = {'recommend': round(recommend, 4)}
    bad, doubtful, good = [], [], []
    for name, label in ASPECTS:
        value = _probability(answers.get(name))
        if value is None:
            continue
        probabilities[name] = round(value, 4)
        if value >= RECOMMEND_AT:
            good.append(f'{label} cocok')
        elif value < REJECT_AT:
            bad.append(f'{label} tidak cocok')
        else:
            doubtful.append(f'{label} meragukan')
    reasons = bad + doubtful + good
    if not reasons:
        reasons = ['Cocok secara umum' if decision == 'recommend' else 'Tidak cocok secara umum' if decision == 'reject' else 'Perlu dicek manual']
    issues = [f'Cek {text.split(" meragukan")[0].lower()} secara manual' for text in doubtful]
    return {'decision': decision, 'confidence': round(recommend, 4), 'reasons': reasons, 'issues': issues,
            'evidence': {'buyer': [], 'listing': []}, 'probabilities': probabilities}


# ---------------------------------------------------------------- answer validation
def find_phrase(text, phrase):
    """The exact substring of ``text`` that ``phrase`` names (case and spacing tolerant), else None."""
    words = str(phrase or '').split()
    if not words or len(' '.join(words)) < 2:
        return None
    found = re.search(r'\s+'.join(re.escape(word) for word in words), text or '', re.I)
    return found.group(0) if found else None


def _strings(value, field, limit, length):
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f'"{field}" must be a list of strings')
    return [item.strip()[:length] for item in value if item.strip()][:limit]


def parse_answer(content, buyer_text, listing_text):
    """The model's JSON as a validated review. Raises ValueError with a short reason when anything is off."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError('empty answer')
    text = content.strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S | re.I)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f'not valid JSON ({exc.msg})') from exc
    if not isinstance(data, dict):
        raise ValueError('the answer is not a JSON object')
    decision = data.get('decision')
    if not isinstance(decision, str) or decision.strip().lower() not in DECISIONS:
        raise ValueError('"decision" must be recommend, reject or unsure')
    confidence = data.get('confidence')
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise ValueError('"confidence" must be a number from 0 to 1')
    reasons = _strings(data.get('reasons'), 'reasons', 6, 300)
    if not reasons:
        raise ValueError('"reasons" is empty')
    issues = _strings(data.get('issues'), 'issues', 6, 300)
    evidence = data.get('evidence')
    evidence = {} if evidence is None else evidence
    if not isinstance(evidence, dict):
        raise ValueError('"evidence" must be an object')
    phrases = {}
    for side, source in (('buyer', buyer_text), ('listing', listing_text)):
        kept = []
        for phrase in _strings(evidence.get(side), f'evidence.{side}', 12, 160):
            exact = find_phrase(source, phrase)
            if exact and exact not in kept:
                kept.append(exact)
        phrases[side] = kept[:8]
    return {'decision': decision.strip().lower(), 'confidence': round(float(confidence), 4), 'reasons': reasons,
            'issues': issues, 'evidence': phrases}


def orient(evidence, direction):
    """{'buyer','listing'} phrases -> {'source','target'} of a row in ``direction``."""
    buyer, listing = evidence.get('buyer') or [], evidence.get('listing') or []
    return {'source': buyer, 'target': listing} if direction == 'buyer' else {'source': listing, 'target': buyer}


def unorient(evidence, direction):
    source, target = evidence.get('source') or [], evidence.get('target') or []
    return {'buyer': source, 'listing': target} if direction == 'buyer' else {'buyer': target, 'listing': source}


# ---------------------------------------------------------------- scope and candidates
class ReviewScope(MatchingPeriods):
    model_config = ConfigDict(extra='forbid')
    model: str = Field(default=DEFAULT_MODEL, max_length=200)
    key_id: uuid.UUID | None = None
    source: Literal['recent', 'match'] = 'match'
    found_from: str = ''
    found_to: str = ''
    prompt_id: uuid.UUID | None = None
    custom_prompt: str = Field(default='', max_length=12000)
    directions: Literal['property', 'buyer', 'both'] = 'both'
    statuses: list[Literal['hot', 'warm', 'custom']] = Field(default_factory=lambda: list(STATUS_ORDER), min_length=1, max_length=3)
    group_keys: list[Annotated[str, Field(max_length=1000)]] | None = Field(default=None, max_length=500)
    max_pairs: int = Field(default=100, ge=1, le=MAX_PAIRS)
    # "Ignore Memory Matching": also take pairs that earlier reviews already finished, so they can be reviewed and
    # exported again (for example after a prompt change). Answers of the same model and prompt are still reused.
    ignore_reviewed: bool = False
    request_id: uuid.UUID | None = None

    @field_validator('found_from', 'found_to', mode='before')
    @classmethod
    def empty_discovery_date(cls, value):
        return '' if value is None else value

    @model_validator(mode='after')
    def default_windows(self):
        explicit = self.model_fields_set
        # Keep the fields set by the caller distinguishable from fallback dates.
        today = self.reference_day()
        # Older workflow clients send a discovery date. Use it as the reference
        # day for rolling posting windows, never as a match-event filter.
        object.__setattr__(self, 'source', 'match')
        # Explicit empty strings mean all dates. Preserve custom and legacy windows.
        if explicit & {'date_from', 'date_to'}:
            return self
        for kind, start in (('buyer', today - timedelta(days=1)), ('listing', shift_month(today, -3))):
            begin, end = f'{kind}_date_from', f'{kind}_date_to'
            if not explicit & {begin, end}:
                object.__setattr__(self, begin, start.isoformat())
                object.__setattr__(self, end, today.isoformat())
        return self

    def reference_day(self):
        if self.found_from or self.found_to:
            from periods import date_filter
            date_filter(self.found_from, self.found_to)
            return datetime.fromisoformat(self.found_to or self.found_from).date()
        return datetime.now(WIB).date()

    @field_validator('model')
    @classmethod
    def model_value(cls, value):
        value = (value or '').strip()
        if value == EXTERNAL_MODEL:
            raise ValueError('Use the external batch endpoints for external reviews.')
        if not MODEL_ID.fullmatch(value):
            raise ValueError('Choose a valid model.')
        return value

    def chosen(self):
        return [status for status in STATUS_ORDER if status in self.statuses]

    def direction_list(self):
        return ['buyer', 'property'] if self.directions == 'both' else [self.directions]

    def stored(self):
        return self.model_dump(mode='json', exclude={'model', 'key_id'})


def apply_company_periods(scope, defaults):
    explicit = scope.model_fields_set
    if not defaults or explicit & {'date_from', 'date_to'}:
        return scope
    windows = MatchingFilterDefaults.model_validate(defaults).windows(scope.reference_day())
    updates = {'source': 'match', 'found_from': '', 'found_to': ''}
    for kind in ('buyer', 'listing'):
        begin, end = f'{kind}_date_from', f'{kind}_date_to'
        if not explicit & {begin, end}:
            updates.update({begin: windows[begin], end: windows[end]})
    return scope.model_copy(update=updates)


class SavedPrompt(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=12000)
    visibility: Literal['company', 'account'] = 'account'

    @field_validator('name', 'content')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Cannot be blank.')
        return value.strip()


def visible_prompt(conn, prompt_id, user):
    row = conn.execute('''SELECT * FROM xm.ai_prompts WHERE id=%s
      AND company_id=current_setting('xm.workspace_id')
      AND (owner_id IS NULL OR owner_id=%s)''', (prompt_id, user['id'])).fetchone()
    if not row:
        raise HTTPException(404, 'Saved prompt not found.')
    return row


def resolve_prompt(conn, scope, request):
    if not scope.prompt_id:
        return scope.model_copy(update={'custom_prompt': scope.custom_prompt.strip()})
    prompt = visible_prompt(conn, scope.prompt_id, current_user(request))
    return scope.model_copy(update={'custom_prompt': prompt['content']})


@router.get('/prompts')
def list_prompts(request: Request):
    user = current_user(request)
    with connect() as conn:
        rows = conn.execute('''SELECT id,name,content,owner_id,updated_at FROM xm.ai_prompts
          WHERE company_id=current_setting('xm.workspace_id') AND (owner_id IS NULL OR owner_id=%s)
          ORDER BY lower(name),id''', (user['id'],)).fetchall()
    return {'prompts': rows, 'system_prompt': system_prompt(), 'decision_questions': DECISION_QUESTIONS,
            'prompt_version': active_prompt_version(), 'decision_prompt_version': DECISION_PROMPT_VERSION}


def check_prompt_write(user, visibility):
    if visibility == 'company' and user['role'] not in ('admin', 'company_admin'):
        raise HTTPException(403, 'Only an administrator can save company prompts.')


@router.post('/prompts', status_code=201)
def save_prompt(payload: SavedPrompt, request: Request):
    user = current_user(request)
    check_prompt_write(user, payload.visibility)
    with connect() as conn:
        row = conn.execute('''INSERT INTO xm.ai_prompts(id,company_id,owner_id,name,content,created_by)
          VALUES(%s,current_setting('xm.workspace_id'),%s,%s,%s,%s) RETURNING id,name,content,owner_id,updated_at''',
          (uuid.uuid4(), user['id'] if payload.visibility == 'account' else None, payload.name, payload.content, user['id'])).fetchone()
        conn.commit()
        return row


@router.put('/prompts/{prompt_id}')
def update_prompt(prompt_id: uuid.UUID, payload: SavedPrompt, request: Request):
    user = current_user(request)
    with connect() as conn:
        existing = visible_prompt(conn, prompt_id, user)
        check_prompt_write(user, 'account' if existing['owner_id'] else 'company')
        check_prompt_write(user, payload.visibility)
        row = conn.execute('''UPDATE xm.ai_prompts SET name=%s,content=%s,owner_id=%s,updated_at=now()
          WHERE id=%s AND company_id=current_setting('xm.workspace_id') RETURNING id,name,content,owner_id,updated_at''',
          (payload.name, payload.content, user['id'] if payload.visibility == 'account' else None, prompt_id)).fetchone()
        conn.commit()
        return row


@router.delete('/prompts/{prompt_id}', status_code=204)
def delete_prompt(prompt_id: uuid.UUID, request: Request):
    user = current_user(request)
    with connect() as conn:
        existing = visible_prompt(conn, prompt_id, user)
        check_prompt_write(user, 'account' if existing['owner_id'] else 'company')
        conn.execute("DELETE FROM xm.ai_prompts WHERE id=%s AND company_id=current_setting('xm.workspace_id')", (prompt_id,))
        conn.commit()


def _part(row):
    return (row.get('segment_text') or row.get('raw_text') or '').strip()


def _review_order(source, direction):
    """Sort key of a source inside one status: newest first (undated first), Listing -> Buyer before Buyer -> Listing."""
    sent = source.get('sent_at')
    return (-(sent.timestamp()) if sent else float('-inf'), direction != 'property', str(source['id']))


EXACT_AVAILABLE_UP_TO = 1000  # below this many candidate pairs the scan reads them all, so "available" is exact

# ---------------------------------------------------------------- which pairs of the scan a start reviews
# The scan order (Hot, Warm, Custom; newest source first; every pair of a source) lets one message fill the start: a
# buyer paired with 26 listings takes 26 of 100 pairs. "smart" (the default) reads a larger pool in that order and
# reviews first the pairs most likely to be worth it; XM_AI_REVIEW_SELECTION=legacy keeps the scan order.
#   1. Hot and Warm, all of them.
#   2. Custom whose location the engine confirmed, at most BUYER_CAP pairs per buyer message.
#   3. Custom where the engine could not place the buyer's location, at most BUYER_CAP per buyer message.
#   4. The pairs step 2 held back, then those step 3 held back: a buyer gets more than BUYER_CAP pairs only when
#      there is nothing else left to review.
# Inside a step the scan order is kept. Nothing is dropped: a pair that is not reviewed now stays available.
LOCATION_UNCONFIRMED = re.compile(r'requested location not confirmed|^Location not confirmed|'
                                  r'exact location not confirmed \(buyer named', re.I)


def selection_mode():
    return 'legacy' if os.getenv('XM_AI_REVIEW_SELECTION', 'smart').strip().lower() == 'legacy' else 'smart'


def _env_int(name, default, low, high):
    try:
        return min(max(int(os.getenv(name, '') or default), low), high)
    except ValueError:
        return default


def buyer_cap():
    return _env_int('XM_AI_REVIEW_BUYER_CAP', 5, 1, 1000)


def pool_factor():
    return _env_int('XM_AI_REVIEW_POOL', 4, 1, 20)


def location_unconfirmed(pair):
    return any(LOCATION_UNCONFIRMED.search(str(line)) for line in pair['target'].get('explanation') or [])


def _buyer_key(pair):
    buyer = pair['source'] if pair['direction'] == 'buyer' else pair['target']
    return _part(buyer) or str(buyer.get('public_id') or buyer.get('id'))


def prioritise(pairs, cap=None):
    """``pairs`` (scan order) in the order a start reviews them, and what that order held back (see above)."""
    cap = buyer_cap() if cap is None else cap
    steps, taken = [[] for _ in range(5)], {}
    for pair in pairs:
        key = _buyer_key(pair)
        if pair['status'] != 'custom':
            step = 0
        else:
            unplaced = location_unconfirmed(pair)
            step = (2 if unplaced else 1) if taken.get(key, 0) < cap else (4 if unplaced else 3)
        if step < 3:
            taken[key] = taken.get(key, 0) + 1
        steps[step].append(pair)
    return [pair for step in steps for pair in step], {'over_cap': len(steps[3]) + len(steps[4]),
                                                        'location_unconfirmed': len(steps[2]) + len(steps[4])}


def scan_candidates(conn, scope):
    """(group_by, deduplicated pairs in review order, number of pairs found, is that number an upper bound?, selection).

    With the smart selection (``selection_mode``) the scan below reads ``pool_factor`` times ``max_pairs`` pairs and
    ``prioritise`` puts them in the order a start reviews them; ``selection`` says what that did.

    Review order: Hot, then Warm, then Custom; inside a status the newest source first; per source its list order.
    The per-status pair counts of every eligible source come from one query per direction; recommendations are then
    read only for the sources needed to fill ``max_pairs``, in review order, so the first ``max_pairs`` pairs are
    exactly those of a full scan. ``available`` is exact for small scopes, otherwise the number of matched pairs
    before skipping reviewed and duplicate pairs (``truncated`` then says it is an upper bound)."""
    from export_all import Filters, scope as export_scope
    from report import pair_status
    group_by = company_row(conn)['listing_group_by'] or 'sender'
    if not workspace_cache.ready(conn):
        raise HTTPException(409, 'Results are being prepared. Please try again in a moment.')
    chosen = scope.chosen()
    wanted = set(scope.group_keys) if scope.group_keys is not None else None
    periods = scope.model_dump(include=set(MatchingPeriods.model_fields))
    # Direction-independent public codes survive reindexing. Pending pairs are
    # reserved only while their run is live, so failed/cancelled work can retry.
    # "Ignore Memory Matching" takes finished pairs again; pairs of a live run stay reserved.
    finished = "" if scope.ignore_reviewed else "a.status='done' OR "
    prior = conn.execute(f"""SELECT DISTINCT
        CASE WHEN a.direction='buyer' THEN a.source_public_id ELSE a.target_public_id END AS buyer,
        CASE WHEN a.direction='buyer' THEN a.target_public_id ELSE a.source_public_id END AS listing
      FROM xm.ai_reviews a JOIN xm.ai_review_runs r ON r.id=a.run_id
      WHERE a.company_id=current_setting('xm.workspace_id')
        AND ({finished}(a.status='pending' AND r.status IN ('queued','running')))
        AND a.source_public_id IS NOT NULL AND a.target_public_id IS NOT NULL""").fetchall()
    reviewed = {(row['buyer'], row['listing']) for row in prior}
    directions = scope.direction_list()
    yield 5
    # Every eligible source of each direction with its pair counts per status (the export's own scope).
    sources, windows = [], {}
    for index, direction in enumerate(directions):
        filters = Filters(direction=direction, statuses=','.join(chosen), stock_status='ready', group_by=group_by,
                          **periods)
        _, eligible, params = export_scope(conn, None, filters)
        rows = conn.execute('WITH ' + eligible + """ SELECT id,group_key,contact_name,sent_at,hot_count,warm_count,custom_count
          FROM eligible ORDER BY sent_at DESC NULLS LAST,id""", params).fetchall()
        groups_by_id = {row['id']: row for row in rows if wanted is None or row['group_key'] in wanted}
        windows[direction] = filters.windows(direction)[1]
        sources += [(direction, row) for row in groups_by_id.values()]
        yield 5 + int(25 * (index + 1) / len(directions))
    total = sum(row[f'{status}_count'] or 0 for _, row in sources for status in chosen)
    smart = selection_mode() == 'smart'
    # The smart selection chooses from a pool larger than the start, read in the same order.
    limit = max(scope.max_pairs * (pool_factor() if smart else 1), total if total <= EXACT_AVAILABLE_UP_TO else 0)
    recommendations, seen, pairs = {}, set(), []

    def fetch(batch):
        """Read the recommendations of these (direction, row) sources, one query per direction."""
        for direction in directions:
            ids = [row['id'] for d, row in batch if d == direction and (d, row['id']) not in recommendations]
            if not ids:
                continue
            target_clause, target_params = windows[direction]
            groups = workspace_cache.recommendations(conn, direction, ids, target_clause=target_clause,
                                                     target_params=target_params)['groups']
            for id_ in ids:
                recommendations[(direction, id_)] = None  # sources the recommendations query leaves out
            for group in groups:
                recommendations[(direction, group['source']['id'])] = (group['source'], group['recommendations'])

    done = 0
    for status in chosen:
        queue = [(direction, row) for direction, row in sources if (row[f'{status}_count'] or 0) > 0]
        queue.sort(key=lambda item: (-(item[1]['sent_at'].timestamp()) if item[1]['sent_at'] else float('-inf'),
                                     item[0] != 'property', str(item[1]['id'])))
        position = 0
        while position < len(queue) and len(pairs) < limit:
            # Enough sources to cover the pairs still needed (with room for reviewed and duplicate pairs).
            needed, batch = (limit - len(pairs)) * 1.5 + 10, []
            while position < len(queue) and (len(batch) < 50 or needed > 0) and len(batch) < 500:
                batch.append(queue[position])
                needed -= queue[position][1][f'{status}_count'] or 0
                position += 1
            fetch(batch)
            ordered = []
            for direction, row in batch:
                found = recommendations.get((direction, row['id']))
                if found:
                    ordered.append((_review_order(found[0], direction), direction, row, found))
            ordered.sort(key=lambda item: item[0])
            for _, direction, row, (source, targets) in ordered:
                for rank, target in enumerate(targets):
                    if pair_status(target) != status:
                        continue
                    buyer, listing = (source, target) if direction == 'buyer' else (target, source)
                    if (buyer.get('public_id'), listing.get('public_id')) in reviewed:
                        continue
                    key = (direction, _part(source), _part(target))
                    if key in seen:
                        continue
                    seen.add(key)
                    pairs.append({'direction': direction, 'source': source, 'target': target, 'status': status, 'rank': rank,
                                  'group': row})
            done += len(batch)
            yield min(89, 30 + int(59 * max(len(pairs) / max(limit, 1), done / max(len(sources) * len(chosen), 1))))
    yield 90
    # Every queue ran out, or the scope was small enough to read whole: the count is exact.
    exact = len(pairs) < limit or limit >= total
    selection = {'mode': 'legacy'}
    if smart:
        pairs, held = prioritise(pairs)
        selection = {'mode': 'smart', 'buyer_cap': buyer_cap(), 'pool': len(pairs), **held}
    return group_by, pairs, len(pairs) if exact else max(len(pairs), total), not exact, selection


def review_item(candidate, group_by, position, model, knowledge=None):
    direction, source, target = candidate['direction'], candidate['source'], candidate['target']
    buyer, listing = (source, target) if direction == 'buyer' else (target, source)
    buyer_text, listing_text = prompt_text(buyer), prompt_text(listing)
    hints = {'status': candidate['status'], 'score': float(target.get('score') or 0), 'explanation': list(target.get('explanation') or []),
             'buyer': parsed_hints(buyer), 'listing': parsed_hints(listing)}
    if knowledge is not None:
        hints['knowledge'] = knowledge.for_pair(buyer_text, listing_text, hints['explanation'], hints['buyer'],
                                                row_phones(buyer), row_phones(listing))
    group = candidate['group']
    key = group['group_key']
    return {'position': position, 'direction': direction, 'source_document_id': source['id'], 'target_document_id': target['id'],
            'source_entity_id': source.get('entity_id'), 'target_entity_id': target.get('entity_id'),
            'buyer_entity_id': buyer.get('entity_id'), 'listing_entity_id': listing.get('entity_id'),
            'source_public_id': source.get('public_id'), 'target_public_id': target.get('public_id'),
            'group_key': key, 'group_title': workspace_cache.group_title(group_by, key, group['contact_name']),
            'engine_status': candidate['status'], 'engine_score': float(target.get('score') or 0),
            'engine_explanation': list(target.get('explanation') or []), 'buyer_text': buyer_text, 'listing_text': listing_text,
            'hints': hints, 'model': model, 'prompt_version': active_prompt_version(),
            'input_hash': input_hash(buyer_text, listing_text, tolerance_values(hints.get('knowledge')))}


@router.get('/review-people')
def review_people():
    """The "Only some sales contacts" list at once, before its pair counts arrive from the export plan (which can take a
    minute on a big company). Sales watchlist grouping: every watchlist number, the keys the plan groups by. Other
    groupings: ``groups`` is null and the list comes from the plan only."""
    with connect() as conn:
        group_by = company_row(conn)['listing_group_by'] or 'sender'
        if group_by != 'sales':
            return {'group_by': group_by, 'groups': None}
        rows = conn.execute("""SELECT phone,label FROM xm.tracked_sales WHERE company_id=current_setting('xm.workspace_id')
          ORDER BY label NULLS LAST,phone""").fetchall()
    return {'group_by': group_by, 'groups': [{'key': row['phone'], 'phone': row['phone'],
                                              'title': workspace_cache.group_title(group_by, row['phone'], row['label'])}
                                             for row in rows]}


def plan_run(conn, scope):
    """(items to review, estimate, model info) for ``scope``."""
    return finish(plan_steps(conn, scope))


def plan_steps(conn, scope):
    require_listed(conn, scope.model)
    group_by, pairs, available, approximate, selection = yield from scan_candidates(conn, scope)
    yield 95
    version = prompt_version_for(scope.model)
    decision = version == DECISION_PROMPT_VERSION
    if scope.custom_prompt.strip():
        version += '-' + hashlib.sha256(scope.custom_prompt.strip().encode()).hexdigest()[:20]
    # Text models read the company's location table, distances and glossary with every pair (decision models of older
    # runs have their own fixed questions).
    knowledge = Knowledge(conn) if not decision and pairs else None
    items = [review_item(candidate, group_by, index, scope.model, knowledge) for index, candidate in enumerate(pairs[:scope.max_pairs])]
    for item in items:
        item['prompt_version'] = version
        item['custom_prompt'] = scope.custom_prompt.strip()
    hashes = list(dict.fromkeys(item['input_hash'] for item in items))
    cached = set()
    if hashes:
        cached = {row['input_hash'] for row in conn.execute('''SELECT DISTINCT input_hash FROM xm.ai_reviews
          WHERE company_id=current_setting('xm.workspace_id') AND input_hash=ANY(%s) AND model=%s AND prompt_version=%s
            AND status='done' AND error IS NULL''', (hashes, scope.model, version)).fetchall()}
    first = {}
    for item in items:
        first.setdefault(item['input_hash'], item)
    calls = [item for key, item in first.items() if key not in cached]
    for item in items:
        item['reuse'] = item['input_hash'] in cached  # read by split_estimate; not stored
    if decision:  # no text output: input tokens only
        tokens_in, tokens_out = sum(decision_tokens(item) for item in calls), 0
    else:
        base_tokens = system_tokens()
        tokens_in = sum(base_tokens + approx_tokens(item.get('custom_prompt', '')) + approx_tokens(strict_rules(item['hints'].get('knowledge')) + sales_prompt(item['hints'].get('knowledge')))
                        + approx_tokens(user_message(item)) for item in calls)
        tokens_out = OUTPUT_TOKENS_GUESS * len(calls)
    info = model_info(scope.model, conn)
    pricing = info.get('pricing')
    cost = round(tokens_in * pricing['prompt'] + tokens_out * pricing['completion'], 6) if pricing else None
    groups = {}
    for item in items:
        group = groups.setdefault(item['group_key'], {'key': item['group_key'], 'title': item['group_title'], 'pairs': 0})
        group['pairs'] += 1
    estimate = {
        'model': scope.model, 'model_label': info.get('name') or model_label(scope.model), 'prompt_version': version, 'group_by': group_by,
        'model_kind': 'decision' if decision else 'text',
        'pairs': len(items), 'available': available, 'available_approx': approximate, 'capped': available > len(items),
        'scan_truncated': False, 'selection': selection,
        'unique_inputs': len(first), 'cached': len(first) - len(calls), 'to_call': len(calls),
        'tokens_in': tokens_in, 'tokens_out': tokens_out, 'cost': cost, 'price_varies': pricing is None, 'pricing': pricing,
        'by_status': {status: sum(1 for item in items if item['engine_status'] == status) for status in STATUS_ORDER},
        'by_direction': {direction: sum(1 for item in items if item['direction'] == direction) for direction in ('property', 'buyer')},
        'groups': sorted(groups.values(), key=lambda group: (-group['pairs'], group['title'] or '')),
    }
    batches = start_batches(conn, items)
    if is_split(batches):
        estimate['sales_batches'] = [{'label': batch['label'], 'kind': batch['kind'], 'pairs': len(batch['items'])} for batch in batches]
    return items, estimate, info


# ---------------------------------------------------------------- one batch per sales with a preference (review-v6)
def pair_sales_phone(item):
    """The watchlist number whose AI Review preference applies to this pair (buyer's sales first), or None."""
    tolerance = ((item.get('hints') or {}).get('knowledge') or {}).get('tolerances') or {}
    return tolerance.get('phone') if tolerance.get('source') in ('buyer_sales', 'listing_sales') else None


def batch_label(sales):
    return 'Company setting' if not sales else f"Sales {sales['label'] or sales['phone']}"


def sales_batches(conn, items):
    """[(sales, items)]: the pairs without a sales preference first (sales None), then one batch per watchlist number
    with an AI Review preference (tolerances, strict mode or custom prompt), because that sales number has its own prompt
    and requirements. A company without sales preferences gets one batch [(None, items)], exactly as before."""
    if prompt_choice() == LEGACY_PROMPT_VERSION:  # rollback: one batch, as before review-v6
        return [(None, items)] if items else []
    default, by_phone = [], {}
    for item in items:
        phone = pair_sales_phone(item)
        (by_phone.setdefault(phone, []) if phone else default).append(item)
    if not by_phone:
        return [(None, items)] if items else []
    labels = {row['phone']: row['label'] for row in conn.execute(
        'SELECT phone,label FROM xm.tracked_sales WHERE company_id=current_setting(\'xm.workspace_id\') AND phone=ANY(%s)',
        (list(by_phone),)).fetchall()}
    out = [(None, default)] if default else []
    for phone, part in sorted(by_phone.items(), key=lambda entry: ((labels.get(entry[0]) or entry[0]).lower(), entry[0])):
        knowledge = part[0]['hints']['knowledge']
        tolerance, strict = knowledge['tolerances'], strict_mode(knowledge)
        out.append(({'phone': phone, 'label': labels.get(phone), 'tolerances': {field: tolerance[field] for field in PREFERENCE_FIELDS},
                     'strict_location': bool(strict.get('strict_location')), 'strict_size': bool(strict.get('strict_size')),
                     'custom_prompt': strict.get('review_instructions'),
                     'rules': '\n\n'.join(text for text in (strict_rules(knowledge), sales_prompt(knowledge)) if text)}, part))
    return out


def split_estimate(estimate, part):
    """The estimate of one batch of a split run: counts of its own pairs, tokens and cost shared by the calls it makes."""
    unique = {item['input_hash']: item for item in part}
    calls = sum(1 for item in unique.values() if not item.get('reuse'))
    share = calls / estimate['to_call'] if estimate.get('to_call') else 0
    groups = {}
    for item in part:
        group = groups.setdefault(item['group_key'], {'key': item['group_key'], 'title': item['group_title'], 'pairs': 0})
        group['pairs'] += 1
    out = {key: value for key, value in estimate.items() if key != 'sales_batches'}
    out.update({'pairs': len(part), 'unique_inputs': len(unique), 'cached': len(unique) - calls, 'to_call': calls,
                'tokens_in': round(estimate['tokens_in'] * share), 'tokens_out': round(estimate['tokens_out'] * share),
                'cost': round(estimate['cost'] * share, 6) if estimate.get('cost') is not None else None,
                'by_status': {status: sum(1 for item in part if item['engine_status'] == status) for status in STATUS_ORDER},
                'by_direction': {direction: sum(1 for item in part if item['direction'] == direction) for direction in ('property', 'buyer')},
                'groups': sorted(groups.values(), key=lambda group: (-group['pairs'], group['title'] or ''))})
    return out


def batch_setting():
    """XM_AI_REVIEW_BATCHES: how many company batches one start is split into (default 4, clamped to 1–5)."""
    try:
        value = int(os.getenv('XM_AI_REVIEW_BATCHES', str(DEFAULT_BATCHES)).strip())
    except ValueError:
        value = DEFAULT_BATCHES
    return min(MAX_BATCHES, max(1, value))


def parallel_batches():
    """True when starts are split into company batches that run at the same time. Off with XM_AI_REVIEW_BATCHES=1 and
    with the review-v5 rollback (XM_AI_REVIEW_PROMPT=review-v5 keeps one run per start, reviewed as on main)."""
    return batch_setting() > 1 and prompt_choice() != LEGACY_PROMPT_VERSION


def split_company(items, count):
    """``items`` (in review order) as up to ``count`` parts of about equal size, each a contiguous stretch of the review
    order. Pairs with the same texts (the same input hash, e.g. both directions of one pair) stay in one part, so they
    are sent once and an override covers both directions."""
    by_hash = {}
    for item in items:
        by_hash.setdefault(item['input_hash'], []).append(item)
    count = max(1, min(count, len(by_hash)))
    parts, before = [[] for _ in range(count)], 0
    for group in by_hash.values():
        parts[min(count - 1, before * count // len(items))].extend(group)
        before += len(group)
    return [sorted(part, key=lambda item: item['position']) for part in parts if part]


def start_batches(conn, items):
    """The batches of one start: [{'kind': 'company'|'sales', 'label', 'sales', 'items'}].

    First the sales watchlist is read: every number with an AI Review preference (tolerances, strict mode or custom
    prompt) gets its own special batch with its own prompt (``sales_batches``). The other pairs follow the company
    setting and are split into ``batch_setting()`` company batches of about equal size, in review order. With one
    batch (XM_AI_REVIEW_BATCHES=1 or review-v5) the plan is the one before parallel batches: one company run
    ("Company setting") plus the special runs."""
    batches = sales_batches(conn, items)
    count = batch_setting() if parallel_batches() else 1
    out = []
    for sales, part in batches:
        if sales:
            out.append({'kind': 'sales', 'label': batch_label(sales), 'sales': sales, 'items': part})
        elif count == 1:
            out.append({'kind': 'company', 'label': batch_label(None), 'sales': None, 'items': part})
        else:
            for index, chunk in enumerate(split_company(part, count)):
                out.append({'kind': 'company', 'label': f'Company batch {index + 1}', 'sales': None, 'items': chunk})
    return out


def is_split(batches):
    return len(batches) > 1 or bool(batches and batches[0]['sales'])


def estimate_steps(conn, scope, request):
    scope = apply_company_periods(scope, company_row(conn).get('matching_filter_defaults'))
    scope = resolve_prompt(conn, scope, request)
    _, estimate, _ = yield from plan_steps(conn, scope)
    return estimate


def finish(steps):
    """Run a progress generator to the end and return its value."""
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


def progress_events(steps, key, failure):
    """NDJSON lines: {"progress": n} while ``steps(conn)`` works, then {"progress": 100, key: value} or {"error": ...}.

    Counting the pairs of a big company takes a minute; the stream shows progress and keeps the connection alive."""
    def event(**data):
        return json.dumps(data, default=str) + '\n'

    try:
        yield event(progress=0)
        with connect() as conn:
            work, previous = steps(conn), 0
            while True:
                try:
                    progress = next(work)
                except StopIteration as done:
                    value = done.value
                    break
                if progress > previous:
                    yield event(progress=progress)
                    previous = progress
        yield event(progress=100, **{key: value})
    except HTTPException as exc:
        yield event(error=exc.detail, status=exc.status_code)
    except Exception:
        logging.getLogger(__name__).exception(failure)
        yield event(error='Could not count pairs. Please try again.' if key == 'estimate' else
                    'The review could not be started. Please try again.')


def wants_progress(request):
    return request is not None and request.headers.get('accept') == 'application/x-ndjson'


def progress_response(steps, key, failure):
    return StreamingResponse(progress_events(steps, key, failure), media_type='application/x-ndjson',
                             headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-store'})


@router.post('/review-runs/estimate')
def estimate_run(scope: ReviewScope, request: Request):
    if wants_progress(request):
        return progress_response(lambda conn: estimate_steps(conn, scope, request), 'estimate', 'Pair estimate failed')
    with connect() as conn:
        return finish(estimate_steps(conn, scope, request))


ITEM_COLUMNS = ('position', 'direction', 'source_document_id', 'target_document_id', 'source_entity_id', 'target_entity_id',
                'buyer_entity_id', 'listing_entity_id', 'source_public_id', 'target_public_id', 'group_key', 'group_title',
                'engine_status', 'engine_score', 'engine_explanation', 'buyer_text', 'listing_text', 'hints', 'model',
                'prompt_version', 'input_hash')
JSON_COLUMNS = {'engine_explanation', 'hints'}


def create_steps(conn, scope, request):
    """Progress while the pairs are counted; returns the new run (or the run an earlier try with this request_id made)."""
    # Serialize manual starts per company: concurrent tabs share the same balance.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('xm.workspace_id'), 4053))")
    if scope.request_id:
        previous = conn.execute("SELECT id FROM xm.ai_review_runs WHERE company_id=current_setting('xm.workspace_id') AND request_id=%s", (scope.request_id,)).fetchone()
        if previous:
            return run_with_batches(conn, previous['id'])
    charged = current_user(request)['role'] != 'admin'
    month = credit_month()
    if charged and review_credits(conn, month)['remaining'] <= 0:
        raise HTTPException(409, 'Your company has used this month\'s AI Review credits. They refill to '
                                 f'{MONTHLY_CREDITS} on the 1st of next month.')
    if charged and scope.max_pairs > USER_MAX_PAIRS:
        scope = scope.model_copy(update={'max_pairs': USER_MAX_PAIRS})
    if scope.key_id and current_user(request)['role'] != 'admin':
        raise HTTPException(403, 'Only the platform administrator can choose an API key.')
    scope = apply_company_periods(scope, company_row(conn).get('matching_filter_defaults'))
    scope = resolve_prompt(conn, scope, request)
    key_id = resolve_key_id(conn, scope.key_id)
    items, estimate, info = yield from plan_steps(conn, scope)
    if not items:
        skipped = '' if scope.ignore_reviewed else (' Pairs that earlier reviews already checked are skipped: tick '
                                                    '"Ignore Memory Matching" to review them again.')
        raise HTTPException(400, 'Nothing to review for these filters. Widen the dates or choose more statuses.' + skipped)
    payload = {**scope.stored(), 'json_mode': info.get('json_mode') is not False, 'pricing': info.get('pricing'),
               'model_label': estimate['model_label'], 'kind': estimate['model_kind'],
               'system_prompt': system_prompt(), 'decision_questions': DECISION_QUESTIONS,
               'credits_charged': 1 if charged else 0}
    # One run per batch: the company batches (reviewed at the same time) and one special run per sales number with an
    # AI Review preference (its own prompt and requirements). The runs of one start share one credit, charged on the
    # first. One batch without sales preferences: one run, as before.
    batches = start_batches(conn, items)
    split = is_split(batches)
    run_ids = [uuid.uuid4() for _ in batches]
    columns = ('run_id', 'company_id', *ITEM_COLUMNS)
    for index, (batch, run_id) in enumerate(zip(batches, run_ids)):
        run_payload, run_estimate, part = payload, estimate, batch['items']
        if split:
            run_payload = {**payload, 'credits_charged': payload['credits_charged'] if index == 0 else 0,
                           'batch_group': str(run_ids[0]), 'batch_index': index + 1, 'batch_count': len(batches),
                           'batch_label': batch['label'], 'batch_kind': batch['kind'], 'sales_batch': batch['sales']}
            run_estimate = split_estimate(estimate, part)
            part = [{**item, 'position': position} for position, item in enumerate(part)]
        conn.execute('''INSERT INTO xm.ai_review_runs(id,company_id,created_by,key_id,model,prompt_version,group_by,payload,estimate,request_id,created_at)
          VALUES(%s,current_setting('xm.workspace_id'),%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())''',
          (run_id, current_user(request)['id'], key_id, scope.model, estimate['prompt_version'], estimate['group_by'], json.dumps(run_payload),
           json.dumps(run_estimate, default=str), scope.request_id if index == 0 else None))
        with conn.cursor() as cursor:
            cursor.executemany(
                f"INSERT INTO xm.ai_reviews({','.join(columns)}) VALUES (%s,current_setting('xm.workspace_id'),{','.join(['%s'] * len(ITEM_COLUMNS))})",
                [(run_id, *[json.dumps(item[c], default=str) if c in JSON_COLUMNS else item[c] for c in ITEM_COLUMNS]) for item in part])
    if charged:  # the first run of a month starts the count again; unused credits do not carry over
        conn.execute('''UPDATE xm.app_preferences SET ai_review_credits_used=CASE WHEN ai_review_credits_month=%s
            THEN ai_review_credits_used+1 ELSE 1 END, ai_review_credits_month=%s WHERE company_id=current_setting('xm.workspace_id')''',
            (month, month))
    else:  # company accounts do not choose a model; only the super admin's runs change the company's last model
        conn.execute("UPDATE xm.app_preferences SET ai_review_model=%s WHERE company_id=current_setting('xm.workspace_id')", (scope.model,))
    conn.commit()
    return run_with_batches(conn, run_ids[0])


def run_with_batches(conn, run_id):
    """The run summary; a run that is one batch of a start also lists every run of its start in ``batches`` (first one
    first) and the whole start in ``start`` (overall progress and status)."""
    summary = run_summary(conn, run_id)
    group = (summary.get('payload') or {}).get('batch_group')
    if group:
        summary['batches'] = group_summaries(conn, [group])[group]
        if start_group(summary):
            summary['start'] = start_summary(summary['batches'])
    return summary


def start_group(run):
    """The batch group of a manual start split into batches, or None. Imported External AI Review batches share a
    ``batch_group`` too but have no ``batch_index``: each import stays a review of its own."""
    payload = run.get('payload') or {}
    return payload.get('batch_group') if payload.get('batch_index') else None


def group_summaries(conn, groups):
    """{batch_group: [run summaries in batch order]}."""
    out = {group: [] for group in groups}
    if out:
        for row in conn.execute(RUN_SQL + " AND r.payload->>'batch_group'=ANY(%s) ORDER BY (r.payload->>'batch_index')::int",
                                (list(out),)).fetchall():
            out[row['payload']['batch_group']].append(_summary(row))
    return out


START_COUNTS = ('total', 'done', 'failed', 'pending', 'cached', 'recommend', 'reject', 'unsure', 'overrides', 'tokens_in', 'tokens_out')


def start_status(statuses):
    """One status for the runs of a start: active while any batch is; completed only when every batch completed."""
    if any(status in ('queued', 'running') for status in statuses):
        return 'running' if any(status != 'queued' for status in statuses) else 'queued'
    if all(status == 'completed' for status in statuses):
        return 'completed'
    return 'failed' if 'failed' in statuses else 'cancelled'


def start_summary(batches):
    """The whole start: counts and cost over all its batches, one status, and ``finished`` once no batch is active
    (only then is the download of the whole start ready)."""
    statuses = [batch['status'] for batch in batches]
    out = {name: sum(batch[name] for batch in batches) for name in START_COUNTS}
    out.update({'cost': sum(batch['cost'] for batch in batches), 'cost_estimated': any(batch['cost_estimated'] for batch in batches),
                'status': start_status(statuses), 'finished': not any(status in ('queued', 'running') for status in statuses),
                'error': next((batch['error'] for batch in batches if batch['status'] == 'failed' and batch['error']), None),
                'batch_count': len(batches),
                'credits_charged': sum((batch['payload'] or {}).get('credits_charged') or 0 for batch in batches),
                'finished_at': max((batch['finished_at'] for batch in batches if batch['finished_at']), default=None)})
    return out


def start_run_ids(conn, run_id):
    """The ids of every run of ``run_id``'s start (just ``run_id`` for a start of one run); 404 for another company."""
    row = conn.execute("SELECT payload FROM xm.ai_review_runs WHERE id=%s AND company_id=current_setting('xm.workspace_id')",
                       (run_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'Review run not found.')
    group = start_group(row)
    if not group:
        return [run_id]
    return [item['id'] for item in conn.execute("""SELECT id FROM xm.ai_review_runs WHERE company_id=current_setting('xm.workspace_id')
      AND payload->>'batch_group'=%s ORDER BY (payload->>'batch_index')::int""", (group,)).fetchall()]


@router.post('/review-runs', status_code=202)
def create_run(scope: ReviewScope, request: Request):
    """Start a run. With "Accept: application/x-ndjson" the answer streams the counting progress, then the run."""
    if wants_progress(request):
        return progress_response(lambda conn: create_steps(conn, scope, request), 'run', 'Starting an AI Review failed')
    with connect() as conn:
        return finish(create_steps(conn, scope, request))


def credit_month(now=None):
    """The credit month: credits refill on the 1st, Jakarta time."""
    return (now or datetime.now(WIB)).astimezone(WIB).date().replace(day=1)


def review_credits(conn, month=None):
    month = month or credit_month()
    row = conn.execute('''SELECT ai_review_credits_used AS used, ai_review_credits_month AS month FROM xm.app_preferences
      WHERE company_id=current_setting('xm.workspace_id')''').fetchone()
    used = int(row['used']) if row and row.get('month') == month else 0  # a count from an earlier month has expired
    return {'total': MONTHLY_CREDITS, 'used': used, 'remaining': max(0, MONTHLY_CREDITS - used), 'cost_per_run': 1,
            'max_pairs': USER_MAX_PAIRS, 'resets_at': datetime.combine(shift_month(month, 1), clock(), WIB).isoformat()}


@router.get('/credits')
def credits(request: Request):
    with connect() as conn:
        return {**review_credits(conn), 'unlimited': current_user(request)['role'] == 'admin'}


# ---------------------------------------------------------------- runs, results, overrides
RUN_SQL = '''SELECT r.id,r.model,r.prompt_version,r.group_by,r.payload,r.estimate,r.status,r.error,r.created_at,r.started_at,
    r.finished_at,r.key_id,k.label key_label,k.last4 key_last4,coalesce(nullif(u.display_name,''),u.email) created_by_name,c.*
  FROM xm.ai_review_runs r LEFT JOIN xm.ai_keys k ON k.id=r.key_id LEFT JOIN xm.users u ON u.id=r.created_by
  CROSS JOIN LATERAL (SELECT count(*) total,count(*) FILTER (WHERE a.status='done') done,
      count(*) FILTER (WHERE a.status='failed') failed,count(*) FILTER (WHERE a.status='pending') pending,
      count(*) FILTER (WHERE a.cached) cached,
      count(*) FILTER (WHERE a.status='done' AND coalesce(a.override_decision,a.decision)='recommend') recommend,
      count(*) FILTER (WHERE a.status='done' AND coalesce(a.override_decision,a.decision)='reject') reject,
      count(*) FILTER (WHERE a.status='done' AND coalesce(a.override_decision,a.decision)='unsure') unsure,
      count(*) FILTER (WHERE a.override_decision IS NOT NULL) overrides,
      coalesce(sum(a.cost),0) cost,bool_or(a.cost_estimated) cost_estimated,
      coalesce(sum(a.tokens_in),0) tokens_in,coalesce(sum(a.tokens_out),0) tokens_out
    FROM xm.ai_reviews a WHERE a.run_id=r.id) c
  WHERE r.company_id=current_setting('xm.workspace_id')'''


def _summary(row):
    row = dict(row)
    payload = row.get('payload') or {}
    row['model_label'] = payload.get('model_label') or model_label(row['model'])
    row['key_masked'] = ('••••' + row['key_last4']) if row.get('key_last4') else None
    row['cost'] = float(row['cost'] or 0)
    row['cost_estimated'] = bool(row.get('cost_estimated'))
    for name in ('total', 'done', 'failed', 'pending', 'cached', 'recommend', 'reject', 'unsure', 'overrides', 'tokens_in', 'tokens_out'):
        row[name] = int(row.get(name) or 0)
    return row


def run_summary(conn, run_id):
    row = conn.execute(RUN_SQL + ' AND r.id=%s', (run_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'Review run not found.')
    return _summary(row)


@router.get('/review-runs')
def list_runs(limit: int = 30, offset: int = 0):
    limit = min(max(limit, 1), 100)
    with connect() as conn:
        # One entry per start: the first run of a start split into batches stands for the whole start (``start``).
        rows = conn.execute(RUN_SQL + ''' AND r.id IN (
            SELECT id FROM xm.ai_review_runs WHERE company_id=current_setting('xm.workspace_id')
              AND coalesce(payload->>'batch_index','1')='1'
            ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s)
            ORDER BY r.created_at DESC,r.id DESC''', (limit + 1, max(0, offset))).fetchall()
        runs = [_summary(row) for row in rows[:limit]]
        groups = group_summaries(conn, {start_group(run) for run in runs if start_group(run)})
    for run in runs:
        if start_group(run):
            run['start'] = start_summary(groups[start_group(run)])
    return {'runs': runs, 'has_more': len(rows) > limit}


@router.get('/review-runs/{run_id}')
def get_run(run_id: uuid.UUID):
    with connect() as conn:
        return run_with_batches(conn, run_id)


@router.post('/review-runs/{run_id}/cancel')
def cancel_run(run_id: uuid.UUID):
    with connect() as conn:
        # Cancelling one batch cancels the whole start: it is one review.
        conn.execute("""UPDATE xm.ai_review_runs SET status='cancelled',finished_at=now()
          WHERE id=ANY(%s) AND company_id=current_setting('xm.workspace_id') AND status IN ('queued','running')""",
          (start_run_ids(conn, run_id),))
        conn.commit()
        return run_with_batches(conn, run_id)


@router.post('/review-runs/{run_id}/retry')
def retry_run(run_id: uuid.UUID, request: Request):
    """Review the pairs a stopped, cancelled or finished review left unanswered (pending or failed) again, in every batch
    of its start, without counting the pairs again. Uses the company's current default key (a key added after the stop
    is picked up) and costs one AI Review credit, like a start (the platform admin is not charged)."""
    user = current_user(request)
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('xm.workspace_id'), 4053))")
        ids = start_run_ids(conn, run_id)
        runs = conn.execute("""SELECT id,status,model,payload FROM xm.ai_review_runs
          WHERE id=ANY(%s) AND company_id=current_setting('xm.workspace_id') FOR UPDATE""", (ids,)).fetchall()
        if any(run['status'] in ('queued', 'running') for run in runs):
            raise HTTPException(409, 'This review is still running.')
        if any(run['model'] == EXTERNAL_MODEL for run in runs):
            raise HTTPException(400, 'An External AI Review import cannot be retried here.')
        left = conn.execute("""SELECT run_id,count(*) n FROM xm.ai_reviews WHERE run_id=ANY(%s)
          AND company_id=current_setting('xm.workspace_id') AND status IN ('pending','failed') GROUP BY run_id""", (ids,)).fetchall()
        if not left:
            raise HTTPException(400, 'Every pair of this review already has an answer.')
        charged = user['role'] != 'admin'
        month = credit_month()
        if charged and review_credits(conn, month)['remaining'] <= 0:
            raise HTTPException(409, 'Your company has used this month\'s AI Review credits. They refill to '
                                     f'{MONTHLY_CREDITS} on the 1st of next month.')
        key_id = resolve_key_id(conn, None)
        retry_ids = [row['run_id'] for row in left]
        conn.execute("""UPDATE xm.ai_reviews SET status='pending',error=NULL,decision=NULL,confidence=NULL,reasons='[]',
            evidence='{}',issues='[]',tokens_in=NULL,tokens_out=NULL,cost=NULL,cost_estimated=false,cached=false,probabilities=NULL,
            reviewed_at=NULL WHERE run_id=ANY(%s) AND company_id=current_setting('xm.workspace_id') AND status='failed'""", (retry_ids,))
        conn.execute("""UPDATE xm.ai_review_runs SET status='queued',error=NULL,finished_at=NULL,key_id=%s
          WHERE id=ANY(%s) AND company_id=current_setting('xm.workspace_id')""", (key_id, retry_ids))
        # The credit is counted on the first run of the start, next to the start's own credit.
        conn.execute("""UPDATE xm.ai_review_runs SET payload=jsonb_set(jsonb_set(payload,'{credits_charged}',
            to_jsonb(coalesce((payload->>'credits_charged')::int,0)+%s)),'{retries}',to_jsonb(coalesce((payload->>'retries')::int,0)+1))
          WHERE id=%s""", (1 if charged else 0, ids[0]))
        if charged:
            conn.execute('''UPDATE xm.app_preferences SET ai_review_credits_used=CASE WHEN ai_review_credits_month=%s
                THEN ai_review_credits_used+1 ELSE 1 END, ai_review_credits_month=%s WHERE company_id=current_setting('xm.workspace_id')''',
                (month, month))
        conn.commit()
        return run_with_batches(conn, run_id)


RESULT_FIELDS = '''a.id,a.position,a.direction,a.source_entity_id,a.target_entity_id,a.buyer_entity_id,a.listing_entity_id,
  a.source_public_id,a.target_public_id,a.group_key,a.group_title,a.engine_status,a.engine_score,a.engine_explanation,
  a.buyer_text,a.listing_text,a.status,a.cached,a.decision,a.confidence,a.reasons,a.evidence,a.issues,a.tokens_in,a.tokens_out,
  a.cost,a.cost_estimated,a.error,a.override_decision,a.override_at,coalesce(nullif(u.display_name,''),u.email) override_by_name,
  coalesce(a.override_decision,a.decision) effective_decision,a.model,a.reviewed_at,a.probabilities,
  coalesce(sg.last_seen_at,sr.sent_at,(SELECT max(g.last_seen_at) FROM xm.document_groups g
    WHERE g.entity_id=a.source_entity_id AND g.company_id=a.company_id)) source_updated_at,
  coalesce(tg.last_seen_at,tr.sent_at,(SELECT max(g.last_seen_at) FROM xm.document_groups g
    WHERE g.entity_id=a.target_entity_id AND g.company_id=a.company_id)) target_updated_at'''

REVIEW_DOCUMENTS = '''FROM xm.ai_reviews a
  LEFT JOIN xm.documents s ON s.id=a.source_document_id AND s.company_id=a.company_id
  LEFT JOIN xm.raw_messages sr ON sr.id=s.raw_message_id AND sr.company_id=a.company_id
  LEFT JOIN xm.documents t ON t.id=a.target_document_id AND t.company_id=a.company_id
  LEFT JOIN xm.raw_messages tr ON tr.id=t.raw_message_id AND tr.company_id=a.company_id'''

RESULT_FROM = REVIEW_DOCUMENTS + '''
  LEFT JOIN xm.users u ON u.id=a.override_by
  LEFT JOIN xm.document_group_members sm ON sm.document_id=s.id AND sm.company_id=a.company_id
  LEFT JOIN xm.document_groups sg ON sg.group_id=sm.group_id AND sg.company_id=a.company_id
  LEFT JOIN xm.document_group_members tm ON tm.document_id=t.id AND tm.company_id=a.company_id
  LEFT JOIN xm.document_groups tg ON tg.group_id=tm.group_id AND tg.company_id=a.company_id'''



def _result(row):
    row = dict(row)
    for name in ('confidence', 'cost', 'engine_score'):
        row[name] = float(row[name]) if row.get(name) is not None else None
    return row


@router.get('/review-runs/{run_id}/results')
def run_results(run_id: uuid.UUID, decision: Literal['all', 'recommend', 'reject', 'unsure', 'failed', 'pending'] = 'all',
                part: uuid.UUID | None = None):
    """The results of the whole start (every batch) per person; ``part`` narrows them to one batch of the start."""
    with connect() as conn:
        run = run_with_batches(conn, run_id)
        labels = {batch['id']: (batch['payload'] or {}).get('batch_label') for batch in run.get('batches') or []} if run.get('start') else {}
        ids = list(labels) or [run_id]
        if part is not None:
            if part not in ids:
                raise HTTPException(404, 'This batch is not part of the review.')
            ids = [part]
        clause, params = '', [ids]
        if decision in DECISIONS:
            clause = " AND a.status='done' AND coalesce(a.override_decision,a.decision)=%s"
            params.append(decision)
        elif decision in ('failed', 'pending'):
            clause = ' AND a.status=%s'
            params.append(decision)
        rows = conn.execute(f'''SELECT {RESULT_FIELDS},a.run_id {RESULT_FROM}
          WHERE a.run_id=ANY(%s) AND a.company_id=current_setting('xm.workspace_id'){clause} ORDER BY a.position''', params).fetchall()
    order = {value: index for index, value in enumerate(ids)}
    rows.sort(key=lambda row: (order.get(row['run_id'], 0), row['position']))
    groups = {}
    for row in rows:
        row['batch_label'] = labels.get(row['run_id'])
        group = groups.setdefault(row['group_key'], {'key': row['group_key'], 'title': row['group_title'], 'items': [],
                                                     'counts': {name: 0 for name in (*DECISIONS, 'failed', 'pending')}})
        group['items'].append(_result(row))
        bucket = row['effective_decision'] if row['status'] == 'done' else row['status']
        group['counts'][bucket] = group['counts'].get(bucket, 0) + 1
    ordered = sorted(groups.values(), key=lambda group: (-len(group['items']), group['title'] or ''))
    return {'run': run, 'groups': ordered, 'total': len(rows)}


class Override(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: Literal['recommend', 'reject', 'unsure'] | None = None


@router.put('/reviews/{review_id}/override')
def override_review(review_id: int, payload: Override, request: Request):
    """An admin's decision for a pair. It applies to both directions of the same buyer/listing pair in the review (every
    batch of its start; the pair appears once under the listing's person and once under the buyer's); ``null`` returns
    to the AI's decision."""
    user = current_user(request)
    with connect() as conn:
        row = conn.execute('''SELECT id,run_id,buyer_entity_id,listing_entity_id FROM xm.ai_reviews
          WHERE id=%s AND company_id=current_setting('xm.workspace_id') AND status='done' ''', (review_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Only a finished review can be overridden.')
        changed = conn.execute('''UPDATE xm.ai_reviews SET override_decision=%s,override_by=%s,
            override_at=CASE WHEN %s::text IS NULL THEN NULL ELSE now() END
          WHERE company_id=current_setting('xm.workspace_id') AND status='done' AND run_id=ANY(%s)
            AND (id=%s OR (buyer_entity_id=%s AND listing_entity_id=%s)) RETURNING id''',
          (payload.decision, user['id'] if payload.decision else None, payload.decision, start_run_ids(conn, row['run_id']), review_id,
           row['buyer_entity_id'], row['listing_entity_id'])).fetchall()
        conn.commit()
        result = conn.execute(f'''SELECT {RESULT_FIELDS} {RESULT_FROM}
          WHERE a.id=%s''', (review_id,)).fetchone()
    return {**_result(result), 'also_updated': [item['id'] for item in changed if item['id'] != review_id]}


class PairRef(BaseModel):
    buyer_entity_id: uuid.UUID
    listing_entity_id: uuid.UUID


class Lookup(BaseModel):
    model_config = ConfigDict(extra='forbid')
    pairs: list[PairRef] = Field(max_length=500)


@router.post('/reviews/lookup')
def lookup_reviews(payload: Lookup):
    """The latest finished review of each pair (newest run first), for the AI Review badge on Match cards."""
    if not payload.pairs:
        return {'reviews': []}
    buyers = [str(pair.buyer_entity_id) for pair in payload.pairs]
    listings = [str(pair.listing_entity_id) for pair in payload.pairs]
    with connect() as conn:
        rows = conn.execute('''SELECT DISTINCT ON (a.buyer_entity_id,a.listing_entity_id) a.id,a.run_id,a.buyer_entity_id,
            a.listing_entity_id,a.decision,a.override_decision,coalesce(a.override_decision,a.decision) effective_decision,
            a.confidence,a.reasons,a.model,a.reviewed_at,r.payload->>'model_label' AS run_model_label
          FROM xm.ai_reviews a JOIN xm.ai_review_runs r ON r.id=a.run_id
          JOIN unnest(%s::uuid[],%s::uuid[]) p(b,l) ON a.buyer_entity_id=p.b AND a.listing_entity_id=p.l
          WHERE a.company_id=current_setting('xm.workspace_id') AND a.status='done'
          ORDER BY a.buyer_entity_id,a.listing_entity_id,r.created_at DESC,a.override_decision IS NULL,a.id DESC''', (buyers, listings)).fetchall()
    for row in rows:
        row['confidence'] = float(row['confidence']) if row['confidence'] is not None else None
        row['model_label'] = row.pop('run_model_label') or model_label(row['model'])
    return {'reviews': rows}


# ---------------------------------------------------------------- export
def _documents(conn, ids, entities):
    from matchlog import PAIR_FIELDS
    rows = conn.execute(f'''SELECT {PAIR_FIELDS} FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id
      LEFT JOIN xm.document_group_members gm ON gm.document_id=d.id LEFT JOIN xm.document_groups g ON g.group_id=gm.group_id
      WHERE d.company_id=current_setting('xm.workspace_id') AND d.id=ANY(%s::uuid[])''', ([str(i) for i in ids],)).fetchall()
    by_id = {row['id']: row for row in rows}
    # A rebuilt document keeps its entity: fall back to the entity's current card.
    missing = [str(entity) for doc, entity in entities if doc not in by_id and entity]
    by_entity = {}
    if missing:
        for row in conn.execute(f'''SELECT {PAIR_FIELDS} FROM xm.document_groups g JOIN xm.documents d ON d.id=g.group_id
          JOIN xm.raw_messages r ON r.id=d.raw_message_id
          WHERE g.company_id=current_setting('xm.workspace_id') AND g.entity_id=ANY(%s::uuid[])''', (missing,)).fetchall():
            by_entity[row['entity_id']] = row
    return by_id, by_entity


def approved_pairs(conn, run):
    """[(direction, source, target, position)] of the pairs the AI recommended (or an admin set to recommend)."""
    rows = conn.execute('''SELECT * FROM xm.ai_reviews WHERE run_id=%s AND company_id=current_setting('xm.workspace_id')
      AND status='done' AND coalesce(override_decision,decision)='recommend' ORDER BY position''', (run['id'],)).fetchall()
    refs = [(row['source_document_id'], row['source_entity_id']) for row in rows] + \
           [(row['target_document_id'], row['target_entity_id']) for row in rows]
    by_id, by_entity = _documents(conn, [doc for doc, _ in refs], refs)
    label = run.get('model_label') or model_label(run['model'])
    selected = []
    for row in rows:
        source = by_id.get(row['source_document_id']) or by_entity.get(row['source_entity_id'])
        target = by_id.get(row['target_document_id']) or by_entity.get(row['target_entity_id'])
        if not source or not target:
            continue
        evidence = unorient(row['evidence'] or {}, row['direction'])
        jev = {'model': label, 'confidence': float(row['confidence']) if row['confidence'] is not None else None,
               'reasons': list(row['reasons'] or []), 'issues': list(row['issues'] or []), 'evidence': evidence,
               'override': row['override_decision'] == 'recommend' and row['decision'] != 'recommend'}
        target = {**target, 'status': row['engine_status'], 'score': float(row['engine_score'] or 0),
                  'explanation': list(row['engine_explanation'] or []), 'jev': jev}
        selected.append((row['direction'], dict(source), target, row['position']))
    return selected


def export_name(run):
    """The export file name: a run that is one part of a split start carries its sales ("Saran-AI-Disetujui-Sales-Sari"), so
    the downloads of the parts can be told apart."""
    label = re.sub(r'[^A-Za-z0-9]+', '-', str((run.get('payload') or {}).get('batch_label') or '')).strip('-')[:40]
    return 'Saran-AI-Disetujui' + (f'-{label}' if label else '')


@router.get('/review-runs/{run_id}/export')
def export_approved(run_id: uuid.UUID, output: Literal['grouped', 'single'] = 'grouped'):
    from export_all import people_file, selection_people
    with connect() as conn:
        run = run_summary(conn, run_id)
        selected = approved_pairs(conn, run)
        company = company_row(conn)
        if not selected:
            raise HTTPException(404, 'AI Review has not recommended any pair in this run yet.')
        group_by = company['listing_group_by'] or 'sender'
        people = selection_people(conn, selected, group_by)
    return people_file(people, group_by, company['company_name'], output, export_name(run))


def _folder(label):
    return re.sub(r'[^A-Za-z0-9]+', '-', str(label or '')).strip('-')[:40] or 'Review'


@router.get('/review-runs/{run_id}/export-start')
def export_start(run_id: uuid.UUID, output: Literal['grouped', 'single'] = 'grouped'):
    """One download for the whole start, ready once every batch has finished: a ZIP in which the company batches are
    merged and every special sales batch is kept apart, named by its sales. ``grouped``: one PDF per person (company
    pairs at the top of the ZIP, or under "Company" when the start has special batches; each special batch in a
    folder "Sales-<name>"); ``single``: one PDF per part ("Company.pdf", "Sales-<name>.pdf")."""
    from export_all import group_filename, merge_pdf_parts, person_pdf_parts, section_counts, selection_people
    with connect() as conn:
        run = run_with_batches(conn, run_id)
        batches = run.get('batches') if run.get('start') else [run]
        if any(batch['status'] in ('queued', 'running') for batch in batches):
            raise HTTPException(409, 'The download is ready when every batch of this review has finished.')
        company = company_row(conn)
        group_by = company['listing_group_by'] or 'sender'
        parts, merged = [], []
        for batch in batches:
            selected = approved_pairs(conn, batch)
            if (batch['payload'] or {}).get('sales_batch'):
                parts.append(('Sales-' + _folder(((batch['payload'] or {}).get('batch_label') or '').removeprefix('Sales ')), selected))
            else:  # company batches keep the review order: batch 1 first
                offset = (batch['payload'] or {}).get('batch_index') or 0
                merged.extend((direction, source, target, offset * 1_000_000 + position) for direction, source, target, position in selected)
        parts.insert(0, ('Company', merged))
        parts = [(name, selection_people(conn, selected, group_by)) for name, selected in parts if selected]
    if not parts:
        raise HTTPException(404, 'AI Review has not recommended any pair in this review.')
    generated_at = datetime.now(timezone.utc)
    nested = len(parts) > 1 or parts[0][0] != 'Company'
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, people in parts:
            files = [person_pdf_parts(person, group_by, company['company_name'], generated_at) for person in people]
            if output == 'single':
                content, _ = merge_pdf_parts(*files)
                bundle.writestr(f'{name}.pdf', content)
                continue
            for index, (person, pdf_parts) in enumerate(zip(people, files)):
                content, count = merge_pdf_parts(pdf_parts)
                metadata = {'key': person['key'], 'group_by': group_by, 'contact_name': person['contact_name'],
                            'phone': person['phone'], 'combined': True,
                            'sections': {d: section_counts(items)['sources'] for d, items in person['sections'].items()}}
                filename = group_filename(index, metadata, count)
                bundle.writestr(f'{name}/{filename}' if nested else filename, content)
    filename = 'Saran-AI-Disetujui-Semua-Batch.zip'
    return Response(archive.getvalue(), media_type='application/zip', headers={'Content-Disposition': f'attachment; filename="{filename}"'})


# ---------------------------------------------------------------- worker
class StopRun(Exception):
    """The whole run must stop (key rejected, no credits, model unusable)."""


class PairFailed(Exception):
    def __init__(self, message, client_error=False):
        super().__init__(message)
        self.client_error = client_error


def _error_text(data, status):
    error = data.get('error') if isinstance(data, dict) else None
    if isinstance(error, dict) and error.get('message'):
        return str(error['message'])[:300]
    if isinstance(data, dict) and data.get('_text'):
        return str(data['_text'])[:300]
    return f'HTTP {status}'


def _content(data):
    try:
        content = data['choices'][0]['message'].get('content')
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    if isinstance(content, list):
        content = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
    return content


def call_model(secret, model, item, json_mode=True):
    """One chat completion; returns the parsed response JSON. Retries timeouts, 429 and 5xx with backoff."""
    payload = {'model': model, 'messages': messages_for(item), 'temperature': 0, 'max_tokens': MAX_OUTPUT_TOKENS, 'usage': {'include': True}}
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}
    if REASONING_EFFORT:
        payload['reasoning'] = {'effort': REASONING_EFFORT}
    return post_openrouter(secret, CHAT_URL, payload, 'choices')


def post_openrouter(secret, url, payload, answer_key):
    """POST to OpenRouter; returns the parsed response JSON. Retries timeouts, 429 and 5xx with backoff."""
    headers = {'Authorization': 'Bearer ' + secret, 'HTTP-Referer': APP_URL, 'X-Title': APP_TITLE}
    last = 'no answer'
    for attempt in range(RETRIES + 1):
        if attempt:
            _sleep(RETRY_BASE_SECONDS * 2 ** (attempt - 1))
        try:
            with REQUEST_SLOTS:  # the worker-wide cap on requests at a time (XM_AI_REVIEW_MAX_REQUESTS)
                status, data = http_json('POST', url, headers=headers, payload=payload, timeout=REQUEST_TIMEOUT)
        except TransportError as exc:
            last = f'network error: {exc}'
            continue
        error = data.get('error') if isinstance(data, dict) else None
        code = status
        if status == 200 and isinstance(error, dict) and not data.get(answer_key):
            code = error.get('code') if isinstance(error.get('code'), int) else 502
        if code == 401:
            raise StopRun('OpenRouter rejected the API key (401). Check the key in Settings → AI keys, then start a new run.')
        if code == 402:
            raise StopRun('The OpenRouter account has no credits left (402). Add credits, then start a new run.')
        if code == 200:
            return data
        last = f'OpenRouter error {code}: {_error_text(data, code)}'
        if code in (408, 429) or code >= 500:
            continue
        raise PairFailed(last, client_error=True)
    raise PairFailed(last)


def review_one(secret, run, item):
    """{'status','decision',...} for one input; PairFailed / StopRun propagate."""
    payload = run['payload'] or {}
    if str(run.get('prompt_version', '')).startswith('jev-d'):
        return review_decision(secret, run, item)
    data = call_model(secret, run['model'], item, json_mode=payload.get('json_mode', True))
    usage = data.get('usage') or {}
    tokens_in, tokens_out = usage.get('prompt_tokens'), usage.get('completion_tokens')
    cost, estimated = usage.get('cost'), False
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        pricing = payload.get('pricing')
        cost, estimated = None, True
        if pricing:
            cost = (tokens_in or approx_tokens(messages_for(item)[0]['content']) + approx_tokens(user_message(item))) * pricing['prompt'] + \
                   (tokens_out or OUTPUT_TOKENS_GUESS) * pricing['completion']
    result = {'status': 'done', 'tokens_in': tokens_in, 'tokens_out': tokens_out, 'cost': cost, 'cost_estimated': estimated, 'error': None}
    content = _content(data)
    try:
        answer = parse_answer(content, item['buyer_text'], item['listing_text'])
    except ValueError as exc:
        raw = (content or '')[:300] if isinstance(content, str) else ''
        result.update(decision='unsure', confidence=0, reasons=[], issues=[], evidence={'buyer': [], 'listing': []},
                      error=f'Invalid answer from the model: {exc}.' + (f' Raw: {raw}' if raw else ''))
        return result
    result.update(answer)
    return result


def review_decision(secret, run, item):
    """One Decisions API request: typed yes/no answers with probabilities, mapped to a review."""
    data = post_openrouter(secret, DECISIONS_URL, decision_payload(run['model'], item), 'answers')
    usage = data.get('usage') or {}
    tokens_in, tokens_out = usage.get('input_tokens'), usage.get('output_tokens')
    cost, estimated = usage.get('cost'), False
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        pricing = (run['payload'] or {}).get('pricing')
        cost, estimated = ((tokens_in or decision_tokens(item)) * pricing['prompt'] if pricing else None), True
    result = {'status': 'done', 'tokens_in': tokens_in, 'tokens_out': tokens_out, 'cost': cost, 'cost_estimated': estimated, 'error': None}
    try:
        result.update(decision_from_answers(data.get('answers')))
    except ValueError as exc:
        result.update(decision='unsure', confidence=0, reasons=[], issues=[], evidence={'buyer': [], 'listing': []},
                      error=f'Invalid answer from the model: {exc}.')
    return result


def _store(conn, run_id, item_hash, result):
    """Write one answer to every pending row of the run with the same texts (the first carries tokens and cost)."""
    rows = conn.execute("SELECT id,direction FROM xm.ai_reviews WHERE run_id=%s AND input_hash=%s AND status='pending' ORDER BY position",
                        (run_id, item_hash)).fetchall()
    for index, row in enumerate(rows):
        primary = index == 0 and not result.get('cached')
        conn.execute('''UPDATE xm.ai_reviews SET status=%s,decision=%s,confidence=%s,reasons=%s,evidence=%s,issues=%s,
            tokens_in=%s,tokens_out=%s,cost=%s,cost_estimated=%s,error=%s,cached=%s,probabilities=%s,reviewed_at=now() WHERE id=%s''',
            (result['status'], result.get('decision'), result.get('confidence'), json.dumps(result.get('reasons') or []),
             json.dumps(orient(result.get('evidence') or {}, row['direction'])), json.dumps(result.get('issues') or []),
             result.get('tokens_in') if primary else None, result.get('tokens_out') if primary else None,
             (result.get('cost') if primary else 0) if result['status'] == 'done' else None,
             bool(result.get('cost_estimated')) and primary, result.get('error'), not primary,
             json.dumps(result['probabilities']) if result.get('probabilities') is not None else None, row['id']))


def _finish(conn, run_id, status, error=None):
    conn.execute('''UPDATE xm.ai_review_runs SET status=%s,error=coalesce(%s,error),finished_at=now()
      WHERE id=%s AND status IN ('queued','running')''', (status, error, run_id))


class StartStopped(Exception):
    """Another batch of the same start stopped it (key rejected, no credits, the same client error everywhere)."""


_STOPPED_STARTS = set()  # batch groups stopped by a key-level error; requests of their other batches are not sent
_STOPPED_LOCK = threading.Lock()


def _start_of(run):
    return start_group(run)


def _fail_start(conn, run, error):
    """Stop ``run`` and, when it is one batch of a start, every other active batch of that start with the same error:
    a key-level stop (401, 402, deleted key, the same client error on every request) applies to the whole start."""
    group = _start_of(run)
    if group:  # one batch at a time stops its start (two batches stopping each other would deadlock)
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 4054))", (group,))
    _finish(conn, run['id'], 'failed', error)
    if group:
        with _STOPPED_LOCK:
            if len(_STOPPED_STARTS) > 1000:
                _STOPPED_STARTS.clear()
            _STOPPED_STARTS.add(group)
        conn.execute("""UPDATE xm.ai_review_runs SET status='failed',error=coalesce(error,%s),finished_at=now()
          WHERE company_id=%s AND payload->>'batch_group'=%s AND status IN ('queued','running')""", (error, run['company_id'], group))


def _review_unless_stopped(secret, run, item):
    group = _start_of(run)
    if group and group in _STOPPED_STARTS:
        raise StartStopped()
    return review_one(secret, run, item)


def process_run_chunk(run_id, chunk=CHUNK):
    """Review up to ``chunk`` pending pairs of one run (inside its workspace scope)."""
    with connect() as conn:
        run = conn.execute('SELECT * FROM xm.ai_review_runs WHERE id=%s AND company_id=%s', (run_id, workspace_id())).fetchone()
        if not run or run['status'] not in ('queued', 'running'):
            return
        if _start_of(run):  # active again after a stop: the start was retried, so its requests are sent again
            with _STOPPED_LOCK:
                _STOPPED_STARTS.discard(_start_of(run))
        items = conn.execute('''SELECT id,direction,input_hash,buyer_text,listing_text,hints FROM xm.ai_reviews
          WHERE run_id=%s AND status='pending' ORDER BY position LIMIT %s''', (run_id, chunk)).fetchall()
        if not items:
            _finish(conn, run_id, 'completed')
            conn.commit()
            return
        for item in items:
            item['custom_prompt'] = (run['payload'] or {}).get('custom_prompt', '')
            item['system_prompt'] = (run['payload'] or {}).get('system_prompt', system_prompt())
            item['decision_questions'] = (run['payload'] or {}).get('decision_questions', DECISION_QUESTIONS)
        unique = list({item['input_hash']: item for item in reversed(items)}.values())[::-1]
        # Earlier answers for the same texts, model and prompt version are reused without calling the API.
        cached = {row['input_hash']: row for row in conn.execute('''SELECT DISTINCT ON (input_hash) input_hash,direction,decision,
            confidence,reasons,evidence,issues,probabilities FROM xm.ai_reviews WHERE company_id=%s AND input_hash=ANY(%s) AND model=%s
            AND prompt_version=%s AND status='done' AND error IS NULL ORDER BY input_hash,reviewed_at DESC,id DESC''',
            (workspace_id(), [item['input_hash'] for item in unique], run['model'], run['prompt_version'])).fetchall()}
        for key, row in cached.items():
            _store(conn, run_id, key, {'status': 'done', 'decision': row['decision'], 'confidence': row['confidence'],
                                       'reasons': row['reasons'], 'issues': row['issues'], 'cached': True,
                                       'probabilities': row['probabilities'],
                                       'evidence': unorient(row['evidence'] or {}, row['direction']), 'cost': 0})
        conn.execute('UPDATE xm.ai_review_runs SET heartbeat_at=now() WHERE id=%s', (run_id,))
        conn.commit()
        calls = [item for item in unique if item['input_hash'] not in cached]
        if not calls:
            return
        if not run['key_id']:
            _fail_start(conn, run, 'The API key of this run was deleted.')
            conn.commit()
            return
        try:
            found = key_secret(conn, run['key_id'], workspace_id())
        except SecretUnavailable as exc:
            _fail_start(conn, run, str(exc))
            conn.commit()
            return
        if not found:
            _fail_start(conn, run, 'The API key of this run was deleted.')
            conn.commit()
            return
        secret = found[1]
    results, stop, client_errors = {}, None, []
    executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENCY)
    futures = {executor.submit(_review_unless_stopped, secret, run, item): item for item in calls}
    try:
        for future, item in futures.items():
            if future.cancelled():  # never sent because the run stopped: the pair stays pending
                continue
            try:
                results[item['input_hash']] = future.result()
            except StartStopped:  # another batch of the start hit a key-level stop: never sent, stays pending
                continue
            except StopRun as exc:
                stop = str(exc)
                for other in futures:
                    other.cancel()
            except PairFailed as exc:
                results[item['input_hash']] = {'status': 'failed', 'error': str(exc)}
                if exc.client_error:
                    client_errors.append(str(exc))
            except Exception as exc:  # a bug must not leave the pair pending forever
                results[item['input_hash']] = {'status': 'failed', 'error': f'Unexpected error: {type(exc).__name__}'}
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    with connect() as conn:
        for key, result in results.items():
            _store(conn, run_id, key, result)
        conn.execute('UPDATE xm.ai_review_runs SET heartbeat_at=now() WHERE id=%s', (run_id,))
        conn.commit()
        # Short transactions of their own: batches running at the same time share the key row and stop each other, so no
        # transaction holds one of those locks while it waits for another.
        conn.execute('UPDATE xm.ai_keys SET last_used_at=now() WHERE id=%s', (run['key_id'],))
        conn.commit()
        if stop:
            _fail_start(conn, run, stop)
        elif client_errors and len(client_errors) == len(calls) and len(set(client_errors)) == 1:
            # Every request of the chunk was refused the same way (unknown model, bad request): stop instead of paying for more.
            _fail_start(conn, run, client_errors[0])
        conn.commit()


def process_next_review(chunk=CHUNK):
    """Work on the oldest active run for one chunk. Returns False when no run is waiting."""
    with connect() as conn:
        row = conn.execute("""SELECT id,company_id FROM xm.ai_review_runs WHERE status IN ('queued','running')
          ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not row:
            return False
        conn.execute("UPDATE xm.ai_review_runs SET status='running',started_at=coalesce(started_at,now()),heartbeat_at=now() WHERE id=%s",
                     (row['id'],))
        conn.commit()
    with workspace_scope(row['company_id']):
        process_run_chunk(row['id'], chunk)
    return True


def pick_runs(slots, busy):
    """Up to ``slots`` active runs to work on next, besides the ``busy`` ones ({run_id: company_id}); marked running.

    Fair between companies: each pick goes to the company with the fewest runs in progress, so one company's big
    start never takes every slot while another company waits; inside a company the oldest start comes first, its
    batches in order. The batches of one start therefore run at the same time when slots are free."""
    if slots <= 0:
        return []
    with connect() as conn:
        rows = conn.execute("""SELECT id,company_id FROM xm.ai_review_runs WHERE status IN ('queued','running')
          ORDER BY created_at,coalesce((payload->>'batch_index')::int,1),id""").fetchall()
        load = Counter(busy.values())
        waiting = [(index, row) for index, row in enumerate(rows) if row['id'] not in busy]
        picked = []
        while waiting and len(picked) < slots:
            entry = min(waiting, key=lambda pair: (load[pair[1]['company_id']], pair[0]))
            waiting.remove(entry)
            load[entry[1]['company_id']] += 1
            picked.append(entry[1])
        if picked:
            conn.execute("""UPDATE xm.ai_review_runs SET status='running',started_at=coalesce(started_at,now()),heartbeat_at=now()
              WHERE id=ANY(%s) AND status IN ('queued','running')""", ([row['id'] for row in picked],))
            conn.commit()
    return picked


def _review_chunk(run_id, company_id):
    with workspace_scope(company_id):
        process_run_chunk(run_id)


def review_loop(idle_exit=False):
    """The worker's review thread: separate from the import/maintenance loop, so a long run never delays those.

    With parallel batches (``parallel_batches()``) up to ``RUN_SLOTS`` runs get a chunk at the same time (``pick_runs``
    shares them fairly), every OpenRouter request inside the worker-wide ``REQUEST_SLOTS`` cap. Otherwise (rollback:
    XM_AI_REVIEW_BATCHES=1 or review-v5) one chunk of the oldest active run at a time, as before. ``idle_exit``
    (tests) returns once nothing is left to do."""
    poll = float(os.getenv('WORKER_POLL_SECONDS', '2'))
    pool, busy, resting = None, {}, {}  # busy: run_id -> (future, company_id); resting: run_id -> time its chunk failed
    while True:
        try:
            for run_id in [run_id for run_id, (future, _) in busy.items() if future.done()]:
                future, _ = busy.pop(run_id)
                if future.exception() is not None:
                    exc = future.exception()
                    print(f'AI Review chunk failed: {type(exc).__name__}: {exc}', flush=True)
                    resting[run_id] = time.monotonic()
            if not parallel_batches() and not busy:
                if process_next_review():
                    continue
                if idle_exit:
                    return
                time.sleep(poll)
                continue
            if parallel_batches():
                now = time.monotonic()
                resting = {run_id: since for run_id, since in resting.items() if now - since < poll}
                if pool is None:
                    pool = ThreadPoolExecutor(max_workers=RUN_SLOTS, thread_name_prefix='ai-review-run')
                taken = {run_id: company for run_id, (_, company) in busy.items()}
                taken.update({run_id: None for run_id in resting})  # a run whose chunk just failed rests one poll
                for row in pick_runs(RUN_SLOTS - len(busy), taken):
                    busy[row['id']] = (pool.submit(_review_chunk, row['id'], row['company_id']), row['company_id'])
            if busy:
                wait([future for future, _ in busy.values()], timeout=poll, return_when=FIRST_COMPLETED)
                continue
            if idle_exit and not resting:
                return
        except Exception as exc:
            print(f'AI Review chunk failed: {type(exc).__name__}: {exc}', flush=True)
        time.sleep(poll)


@router.get('/pair-history')
def pair_history(group: str | None = None, offset: int = 0,
                 decision: Literal['all', 'recommend', 'reject', 'unsure'] = 'all',
                 level: Literal['all', 'hot', 'warm', 'custom'] = 'all'):
    from stock import sender_title
    from parser import normalize_phone

    with connect() as conn:
        mode = company_row(conn)['listing_group_by'] or 'sender'
        key, label, join = workspace_cache.grouping(mode)
        # Either side may belong to a sales contact, even in a one-direction run.
        cte = f"""WITH reviewed AS (
          SELECT a.id,a.reviewed_at,a.engine_status,coalesce(a.override_decision,a.decision) AS decision,
                 side.kind,side.code,side.other_code,side.doc_id
          FROM xm.ai_reviews a CROSS JOIN LATERAL (VALUES
            (a.direction,a.source_public_id,a.target_public_id,a.source_document_id),
            (CASE WHEN a.direction='buyer' THEN 'property' ELSE 'buyer' END,
             a.target_public_id,a.source_public_id,a.target_document_id)
          ) AS side(kind,code,other_code,doc_id)
          WHERE a.company_id=current_setting('xm.workspace_id') AND a.status='done'
            AND a.source_public_id IS NOT NULL AND a.target_public_id IS NOT NULL
        ), owned AS (
          SELECT x.*, {key} AS owner, {label} AS label FROM reviewed x
          JOIN xm.documents d ON d.id=x.doc_id AND d.company_id=current_setting('xm.workspace_id')
          JOIN xm.raw_messages r ON r.id=d.raw_message_id {join}
        ) """
        if group is not None:
            rows = conn.execute(cte + """SELECT page.*,a.run_id,a.buyer_text,a.listing_text FROM (SELECT * FROM (
                SELECT DISTINCT ON (buyer,listing)
                  CASE WHEN kind='buyer' THEN code ELSE other_code END AS buyer,
                  CASE WHEN kind='buyer' THEN other_code ELSE code END AS listing, decision,engine_status,reviewed_at,id
                FROM owned WHERE owner=%s ORDER BY buyer,listing,reviewed_at DESC NULLS LAST,id DESC
              ) pairs WHERE (%s='all' OR decision=%s) AND (%s='all' OR engine_status=%s)
              ORDER BY reviewed_at DESC NULLS LAST,id DESC LIMIT 51 OFFSET %s) page
              JOIN xm.ai_reviews a ON a.id=page.id AND a.company_id=current_setting('xm.workspace_id')
              ORDER BY page.reviewed_at DESC NULLS LAST,page.id DESC""",
              [group, decision, decision, level, level, max(0, offset)]).fetchall()
            return {'rows': rows[:50], 'has_more': len(rows) > 50}
        rows = conn.execute(cte + """SELECT owner,max(label) AS label,
            count(DISTINCT code) FILTER (WHERE kind='buyer') AS buyers,
            count(DISTINCT code) FILTER (WHERE kind='property') AS listings
          FROM owned GROUP BY owner ORDER BY max(reviewed_at) DESC NULLS LAST,owner""").fetchall()
    for row in rows:
        key = row['owner']
        if mode == 'sender':
            number = key.rsplit(',', 1)[-1].strip()
            row['phone'] = normalize_phone(number) if re.fullmatch(r'[+0-9][0-9 ().-]{6,}', number) else ''
            row['name'] = sender_title(key)
        else:
            row['phone'] = key
            row['name'] = (row['label'] or '').strip() or '-'
    return {'group_by': mode, 'groups': rows}


@router.get('/pair-history/{review_id}/messages')
def pair_history_messages(review_id: int):
    with connect() as conn:
        row = conn.execute(f"""SELECT
            CASE WHEN a.direction='buyer' THEN sr.raw_text ELSE tr.raw_text END AS buyer,
            CASE WHEN a.direction='buyer' THEN tr.raw_text ELSE sr.raw_text END AS listing
          {REVIEW_DOCUMENTS}
          WHERE a.id=%s AND a.company_id=current_setting('xm.workspace_id')""",
          (review_id,)).fetchone()
    if row is None:
        raise HTTPException(404, 'Review not found.')
    return row
