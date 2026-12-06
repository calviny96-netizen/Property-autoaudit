"""The matching equivalence harness: comparison, the Qdrant stand-in and the rolled-back full and replay scenarios."""
import io
import json
import os
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import matching_equivalence as eq
from harness import ServerTestCase
import equivalence_scenario as scenario_kit


def row(score=80.0, semantic=50.0, status='hot', explanation='[]', **extra):
    return {'score': score, 'location_score': 100.0, 'land_score': 100.0, 'building_score': 0.0, 'price_score': 90.0,
            'semantic_score': semantic, 'explanation': explanation, 'status': status, **extra}


class CompareTests(unittest.TestCase):
    def test_identical_snapshots(self):
        a = {('b1', 'l1'): row(), ('b1', 'l2'): row(70.0, status='warm')}
        result = eq.compare(a, {key: dict(value) for key, value in a.items()})
        self.assertTrue(result['equal'])
        self.assertEqual((result['identical'], result['only_in_a'], result['only_in_b'], result['changed']), (2, 0, 0, 0))

    def test_only_in_a_only_in_b_and_changed_are_counted_and_sorted(self):
        a = {('b1', 'l1'): row(), ('b2', 'l1'): row(), ('b3', 'l1'): row(), ('b4', 'l1'): row()}
        b = {('b1', 'l1'): row(), ('b3', 'l1'): row(status='warm'), ('b9', 'l9'): row(), ('b0', 'l0'): row()}
        result = eq.compare(a, b)
        self.assertFalse(result['equal'])
        self.assertEqual((result['only_in_a'], result['only_in_b'], result['changed'], result['identical']), (2, 2, 1, 1))
        self.assertEqual([e['key'] for e in result['examples']['only_in_a']], [['b2', 'l1'], ['b4', 'l1']])
        self.assertEqual([e['key'] for e in result['examples']['only_in_b']], [['b0', 'l0'], ['b9', 'l9']])
        self.assertEqual(result['examples']['changed'][0]['fields'], {'status': ['hot', 'warm']})
        self.assertEqual(result['changed_by_fields'], {'status': 1})
        self.assertEqual(result['semantic_only']['count'], 0)

    def test_semantic_only_differences_and_the_score_delta_they_explain(self):
        a = {('b1', 'l1'): row(80.0, 50.0), ('b2', 'l1'): row(80.0, 50.0), ('b3', 'l1'): row(80.0, 50.0), ('b4', 'l1'): row(80.0, 50.0)}
        b = {('b1', 'l1'): row(80.25, 55.0),            # 5 points of semantic, 0.25 of score: explained
             ('b2', 'l1'): row(80.0, 75.0),             # score capped: still explained (no move)
             ('b3', 'l1'): row(83.0, 51.0),             # the score moved by more than the semantic score did
             ('b4', 'l1'): row(80.25, 55.0, status='warm')}  # status moved as well: not semantic-only
        result = eq.compare(a, b)
        self.assertEqual(result['changed'], 4)
        self.assertEqual(result['semantic_only'], {'count': 3, 'score_delta_explained': 2, 'score_delta_unexplained': 1,
                                                   'score_delta_min': 0.0, 'score_delta_max': 3.0})
        self.assertEqual(result['semantic_and_status'], 1)
        self.assertEqual([e['key'] for e in result['examples']['semantic_unexplained']], [['b3', 'l1']])
        self.assertEqual(result['changed_by_fields'], {'score+semantic_score': 2, 'score+semantic_score+status': 1, 'semantic_score': 1})

    def test_a_score_change_without_a_semantic_change_is_not_semantic(self):
        result = eq.compare({('b', 'l'): row(80.0)}, {('b', 'l'): row(81.0)})
        self.assertEqual((result['changed'], result['semantic_only']['count']), (1, 0))

    def test_explanation_difference_is_reported(self):
        result = eq.compare({('b', 'l'): row(explanation='["x"]')}, {('b', 'l'): row(explanation='["y"]')})
        self.assertEqual(result['examples']['changed'][0]['fields'], {'explanation': ['["x"]', '["y"]']})

    def test_long_values_are_cut_around_the_first_difference(self):
        common = 'x' * 1000
        a, b = {('b', 'l'): row(explanation=common + 'one' + common)}, {('b', 'l'): row(explanation=common + 'two' + common)}
        left, right = eq.compare(a, b)['examples']['changed'][0]['fields']['explanation']
        self.assertIn('one', left)
        self.assertIn('two', right)
        self.assertLess(max(len(left), len(right)), 260)
        self.assertEqual(eq._short_pair('abc', 'abd'), ('abc', 'abd'))
        self.assertEqual(eq._short_pair(1.5, 2.5), ('1.5', '2.5'))

    def test_examples_are_limited(self):
        a = {(f'b{i}', 'l'): row() for i in range(20)}
        result = eq.compare(a, {}, examples=3)
        self.assertEqual((result['only_in_a'], len(result['examples']['only_in_a'])), (20, 3))

    def test_flags_set_exactly_the_given_flags_and_restore(self):
        with patch.dict(os.environ, {'XM_MATCHING_FAST': '1', 'XM_INCREMENTAL_MATCHING': 'shadow', 'OTHER_FLAG': 'x'}):
            with eq.flags({'XM_INCREMENTAL_MATCHING': 'on'}):
                self.assertEqual(os.environ['XM_MATCHING_FAST'], '0')  # not named: the legacy engine, not the default
                self.assertEqual(os.environ['XM_INCREMENTAL_MATCHING'], 'on')
            with eq.flags():
                self.assertNotIn('XM_INCREMENTAL_MATCHING', os.environ)
            self.assertEqual((os.environ['XM_MATCHING_FAST'], os.environ['XM_INCREMENTAL_MATCHING'], os.environ['OTHER_FLAG']),
                             ('1', 'shadow', 'x'))

    def test_the_shared_connection_never_commits_or_closes(self):
        class Fake:
            closed, committed = False, 0
            def commit(self): self.committed += 1
            def close(self): self.closed = True
            def execute(self, sql): return sql
        fake = Fake()
        shared = eq._SharedConnection(fake)
        with shared as conn:
            conn.commit()
            self.assertEqual(conn.execute('SELECT 1'), 'SELECT 1')
        self.assertEqual((fake.committed, fake.closed), (0, False))

    def test_cli_environment_pairs(self):
        self.assertEqual(eq._parse_env(['A=1', 'B=x=y']), {'A': '1', 'B': 'x=y'})
        with self.assertRaises(SystemExit):
            eq._parse_env(['broken'])


