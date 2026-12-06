"""XM_MATCHING_FAST: the fast path must store exactly what the legacy run stores, with the same side effects."""
import http.server
import os
import json
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

import matcher
import qdrant
from embedding import cosine, embed
from harness import ServerTestCase
from tenant import workspace_id, workspace_scope

PLACES = ['Surabaya Barat', 'Citraland', 'Pakuwon Indah', 'Manyar', 'Rungkut']
KINDS = [('rumah', 'sale'), ('ruko', 'sale'), ('rumah', 'rent'), ('apartemen', 'sale')]


def messages():
    """Buyers and listings across places, kinds and purposes; every third has the company keyword, some are copies."""
    out, phone = [], 81234560000
    for number in range(60):
        place, (kind, purpose) = PLACES[number % len(PLACES)], KINDS[number % len(KINDS)]
        owned = ' KONIG' if number % 2 == 0 else ''
        phone += 1
        tail = f'\nContact: Sales{owned} 0{phone}'
        if purpose == 'rent':
            buyer = f'Cari sewa {kind} {place} LT {100 + number * 7 % 13 * 5} Budget {40 + number} juta per tahun{tail}'
            listing = f'Disewakan {kind} {place} LT {100 + number * 7 % 13 * 5} Harga {45 + number} juta/tahun{tail}'
        else:
            buyer = f'Buyer request {kind} {place} LT {100 + number * 7 % 13 * 5} Budget {2 + number % 7} M{tail}'
            listing = f'Dijual {kind} {place} LT {100 + number * 7 % 13 * 5} Harga {1.5 + number % 6 / 2:g} M{tail}'.replace('.', ',')
        out += [(buyer, '~ A'), (listing, '~ B'), (listing, '~ C')]
        if number % 4 == 0:   # the same content with another signature: one group, a second copy
            out.append((listing.rsplit('\nContact', 1)[0] + f'\nHub: Lain KONIG 08999{number:06}', '~ D'))
        if number % 6 == 1:
            out.append((buyer.rsplit('\nContact', 1)[0] + f'\nHub: Lain 08777{number:06}', '~ E'))
    for number in range(12):   # several categories on both sides, and buyers who name none
        place, tail = PLACES[number % len(PLACES)], f'\nContact: Multi{" KONIG" if number % 2 else ""} 0856000{number:05}'
        out += [(f'Buyer request rumah atau ruko {place} LT {100 + number * 10} Budget {2 + number % 4} M{tail}', '~ A'),
                (f'Cari rumah / ruko / gudang {place} budget {3 + number % 4} M{tail}', '~ A'),
                (f'Buyer request {place} budget {2 + number % 3} M{tail}', '~ A'),
                (f'Dijual rumah atau ruko {place} LT {100 + number * 10} Harga {2 + number % 4} M{tail}', '~ B'),
                (f'Dijual gudang {place} LT {300 + number * 10} Harga {3 + number % 4} M{tail}', '~ B')]
    out.append(('Mohon dicarikan, ada yang punya?', '~ F'))
    return [(text, author, f'2026-10-{1 + n % 28:02}T{10 + n // 28:02}:{n % 60:02}:00') for n, (text, author) in enumerate(out)]


class Recorder:
    """A progress stand-in that records every call."""
    def __init__(self):
        self.calls = []

    def plan(self, **kwargs):
        self.calls.append(('plan', tuple(sorted(kwargs.items()))))

    def report(self, *args, **kwargs):
        self.calls.append(('report', args, tuple(sorted(kwargs.items()))))


class StubQdrant:
    """Exact top-50 cosine over the active listing documents, with Qdrant's filters; optionally failing."""
    def __init__(self, conn_rows, fail=None):
        self.docs = [(str(row['id']), embed(row['normalized_text']), set(row['categories'] or []), row['transaction_type'])
                     for row in conn_rows]
        self.fail, self.calls, self.lock, self.workspaces = fail, {}, threading.Lock(), set()

    def __call__(self, vector, document_type=None, category=None, limit=10, transaction_types=None):
        key = tuple(vector[:6])
        with self.lock:
            self.calls[key] = self.calls.get(key, 0) + 1
            number = self.calls[key]
            self.workspaces.add(workspace_id())
        if self.fail and self.fail(key, number, category):
            raise RuntimeError('qdrant down')
        # a listing in two category searches scores differently in each, so the order of the searches shows
        bonus = 0.02 * (sum(map(ord, category or '')) % 4)
        hits = [(cosine(vector, other) + bonus, doc_id) for doc_id, other, categories, kind in self.docs
                if (not category or category in categories) and (not transaction_types or kind in transaction_types)]
        hits.sort(key=lambda item: (-item[0], item[1]))
        return [{'payload': {'postgres_id': doc_id}, 'score': score} for score, doc_id in hits[:min(limit, 50)]]


