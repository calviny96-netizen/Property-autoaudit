"""Incremental matching: recompute only the pairs an upload can have changed (``XM_INCREMENTAL_MATCHING=off|shadow|on``).

The flag is read on every run. ``off`` (the default, also any unknown value) never reaches this module: the run is the
legacy or the fast one, and nothing is written to ``xm.matching_state`` / ``xm.matching_hits``.

With ``shadow`` or ``on`` every run goes through ``run`` (the fast pieces of ``matcher``, proven identical to the legacy
body) and records its state in the same transaction as its rows:

* ``xm.matching_state``: the watermark (newest ``created_at`` of the documents the run matched), the fingerprint of every
  non-document input, an additive digest of the document rows created up to the watermark, a digest of the match rows
  the run left, and the times of the last full and incremental run.
* ``xm.matching_hits``: per canonical buyer and category, in the order the run asked, the Qdrant hits its semantic score
  came from; a buyer whose Qdrant call failed is flagged and is recomputed live by the next run.

``on`` and ``source='import'`` may then run incrementally. The run is full instead (and says why, ``reason``) when:

  source_not_import      reprocess, settings changes, scope changes and maintenance stay full
  limit_per_request      a per-buyer limit was asked for
  tables_missing         the DDL did not run (``ensure_schema`` skips it when tables are locked)
  no_state               nothing recorded yet, or no documents
  fingerprint:<parts>    match_settings, matching_mode / scope, search_terms, analysis window, watchlist, location index,
                         glossary, reprocess_pending, or the code (matcher, rules, location data, embedding, parser ...)
  membership_changed     the digest of the documents created up to the watermark differs: a document was changed,
                         deactivated, sent to review, approved, deleted or added below the watermark outside an upload
  matches_changed        the match rows are not the ones the recorded run left (another run or a manual edit)
  full_too_old           the last full run is older than ``XM_INCREMENTAL_MAX_AGE_HOURS`` (default 48; 0 = no limit)
  no_hits                no recorded Qdrant hits
  dirty_over_limit       more than 20 % (``XM_INCREMENTAL_MAX_DIRTY``) of the buyer or of the listing groups are dirty; the buyers
                         a new point ties at the cut of a top 50 (matched live, like dirty ones) count as dirty buyers
  incremental_error      reading the record, planning or computing raised before anything was written

Dirty groups are the content groups (content_key, else segment_text, else raw_text; canonical = smallest id; monitored =
any copy in scope) with a document created after the watermark. That covers a new group, a new copy, a canonical change
(a copy with a lower id) and a monitored change.

* R1  dirty (and failed, and unrecorded) buyers against every listing: the per-buyer code of a full run, live Qdrant.
* R2  clean buyers against the dirty listings only: the same code with an index of the dirty listings, Qdrant replaced by
      the recorded hits (mapped to today's canonical ids, same category order) plus, for each new listing document that
      Qdrant would hold, the cosine computed here and inserted in the recorded top 50 when it qualifies. A clean buyer
      for whom a new point lands within 1e-6 of the cut of a full top 50 (a tie Qdrant breaks arbitrarily) is not guessed:
      it joins R1 and is matched against live Qdrant.
* R3  a new point that enters a clean buyer's recorded top 50 pushes its last hit out, and a full run then scores the pushed-out
      pair without it (the default semantic score, or no pair at all when Qdrant was its only route, as for a buyer without a
      location in company mode with no search terms). So every clean pair whose Qdrant score differs between the recorded and
      the adjusted hits is evaluated again, alone (the buyer against an index of exactly those listings, adjusted hits, no
      Qdrant call), and its old row is replaced by the result, a row or none. One ``assess_pair`` per displaced pair, not a
      buyer, so these buyers do not count as dirty.
* --  every other clean buyer / clean listing pair: the stored row stays.

What is still not the same as a full run at the same Qdrant state: the approximation of Qdrant itself. The new points are
inserted in the recorded top 50 by exact cosine; real Qdrant (HNSW) may not return a point exact search ranks inside, or may
return one it ranks outside. That is noise of the same kind a second full run has, and it is not removable here: ``shadow``
measures it on production data and the nightly full run of the worker removes it. A replay against real Qdrant therefore only
bounds that noise (the stub, exact search, shows exactness); the tests use the stub.

A company that has run on incremental results for more than ``XM_INCREMENTAL_MAX_AGE_HOURS`` (default 48) since its last full
run goes full on its next import (``full_too_old``), so the bound does not depend on the nightly step having run.

Concurrency: the digest and the watermark are taken before the universe is read (``_digest_before_load``), so a document
edited by anyone, at any time during the run, makes the next run's digest differ instead of being recorded as matched.
A run with ``limit_per_request`` stores truncated rows: it records no state and deletes the one that was there.
"""
import hashlib
import json
import math
import operator
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import matcher
from analysis_window import in_window_sql, window_start
from embedding import embed
from entities import backfill_content_keys
from location_index import load_index
from matching_rules import location_radius, prepare_document
from matching_scope import load_matching_scope

STATE_VERSION = 1
HITS_LIMIT = 50                 # qdrant.query caps every query at 50 hits
DEFAULT_MAX_DIRTY = 0.20
DEFAULT_MAX_AGE_HOURS = 48.0
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(current_setting('xm.workspace_id'), 9042026))"
# Files whose change can change what a pair scores: a deploy of any of them makes the next run full.
CODE_FILES = ('matcher.py', 'matching_incremental.py', 'matching_rules.py', 'location_index.py', 'embedding.py',
              'matching_scope.py', 'parser.py', 'locations.py', 'location_data.py', 'analysis_window.py', 'search_terms.py',
              # what a Qdrant point is and how a query reads it (HitsAdjuster mirrors both), how documents are grouped
              'qdrant.py', 'reindex.py', 'entities.py', 'stock.py')
# Two scores closer than this are a tie: Qdrant stores float32, the new points are scored here in float64.
TIE_EPSILON = 1e-6
_dot = getattr(math, 'sumprod', None) or (lambda left, right: sum(map(operator.mul, left, right)))


def max_dirty_fraction() -> float:
    try:
        return float(os.getenv('XM_INCREMENTAL_MAX_DIRTY', '') or DEFAULT_MAX_DIRTY)
    except ValueError:
        return DEFAULT_MAX_DIRTY


def max_age_hours() -> float:
    """How long a company may run on incremental results since its last full run (0 or less: no limit)."""
    try:
        return float(os.getenv('XM_INCREMENTAL_MAX_AGE_HOURS', '') or DEFAULT_MAX_AGE_HOURS)
    except ValueError:
        return DEFAULT_MAX_AGE_HOURS


