"""Per-company leases and worker lanes. Database tests need XM_TEST_DATABASE_URL (an isolated database)."""
import os
import threading
import time
import unittest
import uuid
from collections import deque
from pathlib import Path
from unittest.mock import patch

import worker

TEST_DB = os.getenv('XM_TEST_DATABASE_URL')


class LaneLoopTests(unittest.TestCase):
    """The job loop with fake work: no database, no sleeping."""

    def run_loop(self, loop, maintenance, imports, exports, clock, env=None):
        """Run `loop` until its first idle sleep with nothing left; return the order of everything it did."""
        events = []
        stop = threading.Event()
        maintenance, imports, exports, clock = deque(maintenance), deque(imports), deque(exports), deque(clock)

        def process_maintenance():
            events.append('maintenance')
            return maintenance.popleft() if maintenance else False

        def claim_job():
            events.append('claim')
            return imports.popleft() if imports else None

        def process_next_export():
            events.append('export')
            return exports.popleft() if exports else False

        def sleep(seconds):
            events.append(('sleep', seconds))
            if not (maintenance or imports or exports):
                stop.set()

        with patch.object(worker, 'process_maintenance', process_maintenance), \
             patch.object(worker, 'claim_job', claim_job), \
             patch.object(worker, 'process_next_export', process_next_export), \
             patch.object(worker, 'run_import_job', lambda job_id: events.append(('import', job_id))), \
             patch('property_mcp.cleanup_mcp_files', lambda: events.append('cleanup')), \
             patch.object(worker.time, 'sleep', sleep), \
             patch.object(worker.time, 'monotonic', lambda: clock.popleft() if len(clock) > 1 else clock[0]), \
             patch.dict(os.environ, {'WORKER_POLL_SECONDS': '2', **(env or {})}):
            loop(stop)
        return events

    @staticmethod
    def legacy_loop(stop):
        """The loop of worker.py before lanes existed, kept to prove lane 0 still does the same thing."""
        from property_mcp import cleanup_mcp_files
        next_file_cleanup = 0
        while not stop.is_set():
            if worker.time.monotonic() >= next_file_cleanup:
                try:
                    cleanup_mcp_files()
                except OSError as exc:
                    print(f'MCP file cleanup skipped: {exc}', flush=True)
                next_file_cleanup = worker.time.monotonic() + 60
            if worker.process_maintenance():
                continue
            job_id = worker.claim_job()
            if job_id:
                worker.run_import_job(job_id)
            elif worker.process_next_export():
                continue
            else:
                worker.time.sleep(float(os.getenv('WORKER_POLL_SECONDS', '2')))

    def test_single_lane_loop_order_is_unchanged(self):
        scenarios = [
            ([True, False, False], ['a', None, 'b', None], [True, False], [0, 0, 10, 70, 71, 72, 200, 201, 202, 300]),
            ([], [], [], [0, 5]),
            ([False], ['only', None], [], [0, 61, 61, 61, 130, 130]),
            ([True, True, True, False], [None, 'x'], [True, True, False], [0, 1, 2, 3, 4, 5, 65, 66, 67, 68, 69, 70, 71]),
        ]
        for maintenance, imports, exports, clock in scenarios:
            with self.subTest(maintenance=maintenance, imports=imports, exports=exports):
                legacy = self.run_loop(self.legacy_loop, maintenance, imports, exports, clock)
                lane = self.run_loop(lambda stop: worker.run_lane(0, stop), maintenance, imports, exports, clock)
                self.assertEqual(lane, legacy)
                self.assertIn('maintenance', lane)

    def test_maintenance_before_imports_before_exports(self):
        events = self.run_loop(lambda stop: worker.run_lane(0, stop), [True, False, False], ['a', None], [True, False], [0])
        self.assertEqual(events, ['cleanup', 'maintenance', 'maintenance', 'claim', ('import', 'a'), 'maintenance',
                                  'claim', 'export', 'maintenance', 'claim', 'export', ('sleep', 2.0)])

    def test_other_lanes_skip_exports_and_file_cleanup(self):
        events = self.run_loop(lambda stop: worker.run_lane(1, stop), [], ['a', None], [], [0, 100])
        self.assertNotIn('export', events)
        self.assertNotIn('cleanup', events)
        self.assertEqual(events, ['maintenance', 'claim', ('import', 'a'), 'maintenance', 'claim', ('sleep', 2.0)])

    def test_sweep_runs_on_lane_zero_only_when_enabled(self):
        sweeps = []
        with patch.object(worker, 'requeue_orphans', lambda quiet=False: sweeps.append(quiet) or 0):
            self.run_loop(lambda stop: worker.run_lane(0, stop), [False] * 4, [], [], [0, 5, 5, 5, 11, 11, 11, 12, 12, 30, 30, 30],
                          {'XM_REQUEUE_SWEEP_SECONDS': '10'})
            self.assertEqual(sweeps, [True, True])  # at 11 and at 30; a sweep never prints the leased companies
            sweeps.clear()
            self.run_loop(lambda stop: worker.run_lane(0, stop), [False] * 4, [], [], [0, 500, 1000], {'XM_REQUEUE_SWEEP_SECONDS': '0'})
            self.run_loop(lambda stop: worker.run_lane(1, stop), [False] * 4, [], [], [0, 500, 1000], {'XM_REQUEUE_SWEEP_SECONDS': '10'})
            self.assertEqual(sweeps, [])

    def test_sweep_default_depends_on_lanes(self):
        for lanes, sweep, expected in (('1', None, 0.0), (None, None, 0.0), ('2', None, 300.0), ('2', '0', 0.0), ('1', '60', 60.0),
                                       ('1', 'x', 0.0), ('1', '-5', 0.0)):
            with self.subTest(lanes=lanes, sweep=sweep):
                with patch.dict(os.environ):
                    for key, value in (('XM_WORKER_LANES', lanes), ('XM_REQUEUE_SWEEP_SECONDS', sweep)):
                        os.environ.pop(key, None)
                        if value is not None:
                            os.environ[key] = value
                    self.assertEqual(worker.sweep_seconds(), expected)

    def test_extra_lane_sweeps_after_a_crash_and_keeps_going(self):
        stop, calls, sweeps = threading.Event(), [], []

        def run_lane(lane, stop_event):
            calls.append(lane)
            if len(calls) == 1:
                raise RuntimeError('boom')
            stop_event.set()

        with patch.object(worker, 'run_lane', run_lane), patch.object(worker, 'sweep_orphans', lambda: sweeps.append(1)), \
                patch.object(worker.time, 'sleep', lambda seconds: None), patch('builtins.print'):
            worker._extra_lane(1, stop)
        self.assertEqual((calls, sweeps), ([1, 1], [1]))

    def test_main_starts_requeue_review_thread_extra_lanes_then_lane_zero(self):
        events, lanes, lock = [], set(), threading.Lock()
        import contextlib

        def run_lane(lane, stop):
            with lock:
                lanes.add((lane, threading.current_thread() is threading.main_thread()))
            if lane == 0:
                events.append('lane0')
                time.sleep(0.2)  # the other lanes have started by now
                stop.set()
            else:
                stop.wait(5)

        with patch.object(worker, 'startup_lock', contextlib.nullcontext), \
                patch.object(worker, 'ensure_schema', lambda: events.append('schema')), \
                patch('entities.migrate_v4', lambda: events.append('migrate')), \
                patch.object(worker, 'requeue_orphans', lambda quiet=False: events.append('requeue')), \
                patch('ai_review.review_loop', lambda: events.append('review')), \
                patch.object(worker, 'run_lane', run_lane), patch.dict(os.environ, {'XM_WORKER_LANES': '3'}):
            worker.main()
        self.assertEqual(events[:3], ['schema', 'migrate', 'requeue'])
        self.assertLess(events.index('requeue'), events.index('lane0'))
        self.assertIn('review', events)  # one review thread per process
        self.assertEqual(lanes, {(0, True), (1, False), (2, False)})  # lane 0 is the main thread

    def test_lane_count_reads_the_flag(self):
        for value, expected in ((None, 1), ('1', 1), ('2', 2), ('0', 1), ('-3', 1), ('abc', 1), ('', 1), ('99', worker.MAX_LANES)):
            with self.subTest(value=value):
                env = {} if value is None else {'XM_WORKER_LANES': value}
                with patch.dict(os.environ, env):
                    if value is None:
                        os.environ.pop('XM_WORKER_LANES', None)
                    self.assertEqual(worker.lane_count(), expected)