def fail_third(key, number, category):
    return int(abs(key[0]) * 1e7) % 3 == 0


def fail_one_category(key, number, category):
    # a pure function of the request and category, so threads cannot change which calls fail: a buyer with two
    # categories loses all hits or only the later ones, depending on which of them comes first
    return category in ('house', 'warehouse') and int(abs(key[1]) * 1e7) % 2 == 0


class FastMatchingCase(ServerTestCase):
    MODE = 'company'

    def setUp(self):
        super().setUp()
        self.company, self.user, self.boss = self.make_company('Fast')
        self.company_id = self.company['company_id']
        self.call(self.boss, '/search-default', 'PUT', {'terms': ['konig'], 'locked': True})
        self.job = self.upload(self.user, messages=messages(), matching_mode='company')
        self.process(self.job)

    # -- helpers ----------------------------------------------------------------------------------------------
    def query(self, sql, *params):
        from db import connect
        with connect() as conn:
            return conn.execute(sql, params).fetchall()

    def stub(self, fail=None):
        rows = self.query("SELECT id, normalized_text, categories, transaction_type FROM xm.documents "
                          "WHERE company_id=%s AND document_type='property_listing' AND active", self.company_id)
        return StubQdrant(rows, fail)

    def reset_effects(self):
        from db import connect
        with connect() as conn:
            for table in ('match_events', 'stock_log', 'audit_events', 'matches'):
                conn.execute(f'DELETE FROM xm.{table} WHERE company_id=%s', (self.company_id,))
            conn.commit()

    def snapshot(self):
        rows = self.query('''SELECT buyer_request_id, property_listing_id, score, location_score, land_score, building_score,
            price_score, semantic_score, explanation, status FROM xm.matches WHERE company_id=%s
            ORDER BY buyer_request_id, property_listing_id''', self.company_id)
        return {
            'matches': [tuple(row.values()) for row in rows],
            # match_id breaks ties at random in the cache build, so it is not compared
            'group_matches': [tuple(row.values()) for row in self.query(
                'SELECT buyer_group_id, property_group_id, score, status FROM xm.group_matches WHERE company_id=%s '
                'ORDER BY 1, 2', self.company_id)],
            'events': [tuple(row.values()) for row in self.query(
                'SELECT buyer_entity, listing_entity, first_score, last_score, temperature, last_status, source, agent_name, active '
                'FROM xm.match_events WHERE company_id=%s ORDER BY 1, 2', self.company_id)],
            'stock': [tuple(row.values()) for row in self.query(
                'SELECT phone, event_type, agent_name, total, ready, on_hold, sold, deleted, delta_total, delta_ready '
                'FROM xm.stock_log WHERE company_id=%s ORDER BY phone, id', self.company_id)],
            'audit': sorted(json.dumps([row['event_type'], row['details']], sort_keys=True) for row in self.query(
                "SELECT event_type, details FROM xm.audit_events WHERE company_id=%s AND event_type IN ('matching_completed', 'match_log')",
                self.company_id)),
            'mode': self.query('SELECT matching_mode FROM xm.app_preferences WHERE company_id=%s', self.company_id)[0]['matching_mode'],
        }

    def run_matching(self, fast, qdrant_stub, **kwargs):
        self.reset_effects()
        progress = Recorder()
        env = {'XM_MATCHING_FAST': '1' if fast else ''}
        with patch.dict('os.environ', env), patch('matcher.qdrant_query', qdrant_stub):
            inserted = matcher.recompute_matches(self.company_id, progress=progress, **kwargs)
        return inserted, self.snapshot(), progress.calls

    def assertSame(self, qdrant_stub_factory, **kwargs):
        legacy = self.run_matching(False, qdrant_stub_factory(), **kwargs)
        fast = self.run_matching(True, qdrant_stub_factory(), **kwargs)
        self.assertGreater(legacy[0], 10)
        self.assertEqual(legacy[0], fast[0])
        for key in legacy[1]:
            self.assertEqual(legacy[1][key], fast[1][key], key)
        self.assertEqual(legacy[2], fast[2])
        return legacy, fast


