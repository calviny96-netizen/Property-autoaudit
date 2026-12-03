"""XM_INCREMENTAL_MATCHING: an incremental run must store the rows (and leave the history) a full run stores.

Every comparison runs in one rolled-back transaction (``matching_equivalence.Session``) with the deterministic
``QdrantStub``: a baseline full run records the state, the documents of the second upload come back (or the
database is changed some other way), then the candidate (flag on, ``source='import'``) and, after a savepoint
rollback, a full reference run (flag off, fast pieces) start from the same state."""
import io
import json
import os
import threading
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import patch

import equivalence_scenario as kit
import matching_equivalence as eq
import matching_incremental as incremental
import matcher
import progress
import worker
from analysis_window import WIB
from db import connect
from harness import ServerTestCase
from tenant import workspace_scope

ON = {'XM_INCREMENTAL_MATCHING': 'on'}
SHADOW = {'XM_INCREMENTAL_MATCHING': 'shadow'}
REFERENCE = {'XM_MATCHING_FAST': '1'}      # flag off, the fast pieces: what a full run stores


def side_effects(conn, company_id):
    """What the finish steps leave behind, with entity ids replaced by something stable across runs."""
    entity = "(SELECT min(d.id::text) FROM xm.documents d WHERE d.entity_id=me.{side})"
    events = conn.execute(
        f'''SELECT {entity.format(side='buyer_entity')} AS buyer, {entity.format(side='listing_entity')} AS listing,
                   first_score, last_score, temperature, last_status, source, agent_name, active
            FROM xm.match_events me WHERE company_id=%s ORDER BY 1, 2''', (company_id,)).fetchall()
    stock = conn.execute(
        '''SELECT phone, event_type, agent_name, total, ready, on_hold, sold, deleted, delta_total, delta_ready
           FROM xm.stock_log WHERE company_id=%s ORDER BY phone, id''', (company_id,)).fetchall()
    audit = conn.execute(
        """SELECT details FROM xm.audit_events WHERE company_id=%s AND event_type='matching_completed' ORDER BY id DESC LIMIT 1""",
        (company_id,)).fetchone()
    return {'events': [tuple(row.values()) for row in events], 'stock': [tuple(row.values()) for row in stock],
            'completed': audit['details'] if audit else None}


class Outcome:
    def __init__(self, base, candidate, full, effects):
        self.base, self.candidate, self.full, self.effects = base, candidate, full, effects
        runs = [event for event in candidate['audit'] if event['event_type'] == 'incremental_run']
        self.run = runs[-1] if runs else {}
        self.path, self.reason = self.run.get('path'), self.run.get('reason')
        shadow = [event for event in candidate['audit'] if event['event_type'] == 'incremental_shadow']
        self.shadow = shadow[-1] if shadow else None