# -- tables and state ---------------------------------------------------------------------------------------------

def tables_ready(conn) -> bool:
    row = conn.execute("SELECT to_regclass('xm.matching_state') IS NOT NULL AND to_regclass('xm.matching_hits') IS NOT NULL AS ok").fetchone()
    return bool(row['ok'])


def state_ddl() -> str:
    """The CREATE TABLE statements of schema.sql (the part between the markers), for sessions that must make them."""
    text = Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
    return text.split('-- matching-state:begin', 1)[1].split('-- matching-state:end', 1)[0]


def load_state(conn, company_id):
    return conn.execute('''SELECT *, extract(epoch FROM clock_timestamp() - last_full_at) AS full_age_seconds
                           FROM xm.matching_state WHERE company_id=%s''', (company_id,)).fetchone()


@dataclass
class Recorded:
    """The recorded hits of one buyer: ``hits`` = [(category, [(postgres_id, score)])] in the order of the run."""
    failed: bool = False
    hits: list = field(default_factory=list)


def load_hits(conn, company_id) -> dict:
    """{buyer id: Recorded}, streamed so the jsonb of 8,500 rows is never held twice."""
    found = {}
    with conn.cursor(name='xm_matching_hits') as cursor:
        cursor.itersize = 1000
        cursor.execute('SELECT buyer_id::text AS buyer, category, failed, hits FROM xm.matching_hits '
                       'WHERE company_id=%s ORDER BY buyer_id, position', (company_id,))
        for row in cursor:
            entry = found.setdefault(row['buyer'], Recorded())
            if row['failed']:
                entry.failed = True
            else:
                entry.hits.append((row['category'], [(pid, score) for pid, score in row['hits']]))
    return found


HITS_INSERT = ('INSERT INTO xm.matching_hits(company_id, buyer_id, position, category, failed, hits) '
               'VALUES (%s,%s::uuid,%s,%s,%s,%s::jsonb)')


def hit_rows(company_id, buyer_id, hits):
    """Rows of xm.matching_hits for one buyer: a result of ``qdrant_hits`` or its exception (failed)."""
    if isinstance(hits, BaseException):
        return [(company_id, buyer_id, 0, None, True, '[]')]
    return [(company_id, buyer_id, position, category, False, json.dumps([[pid, score] for pid, score in pairs]))
            for position, (category, pairs) in enumerate(hits)]


def write_hit_rows(conn, rows):
    for start in range(0, len(rows), 500):
        with conn.cursor() as cursor:
            cursor.executemany(HITS_INSERT, rows[start:start + 500])


# -- fingerprint, digests -----------------------------------------------------------------------------------------

def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode('utf-8')).hexdigest()[:16]


def code_version() -> str:
    folder, digest = Path(__file__).parent, hashlib.sha256()
    for name in CODE_FILES:
        path = folder / name
        digest.update(name.encode() + b'\0' + (path.read_bytes() if path.exists() else b'-'))
    return digest.hexdigest()[:16]


def compute_fingerprint(conn, company_id, scope, window):
    """(fingerprint, parts): a short hash of every non-document input of a run, and the hash of each part."""
    settings = conn.execute("SELECT to_jsonb(m) - 'updated_at' AS j FROM xm.match_settings m WHERE company_id=%s", (company_id,)).fetchone()
    prefs = conn.execute('''SELECT matching_mode, search_terms, analysis_from, reprocess_pending_since, reprocess_reasons
                            FROM xm.app_preferences WHERE company_id=%s''', (company_id,)).fetchone() or {}
    watchlist = [row['phone'] for row in conn.execute('SELECT phone FROM xm.tracked_sales WHERE company_id=%s ORDER BY phone', (company_id,)).fetchall()]
    location = conn.execute('SELECT md5(data::text) AS h FROM xm.location_indexes WHERE company_id=%s', (company_id,)).fetchone()
    glossary = [list(row.values()) for row in conn.execute(
        'SELECT alias, canonical, kind, parent FROM xm.glossary WHERE company_id=%s ORDER BY alias, canonical, kind, parent', (company_id,)).fetchall()]
    parts = {
        'format': STATE_VERSION,
        'settings': _hash(settings and settings['j']),
        # the mode the run applied (an upload's mode is stored afterwards, so the stored column alone would flip after it)
        'matching_mode': _hash(scope.mode),
        'scope': _hash([scope.mode, list(scope.terms), sorted(scope.phones)]),
        'search_terms': _hash(prefs.get('search_terms')),
        'analysis_from': _hash([prefs.get('analysis_from'), window]),
        'watchlist': _hash(watchlist),
        'location': _hash(location and location['h']),
        'glossary': _hash(glossary),
        'reprocess_pending': _hash([prefs.get('reprocess_pending_since'), prefs.get('reprocess_reasons')]),
        'code': code_version(),
    }
    return _hash(parts), parts


# The document rows are hashed as a whole (minus the columns assign_entities and reindex rewrite without changing what a
# pair is): any column of today or of a later schema takes part, so any edit of a document row below the watermark shows.
_DIGEST_SQL = '''SELECT count(*) AS n, coalesce(sum(hashtextextended(j, 0)::numeric), 0) AS a, coalesce(sum(hashtextextended(j, 1)::numeric), 0) AS b
  FROM (SELECT (to_jsonb(d) - 'entity_id' - 'qdrant_point_id')::text AS j FROM xm.documents d
        WHERE d.company_id=%s AND d.created_at <= %s{after}) s'''


def membership_digest(conn, company_id, upto, after=None):
    """(documents, hash a, hash b) of the document rows created in (after, upto]; additive, so digests of consecutive
    ranges add up and the order of the rows does not matter."""
    sql, params = _DIGEST_SQL.format(after=' AND d.created_at > %s' if after is not None else ''), [company_id, upto]
    if after is not None:
        params.append(after)
    row = conn.execute(sql, params).fetchone()
    return int(row['n']), int(row['a']), int(row['b'])


def digest_text(parts) -> str:
    return ':'.join(str(part) for part in parts)


def parse_digest(text):
    return tuple(int(part) for part in text.split(':'))


def matches_digest(conn, company_id):
    row = conn.execute('''SELECT count(*) AS n, coalesce(sum(hashtextextended(concat_ws('|', buyer_request_id, property_listing_id, score,
             location_score, land_score, building_score, price_score, semantic_score, status, explanation::text), 0)::numeric), 0) AS h
           FROM xm.matches WHERE company_id=%s''', (company_id,)).fetchone()
    return f"{int(row['n'])}:{int(row['h'])}"


# -- the rows of a run, in memory (shadow) ------------------------------------------------------------------------

