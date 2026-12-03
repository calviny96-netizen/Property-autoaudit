"""Background worker: reprocess (maintenance) jobs, chat imports, exports, MCP file cleanup and Jev review.

Per-company lease. A job of a company runs only while its lane holds a session advisory lock
(``LEASE_SEED``) on a dedicated connection, taken before the job turns ``processing`` and released when it
ends, also on an exception. Two lanes or two worker processes therefore never run jobs of the same company
at once, while different companies run side by side. Jobs of a leased company are skipped, FIFO per company
and maintenance before imports stay as they were. A worker that dies loses its lease with its connection.

Heartbeat. The lease connection idles for the whole job, so every ``XM_LEASE_HEARTBEAT_SECONDS`` (default 30, 0 =
off) it runs ``SELECT 1``. That keeps NAT and idle-session timeouts from dropping it. When the connection is
lost anyway the lock is gone, so the heartbeat reconnects and takes it again, and logs a "Lease lost" line when
another worker got it in between (that job may then overlap with a newer one: check the log).

Startup requeue. Only ``processing`` jobs whose company lease is free are put back in the queue, so starting a
second worker no longer steals the jobs of a live one. The consequence is that jobs of a worker that dies while
another worker runs stay ``processing`` until some later requeue. ``XM_REQUEUE_SWEEP_SECONDS`` makes lane 0 run
the same requeue every so many seconds (default 0 = startup only; 300 when ``XM_WORKER_LANES`` > 1). A
``processing`` job with a free lease is always an orphan, because a claim holds the lease before and after the
status change. A lane that crashes with an exception also runs the sweep at once.

Lanes. ``XM_WORKER_LANES`` (default 1, at most 8) is the number of job threads of this process. With 1 the loop
is the single loop it always was. With N > 1 lane 0 (the main thread) is that loop and lanes 1..N-1 only claim
maintenance and import jobs; exports, MCP file cleanup and the Jev review thread run once per process, and so
exports still wait behind a long job of lane 0.

Nightly full recompute. With ``XM_INCREMENTAL_MATCHING=on`` the matches of a company drift a little from a full run (a new
point that displaces an old Qdrant hit; see matching_incremental). When lane 0 has nothing else to do it runs one
full recompute (no reindex) per company between 01:00 and 05:00 Asia/Jakarta, for each company whose state shows an
incremental run since its last full run, so a company is cleaned once a night and only when it needs it. It is the
company lease plus no queued or processing job (checked before and again under the lease); ``xm.matching_state``
(last_full_at, nightly_attempt_at) says what is due and what was tried tonight, so a failing company is tried once a
night, not every poll. It is a plain call of ``recompute_matches`` from the worker, not a queued job: it shows
nowhere in the job lists and clears no "results out of date" flag, which only a reindex may do. A job queued meanwhile
waits for it (up to the length of a full run).

Operating notes.
- Roll out: deploy with the default, then set ``XM_WORKER_LANES=2`` and restart the worker. Unset it to roll back.
- Each running job holds one extra database connection (the lease) next to its own. Count about 3 per lane.
- Memory is the sum of the peaks of the jobs running at once (a Konig recompute is the large one), and CPU is
  shared, so a second lane makes the first slower. Size the VM before raising the number.
- A lease is gone when the owning connection is. A worker on a network that drops silently can keep a company
  blocked until Postgres notices the dead socket (TCP keepalives and a user timeout are set); restart that worker
  to clear it. Do not set ``idle_session_timeout`` below the heartbeat interval on the server.
"""
import os
import threading
import time
from contextlib import suppress

import psycopg
from psycopg.rows import dict_row

from datetime import datetime, time as day_time

from analysis_window import WIB
from db import connect, database_url, ensure_schema, startup_lock
from tenant import workspace_scope
from ingest import process_import
from integration import process_next_export
from worker_memory import release_unused_memory