class EquivalenceTests(FastMatchingCase):
    def test_same_rows_and_side_effects_with_semantic_hits(self):
        legacy, _ = self.assertSame(self.stub, matching_mode='company')
        # The fixture exercises the semantic score, copies and both monitored kinds of buyers.
        self.assertTrue(any(row[7] != 50 for row in legacy[1]['matches']))
        self.assertEqual(legacy[1]['mode'], 'company')
        self.assertTrue(legacy[1]['events'])

    def test_same_without_hits_and_with_a_limit_per_buyer(self):
        self.assertSame(lambda: lambda *a, **kw: [])
        self.assertSame(self.stub, limit_per_request=2)

    def test_same_when_qdrant_fails_for_some_buyers_or_after_the_first_category(self):
        self.assertSame(lambda: self.stub(fail_third))
        self.assertSame(lambda: self.stub(fail_one_category))
        self.assertSame(lambda: self.stub(lambda *a: True))

    def test_same_for_an_import_run_in_sales_mode_with_a_stock_snapshot(self):
        from db import connect
        with connect() as conn:
            conn.execute("INSERT INTO xm.tracked_sales(company_id, phone) SELECT %s, p FROM unnest(%s::text[]) p ON CONFLICT DO NOTHING",
                         (self.company_id, ['62' + str(81234560001 + n) for n in range(0, 60, 3)]))
            conn.commit()
        import_id = self.query('SELECT id FROM xm.imports WHERE company_id=%s', self.company_id)[0]['id']
        legacy, _ = self.assertSame(self.stub, source='import', import_id=import_id, agent_name='Agent', matching_mode='sales')
        self.assertEqual(legacy[1]['mode'], 'sales')
        self.assertTrue(legacy[1]['stock'])

    def test_threads_run_in_the_company_workspace_and_one_thread_gives_the_same(self):
        stub = self.stub()
        with patch.dict('os.environ', {'XM_MATCHING_QDRANT_THREADS': '1'}):
            one = self.run_matching(True, stub)
        stub = self.stub()
        with patch.dict('os.environ', {'XM_MATCHING_QDRANT_THREADS': '6'}):
            six = self.run_matching(True, stub)
        self.assertEqual(stub.workspaces, {self.company_id})
        self.assertEqual(one[:1] + one[2:], six[:1] + six[2:])
        self.assertEqual(one[1]['matches'], six[1]['matches'])

    def test_flag_off_runs_the_legacy_body(self):
        with patch.object(matcher, '_recompute_matches_legacy', return_value=7) as legacy, \
                patch.object(matcher, '_recompute_matches_fast', return_value=9) as fast:
            with patch.dict('os.environ', {'XM_MATCHING_FAST': '', 'XM_INCREMENTAL_MATCHING': 'off'}):
                self.assertEqual(matcher.recompute_matches(self.company_id), 7)
            with patch.dict('os.environ', {'XM_MATCHING_FAST': '0', 'XM_INCREMENTAL_MATCHING': 'off'}):
                self.assertEqual(matcher.recompute_matches(self.company_id), 7)
            with patch.dict('os.environ', {'XM_MATCHING_FAST': '1', 'XM_INCREMENTAL_MATCHING': 'off'}):
                self.assertEqual(matcher.recompute_matches(self.company_id), 9)
            with patch.dict('os.environ', {'XM_INCREMENTAL_MATCHING': 'off'}):
                os.environ.pop('XM_MATCHING_FAST', None)  # not set: the fast path is the default
                self.assertEqual(matcher.recompute_matches(self.company_id), 9)
        self.assertEqual((legacy.call_count, fast.call_count), (2, 2))