def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _explanation_key(value) -> str:
    """The explanation of a row for the shadow comparison: a hash of its canonical JSON. Two snapshots of the whole company
    are held at once, and the explanations (about 470 characters a row) are most of their size; equal text, equal hash."""
    return hashlib.sha256(_canonical_json(value).encode('utf-8')).hexdigest()[:24]


def candidate_fields(candidate) -> dict:
    """The compared fields of one candidate as ``matching_equivalence.match_rows`` reads them back from the table."""
    score, _listing, loc, land, building, price, semantic, explanation, status = candidate
    return {'score': round(score, 2), 'location_score': round(loc, 2), 'land_score': round(land, 2),
            'building_score': round(building, 2), 'price_score': round(price, 2), 'semantic_score': round(semantic, 2),
            'explanation': _explanation_key(json.loads(json.dumps(explanation))), 'status': status}


def snapshot_rows(conn, company_id) -> dict:
    """{(buyer, listing): fields} of the stored rows, streamed (the explanations are the bulk)."""
    rows = {}
    with conn.cursor(name='xm_shadow_rows') as cursor:
        cursor.itersize = 5000
        cursor.execute('''SELECT buyer_request_id::text AS buyer, property_listing_id::text AS listing, score, location_score,
                  land_score, building_score, price_score, semantic_score, explanation, status
                  FROM xm.matches WHERE company_id=%s''', (company_id,))
        for row in cursor:
            rows[(row['buyer'], row['listing'])] = {
                **{name: float(row[name]) for name in ('score', 'location_score', 'land_score', 'building_score', 'price_score', 'semantic_score')},
                'explanation': _explanation_key(row['explanation']), 'status': row['status']}
    return rows


# -- the incremental computation ----------------------------------------------------------------------------------

@dataclass
class NewPoint:
    id: str
    categories: frozenset
    transaction_type: str
    vector: list


def load_new_points(conn, company_id, window, since) -> list:
    """The listing documents created after ``since`` that Qdrant holds: active, in the analysis window, whatever their
    review status (they take slots in a top 50 even when matching never uses them). Vector = embed(normalized_text),
    the text ingest and reindex upsert."""
    rows = conn.execute(
        '''SELECT d.id, d.normalized_text, d.categories, d.transaction_type FROM xm.documents d
           JOIN xm.raw_messages r ON r.id=d.raw_message_id
           WHERE d.company_id=%s AND d.document_type='property_listing' AND d.active AND d.created_at > %s''' + in_window_sql('r')
        + ' ORDER BY d.id', (company_id, since, window)).fetchall()
    vectors, points = {}, []
    for row in rows:
        text = row['normalized_text']
        if text not in vectors:
            vectors[text] = embed(text)
        points.append(NewPoint(str(row['id']), frozenset(row['categories'] or ()), row['transaction_type'] or 'unknown', vectors[text]))
    return points


class HitsAdjuster:
    """Recorded hits of a buyer -> the hits Qdrant would return now: each new point that passes the query's filters (company,
    document type, active, category, purpose) and ranks inside the top 50 of the category is inserted in score order.

    A new point whose score is within ``TIE_EPSILON`` of the last hit of a full list (or of the hit it would push out) is a
    tie at the cut: Qdrant breaks it arbitrarily and the cosine computed here is not Qdrant's float32, so the adjuster does not
    guess. ``check`` says so (``tie``) and the caller recomputes that buyer with live Qdrant."""

    def __init__(self, points, canonical_by_id=None):
        self.points = points
        # {point id: canonical listing id} of the universe: ties between points of one listing group do not matter (below)
        self.canonical_by_id = canonical_by_id
        self.by_category = {}
        for point in points:
            for category in point.categories:
                self.by_category.setdefault(category, []).append(point)

    def check(self, request, recorded):
        """(hits, changed, tie). Hits already recorded are never added twice (a replay's Qdrant already holds the new points)."""
        if not self.points:
            return recorded, False, False
        purposes = matcher.PURPOSE_OFFERS.get(request.get('transaction_type') or 'unknown')
        allowed = {*purposes, 'unknown'} if purposes else None
        vector, changed, tie, adjusted = None, False, False, []
        for category, pairs in recorded:
            pool = self.points if category is None else self.by_category.get(category, ())
            have, extra = None, []
            for point in pool:
                if allowed is not None and point.transaction_type not in allowed:
                    continue
                if have is None:
                    have = {pid for pid, _ in pairs}
                if point.id in have:
                    continue
                if vector is None:
                    vector = embed(request['normalized_text'])
                score = _dot(vector, point.vector)
                if len(pairs) >= HITS_LIMIT and score < pairs[-1][1] - TIE_EPSILON:
                    continue
                extra.append((point.id, score))
            if extra:
                merged = sorted([*pairs, *extra], key=lambda hit: -hit[1])   # stable: ties keep the recorded first
                if len(merged) > HITS_LIMIT and merged[HITS_LIMIT - 1][1] - merged[HITS_LIMIT][1] <= TIE_EPSILON \
                        and not self._same_listing(merged):
                    tie = True
                pairs = merged[:HITS_LIMIT]
                changed = True
            adjusted.append((category, pairs))
        return adjusted, changed, tie

    def _same_listing(self, merged) -> bool:
        """True when every hit of the tie at the cut (the hits scoring within ``TIE_EPSILON`` of slots 50 and 51) is a point of
        one and the same listing group: whichever of them Qdrant keeps, ``match_request`` reads the same listing with the same
        score (it maps hits to canonical ids), so the tie decides nothing. A repost of an old listing is such a tie. A point
        that is no listing of the universe (a document in review, say) is its own group: it takes a slot another listing may
        lose."""
        if self.canonical_by_id is None:
            return False
        high, low = merged[HITS_LIMIT - 1][1] + TIE_EPSILON, merged[HITS_LIMIT][1] - TIE_EPSILON
        groups = {self.canonical_by_id.get(hit_id) for hit_id, score in merged if low <= score <= high}
        return len(groups) == 1 and None not in groups

    def adjust(self, request, recorded):
        """(hits, changed) of ``check``."""
        hits, changed, _tie = self.check(request, recorded)
        return hits, changed


@dataclass
class Prepared:
    """What a run holds after loading: the prepared documents and their lookups."""
    scope: object
    settings: dict
    window: object
    universe: object
    location_index: object
    index: object
    ctx: object

    @property
    def requests(self):
        return self.universe.requests

    @property
    def listings(self):
        return self.universe.listings