# Advisory-lock seed of the per-company lease. Keep it distinct from every other seed in the repo.
LEASE_SEED = 9042040
MAX_LANES = 8
POLL_SECONDS_DEFAULT = "2"


class Lease:
    """A company's session advisory lock, owned by the connection it was taken on.

    A heartbeat thread pings the connection while the lease is held, and takes the lock again on a new
    connection when the old one died (see the module docstring).
    """

    def __init__(self, conn, company_id, heartbeat=None):
        self.conn = conn
        self.company_id = company_id
        self.lost = False  # the connection died and another worker took the lock before we could
        self._guard = threading.Lock()
        self._closed = threading.Event()
        interval = heartbeat_seconds() if heartbeat is None else heartbeat
        if interval > 0:
            threading.Thread(target=self._beat, args=(interval,), name=f'lease-{company_id}', daemon=True).start()

    def _beat(self, interval):
        while not self._closed.wait(interval):
            with self._guard:
                if self.conn is None:
                    return
                try:
                    self.conn.execute('SELECT 1')
                    if not self.lost:
                        continue
                    error = 'lock was held by another session'
                except Exception as exc:
                    error = str(exc)
                try:
                    self._retake(error)
                except Exception as exc:  # database unreachable: try again at the next beat
                    print(f"Lease of {self.company_id}: reconnect failed: {exc}", flush=True)

    def _retake(self, error):
        with suppress(Exception):
            self.conn.close()
        self.conn = _lease_connection()
        if _try_lock(self.conn, self.company_id):
            if self.lost:
                print(f"Lease of {self.company_id} is held again.", flush=True)
            else:
                print(f"Lease of {self.company_id}: connection lost ({error}); lock taken again.", flush=True)
            self.lost = False
        elif not self.lost:
            self.lost = True
            print(f"Lease lost for {self.company_id}: connection lost ({error}) and another worker holds the lock now. "
                  "Its job and a newer job of this company may run at once.", flush=True)

    def release(self):
        """Idempotent. Closing the connection frees the lock even when the explicit unlock cannot run."""
        self._closed.set()
        # A heartbeat stuck on a dead socket must not hold up the end of the job: after a short wait close anyway.
        held = self._guard.acquire(timeout=5)
        try:
            conn, self.conn = self.conn, None
            if conn is None:
                return
            try:
                if held:
                    with suppress(Exception):
                        _unlock(conn, self.company_id)
            finally:
                with suppress(Exception):
                    conn.close()
        finally:
            if held:
                self._guard.release()


def _lease_connection():
    # Autocommit: the session lock must not depend on a transaction, and the connection never idles inside one.
    # Keepalives let Postgres notice a dead worker whose socket was not closed, so its lease does not linger.
    # tcp_user_timeout bounds a heartbeat on a half-dead socket (milliseconds).
    return psycopg.connect(database_url(), autocommit=True, row_factory=dict_row,
                           keepalives=1, keepalives_idle=60, keepalives_interval=15, keepalives_count=4,
                           tcp_user_timeout=30000)


def heartbeat_seconds():
    try:
        return max(float(os.getenv("XM_LEASE_HEARTBEAT_SECONDS", "30")), 0.0)
    except ValueError:
        return 30.0


def _try_lock(conn, company_id):
    return conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, %s)) AS locked',
                        (company_id, LEASE_SEED)).fetchone()['locked']


def _unlock(conn, company_id):
    conn.execute('SELECT pg_advisory_unlock(hashtextextended(%s, %s))', (company_id, LEASE_SEED))


def try_lease(company_id):
    """The lease of a company, or None when another lane or process holds it."""
    conn = _lease_connection()
    try:
        if _try_lock(conn, company_id):
            lease, conn = Lease(conn, company_id), None
            return lease
        return None
    finally:
        if conn is not None:
            conn.close()


