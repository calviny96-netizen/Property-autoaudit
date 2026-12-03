"""AI Review over real HTTP + PostgreSQL with a fake OpenRouter (no network, no real API key)."""
import io
import json
import uuid
import os
import re
import stat
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from pypdf import PdfReader

import ai_keys
import ai_review
from db import connect
from test_v4_features import BUYER_HOUSE, LISTING_HOUSE_A, SALES_A, V4Case

SECRET = 'sk-or-v1-0123456789abcdefXY12'
OTHER_SECRET = 'sk-or-v1-fedcba9876543210ZZ99'
DEEPSEEK = 'deepseek/deepseek-v4.1-flash'
MODELS = [
    {'id': DEEPSEEK, 'name': 'DeepSeek: V4.1 Flash', 'context_length': 128000,
     'pricing': {'prompt': '0.0000002', 'completion': '0.0000008'},
     'architecture': {'modality': 'text->text', 'input_modalities': ['text'], 'output_modalities': ['text']},
     'supported_parameters': ['temperature', 'response_format', 'max_tokens']},
    {'id': 'acme/plain-model', 'name': 'Acme Plain', 'context_length': 8000, 'pricing': {'prompt': '0.000001', 'completion': '0.000002'},
     'architecture': {'modality': 'text->text', 'output_modalities': ['text']}, 'supported_parameters': ['temperature']},
    {'id': 'typesafe/jev-router', 'name': 'Jev Router', 'context_length': 64000, 'pricing': {'prompt': '-1', 'completion': '-1'},
     'architecture': {'modality': 'text->text', 'output_modalities': ['text']}, 'supported_parameters': ['response_format']},
    {'id': 'typesafe/jev-1.13', 'name': 'TypeSafe: Jev 1.13', 'context_length': 32000, 'pricing': {'prompt': '0.00000004'},
     'architecture': {'input_modalities': ['text'], 'output_modalities': ['decisions']}},
    {'id': 'acme/painter', 'name': 'Acme Painter', 'pricing': {'prompt': '0.00001', 'completion': '0.00004'},
     'architecture': {'modality': 'text->image', 'output_modalities': ['image']}},
]


def model_endpoints(model):
    """OpenRouter's GET /models/{id}/endpoints for the fake catalogue: one endpoint per model, 404 for others."""
    found = next((m for m in MODELS if m['id'] == model), None)
    if not found:
        return 404, {'error': {'code': 404, 'message': 'No model'}}
    endpoint = {'name': 'Fake provider', 'context_length': found.get('context_length'), 'pricing': found['pricing'],
                'supported_parameters': found.get('supported_parameters', []), 'status': 0}
    return 200, {'data': {'id': model, 'name': found['name'], 'architecture': found['architecture'], 'endpoints': [endpoint]}}


def list_model(model, name=None, prompt=None, completion=None, json_mode=True):
    """Put a model on the AI Review model list directly (as the super admin's "Add to model list" would)."""
    with connect() as conn:
        conn.execute('''INSERT INTO xm.ai_review_models(id,name,prompt_price,completion_price,json_mode,checked_at)
          VALUES (%s,%s,%s,%s,%s,now()) ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name,prompt_price=EXCLUDED.prompt_price,
          completion_price=EXCLUDED.completion_price,json_mode=EXCLUDED.json_mode''', (model, name or model, prompt, completion, json_mode))
        conn.commit()


def block(message, title):
    found = re.search(title + r':\n<<<\n(.*?)\n>>>', message, re.S)
    return found.group(1) if found else ''


def answer(decision='recommend', confidence=0.9, reasons=('Lokasi sama: Surabaya Barat', 'Harga masuk budget'), buyer=('rumah', 'Surabaya Barat'),
           listing=('rumah', 'surabaya barat', 'tidak ada di teks')):
    return json.dumps({'decision': decision, 'confidence': confidence, 'reasons': list(reasons),
                       'evidence': {'buyer': list(buyer), 'listing': list(listing)}, 'issues': ['Cek sertifikat']})


def completion(content, cost=0.00042, prompt_tokens=900, completion_tokens=120):
    return 200, {'choices': [{'message': {'role': 'assistant', 'content': content}}],
                 'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens, 'cost': cost}}


def default_chat(payload):
    """Recommend house pairs, reject the ruko pair (by the listing text the prompt carries)."""
    listing = block(payload['messages'][1]['content'], 'PROPERTY LISTING')
    if 'ruko' in listing.lower():
        return completion(answer('reject', 0.8, ['Bukan rumah yang dicari'], ['ruko'], ['ruko']))
    return completion(answer())


def default_decide(payload):
    """Decisions API: recommend house pairs, reject the ruko pair."""
    ruko = 'ruko' in payload['state']['listing'].lower()
    probs = {'recommend': 0.12 if ruko else 0.91, 'purpose_match': 0.97, 'unit_match': 0.05 if ruko else 0.95,
             'area_match': 0.55, 'price_match': 0.88, 'size_match': 0.9, 'condition_match': 0.8}
    return 200, {'id': 'd-1', 'model': payload['model'] + '-20260917', 'provider': 'TypeSafe',
                 'answers': {name: {'type': 'noul', 'noul': value} for name, value in probs.items()},
                 'usage': {'input_tokens': 476, 'output_tokens': 70, 'cost': 0.000019992}}


class FakeOpenRouter:
    def __init__(self, chat=default_chat):
        self.chat = chat
        self.decide = default_decide
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, method, url, headers=None, payload=None, timeout=60):
        with self.lock:
            self.calls.append({'method': method, 'url': url, 'headers': dict(headers or {}), 'payload': payload, 'timeout': timeout})
        if url.startswith(ai_review.OPENROUTER + '/models/') and url.endswith('/endpoints'):
            return model_endpoints(url[len(ai_review.OPENROUTER + '/models/'):-len('/endpoints')])
        if url == ai_review.DECISIONS_URL:
            return self.decide(payload)
        assert url == ai_review.CHAT_URL, url
        return self.chat(payload)

    def decisions(self):
        return [call for call in self.calls if call['url'] == ai_review.DECISIONS_URL]

    def chats(self):
        return [call for call in self.calls if call['url'] == ai_review.CHAT_URL]