@dataclass
class Result:
    rows: list = field(default_factory=list)            # (request, candidate): the rows R1 and R2 produce
    hits: dict = field(default_factory=dict)            # buyer id -> hits or exception to record (replaces the old rows)
    dirty_buyers: set = field(default_factory=set)      # the buyers recomputed live: the dirty ones and the ties
    redo_pairs: set = field(default_factory=set)        # (clean buyer, clean listing) pairs re-evaluated: their old rows are replaced
    stats: dict = field(default_factory=dict)


def dirty_sets(prep: Prepared, state_hits: dict):
    """(dirty buyer ids, dirty listing ids, failed ids, unrecorded ids): canonical ids of the current universe."""
    dirty = prep.universe.dirty
    ids = [str(row['id']) for row in prep.requests]
    failed = {buyer for buyer in ids if state_hits.get(buyer) is not None and state_hits[buyer].failed}
    unrecorded = {buyer for buyer in ids if buyer not in state_hits or (not state_hits[buyer].failed and not state_hits[buyer].hits)}
    buyers = {buyer for buyer in ids if buyer in dirty} | failed | unrecorded
    listings = {str(row['id']) for row in prep.listings if str(row['id']) in dirty}
    return buyers, listings, failed, unrecorded


@dataclass
class Plan:
    """What the new points do to the clean buyers' recorded hits."""
    adjusted: dict = field(default_factory=dict)     # clean buyer -> the recorded hits with the new points in
    ties: set = field(default_factory=set)           # clean buyers a new point ties at the cut: they are matched live


def plan_adjustments(prep: Prepared, state_hits: dict, new_points, dirty_buyers) -> Plan:
    plan = Plan()
    if not new_points:
        return plan
    adjuster = HitsAdjuster(new_points, prep.ctx.canonical_by_id)
    for row in prep.requests:
        buyer = str(row['id'])
        if buyer in dirty_buyers:
            continue
        hits, changed, tie = adjuster.check(row, state_hits[buyer].hits)
        if tie:
            plan.ties.add(buyer)
        elif changed:
            plan.adjusted[buyer] = hits
    return plan


def effective_scores(hits, canonical_by_id) -> dict:
    """{canonical listing id: Qdrant score} the way ``matcher.match_request`` reads ``hits``: hits are mapped to today's
    canonical ids and, for a listing hit in several categories, the last one wins."""
    found = {}
    for _category, pairs in hits:
        for hit_id, score in pairs:
            postgres_id = canonical_by_id.get(hit_id)
            if postgres_id is not None:
                found[postgres_id] = float(score)
    return found


def compute_incremental(prep: Prepared, state_hits: dict, new_points, dirty_buyers, dirty_listings, hits_for, progress,
                        limit=None, plan=None) -> Result:
    """R1, R2 and R3, the displaced pairs (see the module docstring). ``hits_for(requests)`` yields the live Qdrant result (or
    exception) of each request in order. No database write happens here.

    A clean buyer whose recorded top 50 a new point would enter at a tie (``HitsAdjuster.check``) joins R1: ``result.dirty_buyers``
    is ``dirty_buyers`` plus those, and is what the caller must replace. ``plan`` is ``plan_adjustments`` when the caller made
    it already (it decides the dirty limit)."""
    result, ctx = Result(), prep.ctx
    stats = result.stats
    plan = plan or plan_adjustments(prep, state_hits, new_points, dirty_buyers)
    adjusted, ties = plan.adjusted, plan.ties
    dirty_buyers = result.dirty_buyers = set(dirty_buyers) | ties
    r1 = [row for row in prep.requests if str(row['id']) in dirty_buyers]
    clean = [row for row in prep.requests if str(row['id']) not in dirty_buyers]
    total, done = len(prep.requests), 0
    started = time.monotonic()
    stream = hits_for(r1) if r1 else iter(())
    try:
        for request, hits in zip(r1, stream):
            buyer = str(request['id'])
            result.hits[buyer] = hits
            for candidate in matcher.rank_candidates(matcher.match_request(request, prep.index, ctx, hits), limit):
                result.rows.append((request, candidate))
            done += 1
            if done % 25 == 0:
                progress.report('match', done, total)
    finally:
        close = getattr(stream, 'close', None)
        if close:
            close()
    stats['r1_buyers'], stats['r1_rows'], stats['r1_seconds'] = len(r1), len(result.rows), round(time.monotonic() - started, 2)
    stats['tie_buyers'] = len(ties)
    started, before = time.monotonic(), len(result.rows)
    stats['r2_buyers'], stats['hits_adjusted'] = 0, len(adjusted)
    result.hits.update(adjusted)     # the recorded hits the new points entered, also for buyers with no dirty listing to match
    if dirty_listings and clean:
        rows = [row for row in prep.listings if str(row['id']) in dirty_listings]
        dirty_index = matcher.build_listing_index(rows, prep.location_index, ctx.monitored_ids)
        for request in clean:
            buyer = str(request['id'])
            hits = adjusted.get(buyer, state_hits[buyer].hits)
            for candidate in matcher.rank_candidates(matcher.match_request(request, dirty_index, ctx, hits), limit):
                result.rows.append((request, candidate))
            done += 1
            if done % 250 == 0:
                progress.report('match', done, total)
        stats['r2_buyers'] = len(clean)
    stats['r2_rows'], stats['r2_seconds'] = len(result.rows) - before, round(time.monotonic() - started, 2)
    started, before = time.monotonic(), len(result.rows)
    _redo_displaced(prep, state_hits, adjusted, dirty_listings, limit, result)
    stats['displaced_rows'], stats['displaced_seconds'] = len(result.rows) - before, round(time.monotonic() - started, 2)
    stats['displaced_pairs'] = len(result.redo_pairs)
    return result


def _redo_displaced(prep: Prepared, state_hits: dict, adjusted: dict, dirty_listings, limit, result: Result):
    """R3: a new point in a clean buyer's top 50 pushes the last hit out, and a full run then scores that clean pair without
    it (the default semantic score, or no pair at all when Qdrant was its only route). So every clean pair whose Qdrant score
    differs between the recorded hits and the adjusted ones is evaluated again, alone: the buyer against a small index of
    exactly those listings, with its adjusted hits and no Qdrant call. The old rows of those pairs are replaced by what that
    gives (a row, or none); the buyer's other pairs keep their rows, nothing about them changed. A pair of a dirty listing is
    left to R2, which saw the adjusted hits."""
    result.stats['displaced_buyers'] = 0
    if not adjusted:
        return
    ctx, by_id = prep.ctx, prep.index.by_id
    for request in prep.requests:
        buyer = str(request['id'])
        hits = adjusted.get(buyer)
        if hits is None:
            continue
        before, after = effective_scores(state_hits[buyer].hits, ctx.canonical_by_id), effective_scores(hits, ctx.canonical_by_id)
        changed = sorted(listing for listing in before.keys() | after.keys()
                         if before.get(listing) != after.get(listing) and listing in by_id and listing not in dirty_listings)
        if not changed:
            continue
        mini = matcher.build_listing_index([by_id[listing] for listing in changed], prep.location_index, ctx.monitored_ids)
        result.redo_pairs.update((buyer, listing) for listing in changed)
        for candidate in matcher.rank_candidates(matcher.match_request(request, mini, ctx, hits), limit):
            result.rows.append((request, candidate))
    result.stats['displaced_buyers'] = len({buyer for buyer, _ in result.redo_pairs})