class UniverseTests(FastMatchingCase):
    def legacy_universe(self, conn, scope, window):
        """The grouping the legacy run does in Python (matcher._recompute_matches_legacy)."""
        from analysis_window import in_window_sql
        requests = conn.execute(
            "SELECT d.*,r.raw_text FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id WHERE d.company_id=%s AND d.document_type='buyer_request' AND d.active"
            + in_window_sql('r') + " ORDER BY d.id", (self.company_id, window)).fetchall()
        listings = conn.execute(
            "SELECT d.*,r.raw_text FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id WHERE d.company_id=%s AND d.document_type='property_listing' AND d.active AND d.review_status='auto'"
            + in_window_sql('r') + " ORDER BY d.id", (self.company_id, window)).fetchall()
        unique_listings, unique_requests, canonical_by_id, monitored = {}, {}, {}, set()
        for row in listings:
            canonical = unique_listings.setdefault(matcher.content_group(row), row)
            canonical_by_id[str(row['id'])] = str(canonical['id'])
            if scope.includes(row):
                monitored.add(str(canonical['id']))
        for row in requests:
            canonical = unique_requests.setdefault(matcher.content_group(row), row)
            if scope.includes(row):
                monitored.add(str(canonical['id']))
        return list(unique_requests.values()), list(unique_listings.values()), canonical_by_id, monitored, requests + listings

    def check(self, mode):
        from analysis_window import window_start
        from db import connect
        from matching_scope import load_matching_scope
        with workspace_scope(self.company_id), connect() as conn:
            if mode == 'sales':
                conn.execute("INSERT INTO xm.tracked_sales(company_id, phone) VALUES(%s, '6281234560001'), (%s, '6281234560013') ON CONFLICT DO NOTHING",
                             (self.company_id, self.company_id))
            scope = load_matching_scope(conn, self.company_id, mode)
            window = window_start(conn, self.company_id)
            universe = matcher.load_universe(conn, self.company_id, scope, window)
            requests, listings, canonical_by_id, monitored, every = self.legacy_universe(conn, scope, window)
        self.assertEqual(universe.requests, requests)
        self.assertEqual(universe.listings, listings)
        self.assertEqual(universe.canonical_by_id, canonical_by_id)
        self.assertEqual(universe.monitored_ids, monitored)
        self.assertTrue(0 < len(monitored) < len(requests) + len(listings))
        self.assertLess(len(listings), len(canonical_by_id))
        # members: every copy of a group once, with its creation time
        copies = {(str(row['id']), row['created_at']) for row in every}
        self.assertEqual({item for items in universe.members.values() for item in items}, copies)
        for canonical, items in universe.members.items():
            self.assertIn(canonical, {doc for doc, _ in items})
            self.assertEqual(canonical, min(doc for doc, _ in items))

    def test_a_load_without_members_is_otherwise_the_same(self):
        from analysis_window import window_start
        from db import connect
        from matching_scope import load_matching_scope
        with workspace_scope(self.company_id), connect() as conn:
            scope = load_matching_scope(conn, self.company_id)
            window = window_start(conn, self.company_id)
            full = matcher.load_universe(conn, self.company_id, scope, window)
            light = matcher.load_universe(conn, self.company_id, scope, window, with_members=False)
        self.assertEqual(light.members, {})
        self.assertTrue(full.members)
        for name in ('requests', 'listings', 'canonical_by_id', 'monitored_ids'):
            self.assertEqual(getattr(full, name), getattr(light, name), name)

    def test_a_document_changed_after_the_grouping_stream_drops_out(self):
        """The full rows are a later statement than the grouping: documents that stopped qualifying are not matched."""
        from analysis_window import window_start
        from db import connect
        from matching_scope import load_matching_scope
        original = matcher._full_rows
        changed = []

        def full_rows(conn, ids, company_id, window, document_type):
            if not changed and ids and document_type == 'property_listing':
                with connect() as other:
                    other.execute("UPDATE xm.documents SET active=false WHERE id=%s::uuid", (ids[0],))
                    other.execute("UPDATE xm.documents SET review_status='review' WHERE id=%s::uuid", (ids[1],))
                    other.commit()
                changed.extend(ids[:2])
            return original(conn, ids, company_id, window, document_type)
        with workspace_scope(self.company_id), connect() as conn:
            scope = load_matching_scope(conn, self.company_id)
            window = window_start(conn, self.company_id)
            before = matcher.load_universe(conn, self.company_id, scope, window)
            with patch.object(matcher, '_full_rows', full_rows):
                after = matcher.load_universe(conn, self.company_id, scope, window)
        self.assertEqual(len(changed), 2)
        self.assertEqual(len(after.listings), len(before.listings) - 2)
        self.assertFalse({str(row['id']) for row in after.listings} & set(changed))
        self.assertEqual(after.requests, before.requests)

    def test_company_scope_matches_the_legacy_grouping(self):
        self.check('company')

    def test_sales_scope_matches_the_legacy_grouping(self):
        self.check('sales')

    def test_empty_and_missing_keys_group_like_python_truthiness(self):
        """'' is falsy for content_key and segment_text: the group falls through to the next one, as in Python."""
        from db import connect
        docs = self.query("SELECT id, document_type FROM xm.documents WHERE company_id=%s ORDER BY id", self.company_id)
        listings = [str(row['id']) for row in docs if row['document_type'] == 'property_listing']
        with connect() as conn:
            conn.execute("UPDATE xm.documents SET content_key='' WHERE id = ANY(%s::uuid[])", (listings[:6],))
            conn.execute("UPDATE xm.documents SET content_key=NULL, segment_text='' WHERE id = ANY(%s::uuid[])", (listings[6:12],))
            conn.execute("UPDATE xm.documents SET content_key=NULL, segment_text=NULL WHERE id = ANY(%s::uuid[])", (listings[12:20],))
            conn.commit()
        self.check('company')


