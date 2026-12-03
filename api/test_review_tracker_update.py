"""Credits, stock drill-down, tracker isolation and timestamp regressions.

Pure tests run without PostgreSQL. HTTP tests require XM_TEST_DATABASE_URL,
pointing at an isolated database, as with the rest of the integration suite.
"""
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from pypdf import PdfReader
from access import allowed, permissions
import ai_review
from ai_review import ReviewScope
from report import build_report, last_updated_at
from matching_tracker import event_filter, rate
from periods import shift_month
from db import connect
from tenant import workspace_scope
from test_v4_features import V4Case, SALES_A, SALES_B, LISTING_HOUSE_B, BUYER_HOUSE
from review_context import PREFERENCE_FIELDS, Knowledge
from test_jev_review import JevCase, SECRET, DEEPSEEK


class ReviewPolicyTests(unittest.TestCase):
    def test_defaults_and_upload_visibility(self):
        self.assertEqual(ReviewScope().model, 'z-ai/glm-5.3-flash')
        self.assertEqual(ReviewScope().max_pairs, 100)
        for role in ('user', 'company_admin', 'admin'):
            self.assertEqual(permissions(role, features=['upload'])['upload_data'], role == 'admin')
        self.assertFalse(allowed({'role': 'user', 'features': ['stock']}, 'GET', '/matching-tracker'))
        self.assertTrue(allowed({'role': 'user', 'features': ['match']}, 'GET', '/matching-tracker/history'))
        self.assertTrue(allowed({'role': 'user', 'features': ['stock']}, 'GET', '/stock/listings'))

    def test_exhausted_credit_blocks_before_planning(self):
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = {'used': 100, 'month': ai_review.credit_month()}
        with patch('ai_review.connect') as factory, patch('ai_review.current_user', return_value={'role': 'company_admin'}), patch('ai_review.plan_run') as plan:
            factory.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as failure:
                ai_review.create_run(ReviewScope(), None)
            self.assertEqual(failure.exception.status_code, 409)
            plan.assert_not_called()
            conn.commit.assert_not_called()

    def test_same_request_returns_existing_run_even_when_balance_is_empty(self):
        conn = MagicMock()
        existing = uuid.uuid4()
        conn.execute.return_value.fetchone.return_value = {'id': existing}
        with patch('ai_review.connect') as factory, patch('ai_review.run_summary', return_value={'id': existing}) as summary, patch('ai_review.plan_run') as plan:
            factory.return_value.__enter__.return_value = conn
            result = ai_review.create_run(ReviewScope(request_id=uuid.uuid4()), None)
            self.assertEqual(result['id'], existing)
            summary.assert_called_once_with(conn, existing)
            plan.assert_not_called()
            conn.commit.assert_not_called()

    def test_period_boundaries_are_wib_and_empty_rate_is_zero(self):
        _, values = event_filter('2026-11-17', '2026-11-17')
        self.assertEqual(values[0].astimezone(timezone.utc).isoformat(), '2026-11-16T17:00:00+00:00')
        self.assertEqual(values[1].astimezone(timezone.utc).isoformat(), '2026-11-17T17:00:00+00:00')
        self.assertEqual(rate(1, 3), 33.3)
        self.assertEqual(rate(0, 0), 0)
        with self.assertRaises(HTTPException):
            event_filter('2026-11-18', '2026-11-17')

    def test_pdf_timestamps_are_under_both_ids_and_do_not_replace_message(self):
        buyer = {'public_id': 'B-AA000', 'raw_text': 'BUYER COMPLETE TEXT', 'sent_at': '2026-11-16T08:00:00', 'last_seen_at': '2026-11-17T18:34:00'}
        listing = {'public_id': 'L-AA000', 'raw_text': 'LISTING COMPLETE TEXT', 'sent_at': '2026-11-17T11:34:00Z'}
        self.assertEqual(last_updated_at(buyer), '17 Nov 2026 - 18:34 WIB')
        self.assertEqual(last_updated_at(listing), '17 Nov 2026 - 18:34 WIB')
        self.assertIsNone(last_updated_at({'sent_at': 'broken'}))
        page = PdfReader(BytesIO(build_report([(buyer, listing)], 'buyer'))).pages[0]
        text = page.extract_text()
        self.assertEqual(text.count('Last updated at : 17 Nov 2026 - 18:34 WIB'), 2)
        for value in ['B-AA000', 'L-AA000', buyer['raw_text'], listing['raw_text']]:
            self.assertIn(value, text)
        positions = []
        page.extract_text(visitor_text=lambda text, cm, tm, font, size: positions.append((text, tm[5])))
        id_y = next(y for text, y in positions if 'B-AA000' in text)
        stamp_y = next(y for text, y in positions if 'Last updated at' in text)
        self.assertLess(stamp_y, id_y)