class JevCase(V4Case):
    def setUp(self):
        super().setUp()
        self.fake = FakeOpenRouter()
        for item in (patch.dict(os.environ, {'XM_SECRET_KEY': 'jev-test-secret'}), patch('ai_review.http_json', self.fake),
                     patch('ai_review._sleep', lambda seconds: None)):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.clear_model_list)
        # The fixtures are posted on fixed days: review every posting date unless a test narrows it.
        self.call(self.admin, '/company/settings', 'PUT', {'matching_filter_defaults': {'buyer_period': 'all', 'listing_period': 'all'}},
                  owner=self.user)
        list_model(DEEPSEEK, 'DeepSeek V4.1 Flash', 0.0000002, 0.0000008)
        list_model('acme/plain-model', 'Acme Plain', 0.000001, 0.000002, json_mode=False)
        list_model('typesafe/jev-router', 'Jev Router')  # a router: price varies

    @staticmethod
    def clear_model_list():
        with connect() as conn:
            conn.execute('DELETE FROM xm.ai_review_models WHERE id<>%s', (ai_review.DEFAULT_MODEL,))
            conn.commit()

    def add_key(self, label='Main key', secret=SECRET, **extra):
        """Only the platform admin (super admin) manages the company's OpenRouter keys."""
        return self.call(self.admin, '/ai/keys', 'POST', {'label': label, 'api_key': secret, **extra}, owner=self.user, status=201)

    def progress(self, client, path, payload):
        """POST with "Accept: application/x-ndjson": the progress lines of an estimate or a start."""
        request = urllib.request.Request(self.base + path, data=json.dumps(payload).encode(), method='POST',
                                         headers={'Content-Type': 'application/json', 'Accept': 'application/x-ndjson'})
        with client.open(request, timeout=60) as response:
            self.assertEqual(response.headers['Content-Type'], 'application/x-ndjson')
            return [json.loads(line) for line in response.read().decode().splitlines() if line.strip()]

    def work(self, limit=50):
        for _ in range(limit):
            if not ai_review.process_next_review():
                return
        self.fail('the review queue did not drain')

    def start(self, **scope):
        return self.call(self.boss, '/ai/review-runs', 'POST', {'model': DEEPSEEK, **scope}, status=202)


class KeyTests(JevCase):
    def test_key_crud_encryption_masking_and_member_403(self):
        first = self.add_key()
        self.assertEqual((first['last4'], first['masked'], first['is_default'], first['provider']), ('XY12', '••••XY12', True, 'openrouter'))
        self.assertTrue(first['created_by_name'])
        second = self.add_key(label='Backup', secret=OTHER_SECRET)
        self.assertFalse(second['is_default'])
        listed = self.call(self.admin, '/ai/keys', owner=self.user)
        text = json.dumps(listed)
        for secret in (SECRET, OTHER_SECRET):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret[:-4], text)
        with connect() as conn:
            row = conn.execute('SELECT secret_encrypted,last4 FROM xm.ai_keys WHERE id=%s', (first['id'],)).fetchone()
        self.assertNotIn(SECRET, row['secret_encrypted'])
        self.assertEqual(ai_keys.decrypt(row['secret_encrypted']), SECRET)
        # Default moves; deleting the default promotes another key.
        keys = self.call(self.admin, f"/ai/keys/{second['id']}/default", 'POST', owner=self.user)['keys']
        self.assertEqual([k['id'] for k in keys if k['is_default']], [second['id']])
        keys = self.call(self.admin, f"/ai/keys/{second['id']}", 'DELETE', owner=self.user)['keys']
        self.assertEqual([(k['id'], k['is_default']) for k in keys], [(first['id'], True)])
        self.call(self.admin, '/ai/keys', 'POST', {'label': 'x', 'api_key': 'has spaces in it'}, owner=self.user, status=422)
        # Company admins use AI Review but never see or change the keys.
        self.call(self.boss, '/ai/keys', status=403)
        self.call(self.boss, '/ai/keys', 'POST', {'label': 'm', 'api_key': SECRET}, status=403)
        # Members get 403 on every AI Review endpoint, reads included, and do not get the menu permission.
        for path, method, body in (('/ai/keys', 'GET', None), ('/ai/keys', 'POST', {'label': 'm', 'api_key': SECRET}),
                                   (f"/ai/keys/{first['id']}", 'DELETE', None), ('/ai/models', 'GET', None),
                                   ('/ai/review-runs/estimate', 'POST', {}), ('/ai/review-runs', 'GET', None),
                                   ('/ai/reviews/lookup', 'POST', {'pairs': []})):
            self.call(self.staff, path, method, body, status=403)
        self.assertTrue(self.call(self.boss, '/company/settings')['permissions']['jev_review'])
        self.assertFalse(self.call(self.staff, '/company/settings')['permissions']['jev_review'])
        # Another company never sees or touches these keys.
        _, other_user, _ = self.make_company('Other AI')
        self.assertEqual(self.call(self.admin, '/ai/keys', owner=other_user)['keys'], [])
        self.call(self.admin, f"/ai/keys/{first['id']}", 'DELETE', owner=other_user, status=404)
        self.call(self.admin, f"/ai/keys/{first['id']}/default", 'POST', owner=other_user, status=404)

    def test_secret_file_is_created_once_with_owner_only_permissions(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'XM_SECRET_KEY': ''}), \
                patch('ai_keys.SECRET_FILE', Path(folder) / 'xm-secret.key'):
            token = ai_keys.encrypt(SECRET)
            path = Path(folder) / 'xm-secret.key'
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            saved = path.read_text()
            self.assertEqual(ai_keys.decrypt(token), SECRET)
            self.assertEqual(path.read_text(), saved)
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['xm-secret.key'])
        with patch.dict(os.environ, {'XM_SECRET_KEY': 'another-secret'}):
            with self.assertRaises(ai_keys.SecretUnavailable):
                ai_keys.decrypt(token)