class PrefetchTests(unittest.TestCase):
    def requests(self, count):
        return [{'id': str(n), 'normalized_text': f'rumah nomor {n}', 'categories': ['house'], 'transaction_type': 'sale'}
                for n in range(count)]

    def test_results_come_in_buyer_order_in_the_company_workspace(self):
        seen = set()

        def slow(vector, document_type=None, category=None, limit=10, transaction_types=None):
            seen.add(workspace_id())
            time.sleep(0.02 if vector[0] > 0 else 0.0)
            return [{'payload': {'postgres_id': f'p{vector[0]:.4f}'}, 'score': 0.5}]
        requests = self.requests(40)
        with patch('matcher.qdrant_query', slow):
            results = list(matcher.iter_qdrant_hits(requests, 'company-x', threads=4))
        self.assertEqual(len(results), 40)
        for request, result in zip(requests, results):
            self.assertEqual(result, [('house', [(f"p{embed(request['normalized_text'])[0]:.4f}", 0.5)])])
        self.assertEqual(seen, {'company-x'})

    def test_lookahead_is_bounded(self):
        started, consumed, peak = [], [], [0]
        lock = threading.Lock()

        def query(vector, **kwargs):
            with lock:
                started.append(1)
                peak[0] = max(peak[0], len(started) - len(consumed))
            return []
        with patch('matcher.qdrant_query', query):
            for _ in matcher.iter_qdrant_hits(self.requests(60), 'c', threads=2, lookahead=5):
                time.sleep(0.002)
                consumed.append(1)
        self.assertLessEqual(peak[0], 5 + 1)
        self.assertEqual(len(consumed), 60)

    def test_a_failure_arrives_in_its_place_with_the_hits_read_before_it(self):
        request = {'id': '1', 'normalized_text': 'rumah', 'categories': ['a', 'b'], 'transaction_type': 'rent'}
        order = list(set(request['categories']))
        calls = []

        def second_query_fails(vector, document_type=None, category=None, limit=10, transaction_types=None):
            calls.append((category, limit, transaction_types))
            if category == order[1]:
                raise RuntimeError('down')
            return [{'payload': {'postgres_id': 'x'}, 'score': 1}, {'payload': {}, 'score': 2}]

        def bad_hit(vector, **kwargs):
            return [{'payload': {'postgres_id': 'x'}, 'score': 1}, {'payload': None, 'score': 2}]
        for threads in (1, 3):
            calls.clear()
            with patch('matcher.qdrant_query', second_query_fails):
                result, = list(matcher.iter_qdrant_hits([request], 'c', threads=threads))
            self.assertIsInstance(result, matcher.QdrantHitsError)
            self.assertIsInstance(result.__cause__, RuntimeError)
            self.assertEqual(result.partial, [(order[0], [('x', 1), (None, 2)])])
            self.assertEqual(calls, [(category, 150, ['rent', 'both', 'unknown']) for category in order])
            with patch('matcher.qdrant_query', bad_hit):
                result, = list(matcher.iter_qdrant_hits([request], 'c', threads=threads))
            self.assertIsInstance(result.__cause__, AttributeError)
            self.assertEqual(result.partial, [(order[0], [('x', 1)])])

    def test_no_category_asks_once_without_a_filter_and_unknown_purpose_has_no_purpose_filter(self):
        calls = []
        request = {'id': '1', 'normalized_text': 'cari tanah', 'categories': [], 'transaction_type': None}
        with patch('matcher.qdrant_query', lambda *a, **kw: calls.append(kw) or []):
            self.assertEqual(matcher.qdrant_hits(request), [(None, [])])
        self.assertEqual([(call['category'], call['transaction_types']) for call in calls], [(None, None)])

    def test_an_embedding_error_is_not_a_qdrant_failure(self):
        with patch('matcher.embed', side_effect=ValueError('bad')), patch('matcher.qdrant_query', lambda *a, **kw: []):
            for threads in (1, 2):
                with self.assertRaises(ValueError):
                    list(matcher.iter_qdrant_hits(self.requests(3), 'c', threads=threads))