def _claim(table, columns):
    """Claim the oldest queued job of the oldest company whose lease is free: (row, lease) or None.

    The lease is taken before the job turns ``processing``. The job is picked after the lease, so a job another
    lane just took, or an older one of the same company, is never mistaken for the one we saw while scanning.
    """
    conn = _lease_connection()
    try:
        companies = conn.execute(
            f"SELECT company_id FROM {table} WHERE status='queued' GROUP BY company_id ORDER BY min(created_at)").fetchall()
        for company in companies:
            company_id = company['company_id']
            if not _try_lock(conn, company_id):
                continue
            with conn.transaction():
                row = conn.execute(
                    f"SELECT {columns} FROM {table} WHERE status='queued' AND company_id=%s "
                    "ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1", (company_id,)).fetchone()
                if row:
                    conn.execute(f"UPDATE {table} SET status='processing', started_at=now() WHERE id=%s", (row['id'],))
            if row:
                lease, conn = Lease(conn, company_id), None  # the connection now belongs to the lease
                return row, lease
            _unlock(conn, company_id)
        return None
    finally:
        if conn is not None:
            conn.close()


# Leases of imports handed out by claim_job(), released by run_import_job() of the same job.
_held = {}
_held_lock = threading.Lock()


def claim_job():
    claimed = _claim('xm.imports', 'id')
    if not claimed:
        return None
    row, lease = claimed
    job_id = str(row['id'])
    with _held_lock:
        _held[job_id] = lease
    return job_id


def run_import_job(job_id):
    with _held_lock:
        lease = _held.pop(job_id, None)
    try:
        try:
            process_import(job_id)
        except Exception as exc:
            print(f"Import {job_id} failed: {exc}", flush=True)
        # Outside the exception handler: its traceback can retain the full payload.
        # Import status, commits and workspace scope have already been finalized.
        release_unused_memory()
    finally:
        if lease is not None:
            lease.release()


def finish_maintenance(row, status, result=None, error=None):
    """Complete the active job and atomically honor ownership changes during it.

    A completed job also clears "results out of date", but only for changes
    saved before it was queued (clear_reprocess_pending compares timestamps).
    """
    import json
    from matching_scope import clear_reprocess_pending, queue_scope_recompute

    with workspace_scope(row['company_id']), connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('xm.workspace_id'), 9042027))")
        job = conn.execute('SELECT result FROM xm.maintenance_jobs WHERE id=%s AND company_id=%s FOR UPDATE',
                           (row['id'], row['company_id'])).fetchone()
        if not job:
            return
        changed = bool((job['result'] or {}).get('scope_changed'))
        conn.execute('''UPDATE xm.maintenance_jobs SET status=%s,result=%s::jsonb,error=%s,finished_at=now()
          WHERE id=%s AND company_id=%s''',
          (status, json.dumps(result or {}), error, row['id'], row['company_id']))
        if status == 'completed':
            clear_reprocess_pending(conn, row['id'])
        if changed:
            queue_scope_recompute(conn)
        conn.commit()


def process_maintenance():
    from reindex import reindex_documents
    from matcher import recompute_matches
    from progress import Progress, active
    claimed = _claim('xm.maintenance_jobs', 'id,company_id,progress')
    if not claimed: return False
    row, lease = claimed
    progress = None
    try:
        with workspace_scope(row['company_id']):
            progress = Progress('reprocess', row['id'], row['company_id'], (row.get('progress') or {}).get('items'))
            with active(progress):
                count=reindex_documents()
                matches=recompute_matches()
            progress.finish()  # learned durations/items live in the progress column
        finish_maintenance(row, 'completed', {'documents': count, 'matches': matches})
    except Exception as exc:
        if progress is not None:
            with workspace_scope(row['company_id']):
                progress.fail(exc)
        finish_maintenance(row, 'failed', error=str(exc))
    finally:
        lease.release()
    return True


NIGHT_START_HOUR, NIGHT_END_HOUR = 1, 5     # Asia/Jakarta, [start, end)
NIGHTLY_CHECK_SECONDS = 300