class StockTrackerHTTPTests(V4Case):
    def test_stock_is_independent_of_matching_keyword_and_cache(self):
        self.seed()
        self.run_import([(LISTING_HOUSE_B, '~ Repost')], agent='Second')
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        self.call(self.boss, '/search-default', 'PUT', {'terms': ['no-such-company-keyword'], 'locked': True})
        with workspace_scope(self.company['company_id']), connect() as conn:
            conn.execute("DELETE FROM xm.document_groups WHERE company_id=current_setting('xm.workspace_id')")
            conn.execute("UPDATE xm.users SET features='[\"stock\"]'::jsonb WHERE id=%s", (self.member['id'],))
            conn.commit()
        overview = self.call(self.staff, '/stock/overview')
        listings = self.call(self.staff, '/stock/listings?phone=' + SALES_A)
        self.assertEqual(listings['total'], overview['tracked'][0]['counts']['total'])
        self.assertEqual(len(listings['rows']), 1)
        _, _, other = self.make_company('Other tracker')
        self.call(other, '/stock/listings?phone=' + SALES_A, status=404)

    def test_tracker_unique_counts_retired_history_and_buyer_direction(self):
        self.run_import([(BUYER_HOUSE + '\nContact: Sari ' + SALES_A, '~ Buyer'), (LISTING_HOUSE_B, '~ Listing')])
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        for direction in ('property', 'buyer'):
            overview = self.call(self.staff, '/matching-tracker?direction=' + direction)
            self.assertEqual(overview['totals']['total'], 1)
            self.assertEqual(overview['totals']['matched'], 1)
            self.assertEqual(overview['totals']['matching_rate'], 100)
            entity = self.call(self.staff, '/matching-tracker/entities?direction=' + direction)['rows'][0]
            path = '/matching-tracker/history?direction=' + direction + '&entity_id=' + entity['entity_id']
            before = self.call(self.staff, path)
            self.assertEqual(len(before['rows']), 1)
            with workspace_scope(self.company['company_id']), connect() as conn:
                conn.execute("UPDATE xm.match_events SET active=false WHERE company_id=current_setting('xm.workspace_id')")
                conn.commit()
            after = self.call(self.staff, path)
            self.assertEqual(after['rows'][0]['id'], before['rows'][0]['id'])
            self.assertFalse(after['rows'][0]['active'])
            _, _, other = self.make_company('Foreign history')
            self.call(other, path, status=404)
        empty = self.call(self.staff, '/matching-tracker?date_from=2020-01-01&date_to=2020-01-02')
        self.assertEqual(empty['totals']['matched'], 0)
        self.assertEqual(empty['totals']['total'], 1)