class MatchRequestTests(unittest.TestCase):
    """2c: a buyer that is not monitored collects only monitored listings; the others could never be stored."""

    def setUp(self):
        from location_index import load_index  # noqa: F401  (the module must import)
        from matching_rules import prepare_document
        from test_v41_matching import SETTINGS, row
        from matching_scope import MatchingScope
        self.scope = MatchingScope('company', ('konig',))
        self.settings = SETTINGS
        self.listings = [row(f'Dijual rumah Surabaya Barat LT {100 + n} Harga 2 M{" KONIG" if n % 3 == 0 else ""}') for n in range(9)]
        for number, listing in enumerate(self.listings):
            listing['id'] = f'l{number}'
        self.buyers = [row('Buyer request rumah Surabaya Barat LT 100 Budget 2 M'), row('Buyer request rumah Surabaya Barat LT 100 Budget 2 M KONIG')]
        for number, buyer in enumerate(self.buyers):
            buyer['id'] = f'b{number}'
        from location_index import empty_index
        self.index = empty_index()
        for item in self.listings + self.buyers:
            prepare_document(item, self.index)
        self.monitored = {'l0', 'l3', 'l6', 'b1'}
        self.listing_index = matcher.build_listing_index(self.listings, self.index, self.monitored)
        self.ctx = matcher.MatchContext(self.settings, self.scope, self.index, 5.0, self.monitored,
                                        {item['id']: item['id'] for item in self.listings})

    def ids(self, buyer, hits):
        return [item[1]['id'] for item in matcher.match_request(buyer, self.listing_index, self.ctx, hits)]

    def test_non_monitored_buyer_gets_only_monitored_listings_and_the_same_order(self):
        hits = [('house', [('l8', 0.9), ('l6', 0.8), ('l3', 0.7)])]
        plain = self.ids(self.buyers[1], hits)
        only = self.ids(self.buyers[0], hits)
        self.assertEqual(only, [item for item in plain if item in self.monitored])
        self.assertTrue(set(only) <= self.monitored)
        self.assertTrue(len(plain) > len(only) > 0)

    def test_fallback_takes_the_first_250_of_the_whole_category_before_dropping_the_unmonitored(self):
        from matching_scope import MatchingScope
        from test_v41_matching import row
        buyer = dict(row('Buyer request rumah LT 100 Budget 2 M'), id='b9')
        listings = [dict(row(f'Dijual rumah LT {100 + n % 3} Harga 2 M'), id=f'm{n}') for n in range(300)]
        for item in listings + [buyer]:
            from matching_rules import prepare_document
            prepare_document(item, self.index)
        monitored = {f'm{n}' for n in (3, 100, 260, 299)}
        index = matcher.build_listing_index(listings, self.index, monitored)
        # no keyword retrieval, so only the fallback can bring candidates
        ctx = matcher.MatchContext(self.settings, MatchingScope('company', ()), self.index, 5.0, monitored, {})
        found = sorted(item[1]['id'] for item in matcher.match_request(buyer, index, ctx, RuntimeError('down')))
        self.assertEqual(found, ['m100', 'm3'])   # m260 and m299 are beyond the first 250


    def test_hits_read_before_a_failure_stay_candidates_and_keep_their_semantic_score(self):
        from matching_rules import prepare_document
        from matching_scope import MatchingScope
        from test_v41_matching import row
        buyer = dict(row('Buyer request rumah LT 100 Budget 2 M'), id='b9')
        listings = [dict(row(f'Dijual rumah LT {100 + n % 3} Harga 2 M'), id=f'm{n}') for n in range(300)]
        for item in listings + [buyer]:
            prepare_document(item, self.index)
        monitored = {item['id'] for item in listings} | {'b9'}
        index = matcher.build_listing_index(listings, self.index, monitored)
        ctx = matcher.MatchContext(self.settings, MatchingScope('company', ()), self.index, 5.0, monitored,
                                   {item['id']: item['id'] for item in listings})
        failure = matcher.QdrantHitsError([('house', [('m299', 0.9), ('nothing', 0.8)])])
        found = {item[1]['id']: item for item in matcher.match_request(buyer, index, ctx, failure)}
        plain = {item[1]['id']: item for item in matcher.match_request(buyer, index, ctx, RuntimeError('down'))}
        self.assertNotIn('m299', plain)                              # beyond the first 250 of the category
        self.assertEqual(set(found), set(plain) | {'m299'})
        self.assertEqual(list(found)[0], 'm299')                     # a hit enters the candidates before the fallback ...
        self.assertGreater(found['m299'][6], plain['m10'][6])        # ... with its own score instead of the neutral 50