class ModelTests(JevCase):
    def test_model_list_default_first_and_no_catalogue_download(self):
        data = self.call(self.boss, '/ai/models')
        self.assertEqual([p['id'] for p in data['presets']], [ai_review.DEFAULT_MODEL, 'acme/plain-model', DEEPSEEK, 'typesafe/jev-router'])
        glm, plain, deepseek, router = data['presets']
        self.assertEqual((glm['name'], glm['default'], glm['listed'], glm['kind']), ('GLM 5.3 Flash', True, True, 'text'))
        self.assertEqual(deepseek['pricing'], {'prompt': 0.0000002, 'completion': 0.0000008})
        self.assertEqual((plain['json_mode'], router['price_varies'], router['pricing']), (False, True, None))
        self.assertEqual((data['models'], data['default_model'], data['last_model'], data['error']),
                         ([], ai_review.DEFAULT_MODEL, ai_review.DEFAULT_MODEL, None))
        # Opening the page never downloads the OpenRouter catalogue (the default's price check runs in the background).
        self.assertFalse([c for c in self.fake.calls if c['url'].endswith('/models') or 'output_modalities' in c['url']])

    def test_super_admin_checks_then_adds_and_removes_a_model(self):
        model = 'acme/fresh-model'
        MODELS.append({'id': model, 'name': 'Acme: Fresh Model', 'context_length': 64000,
                       'pricing': {'prompt': '0.0000003', 'completion': '0.0000009'},
                       'architecture': {'output_modalities': ['text']}, 'supported_parameters': ['response_format']})
        self.addCleanup(MODELS.pop)
        # Company admins and members choose from the list but never change it.
        for client in (self.boss, self.staff):
            self.call(client, '/ai/models/check', 'POST', {'id': model}, status=403)
            self.call(client, '/ai/models', 'POST', {'id': model}, status=403)
        missing = self.call(self.admin, '/ai/models/check', 'POST', {'id': 'acme/nothing'})
        self.assertEqual((missing['available'], 'no model with this ID' in missing['message']), (False, True))
        for unusable in ('typesafe/jev-1.13', 'acme/painter'):  # decisions or images: AI Review needs text answers
            self.assertFalse(self.call(self.admin, '/ai/models/check', 'POST', {'id': unusable})['available'])
            self.call(self.admin, '/ai/models', 'POST', {'id': unusable}, status=400)
        self.call(self.admin, '/ai/models/check', 'POST', {'id': 'not a model id'}, status=422)
        checked = self.call(self.admin, '/ai/models/check', 'POST', {'id': 'https://openrouter.ai/' + model})  # a pasted link
        self.assertEqual((checked['id'], checked['name'], checked['available'], checked['listed'], checked['providers']),
                         (model, 'Fresh Model', True, False, 1))
        self.assertEqual((checked['pricing'], checked['context_length'], checked['json_mode']),
                         ({'prompt': 0.0000003, 'completion': 0.0000009}, 64000, True))
        self.assertEqual([c['url'] for c in self.fake.calls][-1], ai_review.OPENROUTER + f'/models/{model}/endpoints')
        added = self.call(self.admin, '/ai/models', 'POST', {'id': model}, status=201)
        self.assertEqual((added['id'], added['name'], added['listed'], added['default']), (model, 'Fresh Model', True, False))
        self.assertTrue(self.call(self.admin, '/ai/models/check', 'POST', {'id': model})['listed'])
        self.assertIn(model, [p['id'] for p in self.call(self.boss, '/ai/models')['presets']])
        self.seed()
        self.assertEqual(self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': model})['model'], model)
        # Removing: never the default; runs need a listed model.
        self.call(self.boss, f'/ai/models/{model}', 'DELETE', status=403)
        self.call(self.admin, f'/ai/models/{ai_review.DEFAULT_MODEL}', 'DELETE', status=400)
        self.call(self.admin, f'/ai/models/{model}', 'DELETE', status=204)
        self.call(self.admin, f'/ai/models/{model}', 'DELETE', status=404)
        self.assertNotIn(model, [p['id'] for p in self.call(self.boss, '/ai/models')['presets']])
        refused = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': model}, status=400)
        self.assertIn('model list', refused['detail'])


class RunTests(JevCase):
    def test_estimate_run_processing_prompt_and_progress(self):
        self.seed()
        key = self.add_key()
        estimate = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': DEEPSEEK})
        # Both directions: 3 pairs from the listings' side and 3 from the buyers', 3 unique texts to review.
        self.assertEqual((estimate['pairs'], estimate['unique_inputs'], estimate['cached'], estimate['to_call']), (6, 3, 0, 3))
        self.assertEqual(estimate['by_direction'], {'property': 3, 'buyer': 3})
        self.assertFalse(estimate['price_varies'])
        self.assertGreater(estimate['cost'], 0)
        self.assertGreater(estimate['tokens_in'], 3 * ai_review.SYSTEM_TOKENS)
        self.assertEqual({g['title'] for g in estimate['groups']}, {'Andi', 'Budi', 'Rina', 'Dodi'})
        one = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': DEEPSEEK, 'directions': 'buyer', 'max_pairs': 2})
        self.assertEqual((one['pairs'], one['available'], one['capped']), (2, 3, True))
        only = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': DEEPSEEK, 'directions': 'property', 'group_keys': ['~ Andi']})
        self.assertEqual(only['pairs'], 2)
        router = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': 'typesafe/jev-router'})
        self.assertEqual((router['price_varies'], router['cost']), (True, None))
        self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': 'acme/not-listed'}, status=400)
        # The streamed estimate (what the super admin's "Estimate cost" reads) ends with the same estimate.
        lines = self.progress(self.boss, '/ai/review-runs/estimate', {'model': DEEPSEEK})
        self.assertEqual((lines[0], lines[-1]['progress'], lines[-1]['estimate']['pairs']), ({'progress': 0}, 100, 6))
        self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': 'bad model id'}, status=422)
        self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'max_pairs': 2001}, status=422)

        # "Start AI Review" streams the counting progress, then the new run.
        request_id = '6f1d3c1e-8a52-4b7e-9c11-3f7a2b9d0e41'
        lines = self.progress(self.boss, '/ai/review-runs', {'model': DEEPSEEK, 'statuses': ['hot', 'warm', 'custom'], 'request_id': request_id})
        progress = [line['progress'] for line in lines]
        self.assertEqual((progress[0], progress[-1], progress, 'error' in lines[-1]), (0, 100, sorted(progress), False))
        run = lines[-1]['run']
        self.assertEqual((run['status'], run['total'], run['pending'], run['key_id']), ('queued', 6, 6, key['id']))
        # The same request again (a retried click) returns that run instead of starting another one.
        self.assertEqual(self.progress(self.boss, '/ai/review-runs', {'model': DEEPSEEK, 'request_id': request_id})[-1]['run']['id'], run['id'])
        nothing = self.progress(self.boss, '/ai/review-runs', {'model': DEEPSEEK, 'buyer_date_from': '2001-01-01', 'buyer_date_to': '2001-01-02',
                                                               'listing_date_from': '2001-01-01', 'listing_date_to': '2001-01-02'})
        self.assertEqual((nothing[-1]['status'], 'Nothing to review' in nothing[-1]['error']), (400, True))
        # Company accounts do not choose the model: their runs leave the company's last model (the super admin's pick) alone.
        self.assertEqual(self.call(self.boss, '/ai/models')['last_model'], ai_review.DEFAULT_MODEL)
        self.work()
        done = self.call(self.boss, f"/ai/review-runs/{run['id']}")
        self.assertEqual((done['status'], done['done'], done['failed'], done['pending']), ('completed', 6, 0, 0))
        self.assertEqual((done['recommend'], done['reject'], done['cached']), (4, 2, 3))
        self.assertAlmostEqual(done['cost'], 3 * 0.00042)
        chats = self.fake.chats()
        self.assertEqual(len(chats), 3)
        call = chats[0]
        self.assertEqual(call['headers']['Authorization'], 'Bearer ' + SECRET)
        self.assertTrue(call['headers']['HTTP-Referer'] and call['headers']['X-Title'])
        self.assertEqual((call['payload']['model'], call['payload']['temperature'], call['payload']['response_format']),
                         (DEEPSEEK, 0, {'type': 'json_object'}))
        self.assertEqual(call['payload']['reasoning'], {'effort': 'low'})  # bounded thinking: no more empty answers
        self.assertEqual(call['timeout'], 60)
        prompt = call['payload']['messages']
        self.assertEqual(prompt[0]['role'], 'system')
        self.assertIn('Purpose first', prompt[0]['content'])
        self.assertIn('Surat Ijo', prompt[0]['content'])
        self.assertNotIn('Jev', prompt[0]['content'])
        self.assertIn('COMPANY KNOWLEDGE', prompt[1]['content'])  # location table, distances and glossary of the company
        for sent in chats:  # signatures (names and phone numbers) stay out of the prompt
            self.assertNotIn('081234567890', sent['payload']['messages'][1]['content'])
            self.assertNotIn('6282233744657', sent['payload']['messages'][1]['content'])
        results = self.call(self.boss, f"/ai/review-runs/{run['id']}/results")
        items = [item for group in results['groups'] for item in group['items']]
        self.assertEqual(len(items), 6)
        house = next(item for item in items if item['effective_decision'] == 'recommend' and item['direction'] == 'buyer')
        self.assertEqual(house['reasons'], ['Lokasi sama: Surabaya Barat', 'Harga masuk budget'])
        self.assertEqual(house['confidence'], 0.9)
        # Evidence keeps only exact phrases of each text (with the text's own spelling).
        self.assertEqual(house['evidence'], {'source': ['rumah', 'Surabaya Barat'], 'target': ['rumah', 'Surabaya Barat']})
        self.assertIn(house['engine_status'], ('hot', 'warm', 'custom'))
        self.assertTrue(house['engine_explanation'])
        rejected = self.call(self.boss, f"/ai/review-runs/{run['id']}/results?decision=reject")
        self.assertEqual({g['title'] for g in rejected['groups']}, {'Budi', 'Dodi'})
        listed = self.call(self.boss, '/ai/review-runs')['runs']
        self.assertEqual([r['id'] for r in listed], [run['id']])
        # The Match page badge: latest review of a pair.
        lookup = self.call(self.boss, '/ai/reviews/lookup', 'POST', {'pairs': [
            {'buyer_entity_id': house['buyer_entity_id'], 'listing_entity_id': house['listing_entity_id']}]})['reviews']
        self.assertEqual([(r['effective_decision'], r['model_label']) for r in lookup], [('recommend', 'DeepSeek V4.1 Flash')])
        # Another company cannot read the run.
        _, _, other = self.make_company('Other run')
        self.call(other, f"/ai/review-runs/{run['id']}", status=404)
        self.call(other, f"/ai/review-runs/{run['id']}/results", status=404)
        self.assertEqual(self.call(other, '/ai/reviews/lookup', 'POST', {'pairs': [
            {'buyer_entity_id': house['buyer_entity_id'], 'listing_entity_id': house['listing_entity_id']}]})['reviews'], [])

    def test_watchlist_preference_reaches_the_prompt_without_the_phone(self):
        # Prompt review-v4: the listing's sales (Sari, on the watchlist) prefers 25 % over the budget; other pairs keep the company's 15 %.
        self.seed()
        self.add_key()
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {'price_up_pct': 25}})
        self.start(directions='buyer')
        self.work()
        contents = [chat['payload']['messages'][1]['content'] for chat in self.fake.chats()]
        sari = [content for content in contents if 'LT 105' in content]
        self.assertEqual(len(sari), 1)
        self.assertIn("Tolerances (preference of the listing's sales): price up to 25 % above the budget ceiling", sari[0])
        others = [content for content in contents if 'LT 105' not in content]
        self.assertTrue(others)
        for content in others:
            self.assertIn('Tolerances (company setting): price up to 15 % above the budget ceiling', content)
        for content in contents:
            self.assertNotIn(SALES_A, content)

    def test_sales_with_a_preference_gets_its_own_review(self):
        # review-v6: the pairs of a sales number with an AI Review preference are a separate review with its own rules;
        # the reviews of one start share one credit.
        self.seed()
        self.add_key()
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A], 'labels': {SALES_A: 'Sari'}})
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {
            'strict_location': True, 'review_instructions': 'Hanya tawarkan listing di kota yang diminta'}})
        estimate = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': DEEPSEEK, 'directions': 'buyer'})
        self.assertEqual([batch['label'] for batch in estimate['sales_batches']], ['Company setting', 'Sales Sari'])
        used = self.call(self.boss, '/ai/credits')['used']
        request_id = str(uuid.uuid4())
        run = self.start(directions='buyer', request_id=request_id)
        batches = run['batches']
        self.assertEqual([batch['payload']['batch_label'] for batch in batches], ['Company setting', 'Sales Sari'])
        self.assertEqual(batches[0]['id'], run['id'])
        self.assertEqual([batch['payload']['credits_charged'] for batch in batches], [1, 0])
        self.assertEqual(self.call(self.boss, '/ai/credits')['used'], used + 1)
        self.assertEqual(sum(batch['total'] for batch in batches), estimate['pairs'])
        self.assertEqual([batch['total'] for batch in batches], [part['pairs'] for part in estimate['sales_batches']])
        sales = batches[1]['payload']['sales_batch']
        self.assertEqual((sales['phone'], sales['label'], sales['strict_location'], sales['strict_size']), (SALES_A, 'Sari', True, False))
        self.assertIn('- Strict location:', sales['rules'])
        self.assertIn('Custom AI Review prompt for this sales:\nHanya tawarkan', sales['rules'])
        # Opening either part lists both; the run list shows both.
        self.assertEqual([b['id'] for b in self.call(self.boss, f"/ai/review-runs/{batches[1]['id']}")['batches']], [b['id'] for b in batches])
        self.assertEqual({r['id'] for r in self.call(self.boss, '/ai/review-runs')['runs']}, {b['id'] for b in batches})
        # The parts of one start never share a created_at, so the run list and the worker keep their order (Company setting first).
        self.assertLess(batches[0]['created_at'], batches[1]['created_at'])
        self.assertEqual([r['id'] for r in self.call(self.boss, '/ai/review-runs')['runs']], [b['id'] for b in reversed(batches)])
        self.assertEqual([ai_review.export_name(b) for b in batches], ['Saran-AI-Disetujui-Company-setting', 'Saran-AI-Disetujui-Sales-Sari'])
        self.work()
        chats = [chat['payload']['messages'] for chat in self.fake.chats()]
        sari = [messages for messages in chats if 'LT 105' in messages[1]['content']]
        self.assertEqual(len(sari), 1)
        self.assertIn('Sales strict mode', sari[0][0]['content'])
        self.assertTrue(sari[0][0]['content'].endswith('Custom AI Review prompt for this sales:\nHanya tawarkan listing di kota yang diminta'))
        self.assertIn('COMPANY KNOWLEDGE', sari[0][1]['content'])  # on top of the company knowledge, not instead of it
        self.assertIn('Strict location: yes', sari[0][1]['content'])
        for messages in chats:
            if 'LT 105' not in messages[1]['content']:
                self.assertNotIn('Sales strict mode', messages[0]['content'])
                self.assertNotIn('Custom AI Review prompt', messages[0]['content'])
        for batch in batches:
            done = self.call(self.boss, f"/ai/review-runs/{batch['id']}")
            self.assertEqual((done['status'], done['done'] + done['failed']), ('completed', batch['total']))
        # The same request_id returns the same split start.
        again = self.start(directions='buyer', request_id=request_id)
        self.assertEqual([b['id'] for b in again['batches']], [b['id'] for b in batches])
        self.assertEqual(self.call(self.boss, '/ai/credits')['used'], used + 1)

    def test_no_sales_preference_keeps_one_review(self):
        self.seed()
        self.add_key()
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        estimate = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': DEEPSEEK, 'directions': 'buyer'})
        self.assertNotIn('sales_batches', estimate)
        run = self.start(directions='buyer')
        self.assertNotIn('batches', run)
        self.assertFalse({'batch_group', 'batch_label', 'sales_batch'} & set(run['payload']))
        self.assertEqual(ai_review.export_name(run), 'Saran-AI-Disetujui')
        self.assertEqual(run['payload']['credits_charged'], 1)

    def test_alias_model_is_sent_unchanged_and_needs_a_key(self):
        self.seed()
        list_model('~typesafe/jev-latest', 'Jev Latest')  # decision models only come from older lists
        self.call(self.boss, '/ai/review-runs', 'POST', {'model': '~typesafe/jev-latest'}, status=400)  # no key yet
        self.add_key()
        run = self.start(model='~typesafe/jev-latest', directions='buyer')
        self.work()
        self.assertEqual({c['payload']['model'] for c in self.fake.decisions()}, {'~typesafe/jev-latest'})
        self.assertEqual(self.fake.chats(), [])  # a decision model never goes to chat/completions
        self.assertEqual(self.call(self.boss, f"/ai/review-runs/{run['id']}")['status'], 'completed')

    def test_jev_router_still_uses_chat_completions(self):
        self.seed()
        self.add_key()
        run = self.start(model='typesafe/jev-router', directions='buyer')
        self.work()
        self.assertTrue(self.fake.chats())
        self.assertEqual(self.fake.decisions(), [])
        self.assertEqual({c['payload']['model'] for c in self.fake.chats()}, {'typesafe/jev-router'})
        self.assertEqual(self.call(self.boss, f"/ai/review-runs/{run['id']}")['status'], 'completed')

    def test_decision_model_request_mapping_and_pdf(self):
        self.seed()
        self.add_key()
        list_model('typesafe/jev-1.13', 'Jev 1.13', 0.00000004, 0.0)  # decision models only come from older lists
        estimate = self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': 'typesafe/jev-1.13'})
        self.assertEqual((estimate['model_kind'], estimate['tokens_out'], estimate['prompt_version']),
                         ('decision', 0, ai_review.DECISION_PROMPT_VERSION))
        self.assertGreater(estimate['tokens_in'], 0)
        self.assertAlmostEqual(estimate['cost'], estimate['tokens_in'] * 0.00000004, places=6)
        run = self.start(model='typesafe/jev-1.13')
        self.work()
        calls = self.fake.decisions()
        self.assertTrue(calls)
        self.assertEqual(self.fake.chats(), [])
        call = calls[0]
        self.assertEqual(call['headers']['Authorization'], 'Bearer ' + SECRET)
        payload = call['payload']
        self.assertEqual(set(payload), {'model', 'state', 'questions'})
        self.assertEqual(payload['model'], 'typesafe/jev-1.13')
        self.assertEqual(set(payload['state']), {'buyer_request', 'listing', 'direction', 'engine_parsed', 'engine_notes'})
        self.assertEqual(set(payload['state']['engine_parsed']), {'buyer', 'listing'})
        self.assertNotIn('08', payload['state']['buyer_request'][-14:])  # signature (phone) stays out
        self.assertEqual(set(payload['questions']), {'recommend', 'purpose_match', 'unit_match', 'area_match', 'price_match',
                                                     'size_match', 'condition_match'})
        for question in payload['questions'].values():
            self.assertEqual((question['type'], set(question['criteria'])), ('noul', {'true', 'false'}))
        self.assertLess(len(json.dumps(payload)), 32000)
        results = self.call(self.boss, f"/ai/review-runs/{run['id']}/results")
        items = [i for g in results['groups'] for i in g['items']]
        house = next(i for i in items if i['decision'] == 'recommend')
        ruko = next(i for i in items if i['decision'] == 'reject')
        self.assertEqual(house['confidence'], 0.91)
        self.assertEqual(house['probabilities']['area_match'], 0.55)
        self.assertEqual(house['reasons'], ['Area meragukan', 'Tujuan cocok', 'Jenis unit cocok', 'Harga cocok', 'Ukuran cocok', 'Kondisi cocok'])
        self.assertEqual(ruko['reasons'][0], 'Jenis unit tidak cocok')
        summary = self.call(self.boss, f"/ai/review-runs/{run['id']}")
        self.assertEqual(summary['status'], 'completed')
        self.assertAlmostEqual(summary['cost'], 0.000019992 * len(calls), places=9)
        single = self.call(self.boss, f"/ai/review-runs/{run['id']}/export?output=single")
        text = '\n'.join(page.extract_text() for page in PdfReader(io.BytesIO(single)).pages)
        self.assertIn('Saran AI', text)
        self.assertIn('Area meragukan', text)
        for hidden in ('Jev', 'jev', '91%', 'keyakinan', 'typesafe'):
            self.assertNotIn(hidden, text)

    def test_invalid_json_becomes_unsure_with_the_error(self):
        self.seed()
        self.add_key()
        self.fake.chat = lambda payload: completion('Sure! The pair looks good.')
        run = self.start(directions='buyer')
        self.work()
        results = self.call(self.boss, f"/ai/review-runs/{run['id']}/results")
        items = [item for group in results['groups'] for item in group['items']]
        self.assertTrue(items)
        for item in items:
            self.assertEqual((item['status'], item['decision'], item['reasons']), ('done', 'unsure', []))
            self.assertIn('Invalid answer from the model: not valid JSON', item['error'])
            self.assertIn('Sure! The pair looks good.', item['error'])
        # Reviewed pairs (unsure ones included) are not offered again; an invalid answer is never reused as a cached answer.
        self.assertEqual(self.call(self.boss, '/ai/review-runs/estimate', 'POST', {'model': DEEPSEEK, 'directions': 'buyer'})['pairs'], 0)
        with connect() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM xm.ai_reviews WHERE run_id=%s AND error IS NULL", (run['id'],)).fetchone())
        # Wrong fields are invalid too (another company with the same messages).
        _, user, boss = self.make_company('Other invalid')
        self.call(self.admin, '/company/settings', 'PUT', {'matching_filter_defaults': {'buyer_period': 'all', 'listing_period': 'all'}}, owner=user)
        self.call(self.admin, '/ai/keys', 'POST', {'label': 'Other', 'api_key': SECRET}, owner=user, status=201)
        self.process(self.upload(user, messages=[(BUYER_HOUSE, '~ Rina'), (LISTING_HOUSE_A, '~ Andi')], agent='Caesar'))
        self.fake.chat = lambda payload: completion(json.dumps({'decision': 'maybe', 'confidence': 2, 'reasons': ['x']}))
        again = self.call(boss, '/ai/review-runs', 'POST', {'model': DEEPSEEK, 'directions': 'buyer'}, status=202)
        self.work()
        items = [i for g in self.call(boss, f"/ai/review-runs/{again['id']}/results")['groups'] for i in g['items']]
        self.assertTrue(items)
        self.assertTrue(all('"decision" must be' in item['error'] for item in items))
        self.assertTrue(all(not item['cached'] for item in items))

    def test_401_stops_the_run_with_a_clear_error(self):
        self.seed()
        self.add_key()
        self.fake.chat = lambda payload: (401, {'error': {'code': 401, 'message': 'No auth credentials found'}})
        run = self.start()
        self.work()
        failed = self.call(self.boss, f"/ai/review-runs/{run['id']}")
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('401', failed['error'])
        self.assertIn('API key', failed['error'])
        self.assertEqual(failed['done'], 0)
        self.assertGreater(failed['pending'], 0)
        self.assertLessEqual(len(self.fake.chats()), ai_review.MAX_CONCURRENCY)
        self.assertFalse(ai_review.process_next_review())  # nothing else is attempted

    def test_402_and_retries(self):
        self.seed()
        self.add_key()
        attempts = []

        def flaky(payload):
            attempts.append(1)
            return (503, {'error': {'message': 'overloaded'}}) if len(attempts) < 3 else completion(answer())
        self.fake.chat = flaky
        run = self.start(directions='buyer', max_pairs=1)
        self.work()
        self.assertEqual(len(attempts), 3)  # two 503s retried, then answered
        self.assertEqual(self.call(self.boss, f"/ai/review-runs/{run['id']}")['done'], 1)
        self.fake.chat = lambda payload: (402, {'error': {'code': 402, 'message': 'Insufficient credits'}})
        broke = self.start(directions='property', model='acme/plain-model')
        self.work()
        failed = self.call(self.boss, f"/ai/review-runs/{broke['id']}")
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('credits', failed['error'])
        # A model without response_format support is asked without it.
        self.assertNotIn('response_format', self.fake.chats()[-1]['payload'])

    def test_history_skips_reviewed_pairs_across_models_and_directions(self):
        self.seed()
        self.call(self.admin, '/ai/keys', 'POST', {'label': 'Test', 'api_key': SECRET}, owner=self.user, status=201)
        windows = dict(buyer_date_from='', buyer_date_to='', listing_date_from='', listing_date_to='')
        run = self.start(**windows)
        results = self.call(self.boss, f"/ai/review-runs/{run['id']}/results")
        items = {item['id']: item for group in results['groups'] for item in group['items']}
        from test_v4_features import BUYER_HOUSE, LISTING_HOUSE_A, LISTING_HOUSE_B
        for direction in ('buyer', 'property'):
            item = next(i for i in items.values() if i['direction'] == direction and i['buyer_text'] == BUYER_HOUSE)
            original = self.call(self.boss, f"/ai/pair-history/{item['id']}/messages")
            self.assertEqual(original['buyer'], BUYER_HOUSE)
            self.assertIn(original['listing'], (LISTING_HOUSE_A, LISTING_HOUSE_B))
            self.assertNotEqual(original['listing'], item['listing_text'])
            self.assertTrue(item['source_updated_at'] and item['target_updated_at'])
        for phase in ('pending', 'done'):
            for direction in ('buyer', 'property'):
                estimate = self.call(self.boss, '/ai/review-runs/estimate', 'POST',
                                     dict(windows, model=DEEPSEEK, directions=direction))
                self.assertEqual(estimate['pairs'], 0, (phase, direction))
            if phase == 'pending':
                self.work()
        self.assertEqual(self.call(self.boss, '/ai/review-runs/estimate', 'POST',
                                   dict(windows, model='acme/plain-model'))['pairs'], 0)
        history = self.call(self.boss, '/ai/pair-history')
        self.assertTrue(history['groups'])
        from urllib.parse import urlencode
        for group in history['groups']:
            pairs = self.call(self.boss, '/ai/pair-history?' + urlencode({'group': group['owner']}))['rows']
            self.assertTrue(pairs)
            self.assertEqual(len(pairs), len({(row['buyer'], row['listing']) for row in pairs}))
            self.assertTrue(all(row['run_id'] == run['id'] and row['id'] in items for row in pairs))
            example = pairs[0]
            filters = {'group': group['owner'], 'decision': example['decision'], 'level': example['engine_status']}
            filtered = self.call(self.boss, '/ai/pair-history?' + urlencode(filters))['rows']
            self.assertEqual([row['id'] for row in filtered], [
                row['id'] for row in pairs if row['decision'] == filters['decision'] and row['engine_status'] == filters['level']
            ])

    def test_ignore_memory_matching_reviews_and_exports_reviewed_pairs_again(self):
        self.seed()
        self.add_key()
        windows = dict(buyer_date_from='', buyer_date_to='', listing_date_from='', listing_date_to='')
        first = self.start(**windows)
        self.work()
        calls = len(self.fake.chats())
        # Default: every pair was reviewed already, so nothing is left and the error points at the checkbox.
        self.assertEqual(self.call(self.boss, '/ai/review-runs/estimate', 'POST', dict(windows, model=DEEPSEEK))['pairs'], 0)
        nothing = self.call(self.boss, '/ai/review-runs', 'POST', dict(windows, model=DEEPSEEK), status=400)
        self.assertIn('Ignore Memory Matching', json.dumps(nothing))
        # Ignore Memory Matching: the same pairs again; the same model and prompt reuse the earlier answers for free.
        again = self.call(self.boss, '/ai/review-runs/estimate', 'POST', dict(windows, model=DEEPSEEK, ignore_reviewed=True))
        self.assertEqual(again['pairs'], first['total'])
        self.assertEqual((again['to_call'], again['cached']), (0, again['unique_inputs']))
        second = self.start(ignore_reviewed=True, **windows)
        self.assertEqual(second['total'], first['total'])
        self.assertTrue(self.call(self.boss, f"/ai/review-runs/{second['id']}")['payload']['ignore_reviewed'])
        # While that run is live its pairs stay reserved, even for another "Ignore Memory Matching" run.
        self.assertEqual(self.call(self.boss, '/ai/review-runs/estimate', 'POST',
                                   dict(windows, model=DEEPSEEK, ignore_reviewed=True))['pairs'], 0)
        self.work()
        self.assertEqual(len(self.fake.chats()), calls)
        done = self.call(self.boss, f"/ai/review-runs/{second['id']}")
        self.assertEqual((done['status'], done['cached'], done['recommend']), ('completed', second['total'],
                         self.call(self.boss, f"/ai/review-runs/{first['id']}")['recommend']))
        # The new run exports the AI-approved pairs again.
        with ZipFile(io.BytesIO(self.call(self.boss, f"/ai/review-runs/{second['id']}/export"))) as bundle:
            self.assertEqual(len(bundle.namelist()), 2)
        # Another prompt is not covered by the earlier answers: the model reads the pairs again.
        fresh = self.call(self.boss, '/ai/review-runs/estimate', 'POST',
                          dict(windows, model=DEEPSEEK, ignore_reviewed=True, custom_prompt='Be strict about the area.'))
        self.assertEqual((fresh['pairs'], fresh['to_call']), (first['total'], fresh['unique_inputs']))

    def test_review_people_lists_the_watchlist_at_once(self):
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        self.call(self.admin, '/company/settings', 'PUT', {'listing_group_by': 'sender'}, owner=self.user)
        self.assertEqual(self.call(self.boss, '/ai/review-people'), {'group_by': 'sender', 'groups': None})
        self.call(self.admin, '/company/settings', 'PUT', {'listing_group_by': 'sales'}, owner=self.user)
        people = self.call(self.boss, '/ai/review-people')
        self.assertEqual(people['group_by'], 'sales')
        self.assertEqual([(g['key'], g['phone']) for g in people['groups']], [(SALES_A, SALES_A)])
        self.assertIn(SALES_A[-4:], people['groups'][0]['title'].replace(' ', '').replace('-', ''))
        # The keys are the ones the export plan groups by, so ticking them picks the same people.
        self.seed()
        plan = self.call(self.boss, '/export/all/plan', 'POST', {'direction': 'buyer', 'combined': True, 'statuses': 'hot,warm,custom',
                                                                  'buyer_date_from': '', 'listing_date_from': ''})
        self.assertTrue(plan['groups'])
        self.assertTrue({g['key'] for g in plan['groups']} <= {g['key'] for g in people['groups']}, plan['groups'])

    def test_cancel_stops_before_the_next_chunk(self):
        self.seed()
        self.add_key()
        run = self.start()
        cancelled = self.call(self.boss, f"/ai/review-runs/{run['id']}/cancel", 'POST')
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertFalse(ai_review.process_next_review())
        self.assertEqual(self.fake.chats(), [])
        self.call(self.staff, f"/ai/review-runs/{run['id']}/cancel", 'POST', status=403)

    def test_override_and_export_only_approved_pairs_per_person(self):
        self.seed()
        self.call(self.admin, '/ai/keys', 'POST', {'label': 'Test', 'api_key': SECRET}, owner=self.user, status=201)
        run = self.start(buyer_date_from='', buyer_date_to='', listing_date_from='', listing_date_to='')
        self.work()
        results = self.call(self.boss, f"/ai/review-runs/{run['id']}/results")
        items = [i for g in results['groups'] for i in g['items']]
        zipped = self.call(self.boss, f"/ai/review-runs/{run['id']}/export?output=grouped")
        with ZipFile(io.BytesIO(zipped)) as bundle:
            names = sorted(bundle.namelist())
            pdfs = {name: PdfReader(io.BytesIO(bundle.read(name))) for name in names}
        # Only Jev's recommendations: Andi's two listings (Listing -> Buyer) and Rina's buyer (Buyer -> Listing, two pairs).
        self.assertEqual(len(names), 2)
        self.assertTrue(any('_Andi_' in name for name in names) and any('_Rina_' in name for name in names), names)
        for name, reader in pdfs.items():
            self.assertEqual(len(reader.pages), 3)  # one cover + two pair pages
            text = '\n'.join(page.extract_text() for page in reader.pages)
            self.assertIn('Saran AI', text)
            self.assertNotIn('Jev', text)
            self.assertNotIn('DeepSeek', text)
            self.assertNotIn('90%', text)
            self.assertIn('Lokasi sama: Surabaya Barat', text)
            self.assertIn('Hal. 1 dari 3', text)
            self.assertIn('No. 2', text)
            self.assertNotIn('ruko', text.lower())
        # An admin override to "recommend" adds the pair to both people (it covers both directions of the pair);
        # going back to Jev's decision removes it again.
        ruko = next(i for i in items if i['decision'] == 'reject' and i['direction'] == 'property')
        other = next(i for i in items if i['decision'] == 'reject' and i['direction'] == 'buyer')
        changed = self.call(self.boss, f"/ai/reviews/{ruko['id']}/override", 'PUT', {'decision': 'recommend'})
        self.assertEqual((changed['effective_decision'], changed['override_by_name'], changed['also_updated']),
                         ('recommend', 'Admin V4', [other['id']]))
        self.call(self.staff, f"/ai/reviews/{ruko['id']}/override", 'PUT', {'decision': 'reject'}, status=403)
        single = self.call(self.boss, f"/ai/review-runs/{run['id']}/export?output=single")
        reader = PdfReader(io.BytesIO(single))
        text = '\n'.join(page.extract_text() for page in reader.pages)
        self.assertEqual(len(reader.pages), 3 + 3 + 2 + 2)  # Andi, Rina, then Budi and Dodi (cover + one pair each)
        self.assertIn('Disetujui manual oleh admin', text)
        self.assertEqual(self.call(self.boss, f"/ai/review-runs/{run['id']}")['overrides'], 2)
        badge = self.call(self.boss, '/ai/reviews/lookup', 'POST', {'pairs': [
            {'buyer_entity_id': ruko['buyer_entity_id'], 'listing_entity_id': ruko['listing_entity_id']}]})['reviews']
        self.assertEqual([(r['decision'], r['effective_decision']) for r in badge], [('reject', 'recommend')])
        reset = self.call(self.boss, f"/ai/reviews/{ruko['id']}/override", 'PUT', {'decision': None})
        self.assertEqual((reset['effective_decision'], reset['override_decision']), ('reject', None))
        with ZipFile(io.BytesIO(self.call(self.boss, f"/ai/review-runs/{run['id']}/export"))) as bundle:
            self.assertEqual(len(bundle.namelist()), 2)
        self.call(self.staff, f"/ai/review-runs/{run['id']}/export", status=403)

    def test_export_without_approved_pairs_is_404(self):
        self.seed()
        self.add_key()
        self.fake.chat = lambda payload: completion(answer('reject', 0.7, ['Tidak cocok']))
        run = self.start(directions='buyer')
        self.work()
        self.call(self.boss, f"/ai/review-runs/{run['id']}/export", status=404)