def in_nightly_window(now=None) -> bool:
    now = (now or datetime.now(WIB)).astimezone(WIB)
    return NIGHT_START_HOUR <= now.hour < NIGHT_END_HOUR


def night_start(now=None) -> datetime:
    """Start of the nightly window the moment ``now`` is in (an attempt before it belongs to an earlier night)."""
    now = (now or datetime.now(WIB)).astimezone(WIB)
    return datetime.combine(now.date(), day_time(NIGHT_START_HOUR), tzinfo=WIB)


_DUE_SQL = """SELECT s.company_id FROM xm.matching_state s
  WHERE s.last_incremental_at IS NOT NULL AND (s.last_full_at IS NULL OR s.last_incremental_at > s.last_full_at)
    AND (s.nightly_attempt_at IS NULL OR s.nightly_attempt_at < %s)
    AND NOT EXISTS (SELECT 1 FROM xm.imports i WHERE i.company_id=s.company_id AND i.status IN ('queued','processing'))
    AND NOT EXISTS (SELECT 1 FROM xm.maintenance_jobs j WHERE j.company_id=s.company_id AND j.status IN ('queued','processing'))
  {only} ORDER BY s.last_incremental_at"""


def nightly_due(conn, now=None, company_id=None):
    """Companies whose last matching run was incremental, not yet tried tonight and with no job queued or running."""
    sql = _DUE_SQL.format(only='AND s.company_id=%s' if company_id else '')
    params = (night_start(now), company_id) if company_id else (night_start(now),)
    return [row['company_id'] for row in conn.execute(sql, params).fetchall()]


def process_nightly(now=None) -> bool:
    """Run the scheduled full recompute of one company when it is due (see the module docstring); True when one ran."""
    from matcher import incremental_mode, recompute_matches
    if incremental_mode() != 'on' or not in_nightly_window(now):
        return False
    conn = _lease_connection()
    try:
        if not conn.execute("SELECT to_regclass('xm.matching_state') IS NOT NULL AS ok").fetchone()['ok']:
            return False
        companies = nightly_due(conn, now)
    finally:
        conn.close()
    for company_id in companies:
        lease = try_lease(company_id)
        if lease is None:        # a job of the company is running
            continue
        try:
            conn = _lease_connection()
            try:
                if not nightly_due(conn, now, company_id):    # a job was queued, or it ran, between the list and the lease
                    continue
                conn.execute('UPDATE xm.matching_state SET nightly_attempt_at=%s WHERE company_id=%s', (now or datetime.now(WIB), company_id))
            finally:
                conn.close()
            print(f'Nightly full recompute of {company_id} started.', flush=True)
            began = time.monotonic()
            try:
                matches = recompute_matches(company_id, source='recompute')
                print(f'Nightly full recompute of {company_id}: {matches} matches in {time.monotonic() - began:.0f}s.', flush=True)
            except Exception as exc:
                print(f'Nightly full recompute of {company_id} failed after {time.monotonic() - began:.0f}s: {exc}', flush=True)
            # Outside the exception handler (its traceback can retain the run's data), as after an import.
            release_unused_memory()
            return True
        finally:
            lease.release()
    return False


_next_nightly_check = 0.0


def nightly_tick() -> bool:
    """``process_nightly`` at most every NIGHTLY_CHECK_SECONDS; never raises."""
    global _next_nightly_check
    if time.monotonic() < _next_nightly_check:
        return False
    _next_nightly_check = time.monotonic() + NIGHTLY_CHECK_SECONDS
    try:
        return process_nightly()
    except Exception as exc:
        print(f'Nightly check failed: {exc}', flush=True)
        return False