class KeepAliveTests(unittest.TestCase):
    def setUp(self):
        for action in (qdrant._drop_connection, lambda: setattr(qdrant._local, 'keepalive', False)):
            action()
            self.addCleanup(action)

    def serve(self, handler_class):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler_class)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return f'http://127.0.0.1:{server.server_address[1]}'

    def handler(self, connections, behave=None):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def setup(inner):
                super().setup()
                connections.append(1)

            def do_POST(inner):
                inner.rfile.read(int(inner.headers.get('Content-Length') or 0))
                status, body = (behave or (lambda: (200, {'result': {'points': []}})))()
                data = json.dumps(body).encode()
                inner.send_response(status)
                inner.send_header('Content-Length', str(len(data)))
                inner.end_headers()
                inner.wfile.write(data)

            def log_message(inner, *args):
                pass
        return Handler

    def test_one_connection_serves_many_queries_and_the_default_does_not_use_it(self):
        connections = []
        url = self.serve(self.handler(connections))
        results = []

        def worker():
            qdrant.enable_keepalive()
            results.extend(qdrant.query([0.1], document_type='property_listing') for _ in range(4))
        with patch.object(qdrant, 'QDRANT_URL', url), patch.object(qdrant, '_proxied', lambda: False):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            self.assertEqual((results, len(connections)), ([[]] * 4, 1))
            qdrant.query([0.1])
            qdrant.query([0.1])
            self.assertEqual(len(connections), 3)    # urlopen: a new connection per call

    def test_http_errors_are_not_retried_and_keep_their_code(self):
        connections = []
        url = self.serve(self.handler(connections, lambda: (404, {'status': {'error': 'nope'}})))
        with patch.object(qdrant, 'QDRANT_URL', url), patch('qdrant.time.sleep') as sleep:
            qdrant.enable_keepalive()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                qdrant._request_keepalive('POST', '/x', {'a': 1})
            self.assertEqual(caught.exception.code, 404)
            self.assertEqual(json.loads(caught.exception.read()), {'status': {'error': 'nope'}})
            sleep.assert_not_called()

    def test_a_closed_idle_connection_is_reopened_without_backoff(self):
        connections = []
        state = {'n': 0}

        class Closing(self.handler(connections)):
            def do_POST(inner):
                state['n'] += 1
                super().do_POST()
                if state['n'] == 1:
                    inner.close_connection = True
        url = self.serve(Closing)
        with patch.object(qdrant, 'QDRANT_URL', url), patch('qdrant.time.sleep') as sleep:
            for _ in range(2):
                self.assertEqual(qdrant._request_keepalive('POST', '/x', {}), {'result': {'points': []}})
            sleep.assert_not_called()
            self.assertEqual(len(connections), 2)

    def test_connection_errors_back_off_like_request_and_end_in_the_last_error(self):
        with patch.object(qdrant, 'QDRANT_URL', 'http://127.0.0.1:9'), patch('qdrant.time.sleep') as sleep:
            with self.assertRaises(OSError):
                qdrant._request_keepalive('POST', '/x', {})
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8])

    def test_a_redirect_is_left_to_urllib(self):
        connections = []
        url = self.serve(self.handler(connections, lambda: (307, {})))
        with patch.object(qdrant, 'QDRANT_URL', url):
            with self.assertRaises(urllib.error.HTTPError) as keepalive:
                qdrant._request_keepalive('POST', '/x', {})
            with self.assertRaises(urllib.error.HTTPError) as plain:
                qdrant._request('POST', '/x', {})
        self.assertEqual((keepalive.exception.code, plain.exception.code), (307, 307))

    def test_the_proxy_check_runs_once_per_url(self):
        calls = []
        qdrant._proxy_verdicts.clear()
        self.addCleanup(qdrant._proxy_verdicts.clear)
        with patch.object(qdrant, '_proxied', lambda: calls.append(1) or False):
            self.assertEqual([qdrant._keepalive_allowed() for _ in range(3)], [True] * 3)
        self.assertEqual(len(calls), 1)

    def test_proxy_settings_keep_the_urllib_path(self):
        calls = []
        qdrant.enable_keepalive()
        self.addCleanup(setattr, qdrant._local, 'keepalive', False)
        qdrant._proxy_verdicts.clear()
        self.addCleanup(qdrant._proxy_verdicts.clear)
        with patch.object(qdrant, '_proxied', lambda: True), patch.object(qdrant, '_request', lambda *a, **kw: calls.append(a) or {'result': {'points': ['p']}}):
            self.assertEqual(qdrant.query([0.1]), ['p'])
        self.assertEqual(len(calls), 1)