def stale_ids(existing_buyers, existing_listings, prep: Prepared):
    """Ids with stored rows that are not canonical documents of the universe any more (a group's old canonical)."""
    return (set(existing_buyers) - {str(row['id']) for row in prep.requests},
            set(existing_listings) - {str(row['id']) for row in prep.listings})


# -- a run --------------------------------------------------------------------------------------------------------

class Clock:
    """Seconds per named stage."""

    def __init__(self):
        self.seconds, self._at = {}, time.monotonic()

    def lap(self, name):
        now = time.monotonic()
        self.seconds[name] = round(self.seconds.get(name, 0.0) + now - self._at, 2)
        self._at = now

    def skip(self):
        self._at = time.monotonic()


def precheck(conn, company_id, state, fingerprint, parts, *, source, limit_per_request, ready):
    """The reason this run must be full, or None when the cheap checks allow an incremental one."""
    if source != 'import':
        return 'source_not_import'
    if limit_per_request is not None:
        return 'limit_per_request'
    if not ready:
        return 'tables_missing'
    if state is None or state['watermark_at'] is None:
        return 'no_state'
    if state['fingerprint'] != fingerprint:
        old = state['fingerprint_parts'] or {}
        changed = sorted(name for name in {*old, *parts} if old.get(name) != parts.get(name))
        return 'fingerprint:' + ','.join(changed or ['?'])
    limit = max_age_hours()
    if limit > 0 and (state.get('full_age_seconds') is None or float(state['full_age_seconds']) > limit * 3600):
        return 'full_too_old'     # the guarantee must not depend on the nightly step having run
    try:
        recorded = parse_digest(state['membership_digest'])
    except ValueError:
        return 'membership_changed'
    if membership_digest(conn, company_id, state['watermark_at']) != recorded:
        return 'membership_changed'
    if matches_digest(conn, company_id) != state['matches_digest']:
        return 'matches_changed'
    return None


def _audit(conn, event_type, details):
    try:
        conn.execute('SAVEPOINT xm_audit')
        conn.execute("INSERT INTO xm.audit_events(event_type, entity_type, details) VALUES (%s,'match',%s::jsonb)",
                     (event_type, json.dumps(details, default=str)))
        conn.execute('RELEASE SAVEPOINT xm_audit')
    except Exception as exc:   # an audit row is never worth the job
        try:
            conn.execute('ROLLBACK TO SAVEPOINT xm_audit')
        except Exception:      # the savepoint was never made (the transaction is already aborted): nothing to undo here
            pass
        print(f'{event_type}: audit row not written: {exc}', flush=True)


def _over_limit(buyers, listings, total_buyers, total_listings) -> bool:
    return max(buyers / max(total_buyers, 1), listings / max(total_listings, 1)) > max_dirty_fraction()


def run(conn, company_id, *, limit_per_request, source, import_id, agent_name, matching_mode, progress, flag):
    """One matching run of a company with the flag ``shadow`` or ``on``; returns the number of stored pairs."""
    clock, started = Clock(), time.monotonic()
    conn.execute(LOCK_SQL)
    backfill_content_keys(conn, company_id)
    scope = load_matching_scope(conn, company_id, matching_mode)
    settings = conn.execute('SELECT * FROM xm.match_settings WHERE company_id = %s', (company_id,)).fetchone()
    window = window_start(conn, company_id)
    ready = tables_ready(conn)
    fingerprint, parts = compute_fingerprint(conn, company_id, scope, window) if ready else (None, {})
    state = load_state(conn, company_id) if ready else None
    clock.lap('setup')
    reason = precheck(conn, company_id, state, fingerprint, parts, source=source,
                      limit_per_request=limit_per_request, ready=ready)
    clock.lap('check')
    digest, watermark = _digest_before_load(conn, company_id, window, state, ready, reason)
    clock.lap('check')
    universe = matcher.load_universe(conn, company_id, scope, window, with_members=False,
                                     dirty_since=state['watermark_at'] if reason is None else None)
    location_index = load_index(conn, company_id)
    requests, listings = universe.requests, universe.listings
    progress.plan(match=len(requests))
    progress.report('match', 0, len(requests))
    for row in requests + listings:
        prepare_document(row, location_index)
    index = matcher.build_listing_index(listings, location_index, universe.monitored_ids)
    ctx = matcher.MatchContext(settings, scope, location_index, location_radius(settings), universe.monitored_ids,
                               universe.canonical_by_id)
    prep = Prepared(scope, settings, window, universe, location_index, index, ctx)
    clock.lap('load')
    state_hits, dirty_buyers, dirty_listings, details = {}, set(), set(), {}
    new_points, plan = [], Plan()
    if reason is None:
        # Everything up to the first write sits in one savepoint: whatever raises here (a malformed row of the record, a bug,
        # a database error) is a full run, never a failed import.
        try:
            conn.execute('SAVEPOINT xm_incremental_plan')
            state_hits = load_hits(conn, company_id)
            dirty_buyers, dirty_listings, failed, unrecorded = dirty_sets(prep, state_hits)
            details = {'dirty_buyers': len(dirty_buyers), 'dirty_listings': len(dirty_listings), 'failed_buyers': len(failed),
                       'unrecorded_buyers': len(unrecorded)}
            if not state_hits:
                reason = 'no_hits'
            elif _over_limit(len(dirty_buyers), len(dirty_listings), len(requests), len(listings)):
                reason = 'dirty_over_limit'
            else:
                new_points = load_new_points(conn, company_id, window, state['watermark_at'])
                plan = plan_adjustments(prep, state_hits, new_points, dirty_buyers)
                details['new_points'] = len(new_points)
                # a tie buyer is matched live like a dirty one: it counts for the limit too
                if _over_limit(len(dirty_buyers | plan.ties), len(dirty_listings), len(requests), len(listings)):
                    reason = 'dirty_over_limit'
                    details['tie_buyers'] = len(plan.ties)
            conn.execute('RELEASE SAVEPOINT xm_incremental_plan')
        except Exception as exc:
            print(f'Incremental matching could not plan, running full: {type(exc).__name__}: {exc}', flush=True)
            conn.execute('ROLLBACK TO SAVEPOINT xm_incremental_plan')
            state_hits, dirty_buyers, dirty_listings, new_points, plan = {}, set(), set(), [], Plan()
            reason = f'incremental_error: {type(exc).__name__}: {str(exc)[:160]}'
    clock.lap('dirty')
    outcome, inserted = {'path': 'full', 'reason': reason}, None
    if flag == 'on' and reason is None:
        try:
            conn.execute('SAVEPOINT xm_incremental')
            computed = _compute_phase(conn, company_id, prep, state_hits, new_points, plan, dirty_buyers, dirty_listings, digest,
                                      watermark, clock, progress, details)
            conn.execute('RELEASE SAVEPOINT xm_incremental')
        except Exception as exc:   # nothing was written yet: undo what the computation did and run full
            print(f'Incremental matching failed, running full: {type(exc).__name__}: {exc}', flush=True)
            conn.execute('ROLLBACK TO SAVEPOINT xm_incremental')
            reason = outcome['reason'] = f'incremental_error: {type(exc).__name__}: {str(exc)[:160]}'
        else:
            inserted = _write_phase(conn, company_id, prep, fingerprint, parts, computed, clock, details)
            outcome = {'path': 'incremental', 'reason': None}
    if inserted is None:
        shadow = flag == 'shadow' and reason is None
        inserted = _full_run(conn, company_id, prep, state, fingerprint, parts, ready, limit_per_request, flag, shadow,
                             state_hits, new_points, plan, dirty_buyers, dirty_listings, digest, watermark, details, clock, progress)
        if flag == 'shadow' and not shadow:
            _audit(conn, 'incremental_shadow', {'flag': 'shadow', 'would_run_incremental': False, 'reason': reason})
    matcher.finish_matching(conn, company_id, scope=scope, requests=requests, listings=listings, inserted=inserted,
                            source=source, import_id=import_id, agent_name=agent_name, matching_mode=matching_mode,
                            progress=progress)
    clock.lap('finish')
    summary = {'flag': flag, **outcome, 'source': source, 'buyers': len(requests), 'listings': len(listings),
               'matches': inserted, 'seconds': {**clock.seconds, 'total': round(time.monotonic() - started, 2)},
               'peak_rss_mb': round(matcher._peak_rss_mb()), **details}
    _audit(conn, 'incremental_run', summary)
    conn.commit()
    print(f"Matching ({outcome['path']}{', ' + str(outcome['reason']) if outcome['reason'] else ''}): {summary['seconds']}; "
          f"{len(requests)} buyers, {len(listings)} listings, {inserted} pairs, peak RSS {summary['peak_rss_mb']} MB", flush=True)
    return inserted