class ScenarioCase(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.scenario = scenario_kit.build(self)
        self.company_id = self.scenario.company_id

    def committed_state(self):
        from db import connect
        from tenant import workspace_scope
        with workspace_scope(self.company_id), connect() as conn:
            matches = conn.execute('SELECT id::text FROM xm.matches WHERE company_id=%s ORDER BY id', (self.company_id,)).fetchall()
            groups = conn.execute('SELECT group_id::text FROM xm.document_groups WHERE company_id=%s ORDER BY group_id', (self.company_id,)).fetchall()
            documents = conn.execute('SELECT count(*) FILTER (WHERE active) a, count(*) n FROM xm.documents WHERE company_id=%s', (self.company_id,)).fetchone()
            events = conn.execute('SELECT count(*) n FROM xm.audit_events WHERE company_id=%s', (self.company_id,)).fetchone()
            return matches, groups, dict(documents), dict(events)


class StubTests(ScenarioCase):
    def stub(self):
        from db import connect
        from tenant import workspace_scope
        with workspace_scope(self.company_id):
            conn = connect()
        self.addCleanup(conn.close)
        stub = eq.QdrantStub(conn, self.company_id)
        stub.refresh()
        return stub

    def test_points_are_the_active_documents_inside_the_window(self):
        stub = self.stub()
        docs = {point['doc'] for point in stub.points}
        ids = self.scenario.ids
        for label in ('buyer_monitored', 'listing_monitored', 'listing_external_copy', 'lower_id_copy', 'buyer_no_category'):
            self.assertIn(ids[label], docs, label)
        for label in ('listing_old', 'buyer_old'):  # stored as documents, never upserted
            self.assertIsNotNone(ids[label], label)
            self.assertNotIn(ids[label], docs, label)

    def test_query_filters_orders_and_caps_like_qdrant(self):
        stub = self.stub()
        ids = self.scenario.ids
        vector = next(point['vector'] for point in stub.points if point['doc'] == ids['listing_monitored'])
        hits = stub.query(vector, document_type='property_listing', category='house', limit=150, transaction_types=['sale', 'unknown'])
        found = [hit['payload']['postgres_id'] for hit in hits]
        self.assertTrue(all(hit['payload'].keys() == {'postgres_id'} for hit in hits))
        self.assertEqual([hit['score'] for hit in hits], sorted((hit['score'] for hit in hits), reverse=True))
        # The text itself and its copy with another id score 1.0. Equal scores are ordered by point id, which for
        # a document is derived from its (random) id: the pair is known, its order is not.
        self.assertEqual(set(found[:2]), {ids['lower_id_copy'], ids['listing_monitored']})
        self.assertEqual([(-hit['score'], hit['id']) for hit in hits], sorted((-hit['score'], hit['id']) for hit in hits))
        self.assertAlmostEqual(hits[0]['score'], 1.0, places=5)
        self.assertNotIn(ids['listing_rent'], found)          # rent-only listing: not in the sale transaction types
        self.assertNotIn(ids['buyer_new'], found)             # other document type
        self.assertNotIn(ids['listing_old'], found)           # outside the window
        rent = [hit['payload']['postgres_id'] for hit in stub.query(vector, 'property_listing', 'house', 150, ['rent', 'unknown'])]
        self.assertIn(ids['listing_rent'], rent)
        self.assertEqual(stub.query(vector, 'property_listing', 'apartment', 150), [])
        self.assertEqual(len(stub.query(vector, 'property_listing', None, limit=3)), 3)
        self.assertEqual(stub.calls, 4)

    def test_limit_is_capped_at_fifty(self):
        stub = eq.QdrantStub(None)
        stub.points = [{'point': f'{i:04}', 'doc': f'd{i}', 'type': 'property_listing', 'categories': {'house'},
                        'transaction_type': 'sale', 'vector': [1.0, 0.0]} for i in range(80)]
        hits = stub.query([1.0, 0.0], 'property_listing', 'house', limit=150)
        self.assertEqual(len(hits), 50)
        self.assertEqual([hit['id'] for hit in hits], [f'{i:04}' for i in range(50)])  # equal scores: point id order

    def test_inactive_documents_are_not_points(self):
        from db import connect
        from tenant import workspace_scope
        with workspace_scope(self.company_id), connect() as conn:
            conn.execute('UPDATE xm.documents SET active=false WHERE id=%s', (self.scenario.ids['listing_new'],))
            conn.commit()
        self.assertNotIn(self.scenario.ids['listing_new'], {point['doc'] for point in self.stub().points})


class EquivalenceTests(ScenarioCase):
    def test_full_vs_full_with_the_stub_has_no_difference_and_is_rolled_back(self):
        import db, matcher, qdrant
        originals = (db.connect, matcher.connect, matcher.qdrant_query, qdrant.query)
        before = self.committed_state()
        result = eq.full_vs_full(self.company_id, qdrant='stub', groups=True)
        self.assertEqual((db.connect, matcher.connect, matcher.qdrant_query, qdrant.query), originals)  # patches are gone
        self.assertTrue(result['equal'], json.dumps(result['comparisons'], indent=1)[:3000])
        first, second = result['runs']
        self.assertGreater(first['rows'], 5)
        self.assertEqual(first['rows'], second['rows'])
        for part in result['comparisons']['full_1_vs_full_2'].values():
            if isinstance(part, dict):
                self.assertEqual(part['changed'] + part['only_in_a'] + part['only_in_b'], 0)
        self.assertGreater(result['comparisons']['full_1_vs_full_2']['group_matches']['rows_a'], 0)
        self.assertEqual(self.committed_state(), before)

    def test_the_scenario_has_semantic_hits_from_the_stub(self):
        with eq.Session(self.company_id, 'stub') as session:
            session.refresh_qdrant()
            with_stub = session.run('stub')
            with patch('matcher.qdrant_query', lambda *args, **kwargs: []):
                without = session.run('none')
        result = eq.compare(without['rows'], with_stub['rows'])
        self.assertGreater(result['semantic_only']['count'], 0)
        self.assertEqual(result['semantic_only']['score_delta_unexplained'], 0)

    def test_replay_of_the_legacy_engine_has_no_difference(self):
        before = self.committed_state()
        result = eq.replay(self.company_id, since=self.scenario.since, candidate='legacy', qdrant='stub', groups=True)
        self.assertEqual(result['documents_hidden'], 8)  # batch two (7, two of them old) and the lowest-id copy
        self.assertEqual([run['name'] for run in result['runs']], ['baseline', 'candidate', 'full'])
        self.assertTrue(result['equal'], json.dumps(result['comparisons']['candidate_vs_full'], indent=1)[:3000])
        # The replayed upload must change the matches, or the replay proves nothing.
        baseline = result['comparisons']['baseline_vs_full']['matches']
        self.assertGreater(baseline['only_in_a'], 0)
        self.assertEqual(self.committed_state(), before)

    def test_replay_steps_can_be_chosen(self):
        before = os.environ.get('XM_MATCHING_FAST')  # the suite may itself run with the flag on
        result = eq.replay(self.company_id, since=self.scenario.since.isoformat(), candidate='fast', qdrant='stub',
                           runs=('candidate', 'full'))
        self.assertEqual([run['name'] for run in result['runs']], ['candidate', 'full'])
        self.assertEqual(result['runs'][0]['env'], {'XM_MATCHING_FAST': '1'})
        self.assertNotIn('baseline_vs_full', result['comparisons'])
        self.assertTrue(result['equal'])
        self.assertEqual(os.environ.get('XM_MATCHING_FAST'), before)  # the candidate's flag was put back

    def test_default_since_after_the_last_refresh_replays_nothing_and_says_so(self):
        quiet = scenario_kit.build(self, second_batch=False)
        result = eq.replay(quiet.company_id, candidate='legacy', qdrant='stub', runs=('baseline', 'full'))
        self.assertEqual(result['documents_hidden'], 0)
        self.assertIn('nothing was replayed', result['warning'])
        # Where the data changed after the last refresh (here: the lowest-id copy was added by SQL), that is replayed.
        self.assertEqual(eq.replay(self.company_id, candidate='legacy', qdrant='stub', runs=('baseline',))['documents_hidden'], 1)

    def test_since_last_import_hides_the_newest_import(self):
        result = eq.replay(self.company_id, since='last-import', candidate='legacy', qdrant='stub', runs=('baseline',))
        self.assertEqual(result['documents_hidden'], 8)  # batch two (incl. 2 old ones) plus the lowest-id copy

    def test_a_deliberate_difference_is_detected(self):
        import matcher
        with eq.Session(self.company_id, 'stub') as session:
            session.refresh_qdrant()
            reference = session.run('reference', groups=True)
            # 1. Another semantic input: the same pairs, other semantic scores (and the scores they move).
            with patch.object(matcher, 'qdrant_query', lambda *args, **kwargs: []):
                other_semantic = session.run('no-qdrant', groups=True)
            # 2. Fewer pairs per buyer.
            fewer = session.run('limit-1', limit_per_request=1, groups=True)
        semantic = eq.compare(reference['rows'], other_semantic['rows'])
        self.assertFalse(semantic['equal'])
        self.assertGreater(semantic['semantic_only']['count'], 0)
        self.assertEqual(semantic['semantic_only']['score_delta_unexplained'], 0)
        missing = eq.compare(reference['rows'], fewer['rows'])
        self.assertFalse(missing['equal'])
        self.assertGreater(missing['only_in_a'], 0)
        self.assertEqual(missing['only_in_b'], 0)
        verdict = eq.compare(reference['groups'], fewer['groups'])
        self.assertFalse(verdict['equal'])

    def test_a_hidden_change_of_one_row_is_found_among_many(self):
        with eq.Session(self.company_id, 'stub') as session:
            session.refresh_qdrant()
            first = session.run('first')
            key = sorted(first['rows'])[0]
            tampered = {k: dict(v) for k, v in first['rows'].items()}
            tampered[key]['price_score'] += 0.01
            result = eq.compare(first['rows'], tampered)
        self.assertEqual((result['changed'], result['changed_by_fields']), (1, {'price_score': 1}))

    def test_the_command_line_prints_json_and_returns_the_verdict(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = eq.main(['--company', self.company_id, '--scenario', 'full-vs-full', '--qdrant', 'stub', '--groups'])
        self.assertEqual(code, 0)
        summary = json.loads(out.getvalue())
        self.assertTrue(summary['equal'])
        self.assertEqual([run['name'] for run in summary['runs']], ['full_1', 'full_2'])
        self.assertIn('seconds', summary['runs'][0])
        out = io.StringIO()
        with redirect_stdout(out):
            code = eq.main(['--company', self.company_id, '--scenario', 'replay', '--since', self.scenario.since.isoformat(),
                            '--candidate', 'legacy', '--qdrant', 'stub'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())['candidate'], 'legacy')

    def test_candidate_that_differs_gives_equal_false_and_exit_code_one(self):
        """A flag-controlled variant: the wrapper changes what the matcher finds only when the flag is set."""
        import matcher
        original = matcher.recompute_matches

        def variant(*args, **kwargs):
            if os.environ.get('XM_MATCHING_FAST') == '1':
                with patch.object(matcher, 'qdrant_query', lambda *a, **k: []):
                    return original(*args, **kwargs)
            return original(*args, **kwargs)
        with patch.object(matcher, 'recompute_matches', variant):
            result = eq.replay(self.company_id, since=self.scenario.since, candidate='fast', qdrant='stub', runs=('candidate', 'full'))
            self.assertIs(result['equal'], False)
            self.assertGreater(result['comparisons']['candidate_vs_full']['matches']['semantic_only']['count'], 0)
            out = io.StringIO()
            with redirect_stdout(out):
                code = eq.main(['--company', self.company_id, '--scenario', 'replay', '--since', self.scenario.since.isoformat(),
                                '--candidate', 'fast', '--qdrant', 'stub', '--runs', 'candidate,full'])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out.getvalue())['equal'])

    def test_the_stub_is_asked_and_answers_in_the_scenario(self):
        result = eq.full_vs_full(self.company_id, qdrant='stub')
        for run in result['runs']:
            self.assertGreater(run['qdrant']['calls'], 0)
            self.assertGreater(run['qdrant']['hits'], 0)
            self.assertEqual(run['qdrant']['errors'], 0)
        self.assertEqual((result['qdrant_errors'], result['warnings']), (0, []))

    def test_a_qdrant_that_raises_is_reported_not_hidden(self):
        def broken(*args, **kwargs):
            raise ConnectionError('qdrant is down')
        result = eq.full_vs_full(self.company_id, qdrant=broken)
        self.assertTrue(result['equal'])  # both runs fell back to the same path ...
        self.assertGreater(result['qdrant_errors'], 0)  # ... which the report no longer hides
        self.assertIn('qdrant is down', result['warnings'][0])
        self.assertEqual(result['runs'][0]['qdrant']['hits'], 0)
        out = io.StringIO()
        with patch('matcher.qdrant_query', broken), patch('qdrant.query', broken), redirect_stdout(out):
            code = eq.main(['--company', self.company_id, '--scenario', 'full-vs-full'])
        self.assertEqual(code, 2)
        quiet = eq.full_vs_full(self.company_id, qdrant=lambda *args, **kwargs: [])
        self.assertEqual(quiet['qdrant_errors'], 0)
        self.assertIn('no hit', quiet['warnings'][0])

    def test_a_module_with_any_name_cannot_commit_outside_the_session(self):
        import db
        probe = types.ModuleType('some_future_incremental_engine')
        probe.connect = db.connect
        sys.modules[probe.__name__] = probe
        self.addCleanup(sys.modules.pop, probe.__name__)
        with eq.Session(self.company_id, 'stub') as session:
            self.assertIs(probe.connect(), session.shared)
            with self.assertRaisesRegex(RuntimeError, 'outside the rolled-back session'):
                db.psycopg.connect('postgresql://nobody@localhost/none')
            with self.assertRaises(RuntimeError):
                db.psycopg.Connection.connect('postgresql://nobody@localhost/none')
            self.assertEqual(len(session.stray_connections), 2)
            with self.assertRaisesRegex(RuntimeError, 'tried to open 2 database connection'):
                session.run('stray')  # a matcher that swallowed the refusal still fails the run
        self.assertIs(probe.connect, db.connect)
        self.assertIsNot(db.connect, session.shared)

    def test_a_failed_start_leaves_no_patch_or_scope_behind(self):
        import db, matcher
        from tenant import workspace_id
        before = (workspace_id(), db.connect, matcher.connect, db.psycopg.connect)
        with patch.object(eq.Session, '_patch_all', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                eq.Session(self.company_id, 'stub').__enter__()
        self.assertEqual((workspace_id(), db.connect, matcher.connect, db.psycopg.connect), before)

    def test_the_external_copy_makes_its_listing_group_monitored(self):
        from matching_scope import load_matching_scope
        from db import connect
        from tenant import workspace_scope
        ids = self.scenario.ids
        with workspace_scope(self.company_id), connect() as conn:
            scope = load_matching_scope(conn, self.company_id)
            rows = {label: conn.execute(
                'SELECT d.*, r.raw_text FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id WHERE d.id=%s',
                (ids[label],)).fetchone() for label in ('listing_external', 'listing_external_copy')}
        original, copy = rows['listing_external'], rows['listing_external_copy']
        self.assertEqual(original['content_key'], copy['content_key'])  # one group ...
        self.assertFalse(scope.includes(original))                      # ... that only the copy puts on the watchlist
        self.assertTrue(scope.includes(copy))


if __name__ == '__main__':
    unittest.main()