class SalesPreferenceHTTPTests(V4Case):
    def test_ai_review_tolerances_per_watchlist_number(self):
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A, SALES_B]})
        overview = self.call(self.boss, '/stock/overview')
        self.assertEqual(overview['company_tolerances'], {'price_up_pct': 15.0, 'land_down_pct': 15.0, 'land_up_pct': 15.0,
                                                          'building_down_pct': 15.0, 'building_up_pct': 15.0})
        self.assertEqual(overview['tracked'][0]['preferences'], {**dict.fromkeys(PREFERENCE_FIELDS), 'strict_location': False,
                                                                 'strict_size': False, 'review_instructions': None})  # nothing set = the company setting
        saved = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': '0' + SALES_A[2:], 'preferences': {'price_up_pct': 20, 'land_down_pct': 7.5}})
        prefs = {item['phone']: item['preferences'] for item in saved['tracked']}
        self.assertEqual((prefs[SALES_A]['price_up_pct'], prefs[SALES_A]['land_down_pct'], prefs[SALES_A]['building_up_pct']), (20.0, 7.5, None))
        self.assertEqual({prefs[SALES_B][field] for field in PREFERENCE_FIELDS}, {None})
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {'price_up_pct': 150}}, status=422)
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': '6289999999999', 'preferences': {}}, status=404)
        self.call(self.staff, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {}}, status=403)  # company admins only
        _, _, other = self.make_company('Other preferences')
        self.call(other, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {'price_up_pct': 30}}, status=404)
        # Replacing the list, renaming or correcting the number keeps the preferences.
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        renamed = self.call(self.boss, '/stock/tracked/item', 'PATCH', {'original_phone': SALES_A, 'phone': SALES_B, 'label': 'Albert'})
        self.assertEqual(renamed['tracked'][0]['preferences']['price_up_pct'], 20.0)
        with workspace_scope(self.company['company_id']), connect() as conn:
            self.assertEqual(Knowledge(conn).preferences, {SALES_B: {'price_up_pct': 20.0, 'land_down_pct': 7.5}})
        # Strict mode (review-v6): two switches and instructions, saved with the tolerances and read by Knowledge.
        strict = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_B, 'preferences': {
            'price_up_pct': 20, 'strict_location': True, 'strict_size': True, 'review_instructions': '  Hanya Sidoarjo, LT persis  '}})
        self.assertEqual({key: strict['tracked'][0]['preferences'][key] for key in ('price_up_pct', 'land_down_pct', 'strict_location', 'strict_size', 'review_instructions')},
                         {'price_up_pct': 20.0, 'land_down_pct': None, 'strict_location': True, 'strict_size': True, 'review_instructions': 'Hanya Sidoarjo, LT persis'})
        with workspace_scope(self.company['company_id']), connect() as conn:
            self.assertEqual(Knowledge(conn).preferences, {SALES_B: {'price_up_pct': 20.0, 'strict_location': True, 'strict_size': True,
                                                                     'review_instructions': 'Hanya Sidoarjo, LT persis'}})
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_B, 'preferences': {'review_instructions': 'x' * 4001}}, status=422)
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_B, 'preferences': {'review_instructions': 'x' * 4000}})
        blank = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_B, 'preferences': {
            'strict_location': False, 'strict_size': True, 'review_instructions': '   '}})
        self.assertEqual((blank['tracked'][0]['preferences']['strict_location'], blank['tracked'][0]['preferences']['review_instructions']), (False, None))
        with workspace_scope(self.company['company_id']), connect() as conn:
            self.assertEqual(Knowledge(conn).preferences, {SALES_B: {'strict_size': True}})
        cleared = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_B, 'preferences': {}})
        self.assertEqual(cleared['tracked'][0]['preferences'], {**dict.fromkeys(PREFERENCE_FIELDS), 'strict_location': False,
                                                                'strict_size': False, 'review_instructions': None})
        with workspace_scope(self.company['company_id']), connect() as conn:
            self.assertEqual(Knowledge(conn).preferences, {})

    def test_a_client_that_sends_only_tolerances_keeps_the_strict_mode(self):
        # An old browser tab or an API client that knows no strict fields must not switch them off.
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {
            'strict_location': True, 'strict_size': True, 'review_instructions': 'Hanya Sidoarjo', 'land_up_pct': 5}})
        saved = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {'land_up_pct': 7}})
        prefs = saved['tracked'][0]['preferences']
        self.assertEqual((prefs['land_up_pct'], prefs['strict_location'], prefs['strict_size'], prefs['review_instructions']),
                         (7.0, True, True, 'Hanya Sidoarjo'))
        # An empty body resets everything, as before.
        reset = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {}})['tracked'][0]['preferences']
        self.assertEqual((reset['strict_location'], reset['strict_size'], reset['review_instructions'], reset['land_up_pct']), (False, False, None, None))
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {
            'strict_location': True, 'strict_size': True, 'review_instructions': 'Hanya Sidoarjo'}})
        # Sending them (also false / null) still changes them.
        off = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {
            'strict_location': False, 'review_instructions': None}})['tracked'][0]['preferences']
        self.assertEqual((off['strict_location'], off['strict_size'], off['review_instructions']), (False, True, None))

    def test_instructions_limit_counts_the_text_without_surrounding_blanks(self):
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [SALES_A]})
        text = 'x' * 3990
        saved = self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {'review_instructions': text + ' ' * 30}})
        self.assertEqual(saved['tracked'][0]['preferences']['review_instructions'], text)
        self.call(self.boss, '/stock/tracked/preferences', 'PUT', {'phone': SALES_A, 'preferences': {'review_instructions': 'x' * 4001}}, status=422)