_BOUND_SQL = ("""SELECT max(d.created_at) AS at FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id
                 WHERE d.company_id=%s AND d.active AND (d.document_type='buyer_request'
                       OR (d.document_type='property_listing' AND d.review_status='auto'))""" + in_window_sql('r'))


def _digest_before_load(conn, company_id, window, state, ready, reason):
    """(digest, watermark) the state of this run will record, taken BEFORE the universe is read.

    The transaction is READ COMMITTED and a document edit takes no company lock, so a document that changes while the run
    matches would, with a digest taken afterwards, be recorded as if the run had matched it. Taken first, every document row
    the run reads is at least as new as the digest's: a change that lands between the digest and the load, or after the load,
    makes the next run's digest differ (membership_changed, a full run), and nothing is ever skipped silently.

    The watermark is the newest ``created_at`` among the documents the universe is made of (the filters of
    ``matcher._stream_groups``): a document created later is dirty for the next run, one created earlier is covered by the
    digest, which hashes every row of the company up to the watermark, whatever its status.
    ``(None, None)``: nothing to record."""
    if not ready:
        return None, None
    bound = conn.execute(_BOUND_SQL, (company_id, window)).fetchone()['at']
    if bound is None:
        return None, None
    if reason is None:       # the digest up to the old watermark was just verified: add the documents created since
        old, since = parse_digest(state['membership_digest']), state['watermark_at']
        if bound <= since:
            return old, since
        added = membership_digest(conn, company_id, bound, after=since)
        return tuple(left + right for left, right in zip(old, added)), bound
    return membership_digest(conn, company_id, bound), bound


@dataclass
class Computed:
    """What the compute phase hands to the write phase."""
    result: Result
    dirty_buyers: set
    dirty_listings: set
    stale_buyers: set
    stale_listings: set
    stale_hits: set
    redo_pairs: set
    digest: tuple
    watermark: object


def _compute_phase(conn, company_id, prep, state_hits, new_points, plan, dirty_buyers, dirty_listings, digest, watermark, clock,
                   progress, details):
    """R1, R2, the displaced pairs and what the write phase needs to know. Reads only."""
    result = compute_incremental(prep, state_hits, new_points, dirty_buyers, dirty_listings,
                                 lambda requests: matcher.iter_qdrant_hits(requests, company_id), progress, plan=plan)
    clock.seconds['r1'], clock.seconds['r2'] = result.stats.pop('r1_seconds'), result.stats.pop('r2_seconds')
    clock.seconds['displaced'] = result.stats.pop('displaced_seconds')
    clock.skip()
    details.update(result.stats)
    existing_buyers = [row['id'] for row in conn.execute('SELECT DISTINCT buyer_request_id::text AS id FROM xm.matches WHERE company_id=%s', (company_id,)).fetchall()]
    existing_listings = [row['id'] for row in conn.execute('SELECT DISTINCT property_listing_id::text AS id FROM xm.matches WHERE company_id=%s', (company_id,)).fetchall()]
    stale_buyers, stale_listings = stale_ids(existing_buyers, existing_listings, prep)
    stale_hits = set(state_hits) - {str(row['id']) for row in prep.requests}
    clock.lap('dirty')
    return Computed(result, result.dirty_buyers, dirty_listings, stale_buyers, stale_listings, stale_hits, result.redo_pairs, digest, watermark)


def _insert_rows(conn, company_id, rows):
    pending = []
    for request, candidate in rows:
        pending.append(matcher.match_row(company_id, request, candidate))
        if len(pending) >= 1000:
            with conn.cursor() as cursor:
                cursor.executemany(matcher.INSERT_MATCH_SQL, pending)
            pending = []
    if pending:
        with conn.cursor() as cursor:
            cursor.executemany(matcher.INSERT_MATCH_SQL, pending)


