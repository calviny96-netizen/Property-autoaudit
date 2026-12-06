"""Equivalence harness for the matching engine: run it inside a transaction that is always rolled back and compare
the xm.matches rows two runs leave behind.

Why: every performance change of the matcher (faster full runs, incremental runs) must give the rows a full run gives.
``Session`` runs ``matcher.recompute_matches`` as it is, so any variant behind an environment flag
(``XM_MATCHING_FAST``, ``XM_INCREMENTAL_MATCHING``) is exercised by setting the flag around the run, without changes here.

Nothing is stored. The matcher opens its own connection and commits; ``Session`` hands it a wrapper of ONE
connection whose commit is a no-op, so the whole session (all runs, the hiding of documents) ends in ROLLBACK.

Command line (run from the api folder)::

    python matching_equivalence.py --company <id> --scenario full-vs-full
    python matching_equivalence.py --company <id> --scenario replay --since 2026-12-02T03:00:00+00:00 --candidate fast
    python matching_equivalence.py --company <id> --scenario replay --since last-import --candidate incremental

``--candidate incremental`` (or ``shadow``) replays the last upload(s) through the incremental matcher: baseline = a full run
(flag on, no state yet, so it runs full and records its state and hits), the hidden documents come back, candidate = an
import-source run with the flag on (incremental when allowed; the summary says which fallback it took otherwise), then a
full run as the reference. The state tables are created inside the rolled-back transaction when the database lacks them.
On company ``xm`` (Konig, 80k pairs) the legacy matcher is refused and every full run is forced to ``XM_MATCHING_FAST=1``.
"""
import argparse
import json
import os
import sys
import threading
import time
import types
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

import db
import progress as job_progress
import psycopg
from analysis_window import in_window_sql, window_start
from embedding import embed
from tenant import workspace_id, workspace_scope

# Flags the matcher variants are switched with. Each run sets exactly the flags it is given and unsets the others,
# so a run never inherits a flag from the shell. The fast path is the default of the matcher, so a run that does not
# name XM_MATCHING_FAST gets XM_MATCHING_FAST=0 here: without the flag a run is the legacy engine, as before.
FLAGS = ('XM_MATCHING_FAST', 'XM_INCREMENTAL_MATCHING')
CANDIDATES = {'legacy': {}, 'fast': {'XM_MATCHING_FAST': '1'}, 'incremental': {'XM_INCREMENTAL_MATCHING': 'on'},
              'shadow': {'XM_INCREMENTAL_MATCHING': 'shadow'}}
# The incremental candidate needs the state (and recorded Qdrant hits) of a first full run; with the flag on and no
# state yet, that first run is a full one. The other candidates start from the legacy engine.
BASELINES = {'legacy': {}, 'fast': {}, 'incremental': {'XM_INCREMENTAL_MATCHING': 'on'}, 'shadow': {'XM_INCREMENTAL_MATCHING': 'shadow'}}
STATE_CANDIDATES = ('incremental', 'shadow')
# Companies the legacy matcher must never run on: it holds every listing row at once and takes the 5 GB Colima VM down.
LEGACY_REFUSED = ('xm',)
# xm.matches columns compared; id, created_at and updated_at are new on every run, so they never take part.
MATCH_FIELDS = ('score', 'location_score', 'land_score', 'building_score', 'price_score', 'semantic_score',
                'explanation', 'status')
GROUP_FIELDS = ('score', 'status')
# Modules that must keep the real ``db.connect`` (they never take part in a matching run).
KEEP_REAL_CONNECT = ('db', 'psycopg', '__main__', 'matching_equivalence')
AUDIT_TYPES = ('incremental_shadow', 'incremental_run', 'matching_completed')


# -- snapshots and comparison ----------------------------------------------------------------------------------