def requeue_orphans(quiet=False):
    """Put 'processing' jobs back in the queue when no worker holds their company's lease; returns how many.

    A restart mid-job: maintenance jobs start over; imports resume (ingest skips the messages it already stored).
    A live worker keeps its lease, so its jobs stay where they are; a dead one lost it with its connection.
    The sweep (``quiet``) runs while this process has jobs of its own, so it does not report the leased ones.
    """
    requeued = 0
    conn = _lease_connection()
    try:
        for table, reset in (('xm.maintenance_jobs', ''), ('xm.imports', ', error=NULL')):
            for company in conn.execute(f"SELECT DISTINCT company_id FROM {table} WHERE status='processing'").fetchall():
                company_id = company['company_id']
                if not _try_lock(conn, company_id):
                    if not quiet:
                        print(f"Requeue skipped for {company_id}: another worker is running its jobs.", flush=True)
                    continue
                try:
                    requeued += conn.execute(
                        f"UPDATE {table} SET status='queued'{reset} WHERE status='processing' AND company_id=%s", (company_id,)).rowcount
                finally:
                    _unlock(conn, company_id)
    finally:
        conn.close()
    return requeued


def lane_count():
    try:
        lanes = int(os.getenv("XM_WORKER_LANES", "1"))
    except ValueError:
        lanes = 1
    return min(max(lanes, 1), MAX_LANES)


def sweep_seconds():
    """Seconds between requeue sweeps of lane 0; 0 = only at startup."""
    try:
        return max(float(os.environ["XM_REQUEUE_SWEEP_SECONDS"]), 0.0)
    except (KeyError, ValueError):
        return 300.0 if lane_count() > 1 else 0.0


def sweep_orphans():
    try:
        requeued = requeue_orphans(quiet=True)
        if requeued:
            print(f"Requeued {requeued} orphaned job(s).", flush=True)
    except Exception as exc:  # a failed sweep must not stop the lane
        print(f"Orphan sweep failed: {exc}", flush=True)


def run_lane(lane=0, stop=None):
    """One job loop. Lane 0 also does the per-process chores: MCP file cleanup and exports."""
    stop = stop or threading.Event()
    primary = lane == 0
    if primary:
        from property_mcp import cleanup_mcp_files
    next_file_cleanup = 0
    sweep = sweep_seconds() if primary else 0
    next_sweep = time.monotonic() + sweep if sweep else 0
    while not stop.is_set():
        if sweep and time.monotonic() >= next_sweep:
            sweep_orphans()
            next_sweep = time.monotonic() + sweep
        if primary and time.monotonic() >= next_file_cleanup:
            try:
                cleanup_mcp_files()
            except OSError as exc:
                print(f'MCP file cleanup skipped: {exc}', flush=True)
            next_file_cleanup = time.monotonic() + 60
        if process_maintenance():
            continue
        job_id = claim_job()
        if job_id:
            run_import_job(job_id)
        elif primary and process_next_export():
            continue
        elif primary and nightly_tick():
            continue
        else:
            time.sleep(float(os.getenv("WORKER_POLL_SECONDS", POLL_SECONDS_DEFAULT)))


def _extra_lane(lane, stop):
    # Only lane 0 may end the process on an unexpected error (PM2 restarts it); another lane just tries again.
    while not stop.is_set():
        try:
            run_lane(lane, stop)
        except Exception as exc:
            print(f"Worker lane {lane} error: {exc}", flush=True)
            sweep_orphans()  # the job it was on may be left 'processing' with its lease released
            time.sleep(float(os.getenv("WORKER_POLL_SECONDS", POLL_SECONDS_DEFAULT)))


def main():
    from entities import migrate_v4
    with startup_lock():
        ensure_schema()
        migrate_v4()
    requeue_orphans()
    # Jev review runs call an external API for minutes: they get their own thread so imports,
    # exports and maintenance jobs in the loop below are never kept waiting.
    from ai_review import review_loop
    threading.Thread(target=review_loop, name='jev-review', daemon=True).start()
    stop = threading.Event()
    for lane in range(1, lane_count()):
        threading.Thread(target=_extra_lane, args=(lane, stop), name=f'worker-lane-{lane}', daemon=True).start()
    run_lane(0, stop)


if __name__ == "__main__":
    main()
