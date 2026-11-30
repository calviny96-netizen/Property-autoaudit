"""External AI Review JSON round trips against the existing Property review history."""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import uuid
from unittest.mock import patch

import test_property_mcp_auth as mcp_tests
from test_v4_features import V4Case


BATCH_PATH = '/ai/external-batches'


class ExternalAiReviewTests(V4Case):
    def test_ranked_json_download_and_idempotent_review_import(self):
        self.seed()
        original_matches = self.call(self.boss, '/matches?limit=200')
        batch = self.call(self.boss, BATCH_PATH, 'POST', {'limit': 2}, status=201)
        candidates = batch['candidates']
        self.assertEqual(len(candidates), 2)
        candidate_scores = [item['engine_score'] for item in candidates]
        self.assertEqual(candidate_scores, sorted(candidate_scores, reverse=True))
        self.assertTrue(all(item['buyer_text'] and item['listing_text'] for item in candidates))

        path = f"{BATCH_PATH}/{batch['batch_id']}"
        self.assertEqual(self.call(self.boss, path), batch)
        with self.boss.open(self.base + path + '/download', timeout=15) as response:
            self.assertIn('attachment', response.headers['Content-Disposition'])
            self.assertTrue(response.headers['Content-Type'].startswith('application/json'))
            self.assertEqual(json.load(response), batch)

        results = [
            {'pair_id': item['pair_id'], 'decision': decision, 'confidence': confidence, 'reasons': [reason]}
            for item, (decision, confidence, reason) in zip(candidates, (
                ('recommend', 0.93, 'Price within buyer budget'),
                ('reject', 0.64, 'Manual follow-up required'),
            ))
        ]
        credits = self.call(self.boss, '/ai/credits')['used']
        def submit(items):
            return self.call(self.boss, path + '/results', 'POST', {'results': items})

        with ThreadPoolExecutor(max_workers=2) as calls:
            first, second = calls.map(submit, (results, list(reversed(results))))
        imported, replayed = sorted((first, second), key=lambda result: result['already_imported'])
        self.assertEqual(imported['saved'], len(results))
        self.assertFalse(imported['already_imported'])
        self.assertEqual(replayed['run_id'], imported['run_id'])
        self.assertTrue(replayed['already_imported'])

        actual = [dict(result) for result in results]
        actual[0]['decision'] = 'unsure'
        self.call(self.boss, path + '/results', 'POST', {'results': actual}, status=409)
        summary = self.call(self.boss, f"/ai/review-runs/{imported['run_id']}")
        self.assertEqual(summary['status'], 'completed')
        self.assertEqual(summary['model'], 'external')
        history = self.call(self.boss, f"/ai/review-runs/{imported['run_id']}/results")
        saved = {
            (row['buyer_entity_id'], row['listing_entity_id']): row
            for group in history['groups'] for row in group['items']
        }
        self.assertEqual(len(saved), len(results))
        for candidate, intended in zip(candidates, results):
            row = saved[(candidate['buyer_entity_id'], candidate['listing_entity_id'])]
            self.assertEqual(row['decision'], intended['decision'])
            self.assertAlmostEqual(row['confidence'], intended['confidence'])
            self.assertEqual(row['reasons'], intended['reasons'])
            self.assertEqual(row['engine_score'], candidate['engine_score'])
        self.assertEqual(self.call(self.boss, '/matches?limit=200'), original_matches)
        self.assertEqual(self.call(self.boss, '/ai/credits')['used'], credits)

    def test_permissions_and_invalid_imports_leave_batch_unchanged(self):
        self.call(self.staff, BATCH_PATH, 'POST', {'limit': 200}, status=403)
        self.call(self.boss, BATCH_PATH, 'POST', {'limit': 201}, status=422)
        self.seed()
        batch = self.call(self.boss, BATCH_PATH, 'POST', {'limit': 2}, status=201)
        path = f"{BATCH_PATH}/{batch['batch_id']}"
        _, _, other = self.make_company('Other AI Review')
        self.call(self.staff, path, status=403)
        self.call(other, path, status=404)
        self.call(other, path + '/download', status=404)
        first, second = batch['candidates']
        analysis = {'decision': 'unsure', 'confidence': 0.5, 'reasons': ['Needs verification']}
        valid = [{**analysis, 'pair_id': candidate['pair_id']} for candidate in (first, second)]
        self.call(other, path + '/results', 'POST', {'results': valid}, status=404)
        for results in (valid[:1], [valid[0], valid[0]], [valid[0], {**analysis, 'pair_id': str(uuid.uuid4())}]):
            with self.subTest(results=results):
                self.call(self.boss, path + '/results', 'POST', {'results': results}, status=400)
        self.call(self.boss, path + '/results', 'POST', {
            'results': [{**valid[0], 'confidence': 1.1}, valid[1]],
        }, status=422)
        self.assertEqual(self.call(self.boss, '/ai/review-runs')['runs'], [])
        self.assertEqual(self.call(self.boss, path), batch)
        imported = self.call(self.boss, path + '/results', 'POST', {'results': valid})
        self.assertEqual(imported['saved'], len(valid))

    def test_authenticated_mcp_creates_downloads_and_imports_a_batch(self):
        self.seed()
        mcp = mcp_tests.PropertyMcpAuthTests()
        mcp.base = self.base
        config = {
            'XM_MCP_PUBLIC_URL': mcp_tests.RESOURCE,
            'XM_MCP_CLIENTS': json.dumps({mcp_tests.CLIENT_ID: [mcp_tests.REDIRECT]}),
            'XM_MCP_ARTIFACT_DIR': self.temp.name,
        }
        with patch.dict(os.environ, config):
            token = mcp.exchange(mcp.authorize_code(self.boss))['access_token']
            mcp.rpc(token, 'initialize', protocolVersion='2025-11-25')
            listed = mcp.tools(token)
            create = 'property_post_ai_external_batches'
            download = 'property_get_ai_external_batches_batch_id_download'
            submit = 'property_post_ai_external_batches_batch_id_results'
            self.assertTrue({create, download, submit, 'property_read_file'} <= listed)
            batch = mcp.tool(token, create, {'body': {'limit': 1}}, status=201)
            selector = {'path': {'batch_id': batch['batch_id']}}
            artifact = mcp.tool(token, download, selector)
            chunk = mcp.tool(token, 'property_read_file', {'file_id': artifact['file_id']})
            self.assertIsNone(chunk['next_offset'])
            self.assertEqual(json.loads(base64.b64decode(chunk['data_base64'])), batch)
            imported = mcp.tool(token, submit, {**selector, 'body': {'results': [{
                'pair_id': batch['candidates'][0]['pair_id'], 'decision': 'recommend',
                'confidence': 0.9, 'reasons': ['Matches buyer requirements'],
            }]}})
        summary = self.call(self.boss, f"/ai/review-runs/{imported['run_id']}")
        self.assertEqual((summary['status'], summary['done']), ('completed', 1))