def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def match_rows(conn, company_id) -> dict:
    """{(buyer_request_id, property_listing_id): {field: value}} of the company's xm.matches."""
    rows = conn.execute(
        '''SELECT buyer_request_id::text AS buyer, property_listing_id::text AS listing, score, location_score,
                  land_score, building_score, price_score, semantic_score, explanation, status
           FROM xm.matches WHERE company_id=%s''', (company_id,)).fetchall()
    return {(row['buyer'], row['listing']): {
        **{field: float(row[field]) for field in MATCH_FIELDS if field not in ('explanation', 'status')},
        'explanation': _canonical_json(row['explanation']), 'status': row['status']} for row in rows}


def group_rows(conn, company_id) -> dict:
    """{(buyer_group_id, property_group_id): {score, status}} of xm.group_matches, the pairs the lists and history read.

    The match the row points to (match_id) is not compared: at equal scores it is picked by a random match id."""
    rows = conn.execute(
        '''SELECT buyer_group_id::text AS buyer, property_group_id::text AS listing, score, status
           FROM xm.group_matches WHERE company_id=%s''', (company_id,)).fetchall()
    return {(row['buyer'], row['listing']): {'score': float(row['score']), 'status': row['status']} for row in rows}


def _short(value, size=240):
    text = value if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= size else text[:size] + '...'