class AnswerTests(unittest.TestCase):
    def test_decision_answers_map_to_decision_and_reasons(self):
        noul = lambda value: {'type': 'noul', 'noul': value}
        mapped = ai_review.decision_from_answers({'recommend': noul(0.7), 'purpose_match': noul(0.1), 'area_match': noul(0.3),
                                                  'price_match': noul(0.31), 'unit_match': noul(0.69)})
        self.assertEqual((mapped['decision'], mapped['confidence']), ('recommend', 0.7))
        self.assertEqual(mapped['reasons'], ['Tujuan tidak cocok', 'Area tidak cocok', 'Harga tidak cocok', 'Jenis unit meragukan'])
        self.assertEqual(mapped['evidence'], {'buyer': [], 'listing': []})
        self.assertEqual(ai_review.decision_from_answers({'recommend': noul(0.3)})['decision'], 'reject')
        self.assertEqual(ai_review.decision_from_answers({'recommend': noul(0.5)})['decision'], 'unsure')
        with self.assertRaises(ValueError):
            ai_review.decision_from_answers({'purpose_match': noul(0.9)})
        self.assertTrue(ai_review.is_known_decision('~typesafe/jev-1.13'))
        self.assertFalse(ai_review.is_known_decision('typesafe/jev-router'))

    def test_answer_validation(self):
        parse = ai_review.parse_answer
        good = parse('```json\n' + answer() + '\n```', 'Cari rumah Surabaya Barat', 'Dijual rumah  Surabaya   Barat')
        self.assertEqual(good['evidence'], {'buyer': ['rumah', 'Surabaya Barat'], 'listing': ['rumah', 'Surabaya   Barat']})
        for bad in ('', '[]', '{"decision":"yes","confidence":0.5,"reasons":["a"]}', '{"decision":"reject","confidence":true,"reasons":["a"]}',
                    '{"decision":"reject","confidence":0.5,"reasons":[]}', '{"decision":"reject","confidence":0.5,"reasons":["a"],"evidence":[]}'):
            with self.assertRaises(ValueError):
                parse(bad, 'a', 'b')

    def test_pdf_highlights_come_from_jev_phrases(self):
        from report import jev_callout, jev_evidence
        source = {'raw_text': 'Cari rumah di Darmo budget 3 M', 'id': 1}
        target = {'raw_text': 'Dijual rumah Darmo harga 2,8 M', 'id': 2,
                  'jev': {'model': 'Jev Latest', 'confidence': 0.876, 'reasons': ['Lokasi sama'], 'issues': [],
                          'evidence': {'buyer': ['Darmo', 'budget 3 M'], 'listing': ['harga 2,8 M']}}}
        title, items = jev_callout(target)
        self.assertEqual(title, 'Saran AI')
        self.assertEqual(items, [('positive', 'Lokasi sama')])
        buyer_marks, listing_marks = jev_evidence(source, target, 'buyer')
        self.assertEqual([source['raw_text'][a:b] for a, b in buyer_marks], ['Darmo', 'budget 3 M'])
        self.assertEqual([target['raw_text'][a:b] for a, b in listing_marks], ['harga 2,8 M'])


if __name__ == '__main__':
    unittest.main()