def _write_phase(conn, company_id, prep, fingerprint, parts, computed: Computed, clock, details):
    """Delete the rows of dirty and stale groups, insert the new ones, refresh the hits and the state: one transaction with
    the finish steps, under the company lock. Returns the number of stored pairs."""
    result = computed.result
    drop_buyers = sorted(computed.dirty_buyers | computed.stale_buyers)
    drop_listings = sorted(computed.dirty_listings | computed.stale_listings)
    deleted = 0
    if drop_buyers or drop_listings:
        deleted = conn.execute(
            'DELETE FROM xm.matches WHERE company_id=%s AND (buyer_request_id = ANY(%s::uuid[]) OR property_listing_id = ANY(%s::uuid[]))',
            (company_id, drop_buyers, drop_listings)).rowcount
    if computed.redo_pairs:     # the displaced pairs of clean buyers and listings: their rows are replaced by the re-evaluation
        pairs = sorted(computed.redo_pairs)
        deleted += conn.execute(
            'DELETE FROM xm.matches m USING unnest(%s::uuid[], %s::uuid[]) AS t(buyer, listing) '
            'WHERE m.company_id=%s AND m.buyer_request_id=t.buyer AND m.property_listing_id=t.listing',
            ([buyer for buyer, _ in pairs], [listing for _, listing in pairs], company_id)).rowcount
    _insert_rows(conn, company_id, result.rows)
    inserted = conn.execute('SELECT count(*) AS n FROM xm.matches WHERE company_id=%s', (company_id,)).fetchone()['n']
    details.update(deleted_rows=deleted, inserted_rows=len(result.rows), stale_buyers=len(computed.stale_buyers),
                   stale_listings=len(computed.stale_listings),
                   failed_hits=sum(1 for hits in result.hits.values() if isinstance(hits, BaseException)))
    # The hits and the state are bookkeeping: when they cannot be written the state stays what it was, which no longer
    # matches the rows, so the next run is full (matches_changed). The rows above are right either way.
    try:
        conn.execute('SAVEPOINT xm_record')
        replaced = sorted(set(result.hits) | computed.stale_hits)
        if replaced:
            conn.execute('DELETE FROM xm.matching_hits WHERE company_id=%s AND buyer_id = ANY(%s::uuid[])', (company_id, replaced))
        write_hit_rows(conn, [row for buyer, hits in result.hits.items() for row in hit_rows(company_id, buyer, hits)])
        record_state(conn, company_id, prep, fingerprint, parts, computed.digest, computed.watermark, full=False, flag='on', details=details)
        conn.execute('RELEASE SAVEPOINT xm_record')
    except Exception as exc:
        conn.execute('ROLLBACK TO SAVEPOINT xm_record')
        details['record_error'] = f'{type(exc).__name__}: {str(exc)[:200]}'
        print(f'Incremental matching: state not recorded: {details["record_error"]}', flush=True)
    clock.lap('write')
    return inserted


def record_state(conn, company_id, prep, fingerprint, parts, digest, watermark, *, full, flag, details):
    """Upsert xm.matching_state for the run just written (same transaction as its rows)."""
    conn.execute(
        """INSERT INTO xm.matching_state(company_id, watermark_at, fingerprint, fingerprint_parts, membership_digest, membership_docs,
             matches_digest, buyer_docs, listing_docs, last_full_at, last_incremental_at, mode, details, updated_at)
           VALUES (%(c)s, %(w)s, %(f)s, %(p)s::jsonb, %(d)s, %(n)s, %(m)s, %(b)s, %(l)s,
                   CASE WHEN %(full)s THEN clock_timestamp() END, CASE WHEN %(full)s THEN NULL ELSE clock_timestamp() END,
                   %(flag)s, %(details)s::jsonb, now())
           ON CONFLICT (company_id) DO UPDATE SET watermark_at=EXCLUDED.watermark_at, fingerprint=EXCLUDED.fingerprint,
             fingerprint_parts=EXCLUDED.fingerprint_parts, membership_digest=EXCLUDED.membership_digest,
             membership_docs=EXCLUDED.membership_docs, matches_digest=EXCLUDED.matches_digest, buyer_docs=EXCLUDED.buyer_docs,
             listing_docs=EXCLUDED.listing_docs,
             last_full_at=CASE WHEN %(full)s THEN clock_timestamp() ELSE xm.matching_state.last_full_at END,
             last_incremental_at=CASE WHEN %(full)s THEN xm.matching_state.last_incremental_at ELSE clock_timestamp() END,
             mode=EXCLUDED.mode, details=EXCLUDED.details, updated_at=now()""",
        {'c': company_id, 'w': watermark, 'f': fingerprint, 'p': json.dumps(parts), 'd': digest_text(digest), 'n': digest[0],
         'm': matches_digest(conn, company_id), 'b': len(prep.requests), 'l': len(prep.listings), 'full': full, 'flag': flag,
         'details': json.dumps(details, default=str)})