def _short_pair(left, right, size=240):
    """Both values shortened to a window that holds the first difference (a long explanation often differs late)."""
    if not (isinstance(left, str) and isinstance(right, str)) or max(len(left), len(right)) <= size:
        return _short(left, size), _short(right, size)
    at = next((i for i, (x, y) in enumerate(zip(left, right)) if x != y), min(len(left), len(right)))
    start = max(0, at - size // 4)
    def cut(text):
        end = start + size
        return ('...' if start else '') + text[start:end] + ('...' if len(text) > end else '')
    return cut(left), cut(right)


def semantic_explains(a, b) -> bool:
    """Whether the score change of a semantic-only difference is what the semantic change can cause.

    The semantic score is one weighted part of the score (weights sum to 1), so the score moves the same way and by
    no more than the semantic score does, plus the rounding of both to 2 decimals."""
    d_sem = round(b['semantic_score'] - a['semantic_score'], 2)
    d_score = round(b['score'] - a['score'], 2)
    return abs(d_score) <= abs(d_sem) + 0.02 and d_score * d_sem >= -0.0001


def compare(a: dict, b: dict, examples: int = 5) -> dict:
    """Difference between two snapshots (``match_rows`` or ``group_rows``): ``a`` is the reference, ``b`` the candidate.

    Output is deterministic: counts, then up to ``examples`` rows per kind, sorted by key."""
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed, by_fields, semantic_only, semantic_status = [], {}, [], []
    for key in sorted(set(a) & set(b)):
        left, right = a[key], b[key]
        fields = tuple(field for field in sorted(set(left) | set(right)) if left.get(field) != right.get(field))
        if not fields:
            continue
        changed.append((key, fields))
        by_fields['+'.join(fields)] = by_fields.get('+'.join(fields), 0) + 1
        if 'semantic_score' in fields and set(fields) <= {'semantic_score', 'score'}:
            semantic_only.append(key)
        elif 'semantic_score' in fields and set(fields) <= {'semantic_score', 'score', 'status'}:
            semantic_status.append(key)
    deltas = [round(b[key]['score'] - a[key]['score'], 2) for key in semantic_only]
    explained = {key for key in semantic_only if semantic_explains(a[key], b[key])}
    unexplained = [key for key in semantic_only if key not in explained]

    def row_example(key, source):
        return {'key': list(key), **{field: _short(value) for field, value in source[key].items()}}

    def change_example(key, fields):
        return {'key': list(key), 'fields': {field: list(_short_pair(a[key].get(field), b[key].get(field))) for field in fields}}

    changed_fields = dict(changed)
    return {
        'rows_a': len(a), 'rows_b': len(b), 'identical': len(set(a) & set(b)) - len(changed),
        'only_in_a': len(only_a), 'only_in_b': len(only_b), 'changed': len(changed),
        'equal': not (only_a or only_b or changed),
        'changed_by_fields': dict(sorted(by_fields.items())),
        # Rows whose only difference is semantic_score (and the score it moves): what a Qdrant change causes.
        'semantic_only': {'count': len(semantic_only), 'score_delta_explained': len(explained),
                          'score_delta_unexplained': len(unexplained),
                          'score_delta_min': min(deltas, default=0), 'score_delta_max': max(deltas, default=0)},
        'semantic_and_status': len(semantic_status),
        'examples': {
            'only_in_a': [row_example(key, a) for key in only_a[:examples]],
            'only_in_b': [row_example(key, b) for key in only_b[:examples]],
            'changed': [change_example(key, fields) for key, fields in changed[:examples]],
            'semantic_only': [change_example(key, changed_fields[key]) for key in semantic_only[:examples]],
            'semantic_unexplained': [change_example(key, changed_fields[key]) for key in unexplained[:examples]],
        },
    }


# -- deterministic stand-in for Qdrant ---------------------------------------------------------------------------

class QdrantStub:
    """Answers ``qdrant.query`` the way Qdrant with exact search would, from the documents of one workspace.

    The points are what ingest and reindex upsert: the active documents (buyer requests and listings, whatever their
    review_status) whose message is inside the analysis window, with the vector ``embed(normalized_text)``. A query
    keeps the points of the document type, the category and the transaction types, scores them by cosine (the vectors
    have unit length, so a dot product) and returns the best ``min(limit, 50)``, ties by point id.

    ``refresh()`` takes the snapshot; nothing reads the database after that, so queries are safe from several
    threads. Real Qdrant is not told when a transaction hides a document, so a replay refreshes once, before the
    hiding, and keeps that snapshot for all of its runs."""
    MAX_LIMIT = 50  # qdrant.query caps the limit

    def __init__(self, conn, company_id=None):
        self.conn, self.company_id = conn, company_id
        self.points, self.calls, self._lock = None, 0, threading.Lock()

    def refresh(self) -> int:
        from reindex import point_id_for
        company_id = self.company_id or workspace_id()
        rows = self.conn.execute(
            '''SELECT d.id, d.document_type, d.categories, d.transaction_type, d.normalized_text, d.qdrant_point_id
               FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id
               WHERE d.company_id=%s AND d.active''' + in_window_sql('r') + ' ORDER BY d.id',
            (company_id, window_start(self.conn, company_id))).fetchall()
        vectors, points = {}, []
        for row in rows:
            text = row['normalized_text']
            if text not in vectors:
                vectors[text] = embed(text)
            points.append({'point': str(row['qdrant_point_id'] or point_id_for(row['id'])), 'doc': str(row['id']),
                           'type': row['document_type'], 'categories': set(row['categories'] or ()),
                           'transaction_type': row['transaction_type'] or 'unknown', 'vector': vectors[text]})
        self.points = points
        return len(points)

    def query(self, vector, document_type=None, category=None, limit=10, transaction_types=None):
        if self.points is None:
            self.refresh()
        with self._lock:
            self.calls += 1
        hits = []
        for point in self.points:
            if document_type and point['type'] != document_type:
                continue
            if category and category not in point['categories']:
                continue
            if transaction_types and point['transaction_type'] not in transaction_types:
                continue
            hits.append((sum(x * y for x, y in zip(vector, point['vector'])), point))
        hits.sort(key=lambda item: (-item[0], item[1]['point']))
        return [{'id': point['point'], 'score': score, 'payload': {'postgres_id': point['doc']}}
                for score, point in hits[:min(limit, self.MAX_LIMIT)]]

    __call__ = query


# -- the rolled-back session ------------------------------------------------------------------------------------

class _SharedConnection:
    """The connection the matcher gets: commit does nothing, leaving the ``with`` block neither commits nor closes."""

    def __init__(self, conn):
        self._conn = conn

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _loaded_modules():
    """Loaded modules that may keep their own reference to ``connect`` / ``qdrant_query`` (the matcher and whatever
    variants of it exist): all of them, found by what they hold, not by name."""
    return [module for name, module in list(sys.modules.items())
            if module is not None and isinstance(getattr(module, '__dict__', None), dict)
            and name not in KEEP_REAL_CONNECT]


class _Tally:
    """Counts what the matcher asks of Qdrant (real or stub): the matcher swallows every exception of the query and
    falls back to the no-Qdrant path, so two runs that both fell back would look identical without this."""

    def __init__(self):
        self.calls = self.hits = self.errors = 0
        self.last_error = None
        self._lock = threading.Lock()

    def snapshot(self):
        return {'calls': self.calls, 'hits': self.hits, 'errors': self.errors}

    def wrap(self, query):
        def counted(*args, **kwargs):
            try:
                found = query(*args, **kwargs)
            except Exception as problem:
                with self._lock:
                    self.calls += 1
                    self.errors += 1
                    self.last_error = f'{type(problem).__name__}: {problem}'
                raise
            with self._lock:
                self.calls += 1
                self.hits += len(found or ())
            return found
        return counted


@contextmanager
def flags(env=None):
    """Set exactly ``env`` among the matching flags (and any other variable it names) for the block."""
    env = dict(env or {})
    names = {*FLAGS, *env}
    saved = {name: os.environ.get(name) for name in names}
    for name in names:
        os.environ.pop(name, None)
    os.environ.update(env)
    os.environ.setdefault('XM_MATCHING_FAST', '0')
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class Session:
    """One transaction for the whole comparison. ``with Session(company) as s: s.run(...)``; leaving it rolls back.

    ``qdrant``: ``'real'`` (the configured Qdrant, read only), ``'stub'`` (``QdrantStub``) or any callable with the
    ``qdrant.query`` signature. While the session is active no other database connection can be opened (that would
    be one nobody rolls back): it raises, and ``run`` fails if the matcher swallowed that error."""

    def __init__(self, company_id, qdrant='real'):
        self.company_id, self.qdrant_mode = company_id, qdrant
        self.conn = self.shared = self.stub = None
        self.tally, self.stray_connections = _Tally(), []
        self._stack = []

    def __enter__(self):
        try:
            self._enter()
        except BaseException:
            self.__exit__(*sys.exc_info())  # undo the steps already taken; __exit__ is not called when __enter__ raises
            raise
        return self

    def _enter(self):
        import matcher  # imported before the patches: its own references are what they replace
        import qdrant
        scope = workspace_scope(self.company_id)
        scope.__enter__()
        self._stack.append(scope.__exit__)
        self.conn = db.connect()  # before the patches: this one is real
        self._stack.append(lambda *exc: (self.conn.rollback(), self.conn.close()))
        self.shared = _SharedConnection(self.conn)
        if self.qdrant_mode == 'stub':
            self.stub = QdrantStub(self.conn, self.company_id)
            query = self.stub.query
        elif callable(self.qdrant_mode):
            query = self.qdrant_mode
        else:
            query = qdrant.query
        self._patch_all(self.tally.wrap(query), qdrant.query)

    def _patch_all(self, query, real_query):
        self._real_connect, self._fake_connect = db.connect, (lambda: self.shared)
        self._real_query, self._fake_query = real_query, query
        real_psycopg = psycopg.connect

        def refuse(*args, **kwargs):
            self.stray_connections.append('psycopg.connect')  # never the connection string: it holds the password
            raise RuntimeError('matching_equivalence: a database connection was opened outside the rolled-back session')
        patches = [patch.object(db, 'connect', self._fake_connect), patch.object(psycopg, 'connect', refuse),
                   patch.object(psycopg.Connection, 'connect', classmethod(lambda cls, *args, **kwargs: refuse(*args)))]
        for module in _loaded_modules():
            for name, value in list(vars(module).items()):
                if name == 'connect' and value is self._real_connect:
                    patches.append(patch.object(module, name, self._fake_connect))
                elif isinstance(value, types.MethodType) and value == real_psycopg:  # from psycopg import connect
                    patches.append(patch.object(module, name, refuse))
                elif name == 'qdrant_query' and value is real_query:
                    patches.append(patch.object(module, name, query))
        patches.append(patch.object(sys.modules['qdrant'], 'query', query))
        for item in patches:
            item.start()
            self._stack.append(lambda *exc, item=item: item.stop())
        self._stack.append(lambda *exc: self._unbind_fakes())

    def _unbind_fakes(self):
        """A module first imported while the patches were on (``from db import connect`` inside a function) keeps the
        fake after the session: put the real ones back."""
        for module in _loaded_modules():
            namespace = vars(module)
            if namespace.get('connect') is self._fake_connect:
                module.connect = self._real_connect
            if namespace.get('qdrant_query') is self._fake_query:
                module.qdrant_query = self._real_query

    def __exit__(self, *exc):
        error = None
        while self._stack:
            try:
                self._stack.pop()(*exc)
            except Exception as problem:  # keep unwinding: the rollback must happen
                error = error or problem
        if error and not exc[0]:
            raise error
        return False

    # -- steps ---------------------------------------------------------------------------------------------------
    def refresh_qdrant(self):
        """Take the stub's snapshot now (a no-op for real Qdrant)."""
        return self.stub.refresh() if self.stub else None

    def run(self, name, env=None, *, source='recompute', limit_per_request=None, matching_mode=None, groups=False):
        """One ``recompute_matches`` with ``env`` as the matching flags; returns the run's rows and timings."""
        import matcher
        env, forced = self._guard_legacy(name, env)
        after = self.conn.execute('SELECT coalesce(max(id),0) AS id FROM xm.audit_events').fetchone()['id']
        asked = self.tally.snapshot()
        started = time.perf_counter()
        # The matcher prints its progress to stdout; the CLI keeps stdout for the JSON.
        with flags(env), redirect_stdout(sys.stderr), job_progress.active(job_progress.NoProgress()):
            inserted = matcher.recompute_matches(self.company_id, limit_per_request, source=source,
                                                 matching_mode=matching_mode)
        seconds = time.perf_counter() - started
        if self.stray_connections:
            raise RuntimeError(f'run {name!r} tried to open {len(self.stray_connections)} database connection(s) outside the '
                               f'rolled-back session: {self.stray_connections[:3]}')
        rows = match_rows(self.conn, self.company_id)
        audit = [{'event_type': row['event_type'], **row['details']} for row in self.conn.execute(
            '''SELECT event_type, details FROM xm.audit_events WHERE company_id=%s AND id>%s AND event_type=ANY(%s)
               ORDER BY id''', (self.company_id, after, list(AUDIT_TYPES))).fetchall()]
        peak = self._peak_rss_mb()
        return {'name': name, 'env': dict(env or {}), 'forced_fast': forced, 'source': source, 'inserted': inserted, 'rows': rows,
                'groups': group_rows(self.conn, self.company_id) if groups else None, 'seconds': round(seconds, 2),
                'peak_rss_mb': peak, 'audit': audit,
                'qdrant': {key: value - asked[key] for key, value in self.tally.snapshot().items()},
                'qdrant_last_error': self.tally.last_error}

    def _guard_legacy(self, name, env):
        """(env, forced): on a company the legacy matcher must not run on, a run that would be legacy gets XM_MATCHING_FAST=1
        (the fast path stores the same rows); asking for the legacy one explicitly is an error."""
        env = dict(env or {})
        if self.company_id not in LEGACY_REFUSED:
            return env, False
        fast = env.get('XM_MATCHING_FAST', '').strip().lower() in ('1', 'true', 'yes', 'on')
        if env.get('XM_INCREMENTAL_MATCHING', '').strip().lower() in ('shadow', 'on') or fast:
            return env, False
        if 'XM_MATCHING_FAST' in env:
            raise ValueError(f'run {name!r}: the legacy matcher is refused on company {self.company_id!r} (it runs out of memory)')
        env['XM_MATCHING_FAST'] = '1'
        return env, True

    # -- the state of the incremental matcher ---------------------------------------------------------------------
    def ensure_state_tables(self):
        """Create xm.matching_state / xm.matching_hits inside this (rolled back) transaction when the database lacks them."""
        import matching_incremental
        self.conn.execute(matching_incremental.state_ddl())

    def reset_state(self):
        """Forget the recorded state of the company (inside the session), so the next flag-on run is a full one."""
        self.conn.execute('DELETE FROM xm.matching_hits WHERE company_id=%s', (self.company_id,))
        self.conn.execute('DELETE FROM xm.matching_state WHERE company_id=%s', (self.company_id,))

    @staticmethod
    def _peak_rss_mb():
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return round(peak / (1024 * 1024 if sys.platform == 'darwin' else 1024), 1)  # whole process, ever
        except Exception:
            return None

    def hide_since(self, since) -> list:
        """Make the company's active documents created after ``since`` inactive; returns their ids."""
        return [row['id'] for row in self.conn.execute(
            'UPDATE xm.documents SET active=false WHERE company_id=%s AND active AND created_at>%s RETURNING id',
            (self.company_id, since)).fetchall()]

    def restore(self, ids):
        if ids:
            self.conn.execute('UPDATE xm.documents SET active=true WHERE id=ANY(%s)', (list(ids),))

    def newest_refresh(self):
        row = self.conn.execute('SELECT refreshed_at FROM xm.workspace_cache_state WHERE company_id=%s',
                                (self.company_id,)).fetchone()
        return row['refreshed_at'] if row else None

    def last_import_start(self):
        """Just before the first document of the company's newest import that has documents (``--since last-import``)."""
        row = self.conn.execute(
            '''SELECT min(created_at) - interval '1 microsecond' AS since FROM xm.documents
               WHERE company_id=%s AND import_id=(SELECT i.id FROM xm.imports i WHERE i.company_id=%s
                    AND EXISTS (SELECT 1 FROM xm.documents d WHERE d.import_id=i.id) ORDER BY i.created_at DESC LIMIT 1)''',
            (self.company_id, self.company_id)).fetchone()
        return row['since'] if row else None


# -- scenarios --------------------------------------------------------------------------------------------------

def _path(run):
    """{'path': 'full'|'incremental', 'reason': why it was full} of a run made with the flag on or shadow, from its audit row."""
    for event in run['audit']:
        if event['event_type'] == 'incremental_run':
            return {key: event.get(key) for key in ('path', 'reason')}
    return {}


def _summary(run):
    summary = {key: run[key] for key in ('name', 'env', 'source', 'inserted', 'seconds', 'peak_rss_mb', 'audit', 'qdrant')} | {
        'rows': len(run['rows'])}
    if run.get('forced_fast'):
        summary['forced_fast'] = True
    summary.update(_path(run))
    return summary


def _qdrant_warnings(runs) -> list:
    """What the verdict of equal does not show: a Qdrant that raised (the matcher then ran without it) or that never
    found anything, so the semantic path was not exercised."""
    runs = list(runs)
    errors = sum(run['qdrant']['errors'] for run in runs)
    warnings = []
    if errors:
        last = next((run['qdrant_last_error'] for run in reversed(runs) if run['qdrant_last_error']), None)
        warnings.append(f'Qdrant raised {errors} error(s) (last: {last}); the matcher fell back to the no-Qdrant path, '
                        'so the semantic part of the comparison is not valid.')
    elif sum(run['qdrant']['hits'] for run in runs) == 0:
        warnings.append('Qdrant returned no hit in any run: the semantic path was not exercised.')
    return warnings


def _compare_runs(reference, other, examples):
    result = {'matches': compare(reference['rows'], other['rows'], examples)}
    if reference['groups'] is not None and other['groups'] is not None:
        result['group_matches'] = compare(reference['groups'], other['groups'], examples)
    result['equal'] = all(part['equal'] for part in result.values() if isinstance(part, dict))
    return result


def full_vs_full(company_id, *, qdrant='real', groups=False, examples=5, env=None, source='recompute',
                 limit_per_request=None, matching_mode=None, session=None) -> dict:
    """Two full runs in the same transaction. On a static database they must be identical."""
    def go(active):
        active.refresh_qdrant()
        if (env or {}).get('XM_INCREMENTAL_MATCHING', '').strip().lower() in ('shadow', 'on'):
            active.ensure_state_tables()
        kwargs = dict(source=source, limit_per_request=limit_per_request, matching_mode=matching_mode, groups=groups)
        first = active.run('full_1', env, **kwargs)
        second = active.run('full_2', env, **kwargs)
        verdict = _compare_runs(first, second, examples)
        return {'scenario': 'full-vs-full', 'company_id': company_id, 'qdrant': _qdrant_name(qdrant),
                'runs': [_summary(first), _summary(second)], 'comparisons': {'full_1_vs_full_2': verdict},
                'equal': verdict['equal'], 'qdrant_errors': first['qdrant']['errors'] + second['qdrant']['errors'],
                'warnings': _qdrant_warnings([first, second])}
    if session is not None:
        return go(session)
    with Session(company_id, qdrant) as active:
        return go(active)


def replay(company_id, *, since=None, candidate='incremental', qdrant='real', groups=False, examples=5,
           runs=('baseline', 'candidate', 'full'), baseline_env=None, candidate_env=None, limit_per_request=None,
           matching_mode=None, session=None) -> dict:
    """Replay the last upload(s): documents created after ``since`` are hidden, a baseline full run is made, the documents
    come back, the candidate runs, then a full legacy run is the reference.

    ``since``: a datetime, an ISO string, ``'last-import'`` (just before the newest import) or None (the newest
    ``workspace_cache_state.refreshed_at``, which is later than the documents of the last upload unless the data
    changed since: then nothing is replayed, and the summary says so). ``runs`` picks the steps."""
    unknown = set(runs) - {'baseline', 'candidate', 'full'}
    if unknown or candidate not in CANDIDATES:
        raise ValueError(f'unknown runs {sorted(unknown)} or candidate {candidate!r}')
    if candidate == 'legacy' and company_id in LEGACY_REFUSED:
        raise ValueError(f'the legacy matcher is refused on company {company_id!r}: it runs out of memory (use --candidate fast)')

    def go(active):
        moment = since
        if moment is None:
            moment = active.newest_refresh()
        elif moment == 'last-import':
            moment = active.last_import_start()
        elif isinstance(moment, str):
            moment = parse_moment(moment)
        if moment is None:
            raise ValueError('no --since given and the company has no refresh time or import to start from')
        active.refresh_qdrant()  # real Qdrant keeps its points while documents are hidden
        kwargs = dict(limit_per_request=limit_per_request, matching_mode=matching_mode, groups=groups)
        done = {}
        if candidate in STATE_CANDIDATES:
            active.ensure_state_tables()
            active.reset_state()   # the baseline must be a full run that records the state the candidate starts from
        hidden = active.hide_since(moment)
        if 'baseline' in runs:
            done['baseline'] = active.run('baseline', {**BASELINES[candidate], **(baseline_env or {})}, source='import', **kwargs)
        active.restore(hidden)
        if 'candidate' in runs:
            done['candidate'] = active.run('candidate', {**CANDIDATES[candidate], **(candidate_env or {})}, source='import', **kwargs)
        if 'full' in runs:
            done['full'] = active.run('full', dict(baseline_env or {}), source='recompute', **kwargs)
        comparisons = {}
        if 'candidate' in done and 'full' in done:
            comparisons['candidate_vs_full'] = _compare_runs(done['full'], done['candidate'], examples)
        if 'baseline' in done and 'full' in done:
            # Not expected to be equal: it shows what the replayed upload changed (the scenario must change something).
            comparisons['baseline_vs_full'] = _compare_runs(done['full'], done['baseline'], examples)
        result = {'scenario': 'replay', 'company_id': company_id, 'candidate': candidate, 'qdrant': _qdrant_name(qdrant),
                  'since': moment.isoformat(), 'documents_hidden': len(hidden),
                  'runs': [_summary(done[name]) for name in ('baseline', 'candidate', 'full') if name in done],
                  'comparisons': comparisons, 'equal': comparisons['candidate_vs_full']['equal'] if 'candidate_vs_full' in comparisons else None,
                  'qdrant_errors': sum(run['qdrant']['errors'] for run in done.values()), 'warnings': _qdrant_warnings(done.values())}
        if 'candidate' in done:
            result['candidate_path'] = _path(done['candidate'])
        if not hidden:
            result['warning'] = 'No document was created after --since: nothing was replayed. Use --since last-import.'
        return result
    if session is not None:
        return go(session)
    with Session(company_id, qdrant) as active:
        return go(active)


def _qdrant_name(qdrant):
    return qdrant if isinstance(qdrant, str) else 'custom'


def parse_moment(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _parse_env(items):
    env = {}
    for item in items or ():
        name, _, value = item.partition('=')
        if not name or not _:
            raise SystemExit(f'--env expects NAME=VALUE, got {item!r}')
        env[name] = value
    return env


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Equivalence harness for the matching engine (always rolled back).')
    parser.add_argument('--company', required=True, help='company_id (workspace) to match')
    parser.add_argument('--scenario', choices=('full-vs-full', 'replay'), required=True)
    parser.add_argument('--since', help="replay: ISO timestamp, 'last-import', or omitted for the newest workspace_cache_state.refreshed_at")
    parser.add_argument('--candidate', choices=sorted(CANDIDATES), default='incremental', help='replay: engine under test')
    parser.add_argument('--runs', default='baseline,candidate,full', help='replay: steps to run, comma separated')
    parser.add_argument('--qdrant', choices=('real', 'stub'), default='real', help='stub = exact search over the database, no network')
    parser.add_argument('--groups', action='store_true', help='also compare xm.group_matches')
    parser.add_argument('--examples', type=int, default=5)
    parser.add_argument('--env', action='append', metavar='NAME=VALUE', help='extra environment for every run of full-vs-full / the candidate of replay')
    parser.add_argument('--env-all', action='append', metavar='NAME=VALUE', help='replay: extra environment for the baseline and the full run as well')
    parser.add_argument('--limit-per-request', type=int)
    parser.add_argument('--matching-mode', choices=('company', 'sales'))
    args = parser.parse_args(argv)
    extra = _parse_env(args.env)
    common = dict(qdrant=args.qdrant, groups=args.groups, examples=args.examples,
                  limit_per_request=args.limit_per_request, matching_mode=args.matching_mode)
    if args.scenario == 'full-vs-full':
        summary = full_vs_full(args.company, env=extra, **common)
    else:
        summary = replay(args.company, since=args.since, candidate=args.candidate, candidate_env={**_parse_env(args.env_all), **extra},
                         baseline_env=_parse_env(args.env_all),
                         runs=tuple(part.strip() for part in args.runs.split(',') if part.strip()), **common)
    print(json.dumps(summary, indent=2, default=str))
    for warning in summary['warnings']:
        print('WARNING:', warning, file=sys.stderr)
    if summary['qdrant_errors']:
        return 2  # the verdict cannot be trusted
    return 0 if summary['equal'] in (True, None) else 1


if __name__ == '__main__':
    sys.exit(main())