class PathsMixin:
    """``compare_paths``: needs ``company_id``, ``since`` (the moment before the second upload) and ``ids`` (label -> document id)."""

    def uuids(self, *labels):
        return [uuid.UUID(self.ids[label]) for label in labels]

    def compare_paths(self, restore=None, prepare=None, mutate=None, candidate_env=ON, qdrant='stub', after_baseline=None, grows=False,
                      limit=None):
        """Baseline (the first upload only) -> ``mutate`` -> candidate, rolled back -> full reference. ``restore``: labels of the
        second-upload documents that come back (default all); ``prepare`` runs before the baseline.

        ``grows``: Qdrant learns the new documents with the upload, as in production (the stub is refreshed after the hiding
        and again after the documents come back). Otherwise Qdrant holds them all along, as in a replay on real data.

        ``limit``: ``limit_per_request`` of the baseline run."""
        with eq.Session(self.company_id, qdrant) as session:
            session.ensure_state_tables()
            session.reset_state()
            if not grows:
                session.refresh_qdrant()
            hidden = session.hide_since(self.since)
            if grows:
                session.refresh_qdrant()
            if prepare:
                prepare(session)
            base = session.run('baseline', ON, source='import', groups=True, limit_per_request=limit)
            if after_baseline:
                after_baseline(session)
            session.restore(hidden if restore is None else self.uuids(*restore))
            if grows:
                session.refresh_qdrant()
            if mutate:
                mutate(session)
            session.conn.execute('SAVEPOINT candidate')
            candidate = session.run('candidate', candidate_env, source='import', groups=True)
            effects = {'candidate': side_effects(session.conn, self.company_id), 'state': session.conn.execute(
                'SELECT * FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone() if self.tables(session) else None}
            session.conn.execute('ROLLBACK TO SAVEPOINT candidate')
            full = session.run('full', REFERENCE, source='import', groups=True)
            effects['full'] = side_effects(session.conn, self.company_id)
        return Outcome(base, candidate, full, effects)

    @staticmethod
    def tables(session):
        return session.conn.execute("SELECT to_regclass('xm.matching_state') IS NOT NULL AS ok").fetchone()['ok']

    def assertSame(self, outcome, effects=True):
        for part in ('rows', 'groups'):
            verdict = eq.compare(outcome.full[part], outcome.candidate[part])
            self.assertTrue(verdict['equal'], json.dumps(verdict, indent=1, default=str)[:3000])
        self.assertEqual(outcome.candidate['inserted'], outcome.full['inserted'])
        if effects:
            self.assertEqual(outcome.effects['candidate']['events'], outcome.effects['full']['events'])
            self.assertEqual(outcome.effects['candidate']['stock'], outcome.effects['full']['stock'])
            self.assertEqual(outcome.effects['candidate']['completed'], outcome.effects['full']['completed'])

    def assertIncremental(self, outcome):
        self.assertEqual((outcome.path, outcome.reason), ('incremental', None), outcome.run)

    def assertFull(self, outcome, reason):
        self.assertEqual(outcome.path, 'full', outcome.run)
        self.assertTrue((outcome.reason or '').startswith(reason), outcome.run)

    def each_qdrant(self, **kwargs):
        """The outcome with Qdrant holding the new documents all along, and with Qdrant learning them with the upload."""
        for grows in (False, True):
            with self.subTest(qdrant='grows' if grows else 'static'):
                yield self.compare_paths(grows=grows, **kwargs)


class IncrementalCase(PathsMixin, ServerTestCase):
    """The two-upload scenario of ``equivalence_scenario`` in sales mode (watchlist, no keywords)."""

    def setUp(self):
        super().setUp()
        self.scenario = kit.build(self)
        self.company_id = self.scenario.company_id
        self.ids, self.since = self.scenario.ids, self.scenario.since
        # The scenario is tiny: allow any share of dirty groups unless a test is about the limit.
        patcher = patch.dict(os.environ, {'XM_INCREMENTAL_MAX_DIRTY': '1'})
        patcher.start()
        self.addCleanup(patcher.stop)


class IncrementalEquivalenceTests(IncrementalCase):
    def test_the_whole_second_upload_gives_the_rows_and_history_of_a_full_run(self):
        for outcome in self.each_qdrant():
            self.assertIncremental(outcome)
            self.assertSame(outcome)
            # the upload changed something (the replay proves nothing otherwise), and the history has its new matches
            self.assertGreater(eq.compare(outcome.full['rows'], outcome.base['rows'])['only_in_a'], 0)
            self.assertTrue(any(event[6] == 'import' for event in outcome.effects['candidate']['events']))
            self.assertGreater(outcome.run['dirty_buyers'], 0)
            self.assertGreater(outcome.run['dirty_listings'], 0)

    def test_a_new_buyer(self):
        for outcome in self.each_qdrant(restore=['buyer_new']):
            self.assertIncremental(outcome)
            self.assertSame(outcome)
            self.assertEqual((outcome.run['dirty_buyers'], outcome.run['dirty_listings']), (1, 0))
            self.assertGreater(len(outcome.candidate['rows']), len(outcome.base['rows']))

    def test_a_new_listing_sale_and_rent_with_a_buyer_of_each_kind(self):
        for outcome in self.each_qdrant(restore=['listing_new', 'listing_new_rent', 'buyer_new']):
            self.assertIncremental(outcome)
            self.assertSame(outcome)
            self.assertEqual(outcome.run['dirty_listings'], 2)
            # R2 ran: the clean buyers met the dirty listings (their rows come from the recorded hits)
            self.assertGreater(outcome.run['r2_rows'], 0)

    def test_a_buyer_without_a_category(self):
        for outcome in self.each_qdrant(restore=['buyer_no_category']):
            self.assertIncremental(outcome)
            self.assertSame(outcome)

    def test_a_copy_with_a_lower_id_becomes_the_canonical(self):
        for outcome in self.each_qdrant(restore=['lower_id_copy']):
            self.assertIncremental(outcome)
            self.assertSame(outcome)
            self.assertEqual(outcome.run['dirty_listings'], 1)
            self.assertGreaterEqual(outcome.run['stale_listings'], 1)    # the rows of the old canonical were deleted
            rows = outcome.candidate['rows']
            self.assertTrue(any(listing == self.ids['lower_id_copy'] for _, listing in rows))
            self.assertFalse(any(listing == self.ids['listing_monitored'] for _, listing in rows))

    def test_a_copy_that_makes_an_unmonitored_group_monitored(self):
        for outcome in self.each_qdrant(restore=['listing_external_copy']):
            self.assertIncremental(outcome)
            self.assertSame(outcome)
            added = set(outcome.candidate['rows']) - set(outcome.base['rows'])
            self.assertTrue(added, 'the group is monitored now: it pairs with buyers it could not before')

    def test_documents_outside_the_window_change_nothing(self):
        for outcome in self.each_qdrant(restore=['listing_old', 'buyer_old']):
            self.assertIncremental(outcome)
            self.assertSame(outcome)
            self.assertEqual((outcome.run['dirty_buyers'], outcome.run['dirty_listings']), (0, 0))
            self.assertEqual(outcome.candidate['rows'], outcome.base['rows'])

    def test_a_buyer_whose_qdrant_call_failed_in_the_baseline_is_recomputed_live(self):
        holder, flaky = {}, {'on': True}

        def query(vector, document_type=None, category=None, limit=10, transaction_types=None):
            if flaky['on'] and tuple(vector[:6]) == holder['vector']:
                raise ConnectionError('qdrant is down')
            return holder['stub'].query(vector, document_type, category, limit, transaction_types)

        def prepare(session):
            from embedding import embed
            holder['stub'] = eq.QdrantStub(session.conn, self.company_id)
            holder['stub'].refresh()
            row = session.conn.execute('SELECT normalized_text FROM xm.documents WHERE id=%s', (uuid.UUID(self.ids['buyer_monitored']),)).fetchone()
            holder['vector'] = tuple(embed(row['normalized_text'])[:6])

        def after_baseline(session):
            failed = session.conn.execute('SELECT count(*) AS n FROM xm.matching_hits WHERE company_id=%s AND failed', (self.company_id,)).fetchone()
            self.assertEqual(failed['n'], 1)
            flaky['on'] = False                      # Qdrant is back for the candidate and the reference

        def mutate(session):
            holder['stub'].refresh()                 # ... and knows the new documents
        outcome = self.compare_paths(qdrant=query, prepare=prepare, after_baseline=after_baseline, mutate=mutate)
        self.assertIncremental(outcome)
        self.assertEqual(outcome.run['failed_buyers'], 1)
        self.assertSame(outcome)
        # the baseline had no semantic hits for that buyer, the candidate has
        self.assertNotEqual(outcome.base['rows'], outcome.candidate['rows'])

    def test_the_semantic_score_of_a_new_copy_comes_from_the_recorded_hits(self):
        """A clean buyer meets a listing that got a new copy: Qdrant returned the old copies, the score follows the group."""
        buyer, listing = self.ids['buyer_monitored'], self.ids['lower_id_copy']
        for outcome in self.each_qdrant(restore=['lower_id_copy']):
            row = outcome.candidate['rows'][(buyer, listing)]
            self.assertEqual(row, outcome.full['rows'][(buyer, listing)])
            self.assertNotEqual(row['semantic_score'], 50.0)


class FallbackTests(IncrementalCase):
    """Anything that can change a pair outside an upload makes the run full: same rows, and the reason is reported."""

    def check(self, reason, **kwargs):
        outcome = self.compare_paths(**kwargs)
        self.assertFull(outcome, reason)
        self.assertSame(outcome)
        return outcome

    def test_approving_one_listing_and_rejecting_another_keeps_the_count_and_goes_full(self):
        def prepare(session):   # one listing waits in the review queue before the baseline
            session.conn.execute("UPDATE xm.documents SET review_status='review' WHERE id=%s", (uuid.UUID(self.ids['listing_external_2']),))

        def count(session):
            return session.conn.execute(
                "SELECT count(*) FILTER (WHERE review_status='auto') AS auto, count(*) AS n FROM xm.documents "
                "WHERE company_id=%s AND document_type='property_listing'", (self.company_id,)).fetchone()
        seen = {}

        def after_baseline(session):
            seen['before'] = count(session)

        def mutate(session):   # admin: approve one, reject another
            session.conn.execute("UPDATE xm.documents SET review_status='auto' WHERE id=%s", (uuid.UUID(self.ids['listing_external_2']),))
            session.conn.execute("UPDATE xm.documents SET review_status='review' WHERE id=%s", (uuid.UUID(self.ids['listing_external']),))
            seen['after'] = count(session)
        outcome = self.check('membership_changed', restore=['buyer_new'], prepare=prepare, after_baseline=after_baseline, mutate=mutate)
        self.assertEqual(seen['before']['auto'], seen['after']['auto'])      # the count of eligible documents did not move
        self.assertNotEqual(eq.compare(outcome.base['rows'], outcome.full['rows'])['equal'], True)

    def test_a_document_deactivated_between_uploads(self):
        def mutate(session):
            session.conn.execute('UPDATE xm.documents SET active=false WHERE id=%s', (uuid.UUID(self.ids['listing_external']),))
        self.check('membership_changed', restore=['buyer_new'], mutate=mutate)

    def test_a_document_sent_to_review_between_uploads(self):
        def mutate(session):
            session.conn.execute("UPDATE xm.documents SET review_status='review' WHERE id=%s", (uuid.UUID(self.ids['listing_monitored']),))
        self.check('membership_changed', restore=['listing_new'], mutate=mutate)

    def test_an_edit_that_leaves_updated_at_alone_is_seen_too(self):
        def mutate(session):   # price of an old listing, no updated_at bump: only the digest of the row can tell
            session.conn.execute('UPDATE xm.documents SET price_max=price_max+1 WHERE id=%s', (uuid.UUID(self.ids['listing_monitored']),))
        self.check('membership_changed', restore=['buyer_new'], mutate=mutate)

    def test_settings_watchlist_glossary_window_and_the_like_each_go_full(self):
        def sql(statement, *params):
            return lambda session: session.conn.execute(statement, params)
        cases = {
            'settings': sql('UPDATE xm.match_settings SET price_tolerance_pct=price_tolerance_pct+5 WHERE company_id=%s', self.company_id),
            'watchlist': sql('INSERT INTO xm.tracked_sales(company_id, phone) VALUES (%s, %s)', self.company_id, '081299900011'),
            'glossary': sql("INSERT INTO xm.glossary(company_id, alias, canonical, kind) VALUES (%s, 'kota baru', 'surabaya barat', 'synonym')", self.company_id),
            'analysis_from': sql("UPDATE xm.app_preferences SET analysis_from=current_date - 900 WHERE company_id=%s", self.company_id),
            'search_terms': sql("UPDATE xm.app_preferences SET search_terms=ARRAY['other term'] WHERE company_id=%s", self.company_id),
            'reprocess_pending': sql("UPDATE xm.app_preferences SET reprocess_pending_since=now(), reprocess_reasons='[\"Glossary updated\"]'::jsonb WHERE company_id=%s", self.company_id),
            'location': sql("INSERT INTO xm.location_indexes(company_id, data) VALUES (%s, '{\"clusters\":[],\"edges\":[],\"edited\":1}'::jsonb) "
                            "ON CONFLICT (company_id) DO UPDATE SET data=EXCLUDED.data", self.company_id),
        }
        for name, change in cases.items():
            with self.subTest(name):
                outcome = self.compare_paths(restore=['buyer_new'], mutate=change)
                self.assertFull(outcome, 'fingerprint:')
                self.assertIn(name, outcome.reason, outcome.reason)
                self.assertSame(outcome, effects=False)

    def test_the_matching_code_is_part_of_the_fingerprint(self):
        calls = iter(['one', 'two'])
        with patch.object(incremental, 'code_version', lambda: next(calls)):
            outcome = self.compare_paths(restore=['buyer_new'])     # baseline records 'one', the candidate computes 'two'
        self.assertFull(outcome, 'fingerprint:code')

    def test_more_than_twenty_percent_dirty_groups_go_full(self):
        with patch.dict(os.environ, {'XM_INCREMENTAL_MAX_DIRTY': '0.2'}):
            outcome = self.compare_paths()
        self.assertFull(outcome, 'dirty_over_limit')
        self.assertSame(outcome)

    def test_a_rewritten_match_table_goes_full(self):
        def mutate(session):
            session.conn.execute('UPDATE xm.matches SET score=score-1 WHERE id=(SELECT id FROM xm.matches WHERE company_id=%s LIMIT 1)', (self.company_id,))
        self.check('matches_changed', restore=['buyer_new'], mutate=mutate)

    def test_missing_tables_go_full_and_nothing_is_recorded(self):
        def mutate(session):
            session.conn.execute('DROP TABLE xm.matching_hits, xm.matching_state')
        outcome = self.compare_paths(restore=['buyer_new'], mutate=mutate)
        self.assertFull(outcome, 'tables_missing')
        self.assertSame(outcome)
        self.assertIsNone(outcome.effects['state'])

    def test_no_state_goes_full_and_records_one(self):
        with eq.Session(self.company_id, 'stub') as session:
            session.ensure_state_tables()
            session.reset_state()
            session.refresh_qdrant()
            run = session.run('first', ON, source='import')
            state = session.conn.execute('SELECT * FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone()
            hits = session.conn.execute('SELECT count(*) AS n FROM xm.matching_hits WHERE company_id=%s', (self.company_id,)).fetchone()['n']
        self.assertEqual([event['reason'] for event in run['audit'] if event['event_type'] == 'incremental_run'], ['no_state'])
        self.assertIsNotNone(state['last_full_at'])
        self.assertIsNone(state['last_incremental_at'])
        self.assertGreater(hits, 0)

    def test_only_imports_are_incremental(self):
        for source in ('recompute',):
            with eq.Session(self.company_id, 'stub') as session:
                session.ensure_state_tables()
                session.reset_state()
                session.refresh_qdrant()
                hidden = session.hide_since(self.since)
                session.run('baseline', ON, source='import')
                session.restore(hidden)
                run = session.run('candidate', ON, source=source)
                self.assertEqual([event['reason'] for event in run['audit'] if event['event_type'] == 'incremental_run'], ['source_not_import'])
                limited = session.run('limited', ON, source='import', limit_per_request=1)
                self.assertEqual([event['reason'] for event in limited['audit'] if event['event_type'] == 'incremental_run'], ['limit_per_request'])


class FlagTests(IncrementalCase):
    def test_flag_values(self):
        for value, expected in (('', 'off'), ('off', 'off'), ('0', 'off'), ('nonsense', 'off'), ('ON', 'on'), (' shadow ', 'shadow'), ('on', 'on')):
            with patch.dict(os.environ, {'XM_INCREMENTAL_MATCHING': value}):
                self.assertEqual(matcher.incremental_mode(), expected, value)
        with patch.dict(os.environ):
            os.environ.pop('XM_INCREMENTAL_MATCHING', None)
            self.assertEqual(matcher.incremental_mode(), 'off')

    def test_flag_off_runs_the_old_bodies_and_writes_nothing_new(self):
        with eq.Session(self.company_id, 'stub') as session:
            session.ensure_state_tables()
            session.reset_state()
            session.refresh_qdrant()
            for env, body in (({}, '_recompute_matches_legacy'), ({'XM_MATCHING_FAST': '1'}, '_recompute_matches_fast')):
                with patch.object(matcher, '_recompute_matches_tracked', side_effect=AssertionError('tracked run')), \
                        patch.object(matcher, body, wraps=getattr(matcher, body)) as old:
                    run = session.run('off', env, source='import')
                self.assertEqual(old.call_count, 1)
                self.assertEqual([event for event in run['audit'] if event['event_type'].startswith('incremental')], [])
                for table in ('matching_state', 'matching_hits'):
                    self.assertEqual(session.conn.execute(f'SELECT count(*) AS n FROM xm.{table} WHERE company_id=%s', (self.company_id,)).fetchone()['n'], 0)
            # an unknown value is off, too
            run = session.run('odd', {'XM_INCREMENTAL_MATCHING': 'maybe'}, source='import')
            self.assertEqual(session.conn.execute('SELECT count(*) AS n FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone()['n'], 0)

    def test_flag_off_leaves_an_existing_state_alone(self):
        with eq.Session(self.company_id, 'stub') as session:
            session.ensure_state_tables()
            session.reset_state()
            session.refresh_qdrant()
            session.run('record', ON, source='import')
            before = session.conn.execute('SELECT * FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone()
            hits = session.conn.execute('SELECT * FROM xm.matching_hits WHERE company_id=%s ORDER BY buyer_id, position', (self.company_id,)).fetchall()
            session.run('off', REFERENCE, source='import', limit_per_request=1)      # other rows than the recorded ones
            self.assertEqual(session.conn.execute('SELECT * FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone(), before)
            self.assertEqual(session.conn.execute('SELECT * FROM xm.matching_hits WHERE company_id=%s ORDER BY buyer_id, position', (self.company_id,)).fetchall(), hits)
            # ... and the next flag-on run notices that the rows are not the recorded ones
            run = session.run('on again', ON, source='import')
            self.assertTrue(any(event.get('reason') == 'matches_changed' for event in run['audit']), run['audit'])


class ShadowTests(IncrementalCase):
    def shadow(self, **kwargs):
        outcome = self.compare_paths(candidate_env=SHADOW, **kwargs)
        # The official result of a shadow run is the full run, whatever the shadow computed.
        self.assertSame(outcome)
        self.assertEqual(outcome.path, 'full')
        return outcome

    def test_shadow_keeps_the_full_result_and_audits_the_comparison(self):
        outcome = self.shadow()
        report = outcome.shadow
        self.assertIsNotNone(report)
        self.assertTrue(report['equal'], report)
        self.assertEqual((report['only_in_full'], report['only_in_incremental'], report['changed'], report['semantic_only']), (0, 0, 0, 0))
        self.assertEqual(report['rows_full'], report['rows_incremental'])
        self.assertEqual(report['rows_full'], len(outcome.candidate['rows']))
        self.assertGreater(report['identical'], 0)
        self.assertGreater(report['dirty_buyers'], 0)
        self.assertNotIn('error', report)
        # a shadow run records its state like a full one, so the next run can start from it
        self.assertEqual(outcome.effects['state']['mode'], 'shadow')
        self.assertIsNotNone(outcome.effects['state']['last_full_at'])

    def test_shadow_that_would_fall_back_says_so(self):
        def mutate(session):
            session.conn.execute('UPDATE xm.match_settings SET price_tolerance_pct=price_tolerance_pct+5 WHERE company_id=%s', (self.company_id,))
        outcome = self.shadow(restore=['buyer_new'], mutate=mutate)
        self.assertFalse(outcome.shadow['would_run_incremental'])
        self.assertTrue(outcome.shadow['reason'].startswith('fingerprint:settings'))

    def test_shadow_reports_a_difference_without_touching_the_official_rows(self):
        real = incremental.compute_incremental

        def broken(*args, **kwargs):
            result = real(*args, **kwargs)
            result.rows.pop()      # an incremental run that lost a row
            return result
        with patch.object(incremental, 'compute_incremental', broken):
            outcome = self.shadow()
        report = outcome.shadow
        self.assertFalse(report['equal'])
        self.assertEqual(report['only_in_full'], 1)
        self.assertEqual(len(report['examples']['only_in_full']), 1)

    def test_a_failing_shadow_never_fails_the_job(self):
        def explode(*args, **kwargs):
            raise RuntimeError('shadow bug')
        with patch.object(incremental, 'compute_incremental', explode), redirect_stdout(io.StringIO()):
            outcome = self.shadow()
        self.assertIn('shadow bug', outcome.shadow['error'])
        self.assertNotIn('equal', outcome.shadow)

    def test_a_database_error_inside_the_shadow_leaves_the_transaction_usable(self):
        def fail_sql(conn, company_id, window, since):
            conn.execute('SELECT * FROM xm.no_such_table')
        with patch.object(incremental, 'load_new_points', fail_sql), redirect_stdout(io.StringIO()):
            outcome = self.shadow()
        self.assertIn('no_such_table', outcome.shadow['error'])


    def test_a_failure_after_the_comparison_savepoint_never_fails_the_job(self):
        """A bug in the comparison (after the incremental computation) used to hit a savepoint that was already released:
        the rollback to it aborted the official transaction."""
        real, calls = eq.compare, []

        def broken_once(*args, **kwargs):
            if not calls:
                calls.append(1)
                raise RuntimeError('compare bug')
            return real(*args, **kwargs)
        with patch.object(eq, 'compare', broken_once), redirect_stdout(io.StringIO()):
            outcome = self.shadow()
        self.assertIn('compare bug', outcome.shadow['error'])

    def test_a_failed_snapshot_of_the_stored_rows_never_fails_the_job(self):
        """The failure comes before the shadow's savepoint exists: there is nothing to roll back to."""
        def fail_sql(conn, company_id):
            conn.execute('SELECT * FROM xm.no_such_table')
        with patch.object(incremental, 'snapshot_rows', fail_sql), redirect_stdout(io.StringIO()):
            outcome = self.shadow()
        self.assertIn('no_such_table', outcome.shadow['error'])
        self.assertEqual(outcome.effects['state']['mode'], 'shadow')      # the state is recorded: the transaction was never aborted


class LazyStub(eq.QdrantStub):
    """The stub takes its snapshot at the first query (the matching of an import, after its documents are stored)."""

    def __init__(self, conn, company_id):
        super().__init__(conn, company_id)
        self.guard = threading.Lock()

    def query(self, *args, **kwargs):
        with self.guard:
            if self.points is None:
                self.refresh()
        return super().query(*args, **kwargs)


class PipelineTests(ServerTestCase):
    def process(self, job):
        """An import with a Qdrant that answers (the real pipeline with the stub in place of the vector search)."""
        import ingest
        conn = connect()
        self.addCleanup(conn.close)
        with patch.object(ingest, 'upsert', lambda batch: len(batch)), patch.object(matcher, 'qdrant_query', LazyStub(conn, self.pipeline_company)):
            ingest.process_import(job['id'])

    def test_two_real_imports_with_the_flag_on_end_with_the_rows_of_a_full_run(self):
        """ingest -> matching of the worker's import path, no harness: the first run is full, the second incremental."""
        company, owner, boss = self.make_company('Pipeline')
        company_id = self.pipeline_company = company['company_id']
        self.call(boss, '/stock/tracked', 'PUT', {'phones': [kit.WATCHED]})
        stamps = {label: kit._stamp(30 - n) for n, label in enumerate({**kit.BATCH_ONE, **kit.BATCH_TWO})}
        scenario = kit.Scenario(company_id, owner, boss)
        with patch.dict(os.environ, {**ON, 'XM_INCREMENTAL_MAX_DIRTY': '1'}):
            kit._import(self, scenario, kit.BATCH_ONE, stamps)
            kit._import(self, scenario, kit.BATCH_TWO, stamps)
        with workspace_scope(company_id), connect() as conn:
            runs = [row['details'] for row in conn.execute(
                "SELECT details FROM xm.audit_events WHERE company_id=%s AND event_type='incremental_run' ORDER BY id", (company_id,)).fetchall()]
            state = conn.execute('SELECT * FROM xm.matching_state WHERE company_id=%s', (company_id,)).fetchone()
            rows = eq.match_rows(conn, company_id)
        self.assertEqual([(run['path'], run['reason']) for run in runs], [('full', 'no_state'), ('incremental', None)])
        self.assertIsNotNone(state['last_incremental_at'])
        with patch.dict(os.environ, REFERENCE):    # the same data, a full run
            with workspace_scope(company_id), patch('matcher.qdrant_query', LazyStub(connect(), company_id)):
                matcher.recompute_matches(company_id, source='import')
        with workspace_scope(company_id), connect() as conn:
            full = eq.match_rows(conn, company_id)
        self.assertTrue(rows)
        self.assertTrue(eq.compare(full, rows)['equal'], eq.compare(full, rows))


class SaturatedTopFiftyTests(PathsMixin, ServerTestCase):
    """More than 50 listings in a category: a new point enters a buyer's recorded top 50 and pushes the last one out."""

    def setUp(self):
        super().setUp()
        self.company, self.owner, self.boss = self.make_company('Saturated')
        self.company_id = self.company['company_id']
        self.scenario = kit.Scenario(self.company_id, self.owner, self.boss)
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [kit.WATCHED]})
        first = {f'listing_{n}': f'Dijual rumah Surabaya Barat LT {100 + n} Harga {1.5 + n / 100:.2f} M\nContact: Sales {kit.WATCHED if n % 6 == 0 else "0812345" + str(70000 + n)}'.replace('.', ',') for n in range(60)}
        first.update(buyer_a=f'Buyer request rumah Surabaya Barat LT 130 Budget 2 M\nContact: Rina {kit.WATCHED}',
                     buyer_b=f'Buyer request rumah Surabaya Barat LT 150 Budget 3 M\nContact: Joko 081234567893',
                     buyer_c=f'Buyer request rumah Surabaya Barat LT 110 Budget 2 M\nContact: Rina {kit.WATCHED}',
                     buyer_d=f'Buyer request rumah Surabaya Barat LT 160 Budget 4 M\nContact: Joko 081234567894',
                     buyer_e=f'Buyer request rumah Surabaya Barat LT 170 Budget 5 M\nContact: Joko 081234567895')
        kit._import(self, self.scenario, first, {label: kit._stamp(40 - n % 30) for n, label in enumerate(first)})
        with connect() as conn:
            self.since = conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']
        second = {'listing_near': f'Dijual rumah Surabaya Barat LT 130 Harga 1,9 M\nContact: Budi {kit.WATCHED}',
                  'listing_far': f'Dijual rumah Surabaya Barat LT 400 Harga 9 M\nContact: Budi {kit.WATCHED}',
                  'buyer_f': f'Buyer request rumah Surabaya Barat LT 140 Budget 2,5 M\nContact: Rina {kit.WATCHED}'}
        kit._import(self, self.scenario, second, {label: kit._stamp(5 - n) for n, label in enumerate(second)})
        self.scenario.ids.update({label: kit.document_id(self.company_id, text) for label, text in second.items()})
        self.ids = self.scenario.ids
        patcher = patch.dict(os.environ, {'XM_INCREMENTAL_MAX_DIRTY': '0.5'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_new_point_enters_the_recorded_top_fifty(self):
        """Qdrant learns the new listings with the upload: the recorded hits get them by local cosine, as Qdrant would rank them."""
        outcome = self.compare_paths(grows=True)
        self.assertIncremental(outcome)
        self.assertGreater(outcome.run['hits_adjusted'], 0)      # the insertion path ran for some clean buyer
        self.assertGreater(outcome.run['new_points'], 0)
        verdict = eq.compare(outcome.full['rows'], outcome.candidate['rows'])
        # No pair appears or vanishes. What can differ is the documented deviation: an old clean pair whose hit the new point
        # pushed out of a top 50 keeps the semantic score it had until the next full run; the dirty groups are exact.
        self.assertEqual((verdict['only_in_a'], verdict['only_in_b']), (0, 0), verdict['examples'])
        self.assertEqual(verdict['changed'], verdict['semantic_only']['count'] + verdict['semantic_and_status'], verdict['examples'])
        dirty = {self.ids['listing_near'], self.ids['listing_far']}
        changed = {key for key in outcome.full['rows'] if outcome.full['rows'][key] != outcome.candidate['rows'].get(key)}
        self.assertFalse({key for key in changed if key[1] in dirty or key[0] == self.ids['buyer_f']}, 'a dirty group differs from a full run')
        # the near copy of buyer A's own text is in A's recorded top 50 afterwards
        near = [row for key, row in outcome.candidate['rows'].items() if key[1] == self.ids['listing_near']]
        self.assertTrue(near)
        self.assertTrue(any(row['semantic_score'] != 50.0 for row in near))

    def test_with_qdrant_unchanged_the_difference_is_zero(self):
        outcome = self.compare_paths(grows=False)
        self.assertIncremental(outcome)
        self.assertTrue(eq.compare(outcome.full['rows'], outcome.candidate['rows'])['equal'])


class HitsAdjusterTests(unittest.TestCase):
    def point(self, ident, categories=('house',), kind='sale', vector=(1.0, 0.0)):
        return incremental.NewPoint(ident, frozenset(categories), kind, list(vector))

    def request(self, kind='sale'):
        return {'normalized_text': 'rumah surabaya', 'transaction_type': kind, 'categories': ['house']}

    def adjust(self, points, recorded, kind='sale'):
        with patch.object(incremental, 'embed', lambda text: [1.0, 0.0]):
            return incremental.HitsAdjuster(points).adjust(self.request(kind), recorded)

    def test_a_better_point_is_inserted_in_score_order_and_the_last_hit_leaves(self):
        recorded = [('house', [(f'old{i}', 0.9 - i * 0.01) for i in range(50)])]
        hits, changed = self.adjust([self.point('new', vector=(0.95, 0.0))], recorded)
        pairs = hits[0][1]
        self.assertTrue(changed)
        self.assertEqual(len(pairs), 50)
        self.assertEqual(pairs[0][0], 'new')
        self.assertNotIn('old49', [pid for pid, _ in pairs])
        self.assertEqual([score for _, score in pairs], sorted((score for _, score in pairs), reverse=True))

    def test_a_worse_point_does_not_enter_a_full_list_but_enters_a_short_one(self):
        full = [('house', [(f'old{i}', 0.9 - i * 0.01) for i in range(50)])]
        self.assertEqual(self.adjust([self.point('low', vector=(0.1, 0.0))], full), (full, False))
        short = [('house', [('old', 0.9)])]
        hits, changed = self.adjust([self.point('low', vector=(0.1, 0.0))], short)
        self.assertTrue(changed)
        self.assertEqual([pid for pid, _ in hits[0][1]], ['old', 'low'])

    def test_a_point_that_is_recorded_already_is_not_added_twice(self):
        recorded = [('house', [('same', 0.5), ('other', 0.4)])]
        self.assertEqual(self.adjust([self.point('same')], recorded), (recorded, False))

    def test_the_filters_of_the_query_apply(self):
        recorded = [('house', [('old', 0.2)])]
        for point in (self.point('apartment', categories=('apartment',)), self.point('rent', kind='rent')):
            self.assertEqual(self.adjust([point], recorded), (recorded, False), point.id)
        hits, changed = self.adjust([self.point('unknown', kind='unknown'), self.point('both', kind='both')], recorded)
        self.assertEqual(sorted(pid for pid, _ in hits[0][1]), ['both', 'old', 'unknown'])
        # the buyer who wants to rent sees rent, both and unknown, not sale
        rent, _ = self.adjust([self.point('sale'), self.point('rent', kind='rent')], recorded, kind='rent')
        self.assertEqual(sorted(pid for pid, _ in rent[0][1]), ['old', 'rent'])

    def test_a_buyer_without_a_category_takes_every_point(self):
        hits, changed = self.adjust([self.point('any', categories=('apartment',))], [(None, [('old', 0.2)])])
        self.assertTrue(changed)
        self.assertEqual(sorted(pid for pid, _ in hits[0][1]), ['any', 'old'])

    def test_no_points_no_change(self):
        recorded = [('house', [('old', 0.2)])]
        self.assertEqual(incremental.HitsAdjuster([]).adjust(self.request(), recorded), (recorded, False))


class DigestTests(IncrementalCase):
    def test_digests_of_consecutive_ranges_add_up(self):
        with workspace_scope(self.company_id), connect() as conn:
            moments = [row['created_at'] for row in conn.execute(
                'SELECT DISTINCT created_at FROM xm.documents WHERE company_id=%s ORDER BY created_at', (self.company_id,)).fetchall()]
            middle, last = moments[len(moments) // 2], moments[-1]
            whole = incremental.membership_digest(conn, self.company_id, last)
            head = incremental.membership_digest(conn, self.company_id, middle)
            tail = incremental.membership_digest(conn, self.company_id, last, after=middle)
        self.assertEqual(tuple(a + b for a, b in zip(head, tail)), whole)
        self.assertGreater(whole[0], head[0])

    def test_the_digest_sees_state_changes_but_not_entity_assignment(self):
        with workspace_scope(self.company_id), connect() as conn:
            last = conn.execute('SELECT max(created_at) AS m FROM xm.documents WHERE company_id=%s', (self.company_id,)).fetchone()['m']
            before = incremental.membership_digest(conn, self.company_id, last)
            conn.execute('UPDATE xm.documents SET entity_id=NULL, qdrant_point_id=gen_random_uuid() WHERE company_id=%s', (self.company_id,))
            self.assertEqual(incremental.membership_digest(conn, self.company_id, last), before)
            conn.execute("UPDATE xm.documents SET review_status='review' WHERE id=%s", (uuid.UUID(self.ids['listing_monitored']),))
            self.assertNotEqual(incremental.membership_digest(conn, self.company_id, last), before)
            conn.rollback()


class NightlyTests(ServerTestCase):
    NIGHT = datetime(2026, 12, 4, 2, 30, tzinfo=WIB)

    def setUp(self):
        super().setUp()
        self.company, self.owner, self.boss = self.make_company('Nightly')
        self.company_id = self.company['company_id']
        self.calls = []
        for patcher in (patch.dict(os.environ, ON), patch('matcher.recompute_matches', self.recorded)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def recorded(self, company_id=None, *args, **kwargs):
        self.calls.append((company_id, kwargs.get('source')))
        return 0

    def state(self, incremental_after_full=True, **extra):
        with connect() as conn:
            conn.execute('''INSERT INTO xm.matching_state(company_id, watermark_at, fingerprint, membership_digest, last_full_at, last_incremental_at, nightly_attempt_at)
                            VALUES (%s, now(), 'f', '0:0:0', now() - interval '3 hours', %s, %s)
                            ON CONFLICT (company_id) DO UPDATE SET last_full_at=EXCLUDED.last_full_at, last_incremental_at=EXCLUDED.last_incremental_at,
                                                                   nightly_attempt_at=EXCLUDED.nightly_attempt_at''',
                         (self.company_id, datetime.now(WIB) - timedelta(hours=1) if incremental_after_full else datetime.now(WIB) - timedelta(hours=5),
                          extra.get('attempt')))
            conn.commit()

    def test_the_window_is_one_to_five_in_jakarta(self):
        for hour, inside in ((0, False), (1, True), (3, True), (4, True), (5, False), (13, False)):
            self.assertEqual(worker.in_nightly_window(datetime(2026, 12, 4, hour, 59, tzinfo=WIB)), inside, hour)
        # the same instant seen from UTC: 19:30 UTC is 02:30 WIB
        self.assertTrue(worker.in_nightly_window(datetime(2026, 12, 3, 19, 30, tzinfo=__import__('datetime').timezone.utc)))
        self.assertEqual(worker.night_start(self.NIGHT), datetime(2026, 12, 4, 1, 0, tzinfo=WIB))

    def test_it_runs_one_full_recompute_of_the_company_when_due_and_only_once_a_night(self):
        self.state()
        self.assertTrue(worker.process_nightly(self.NIGHT))
        self.assertEqual(self.calls, [(self.company_id, 'recompute')])
        self.assertFalse(worker.process_nightly(self.NIGHT + timedelta(minutes=5)))
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(worker.process_nightly(self.NIGHT + timedelta(days=1)))     # next night: still no full run since
        self.assertEqual(len(self.calls), 2)

    def test_it_does_nothing_unless_the_flag_is_on(self):
        self.state()
        for value in ('', 'off', 'shadow'):
            with patch.dict(os.environ, {'XM_INCREMENTAL_MATCHING': value}):
                self.assertFalse(worker.process_nightly(self.NIGHT), value)
        self.assertEqual(self.calls, [])

    def test_it_does_nothing_outside_the_window(self):
        self.state()
        for hour in (0, 5, 12, 23):
            self.assertFalse(worker.process_nightly(self.NIGHT.replace(hour=hour)), hour)
        self.assertEqual(self.calls, [])

    def test_it_needs_an_incremental_run_since_the_last_full_one(self):
        self.state(incremental_after_full=False)
        self.assertFalse(worker.process_nightly(self.NIGHT))
        with connect() as conn:
            conn.execute('UPDATE xm.matching_state SET last_incremental_at=NULL WHERE company_id=%s', (self.company_id,))
            conn.commit()
        self.assertFalse(worker.process_nightly(self.NIGHT))
        self.assertEqual(self.calls, [])

    def test_it_skips_a_company_with_a_queued_or_running_job(self):
        self.state()
        with connect() as conn:
            job = conn.execute('INSERT INTO xm.maintenance_jobs(id, company_id, status) VALUES (gen_random_uuid(), %s, %s) RETURNING id',
                               (self.company_id, 'queued')).fetchone()['id']
            conn.commit()
        for status in ('queued', 'processing'):
            with connect() as conn:
                conn.execute('UPDATE xm.maintenance_jobs SET status=%s WHERE id=%s', (status, job))
                conn.commit()
            self.assertFalse(worker.process_nightly(self.NIGHT), status)
        with connect() as conn:
            conn.execute("UPDATE xm.maintenance_jobs SET status='completed' WHERE id=%s", (job,))
            conn.commit()
        self.assertEqual(self.calls, [])
        self.assertTrue(worker.process_nightly(self.NIGHT))

    def test_it_skips_a_company_whose_lease_is_held(self):
        self.state()
        lease = worker.try_lease(self.company_id)
        try:
            self.assertFalse(worker.process_nightly(self.NIGHT))
        finally:
            lease.release()
        self.assertEqual(self.calls, [])
        with connect() as conn:    # skipped for the lease: not counted as tonight's attempt
            self.assertIsNone(conn.execute('SELECT nightly_attempt_at FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone()['nightly_attempt_at'])
        self.assertTrue(worker.process_nightly(self.NIGHT))

    def test_a_failing_recompute_is_tried_once_a_night_and_releases_the_lease(self):
        self.state()
        with patch('matcher.recompute_matches', side_effect=RuntimeError('boom')) as failing, redirect_stdout(io.StringIO()):
            self.assertTrue(worker.process_nightly(self.NIGHT))
            self.assertFalse(worker.process_nightly(self.NIGHT + timedelta(minutes=10)))
        self.assertEqual(failing.call_count, 1)
        lease = worker.try_lease(self.company_id)
        self.assertIsNotNone(lease)
        lease.release()

    def test_the_lane_checks_at_most_every_few_minutes_and_survives_errors(self):
        self.state()
        worker._next_nightly_check = 0.0
        with patch.object(worker, 'process_nightly', side_effect=RuntimeError('db down')) as failing, redirect_stdout(io.StringIO()):
            self.assertFalse(worker.nightly_tick())
            self.assertFalse(worker.nightly_tick())     # rate limited
        self.assertEqual(failing.call_count, 1)
        worker._next_nightly_check = 0.0


class HarnessTests(IncrementalCase):
    def test_replay_runs_the_incremental_candidate_end_to_end_and_reports_the_path(self):
        before = self.committed()
        result = eq.replay(self.company_id, since=self.scenario.since, candidate='incremental', qdrant='stub', groups=True)
        self.assertTrue(result['equal'], json.dumps(result['comparisons']['candidate_vs_full'], indent=1, default=str)[:3000])
        self.assertEqual(result['candidate_path'], {'path': 'incremental', 'reason': None})
        self.assertEqual([(run['name'], run.get('path'), run.get('reason')) for run in result['runs']],
                         [('baseline', 'full', 'no_state'), ('candidate', 'incremental', None), ('full', None, None)])
        self.assertEqual(result['runs'][1]['env'], ON)
        self.assertEqual(self.committed(), before)

    def test_replay_names_the_fallback_the_candidate_took(self):
        with patch.dict(os.environ, {'XM_INCREMENTAL_MAX_DIRTY': '0.1'}):
            result = eq.replay(self.company_id, since=self.scenario.since, candidate='incremental', qdrant='stub')
        self.assertTrue(result['equal'])
        self.assertEqual(result['candidate_path'], {'path': 'full', 'reason': 'dirty_over_limit'})

    def test_replay_with_the_shadow_candidate_audits_and_stays_equal(self):
        result = eq.replay(self.company_id, since=self.scenario.since, candidate='shadow', qdrant='stub')
        self.assertTrue(result['equal'])
        audit = [event for run in result['runs'] if run['name'] == 'candidate' for event in run['audit']]
        self.assertTrue(any(event['event_type'] == 'incremental_shadow' and event.get('equal') for event in audit), audit)

    def test_the_command_line_takes_env_for_the_candidate_and_for_all_runs(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = eq.main(['--company', self.company_id, '--scenario', 'replay', '--since', self.scenario.since.isoformat(),
                            '--candidate', 'incremental', '--qdrant', 'stub', '--env', 'XM_INCREMENTAL_MAX_DIRTY=0.1',
                            '--env-all', 'XM_MATCHING_QDRANT_THREADS=1'])
        self.assertEqual(code, 0)
        summary = json.loads(out.getvalue())
        candidate = next(run for run in summary['runs'] if run['name'] == 'candidate')
        self.assertEqual(candidate['env'], {'XM_INCREMENTAL_MATCHING': 'on', 'XM_MATCHING_QDRANT_THREADS': '1', 'XM_INCREMENTAL_MAX_DIRTY': '0.1'})
        self.assertEqual(summary['runs'][0]['env'], {'XM_INCREMENTAL_MATCHING': 'on', 'XM_MATCHING_QDRANT_THREADS': '1'})
        self.assertEqual(summary['runs'][2]['env'], {'XM_MATCHING_QDRANT_THREADS': '1'})

    def test_the_legacy_matcher_is_refused_on_konig_and_full_runs_are_forced_fast(self):
        with self.assertRaises(ValueError):
            eq.replay('xm', since='2026-01-01T00:00:00+00:00', candidate='legacy')
        session = eq.Session('xm')
        self.assertEqual(session._guard_legacy('full', {}), ({'XM_MATCHING_FAST': '1'}, True))
        self.assertEqual(session._guard_legacy('full', {'XM_INCREMENTAL_MATCHING': 'on'}), ({'XM_INCREMENTAL_MATCHING': 'on'}, False))
        self.assertEqual(session._guard_legacy('full', {'XM_MATCHING_FAST': '1'}), ({'XM_MATCHING_FAST': '1'}, False))
        with self.assertRaises(ValueError):
            session._guard_legacy('full', {'XM_MATCHING_FAST': '0'})
        self.assertEqual(eq.Session('other')._guard_legacy('full', {}), ({}, False))

    def committed(self):
        with workspace_scope(self.company_id), connect() as conn:
            return (conn.execute('SELECT count(*) AS n FROM xm.matches WHERE company_id=%s', (self.company_id,)).fetchone()['n'],
                    conn.execute('SELECT count(*) AS n FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone()['n'],
                    conn.execute('SELECT count(*) AS n FROM xm.audit_events WHERE company_id=%s', (self.company_id,)).fetchone()['n'])


if __name__ == '__main__':
    unittest.main()


class RaceTests(IncrementalCase):
    """The state a run records must never claim more than the run matched."""

    def test_a_document_approved_while_a_run_is_matching_is_seen_by_the_next_run(self):
        """READ COMMITTED: the edit commits after the run read its documents. A digest taken after the run would absorb it."""
        listing = uuid.UUID(self.ids['listing_external_2'])
        real, fired = eq.QdrantStub.query, []

        def prepare(session):
            session.conn.execute("UPDATE xm.documents SET review_status='review' WHERE id=%s", (listing,))

        def approve_on_first_query(stub, *args, **kwargs):
            if not fired:
                fired.append(1)
                stub.conn.execute("UPDATE xm.documents SET review_status='auto' WHERE id=%s", (listing,))
            return real(stub, *args, **kwargs)
        with patch.object(eq.QdrantStub, 'query', approve_on_first_query), patch.dict(os.environ, {'XM_MATCHING_QDRANT_THREADS': '1'}):
            outcome = self.compare_paths(restore=['buyer_new'], prepare=prepare)
        self.assertTrue(fired, 'the edit never ran')
        self.assertFull(outcome, 'membership_changed')
        self.assertSame(outcome)
        self.assertNotEqual(eq.compare(outcome.base['rows'], outcome.full['rows'])['equal'], True)


class LimitedRunTests(IncrementalCase):
    def test_a_full_run_with_a_limit_records_no_state_and_drops_the_old_one(self):
        seen = {}

        def after_baseline(session):
            seen['state'] = session.conn.execute('SELECT count(*) AS n FROM xm.matching_state WHERE company_id=%s', (self.company_id,)).fetchone()['n']
            seen['hits'] = session.conn.execute('SELECT count(*) AS n FROM xm.matching_hits WHERE company_id=%s', (self.company_id,)).fetchone()['n']
        outcome = self.compare_paths(limit=1, after_baseline=after_baseline)
        self.assertEqual(seen, {'state': 0, 'hits': 0})
        self.assertFull(outcome, 'no_state')       # not an incremental run on top of the truncated rows
        self.assertSame(outcome)

    def test_a_limited_run_removes_the_state_an_unlimited_one_left(self):
        with eq.Session(self.company_id, 'stub') as session:
            session.ensure_state_tables()
            session.reset_state()
            session.refresh_qdrant()
            session.run('first', ON, source='import')
            count = 'SELECT count(*) AS n FROM xm.matching_state WHERE company_id=%s'
            self.assertEqual(session.conn.execute(count, (self.company_id,)).fetchone()['n'], 1)
            session.run('limited', ON, source='recompute', limit_per_request=1)
            self.assertEqual(session.conn.execute(count, (self.company_id,)).fetchone()['n'], 0)
            hits = session.conn.execute('SELECT count(*) AS n FROM xm.matching_hits WHERE company_id=%s', (self.company_id,)).fetchone()['n']
            self.assertEqual(hits, 0)


class TieTests(unittest.TestCase):
    """A new point that ties the cut of a full top 50 is not guessed: the buyer is matched against live Qdrant."""
    LAST = 0.9 - 49 * 0.01

    def adjuster(self, *scores):
        points = [incremental.NewPoint(f'new{n}', frozenset(['house']), 'sale', [score, 0.0]) for n, score in enumerate(scores)]
        return incremental.HitsAdjuster(points)

    def check(self, *scores):
        recorded = [('house', [(f'old{i}', 0.9 - i * 0.01) for i in range(50)])]
        request = {'normalized_text': 'rumah surabaya', 'transaction_type': 'sale', 'categories': ['house']}
        with patch.object(incremental, 'embed', lambda text: [1.0, 0.0]):
            return self.adjuster(*scores).check(request, recorded)

    def test_a_point_equal_to_the_last_hit_is_a_tie(self):
        for score in (self.LAST, self.LAST + 1e-8, self.LAST - 1e-8):
            with self.subTest(score=score):
                self.assertTrue(self.check(score)[2])

    def test_a_point_clearly_above_or_below_the_cut_is_not(self):
        hits, changed, tie = self.check(self.LAST + 0.05)
        self.assertEqual((changed, tie), (True, False))
        self.assertEqual(len(hits[0][1]), 50)
        self.assertEqual(self.check(self.LAST - 0.05)[1:], (False, False))

    def test_two_new_points_that_tie_at_the_cut_are_a_tie(self):
        recorded = [('house', [(f'old{i}', 0.9 - i * 0.001) for i in range(49)])]   # 49 hits: one slot is free
        request = {'normalized_text': 'rumah surabaya', 'transaction_type': 'sale', 'categories': ['house']}
        with patch.object(incremental, 'embed', lambda text: [1.0, 0.0]):
            self.assertTrue(self.adjuster(0.3, 0.3).check(request, recorded)[2])       # slot 50 and 51 are equal
            self.assertFalse(self.adjuster(0.3, 0.2).check(request, recorded)[2])      # the better one fits, the other is far below

    def test_a_short_list_has_no_cut(self):
        recorded = [('house', [('old', 0.5)])]
        request = {'normalized_text': 'rumah surabaya', 'transaction_type': 'sale', 'categories': ['house']}
        with patch.object(incremental, 'embed', lambda text: [1.0, 0.0]):
            self.assertEqual(self.adjuster(0.5).check(request, recorded)[1:], (True, False))

    def test_a_clean_buyer_with_a_tie_is_recomputed_live_and_reported_dirty(self):
        from types import SimpleNamespace
        requests = [{'id': 'b1', 'normalized_text': 'x', 'transaction_type': 'sale'},
                    {'id': 'b2', 'normalized_text': 'x', 'transaction_type': 'sale'}]
        tied = incremental.Recorded(hits=[('house', [(f'old{i}', 0.9 - i * 0.01) for i in range(50)])])
        safe = incremental.Recorded(hits=[('house', [(f'old{i}', 0.99 - i * 0.001) for i in range(50)])])    # the cut is far above the point
        prep = SimpleNamespace(requests=requests, listings=[], ctx=None, index=None, location_index=None)
        asked = []

        def live(rows):
            asked.append([row['id'] for row in rows])
            return iter(['live'] * len(rows))
        point = incremental.NewPoint('new', frozenset(['house']), 'sale', [self.LAST, 0.0])
        with patch.object(incremental, 'embed', lambda text: [1.0, 0.0]), patch.object(matcher, 'match_request', lambda *a: []), \
                patch.object(matcher, 'rank_candidates', lambda candidates, limit: []):
            result = incremental.compute_incremental(prep, {'b1': tied, 'b2': safe}, [point], set(), set(), live, progress.NoProgress())
        self.assertEqual(asked, [['b1']])
        self.assertEqual(result.dirty_buyers, {'b1'})
        self.assertEqual(result.hits, {'b1': 'live'})
        self.assertEqual((result.stats['tie_buyers'], result.stats['hits_adjusted']), (1, 0))


class InputsGuardTests(unittest.TestCase):
    def test_every_table_the_matching_code_reads_is_covered_by_the_state(self):
        """The fingerprint hashes app_preferences, match_settings, glossary, location_indexes and tracked_sales, the digest
        hashes documents, and matches has its own digest. A matching module that reads another table adds an input
        the incremental run does not watch: add it to ``compute_fingerprint`` or the digest, then to this list."""
        import re
        from pathlib import Path
        covered = {'app_preferences', 'match_settings', 'glossary', 'location_indexes', 'tracked_sales', 'documents', 'matches',
                   'raw_messages',           # joined for the message date (the window is in the fingerprint) and its text
                   'audit_events', 'maintenance_jobs',      # written / read for bookkeeping, not an input of a pair
                   'matching_state', 'matching_hits', 'workspace_id'}
        folder = Path(incremental.__file__).parent
        found = {}
        for name in ('matcher.py', 'matching_rules.py', 'matching_scope.py', 'location_index.py', 'analysis_window.py', 'search_terms.py',
                     'matching_incremental.py'):
            for table in set(re.findall(r'\bxm\.([a-z_]+)', (folder / name).read_text(encoding='utf-8'))):
                found.setdefault(table, []).append(name)
        self.assertEqual({table: files for table, files in found.items() if table not in covered}, {})

    def test_the_code_hash_covers_what_a_qdrant_point_is(self):
        for name in ('qdrant.py', 'reindex.py', 'entities.py'):
            self.assertIn(name, incremental.CODE_FILES)