class CreditHTTPTests(JevCase):
    def add_key(self):
        return self.call(self.admin, '/ai/keys', 'POST', {'label': 'Credit test', 'api_key': SECRET}, owner=self.user, status=201)

    def test_retry_and_parallel_requests_share_last_credit(self):
        self.seed(); self.add_key()
        payload = {'model': DEEPSEEK, 'request_id': str(uuid.uuid4())}
        first = self.call(self.boss, '/ai/review-runs', 'POST', payload, status=202)
        again = self.call(self.boss, '/ai/review-runs', 'POST', payload, status=202)
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(self.call(self.boss, '/ai/credits')['used'], 1)
        # Pairs of a live run are reserved; cancelling frees them for the next starts (the credit stays used).
        self.call(self.boss, f"/ai/review-runs/{first['id']}/cancel", 'POST')
        with workspace_scope(self.company['company_id']), connect() as conn:
            conn.execute("UPDATE xm.app_preferences SET ai_review_credits_used=99 WHERE company_id=current_setting('xm.workspace_id')")
            conn.commit()
        # Separate client cookie jars exercise two simultaneous requests for the same company.
        clients = [self.client(self.user['email'], 'isolation-user-pass') for _ in range(2)]
        def start(client):
            import json, urllib.request, urllib.error
            request = urllib.request.Request(self.base + '/ai/review-runs', data=json.dumps({'model': DEEPSEEK, 'request_id': str(uuid.uuid4())}).encode(), headers={'Content-Type': 'application/json'}, method='POST')
            try:
                with client.open(request, timeout=30) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(start, clients)), [202, 409])
        self.assertEqual(self.call(self.boss, '/ai/credits')['remaining'], 0)
        for run in self.call(self.boss, '/ai/review-runs')['runs']:
            if run['status'] == 'queued':
                self.call(self.boss, f"/ai/review-runs/{run['id']}/cancel", 'POST')
        self.call(self.admin, '/ai/review-runs', 'POST', {'model': DEEPSEEK}, owner=self.user, status=202)
        self.assertEqual(self.call(self.boss, '/ai/credits')['used'], 100)

    def test_monthly_refill_without_carry_over_and_user_pair_limit(self):
        self.seed(); self.add_key()
        month = ai_review.credit_month()
        self.assertEqual(ai_review.credit_month(datetime(2026, 12, 31, 17, 30, tzinfo=timezone.utc)).isoformat(), '2027-01-01')  # WIB
        with workspace_scope(self.company['company_id']), connect() as conn:  # last month's 100 credits were all used
            conn.execute("UPDATE xm.app_preferences SET ai_review_credits_used=100, ai_review_credits_month=%s WHERE company_id=current_setting('xm.workspace_id')",
                         (shift_month(month, -1),))
            conn.commit()
        credits = self.call(self.boss, '/ai/credits')
        self.assertEqual((credits['total'], credits['used'], credits['remaining'], credits['max_pairs']), (100, 0, 100, 100))
        self.assertEqual(credits['resets_at'][:10], shift_month(month, 1).isoformat())
        run = self.call(self.boss, '/ai/review-runs', 'POST', {'model': DEEPSEEK, 'max_pairs': 2000}, status=202)
        self.assertEqual(run['payload']['max_pairs'], 100)  # company accounts cannot raise "Most pairs"
        self.assertEqual(self.call(self.boss, '/ai/credits')['remaining'], 99)
        with workspace_scope(self.company['company_id']), connect() as conn:
            row = conn.execute("SELECT ai_review_credits_used AS used, ai_review_credits_month AS month, ai_review_model AS model FROM xm.app_preferences WHERE company_id=current_setting('xm.workspace_id')").fetchone()
        self.assertEqual((row['used'], row['month']), (1, month))
        self.assertNotEqual(row['model'], DEEPSEEK)  # only the super admin's runs change the company's model
        self.call(self.boss, f"/ai/review-runs/{run['id']}/cancel", 'POST')  # frees its pairs for the next start
        admin =self.call(self.admin, '/ai/review-runs', 'POST', {'model': DEEPSEEK, 'max_pairs': 2000}, owner=self.user, status=202)
        self.assertEqual(admin['payload']['max_pairs'], 2000)
        self.assertEqual(self.call(self.boss, '/ai/credits')['used'], 1)