@unittest.skipUnless(TEST_DB, 'requires isolated XM_TEST_DATABASE_URL')
class LeaseDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg.rows import dict_row
        cls.env = patch.dict(os.environ, {'DATABASE_URL': TEST_DB})
        cls.env.start()
        cls.connect = staticmethod(lambda: psycopg.connect(TEST_DB, row_factory=dict_row, autocommit=True))
        with cls.connect() as conn:
            conn.execute(Path(__file__).with_name('schema.sql').read_text())

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()

    def setUp(self):
        self.tag = 'lane-test-' + uuid.uuid4().hex[:8]
        self.admin = self.connect()
        self.base = time.time() - 3600
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for lease in list(worker._held.values()):
            lease.release()
        worker._held.clear()
        self.admin.execute('DELETE FROM xm.imports WHERE company_id LIKE %s', (self.tag + '%',))
        self.admin.execute('DELETE FROM xm.maintenance_jobs WHERE company_id LIKE %s', (self.tag + '%',))
        self.admin.close()

    def company(self, name):
        return f'{self.tag}-{name}'

    def add_import(self, company, age, status='queued'):
        """A job `age` seconds after the base time: a smaller age is older."""
        job = uuid.uuid4()
        self.admin.execute(
            """INSERT INTO xm.imports(id,company_id,agent_name,file_name,file_path,file_sha256,status,created_at)
               VALUES(%s,%s,'agent','f','f',%s,%s,to_timestamp(%s))""",
            (job, company, str(job), status, self.base + age))
        return str(job)

    def add_maintenance(self, company, age, status='queued'):
        job = uuid.uuid4()
        self.admin.execute("INSERT INTO xm.maintenance_jobs(id,company_id,status,created_at) VALUES(%s,%s,%s,to_timestamp(%s))",
                           (job, company, status, self.base + age))
        return str(job)

    def status(self, table, job):
        return self.admin.execute(f'SELECT status FROM xm.{table} WHERE id=%s', (job,)).fetchone()['status']

    def leased(self, company):
        """True when someone holds the company's lease (probed from a separate session)."""
        lease = worker.try_lease(company)
        if lease:
            lease.release()
        return lease is None

    def finish(self, job_id):
        """Run an import with fake work; releases its lease like the real loop does."""
        with patch.object(worker, 'process_import', lambda job: None), patch.object(worker, 'release_unused_memory'):
            worker.run_import_job(job_id)

    def test_imports_are_claimed_fifo_one_job_per_company(self):
        a, b = self.company('a'), self.company('b')
        a1, b1, a2 = self.add_import(a, 1), self.add_import(b, 2), self.add_import(a, 3)
        self.assertEqual(worker.claim_job(), a1)
        self.assertEqual(self.status('imports', a1), 'processing')
        # Company a is busy: its second job waits and the next company is served.
        self.assertEqual(worker.claim_job(), b1)
        self.assertIsNone(worker.claim_job())
        self.assertEqual(self.status('imports', a2), 'queued')
        self.finish(a1)
        self.assertEqual(worker.claim_job(), a2)
        self.finish(b1)
        self.finish(a2)
        self.assertIsNone(worker.claim_job())

    def test_job_of_a_leased_company_is_skipped(self):
        a, b = self.company('a'), self.company('b')
        older, newer = self.add_import(a, 1), self.add_import(b, 2)
        lease = worker.try_lease(a)  # another lane or process is on company a
        self.assertIsNotNone(lease)
        try:
            self.assertEqual(worker.claim_job(), newer)
            self.assertEqual(self.status('imports', older), 'queued')
            self.assertIsNone(worker.claim_job())
        finally:
            lease.release()
        self.finish(newer)
        self.assertEqual(worker.claim_job(), older)
        self.finish(older)

    def test_maintenance_and_imports_of_one_company_share_the_lease(self):
        a = self.company('a')
        job, queued_import = self.add_maintenance(a, 1), self.add_import(a, 0)
        row, lease = worker._claim('xm.maintenance_jobs', 'id,company_id')
        self.assertEqual(str(row['id']), job)
        self.assertIsNone(worker.claim_job())  # the import of the same company waits for the maintenance job
        lease.release()
        self.assertEqual(worker.claim_job(), queued_import)
        self.finish(queued_import)

    def test_maintenance_runs_first_in_fifo_order_and_blocks_the_company_imports(self):
        a, b = self.company('a'), self.company('b')
        first = self.add_maintenance(a, 5)
        second = self.add_maintenance(b, 4)
        blocked = self.add_import(a, 1)
        seen = []

        def reindex():
            seen.append(('reindex', self.leased(a), self.leased(b)))
            return 3

        with patch('reindex.reindex_documents', reindex), patch('matcher.recompute_matches', lambda: 4):
            self.assertTrue(worker.process_maintenance())
            self.assertTrue(worker.process_maintenance())
            self.assertFalse(worker.process_maintenance())
        # b was older, so it ran first; each ran under its own company's lease only.
        self.assertEqual(seen, [('reindex', False, True), ('reindex', True, False)])
        self.assertEqual((self.status('maintenance_jobs', first), self.status('maintenance_jobs', second)), ('completed', 'completed'))
        self.assertEqual(self.status('imports', blocked), 'queued')

    def test_lease_is_released_after_success_and_failure(self):
        a = self.company('a')
        for failing in (False, True):
            with self.subTest(failing=failing):
                job = self.add_import(a, 1)
                self.assertEqual(worker.claim_job(), job)
                self.assertTrue(self.leased(a))

                def process(job_id):
                    self.assertTrue(self.leased(a))
                    if failing:
                        raise RuntimeError('boom')

                with patch.object(worker, 'process_import', process), patch.object(worker, 'release_unused_memory'), \
                        patch('builtins.print'):
                    worker.run_import_job(job)
                self.assertFalse(self.leased(a))
                self.admin.execute('DELETE FROM xm.imports WHERE id=%s', (job,))

    def test_lease_is_released_when_the_job_is_interrupted(self):
        a = self.company('a')
        job = self.add_import(a, 1)
        self.assertEqual(worker.claim_job(), job)
        with patch.object(worker, 'process_import', side_effect=KeyboardInterrupt), \
                patch.object(worker, 'release_unused_memory'), self.assertRaises(KeyboardInterrupt):
            worker.run_import_job(job)
        self.assertFalse(self.leased(a))
        self.assertEqual(self.status('imports', job), 'processing')  # requeued by the next start

    def test_maintenance_lease_is_released_after_success_and_failure(self):
        a = self.company('a')
        for failing in (False, True):
            with self.subTest(failing=failing):
                job = self.add_maintenance(a, 1)

                def reindex():
                    self.assertTrue(self.leased(a))
                    if failing:
                        raise RuntimeError('boom')
                    return 1

                with patch('reindex.reindex_documents', reindex), patch('matcher.recompute_matches', lambda: 1):
                    self.assertTrue(worker.process_maintenance())
                self.assertFalse(self.leased(a))
                self.assertEqual(self.status('maintenance_jobs', job), 'failed' if failing else 'completed')
                self.admin.execute('DELETE FROM xm.maintenance_jobs WHERE id=%s', (job,))

    def test_dead_worker_loses_its_lease_with_its_connection(self):
        a = self.company('a')
        job = self.add_import(a, 1)
        self.assertEqual(worker.claim_job(), job)
        self.assertTrue(self.leased(a))
        worker._held[job].conn.close()  # what a killed process does
        self.assertFalse(self.leased(a))

    def test_startup_requeue_skips_leased_companies(self):
        live, dead = self.company('live'), self.company('dead')
        live_import, dead_import = self.add_import(live, 1, 'processing'), self.add_import(dead, 1, 'processing')
        live_job, dead_job = self.add_maintenance(live, 2, 'processing'), self.add_maintenance(dead, 2, 'processing')
        self.admin.execute("UPDATE xm.imports SET error='old' WHERE id IN (%s,%s)", (live_import, dead_import))
        lease = worker.try_lease(live)  # the live worker's lease
        try:
            with patch('builtins.print'):
                worker.requeue_orphans()
            self.assertEqual((self.status('imports', live_import), self.status('maintenance_jobs', live_job)), ('processing', 'processing'))
            self.assertEqual((self.status('imports', dead_import), self.status('maintenance_jobs', dead_job)), ('queued', 'queued'))
            self.assertIsNone(self.admin.execute('SELECT error FROM xm.imports WHERE id=%s', (dead_import,)).fetchone()['error'])
            self.assertEqual(self.admin.execute('SELECT error FROM xm.imports WHERE id=%s', (live_import,)).fetchone()['error'], 'old')
        finally:
            lease.release()
        worker.requeue_orphans()  # the live worker is gone now
        self.assertEqual((self.status('imports', live_import), self.status('maintenance_jobs', live_job)), ('queued', 'queued'))
        self.assertFalse(self.leased(live))  # requeue gave its lease back

    def test_sweep_requeues_dead_jobs_quietly_and_counts_them(self):
        live, dead = self.company('live'), self.company('dead')
        live_job, dead_job = self.add_import(live, 1, 'processing'), self.add_import(dead, 1, 'processing')
        dead_maintenance = self.add_maintenance(dead, 2, 'processing')
        lease = worker.try_lease(live)
        try:
            with patch('builtins.print') as printed:
                requeued = worker.requeue_orphans(quiet=True)
            printed.assert_not_called()
        finally:
            lease.release()
        self.assertGreaterEqual(requeued, 2)
        self.assertEqual((self.status('imports', live_job), self.status('imports', dead_job),
                          self.status('maintenance_jobs', dead_maintenance)), ('processing', 'queued', 'queued'))

    def wait_for(self, condition, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return False

    def kill(self, lease):
        self.admin.execute('SELECT pg_terminate_backend(%s)', (lease.conn.info.backend_pid,))

    def test_heartbeat_takes_the_lock_again_after_the_connection_dies(self):
        a = self.company('a')
        lease = worker.try_lease(a)
        lease.release()
        lease = worker.Lease(worker._lease_connection(), a, heartbeat=0.1)
        self.assertTrue(worker._try_lock(lease.conn, a))
        old = lease.conn
        try:
            self.kill(lease)
            self.assertTrue(self.wait_for(lambda: lease.conn is not old and self.leased(a)))
            self.assertFalse(lease.lost)
        finally:
            lease.release()
        self.assertFalse(self.leased(a))

    def test_heartbeat_reports_a_lease_lost_to_another_worker(self):
        a = self.company('a')
        lease = worker.Lease(worker._lease_connection(), a, heartbeat=0.4)
        self.assertTrue(worker._try_lock(lease.conn, a))
        other = None
        try:
            with patch('builtins.print') as printed:
                self.kill(lease)
                other = worker.try_lease(a)  # the other worker gets there before the next beat
                self.assertIsNotNone(other)
                self.assertTrue(self.wait_for(lambda: lease.lost))
                other.release()
                self.assertTrue(self.wait_for(lambda: not lease.lost))
            messages = ' '.join(str(call.args[0]) for call in printed.call_args_list)
            self.assertIn('Lease lost for ' + a, messages)
            self.assertIn('held again', messages)
            self.assertTrue(self.leased(a))
        finally:
            if other:
                other.release()
            lease.release()
        self.assertFalse(self.leased(a))

    def test_release_is_prompt_and_stops_the_heartbeat(self):
        a = self.company('a')
        before = threading.active_count()
        lease = worker.Lease(worker._lease_connection(), a, heartbeat=60)
        worker._try_lock(lease.conn, a)
        started = time.monotonic()
        lease.release()
        lease.release()
        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(self.wait_for(lambda: threading.active_count() <= before))
        self.assertFalse(self.leased(a))

    def test_two_lanes_run_two_companies_at_once_and_never_one_company_twice(self):
        companies = [self.company('a'), self.company('b')]
        jobs = {c: [self.add_import(c, i * 2 + n) for n in range(2)] for i, c in enumerate(companies)}
        owner = {job: c for c, items in jobs.items() for job in items}
        guard = threading.Lock()
        active, started, finished = set(), [], []
        overlap = {'both': False, 'double': False}
        stop = threading.Event()

        def process(job_id):
            if job_id not in owner:  # a queued import another test left in the database
                return
            company = owner[job_id]
            with guard:
                if company in active:
                    overlap['double'] = True
                active.add(company)
                overlap['both'] = overlap['both'] or len(active) == 2
                started.append(job_id)
            time.sleep(0.4)
            self.admin.execute("UPDATE xm.imports SET status='completed' WHERE id=%s", (job_id,))
            with guard:
                active.discard(company)
                finished.append(job_id)
                if len(finished) == len(owner):
                    stop.set()

        errors = []

        def lane(number):
            try:
                worker.run_lane(number, stop)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
                stop.set()

        with patch.object(worker, 'process_import', process), patch.object(worker, 'release_unused_memory'), \
                patch.object(worker, 'process_maintenance', lambda: False), \
                patch.object(worker, 'process_next_export', lambda: False), \
                patch('property_mcp.cleanup_mcp_files', lambda: None), \
                patch.dict(os.environ, {'WORKER_POLL_SECONDS': '0.05'}):
            threads = [threading.Thread(target=lane, args=(n,)) for n in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(errors, [])
        self.assertFalse(overlap['double'])
        self.assertTrue(overlap['both'])
        self.assertEqual(sorted(finished), sorted(owner))
        for company, items in jobs.items():  # FIFO inside a company
            self.assertEqual([j for j in started if owner[j] == company], items)
        for company in companies:
            self.assertFalse(self.leased(company))


if __name__ == '__main__':
    unittest.main()