class PurposeIndexTests(unittest.TestCase):
    def test_creates_the_keyword_index_once(self):
        calls = []

        def request(method, path, payload=None, timeout=20):
            calls.append((method, path, payload))
            return {'result': {'payload_schema': {}}}
        with patch.object(qdrant, '_request', request), patch.object(qdrant, 'COLLECTION', 'c'):
            self.assertTrue(qdrant.ensure_purpose_index())
        self.assertEqual(calls, [('GET', '/collections/c', None),
                                 ('PUT', '/collections/c/index?wait=false', {'field_name': 'transaction_type', 'field_schema': 'keyword'})])

    def test_an_existing_index_is_left_alone(self):
        calls = []

        def request(method, path, payload=None, timeout=20):
            calls.append(method)
            return {'result': {'payload_schema': {'transaction_type': {'data_type': 'keyword'}}}}
        with patch.object(qdrant, '_request', request):
            self.assertFalse(qdrant.ensure_purpose_index())
        self.assertEqual(calls, ['GET'])

    def test_startup_creates_it_only_when_asked(self):
        import asyncio
        import app
        for value, expected in (('1', 1), ('', 0), ('0', 0)):
            with patch.object(app, 'startup_lock'), patch.object(app, 'ensure_schema'), patch.object(app, 'seed_admin'), \
                    patch.object(app, 'migrate_v4'), patch.object(app, 'ensure_collection'), \
                    patch.object(app, 'ensure_purpose_index') as index, patch.dict('os.environ', {'XM_QDRANT_PURPOSE_INDEX': value}):
                async def start():
                    async with app.lifespan(app.app):
                        pass
                asyncio.run(start())
                self.assertEqual(index.call_count, expected, value)


if __name__ == '__main__':
    unittest.main()