def _full_run(conn, company_id, prep, state, fingerprint, parts, ready, limit_per_request, flag, shadow, state_hits,
              new_points, plan, dirty_buyers, dirty_listings, digest, watermark, details, clock, progress):
    """The fast full run (the loop of ``matcher._recompute_matches_fast``) that records the hits and the state when the
    tables exist; with ``shadow`` the incremental result is computed on the side and compared with this run's rows."""
    requests = prep.requests
    old_rows, snapshot_error = None, None
    if shadow:
        try:
            conn.execute('SAVEPOINT xm_shadow_read')
            old_rows = snapshot_rows(conn, company_id)   # the full run is about to delete them
            conn.execute('RELEASE SAVEPOINT xm_shadow_read')
        except Exception as exc:
            conn.execute('ROLLBACK TO SAVEPOINT xm_shadow_read')
            snapshot_error = f'{type(exc).__name__}: {str(exc)[:200]}'
    official = {} if old_rows is not None else None
    official_hits, hit_buffer = {}, []
    conn.execute('DELETE FROM xm.matches WHERE company_id=%s', (company_id,))
    inserted, pending = 0, []
    hits_stream = matcher.iter_qdrant_hits(requests, company_id)
    waited = 0.0
    try:
        for request_number, request in enumerate(requests, 1):
            before = time.monotonic()
            hits = next(hits_stream)
            waited += time.monotonic() - before
            buyer = str(request['id'])
            if ready and limit_per_request is None:
                hit_buffer.extend(hit_rows(company_id, buyer, hits))
            if official is not None and buyer in dirty_buyers:
                official_hits[buyer] = hits
            for candidate in matcher.rank_candidates(matcher.match_request(request, prep.index, prep.ctx, hits), limit_per_request):
                pending.append(matcher.match_row(company_id, request, candidate))
                inserted += 1
                if official is not None:
                    official[(buyer, str(candidate[1]['id']))] = candidate_fields(candidate)
            if len(pending) >= 1000:
                with conn.cursor() as cursor:
                    cursor.executemany(matcher.INSERT_MATCH_SQL, pending)
                pending = []
            if request_number % 100 == 0:
                print(f'Matching {request_number}/{len(requests)} unique buyers; {inserted} pairs', flush=True)
            if request_number % 25 == 0:
                progress.report('match', request_number, len(requests))
    finally:
        hits_stream.close()
    if pending:
        with conn.cursor() as cursor:
            cursor.executemany(matcher.INSERT_MATCH_SQL, pending)
    details['qdrant_wait_seconds'] = round(waited, 2)
    clock.lap('full_loop')
    if shadow:
        _shadow(conn, company_id, prep, state_hits, new_points, plan, dirty_buyers, dirty_listings, old_rows, official,
                official_hits, hit_buffer, snapshot_error, progress)
        clock.lap('shadow')
    if ready and prep.universe.latest is not None and digest is not None:
        try:   # bookkeeping: a failure here leaves no state, and the next run is full
            conn.execute('SAVEPOINT xm_record')
            conn.execute('DELETE FROM xm.matching_hits WHERE company_id=%s', (company_id,))
            if limit_per_request is None:
                write_hit_rows(conn, hit_buffer)
                record_state(conn, company_id, prep, fingerprint, parts, digest, watermark, full=True, flag=flag, details=details)
            else:   # a truncated result is not a base for an incremental run: leave no state
                conn.execute('DELETE FROM xm.matching_state WHERE company_id=%s', (company_id,))
                details['state'] = 'not recorded: limit_per_request'
            conn.execute('RELEASE SAVEPOINT xm_record')
        except Exception as exc:
            conn.execute('ROLLBACK TO SAVEPOINT xm_record')
            conn.execute('DELETE FROM xm.matching_state WHERE company_id=%s', (company_id,))
            details['record_error'] = f'{type(exc).__name__}: {str(exc)[:200]}'
            print(f'Matching: state not recorded: {details["record_error"]}', flush=True)
    clock.lap('write')
    return inserted


def _official_hits(hit_buffer, buyers):
    """{buyer id: hits} of the full run, read back from the rows it is about to record (a buyer whose Qdrant call failed gets
    an exception, as in the run)."""
    wanted, found = set(buyers), {}
    for _company, buyer, _position, category, failed, hits in hit_buffer:
        if buyer not in wanted:
            continue
        if failed:
            found[buyer] = RuntimeError('Qdrant failed in the full run')
        else:
            found.setdefault(buyer, []).append((category, [(pid, score) for pid, score in json.loads(hits)]))
    return found


def _shadow(conn, company_id, prep, state_hits, new_points, plan, dirty_buyers, dirty_listings, old_rows, official, official_hits,
            hit_buffer, snapshot_error, progress):
    """Compute what an incremental run from the state before this run would have stored, compare it with the rows this
    full run stored, and write the audit row. Never raises: a failure is logged and audited, the job goes on.

    The whole computation sits between one savepoint, opened before anything that can fail and rolled back (when it exists)
    by any failure, so the official transaction is never left aborted."""
    started = time.monotonic()
    report = {'flag': 'shadow', 'would_run_incremental': True, 'dirty_buyers': len(dirty_buyers), 'dirty_listings': len(dirty_listings)}
    opened = False
    try:
        if old_rows is None or official is None:
            raise RuntimeError(snapshot_error or 'no snapshot of the stored rows')
        conn.execute('SAVEPOINT xm_shadow')
        opened = True

        def live(requests):   # the full run's own Qdrant answers: the dirty buyers', and the tie buyers' read back from the record
            missing = [str(row['id']) for row in requests if str(row['id']) not in official_hits]
            known = {**official_hits, **_official_hits(hit_buffer, missing)} if missing else official_hits
            return iter([known[str(row['id'])] for row in requests])
        result = compute_incremental(prep, state_hits, new_points, dirty_buyers, dirty_listings, live, progress, plan=plan)
        dirty_buyers = result.dirty_buyers
        stale_buyers, stale_listings = stale_ids({buyer for buyer, _ in old_rows}, {listing for _, listing in old_rows}, prep)
        drop_buyers, drop_listings = dirty_buyers | stale_buyers, dirty_listings | stale_listings
        incremental = {key: fields for key, fields in old_rows.items() if key[0] not in drop_buyers and key[1] not in drop_listings}
        for pair in result.redo_pairs:         # the old row of a displaced pair is replaced by its re-evaluation, or goes
            incremental.pop(pair, None)
        for request, candidate in result.rows:
            incremental[(str(request['id']), str(candidate[1]['id']))] = candidate_fields(candidate)
        from matching_equivalence import compare
        verdict = compare(official, incremental, examples=5)
        conn.execute('RELEASE SAVEPOINT xm_shadow')
        opened = False
        report.update(
            equal=verdict['equal'], rows_full=verdict['rows_a'], rows_incremental=verdict['rows_b'], identical=verdict['identical'],
            only_in_full=verdict['only_in_a'], only_in_incremental=verdict['only_in_b'], changed=verdict['changed'],
            semantic_only=verdict['semantic_only']['count'], semantic_and_status=verdict['semantic_and_status'],
            changed_by_fields=verdict['changed_by_fields'], hits_adjusted=result.stats['hits_adjusted'],
            tie_buyers=result.stats['tie_buyers'], displaced_pairs=len(result.redo_pairs),
            examples={'only_in_full': verdict['examples']['only_in_a'], 'only_in_incremental': verdict['examples']['only_in_b'],
                      'changed': verdict['examples']['changed']})
        print(f"Incremental shadow: {'equal' if verdict['equal'] else 'DIFFERENT'}; {verdict['identical']} identical, "
              f"{verdict['only_in_a']} only in full, {verdict['only_in_b']} only in incremental, {verdict['changed']} changed "
              f"({verdict['semantic_only']['count']} semantic-only); {len(dirty_buyers)} dirty buyers, {len(dirty_listings)} dirty listings", flush=True)
    except Exception as exc:
        if opened:
            try:
                conn.execute('ROLLBACK TO SAVEPOINT xm_shadow')
                conn.execute('RELEASE SAVEPOINT xm_shadow')
            except Exception as rollback_exc:     # the connection is gone: nothing more to protect
                print(f'Incremental shadow: rollback failed: {rollback_exc}', flush=True)
        report['error'] = f'{type(exc).__name__}: {str(exc)[:300]}'
        print(f'Incremental shadow failed: {report["error"]}', flush=True)
    report['seconds'] = round(time.monotonic() - started, 2)
    _audit(conn, 'incremental_shadow', report)
