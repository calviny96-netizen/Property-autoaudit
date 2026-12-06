"""Matching of every buyer request against every listing of a company (``recompute_matches``).

Two implementations produce the same ``xm.matches`` rows:

* ``_recompute_matches_fast``: the algorithm in reusable pieces. It runs by default.
* ``_recompute_matches_legacy`` (``XM_MATCHING_FAST=0``): the original single function, kept as the rollback.

``XM_INCREMENTAL_MATCHING=shadow|on`` (default ``off``) runs ``matching_incremental.run`` instead: the fast pieces below
plus the recorded state, and for imports an incremental run when it is allowed.

Pieces of the fast path (the incremental matcher builds on them):

* ``load_universe(conn, company_id, scope, window)`` -> ``Universe``: the canonical buyers and listings (one row per
  content group, smallest id, ``ORDER BY id``), ``canonical_by_id`` (every in-window auto listing id -> its canonical
  id), ``monitored_ids`` (canonical ids of the groups where any copy passes ``scope.includes``) and ``members``
  (canonical id -> ``[(document id, created_at)]`` of all copies, buyers and listings). The grouping is done in SQL;
  full rows are fetched for the canonical documents only, and the scope is evaluated over streamed minimal columns.
* ``build_listing_index(listings, location_index, monitored_ids)`` -> ``ListingIndex``: the lookups by id, category,
  place, broad area, cluster and "unlocated", for all listings (``index.full``) and for the monitored ones only
  (``index.monitored``). List orders follow ``listings``.
* ``qdrant_hits(request, vector=None)``: the ordered ``[(category, [(postgres_id, score)])]`` of the Qdrant calls the
  legacy loop makes. On failure it raises ``QdrantHitsError`` carrying the hits of the calls that did succeed.
  ``iter_qdrant_hits(requests, company_id)`` yields one result per request, in order, with the calls prefetched on
  ``XM_MATCHING_QDRANT_THREADS`` threads (default 4; 1 = in the calling thread). A failed request yields its
  exception instead of a list.
* ``match_request(request, index, ctx, hits)``: the stored candidate tuples of one buyer, unsorted, exactly as the
  legacy body builds them. ``hits`` is a qdrant_hits result or an exception ("Qdrant failed": the fallback applies).
  ``MatchContext`` carries the settings, scope, location index, radius, monitored ids and ``canonical_by_id``.
  ``rank_candidates`` and ``match_row`` turn the candidates into the rows inserted into ``xm.matches``;
  ``finish_matching`` runs the closing steps (cache refresh, mode, history, stock snapshot, audit).

A buyer that is not monitored can only store pairs with monitored listings, so it collects only those. The
fallback (Qdrant down) still takes the first 250 of the whole category before dropping the others, as before.
"""
import json
import os
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from psycopg.rows import tuple_row

from db import connect
from tenant import workspace_id, workspace_scope
from embedding import embed
import qdrant
from qdrant import query as qdrant_query
from matching_rules import assess_pair, location_radius, prepare_document
from workspace_cache import refresh_workspace_cache
from matchlog import log_matches
from entities import backfill_content_keys
from location_index import load_index
from matching_scope import load_matching_scope
from analysis_window import in_window_sql, window_start
import progress as job_progress


def part_text(row) -> str:
    """What one document says: its own part of a multi-context bubble, else the whole bubble."""
    return row.get('segment_text') or row['raw_text']


def content_group(row) -> str:
    """Copies evaluated once: the content key (v4.10: same content with another signature or casing), else the
    part text. The same key ``entities.group_key`` / the group cache use."""
    return row.get('content_key') or part_text(row)


PURPOSE_OFFERS = {'sale': ('sale', 'both'), 'rent': ('rent', 'both')}


def purpose_fits(request, listing) -> bool:
    """Purpose first (R6): a buy request never meets a rent-only listing and vice versa.

    The same gate assess_pair applies; 'both' and 'unknown' pass. assess_pair then makes a listing that states no
    purpose Custom when the buyer states one (a hard requirement), and Warm at most when neither side states it."""
    want, offer = request.get('transaction_type') or 'unknown', listing.get('transaction_type') or 'unknown'
    return want not in PURPOSE_OFFERS or offer == 'unknown' or offer in PURPOSE_OFFERS[want]


# Storage rule: Hot/Warm pairs are kept from 55 (the views show 60+); a Custom pair only when its score before
# the cap at 79 (assess_pair's pre_cap_score) reached 60 and no later cap took it below 60.
STORED_STATUSES = ('hot', 'warm', 'custom')
MIN_STORED_SCORE = 55.0
MIN_CUSTOM_SCORE = 60.0


def stored(result) -> bool:
    """Whether an assess_pair result becomes a row of xm.matches; its status is stored unchanged."""
    if result is None or result.get('status') not in STORED_STATUSES:
        return False
    score = float(result['score'])
    if result['status'] == 'custom':
        return min(score, float(result.get('pre_cap_score', score))) >= MIN_CUSTOM_SCORE
    return score >= MIN_STORED_SCORE


def _near_duplicate(left_tokens: set[str], right_tokens: set[str]) -> bool:
    if not left_tokens or not right_tokens:
        return False
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens) >= 0.70


# --------------------------------------------------------------------------- fast path (default; XM_MATCHING_FAST=0: legacy)
def fast_enabled() -> bool:
    """On unless the variable is set to something else than 1/true/yes/on (``XM_MATCHING_FAST=0`` is the rollback)."""
    return os.getenv('XM_MATCHING_FAST', '1').strip().lower() in ('1', 'true', 'yes', 'on')


def qdrant_threads() -> int:
    try:
        return max(1, int(os.getenv('XM_MATCHING_QDRANT_THREADS', '4')))
    except ValueError:
        return 4


@dataclass
class Universe:
    requests: list           # canonical buyer rows, ORDER BY id
    listings: list           # canonical listing rows, ORDER BY id
    canonical_by_id: dict    # every in-window active auto listing id -> canonical id
    monitored_ids: set       # canonical ids (buyers and listings) of groups where any copy passes the scope
    members: dict = field(default_factory=dict)   # canonical id -> [(document id, created_at)] of every copy
    latest: object = None    # newest created_at among the documents of the universe (the incremental watermark)
    dirty: set = field(default_factory=set)       # canonical ids of the groups with a copy created after ``dirty_since``


# One group per content_group(row): an empty string is falsy in Python, hence NULLIF. COLLATE "C" compares by bytes,
# which is how equality is decided anyway, and sorts long texts much faster than the locale collation.
_GROUP_SQL = '''COALESCE(NULLIF(d.content_key,''), NULLIF(d.segment_text,''), r.raw_text) COLLATE "C"'''
# The grouping stream and the full-row fetch are separate statements (tens of seconds apart on a large company) and
# the transaction is READ COMMITTED, so the fetch repeats the stream's filters: a document deactivated, sent to review
# or deleted in between drops out of this run instead of being matched.
_FULL_ROWS_SQL = ("SELECT d.*,r.raw_text FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id "
                  "WHERE d.id = ANY(%s::uuid[]) AND d.company_id=%s AND d.document_type=%s AND d.active{review}"
                  + in_window_sql('r') + " ORDER BY d.id")


def _scope_columns(scope):
    """(select items, dict keys) of the columns MatchingScope.includes reads; none when it includes everything."""
    if scope.mode == 'company':
        return (', r.raw_text, d.normalized_text', ('raw_text', 'normalized_text')) if scope.terms else ('', ())
    return ', d.contact_phone, d.contact_phones', ('contact_phone', 'contact_phones')


def _stream_groups(conn, company_id, window, scope, document_type, universe, with_members, dirty_since=None):
    """Stream (id, canonical id, created_at, scope columns) of the in-window active documents of one type.

    Fills ``universe`` (canonical_by_id for listings, members, monitored_ids, latest, and dirty when ``dirty_since`` is
    given: the groups with a copy created after it) and returns the sorted canonical ids.
    Memory stays flat: a copy keeps only its ids and date, never its text."""
    listings = document_type == 'property_listing'
    select, keys = _scope_columns(scope)
    review = " AND d.review_status='auto'" if listings else ''
    sql = (f"SELECT d.id::text, (first_value(d.id) OVER (PARTITION BY {_GROUP_SQL} ORDER BY d.id))::text, d.created_at{select} "
           "FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id "
           f"WHERE d.company_id=%s AND d.document_type=%s AND d.active{review}" + in_window_sql('r'))
    monitored = universe.monitored_ids
    # In sales mode includes() reads only the phones: judge each distinct contact once.
    verdicts = {} if scope.mode == 'sales' else None
    groups, dates = {}, {}
    latest, dirty = universe.latest, universe.dirty
    with conn.cursor(name='xm_universe_' + document_type, row_factory=tuple_row) as cursor:
        cursor.itersize = 5000
        cursor.execute(sql, (company_id, document_type, window))
        for doc_id, canonical, created_at, *extra in cursor:
            canonical = groups.setdefault(canonical, canonical)
            created_at = dates.setdefault(created_at, created_at)
            if latest is None or created_at > latest:
                latest = created_at
            if dirty_since is not None and created_at > dirty_since:
                dirty.add(canonical)
            if listings:
                universe.canonical_by_id[doc_id] = canonical
            if with_members:
                universe.members.setdefault(canonical, []).append((doc_id, created_at))
            if canonical in monitored:
                continue
            if verdicts is None:
                included = scope.includes(dict(zip(keys, extra)))
            else:
                key = (extra[0], tuple(extra[1] or ()))
                if key not in verdicts:
                    verdicts[key] = bool(scope.includes(dict(zip(keys, extra))))
                included = verdicts[key]
            if included:
                monitored.add(canonical)
    universe.latest = latest
    return sorted(groups)


def _full_rows(conn, ids, company_id, window, document_type):
    sql = _FULL_ROWS_SQL.format(review=" AND d.review_status='auto'" if document_type == 'property_listing' else '')
    rows = []
    for start in range(0, len(ids), 2000):
        rows.extend(conn.execute(sql, (ids[start:start + 2000], company_id, document_type, window)).fetchall())
    return rows


def load_universe(conn, company_id, scope, window, with_members=True, dirty_since=None) -> Universe:
    """The in-window documents grouped by content (the groups ``content_group`` makes), see the module docstring.

    ``members`` costs about 100 MB on 470k documents; a full run does not read it and asks without.
    ``dirty_since`` (a timestamp) also collects ``dirty``, the canonical ids of the groups that have a copy created after it;
    ``latest`` (the newest created_at of the universe) is always set."""
    universe = Universe([], [], {}, set())
    request_ids = _stream_groups(conn, company_id, window, scope, 'buyer_request', universe, with_members, dirty_since)
    listing_ids = _stream_groups(conn, company_id, window, scope, 'property_listing', universe, with_members, dirty_since)
    universe.requests = _full_rows(conn, request_ids, company_id, window, 'buyer_request')
    universe.listings = _full_rows(conn, listing_ids, company_id, window, 'property_listing')
    return universe


@dataclass
class ListingView:
    """Candidate lookups of a set of listings, each list in the order of the listings."""
    by_location: dict = field(default_factory=dict)   # (category, place) -> listings
    by_broad: dict = field(default_factory=dict)      # (category, area) -> listings that name only that broad area
    by_cluster: dict = field(default_factory=dict)    # (category, cluster) -> listings
    unlocated: dict = field(default_factory=dict)     # category -> listings without a place


@dataclass
class ListingIndex:
    by_id: dict
    tokens: dict
    by_category: dict
    monitored_by_category: dict
    full: ListingView          # every listing: for a monitored buyer
    monitored: ListingView     # the monitored listings only: for any other buyer, whose other pairs are never stored


def build_listing_index(listings, location_index, monitored_ids) -> ListingIndex:
    index = ListingIndex({str(row['id']): row for row in listings},
                         {str(row['id']): set(row['normalized_text'].split()) for row in listings},
                         {}, {}, ListingView(), ListingView())
    places = location_index.places
    for listing in listings:
        is_monitored = str(listing['id']) in monitored_ids
        views = (index.full, index.monitored) if is_monitored else (index.full,)
        for cluster in listing['_geo_ids']:
            for category in listing['categories'] or []:
                for view in views:
                    view.by_cluster.setdefault((category, cluster), []).append(listing)
        # A place also retrieves for every area that contains it ("Surabaya Barat" finds Citraland);
        # so does a cluster the location index placed the listing in (its names and development).
        names = list(listing["locations"] or [])
        for cluster in listing['_geo_ids']:
            if cluster in location_index.clusters:
                names += location_index.cluster_places(cluster)
        location_keys = set()
        for location in names:
            location_keys.update((location, places.canonical(location)))
            location_keys.update(places.ancestors(location))
        # A listing that only names a broad area ("Surabaya", "Surabaya Barat") is retrieved for
        # buyers asking for any place inside it; assess_pair decides warm or custom.
        named = {places.canonical(location) for location in listing["locations"] or []}
        broad = set() if listing['_geo_ids'] else \
            {p for p in named if places.located(p) and not any(p in places.ancestors(o) for o in named if o != p)}
        located = listing['_geo_ids'] or any(places.located(location) for location in listing["locations"] or [])
        for category in listing["categories"] or []:
            index.by_category.setdefault(category, []).append(listing)
            if is_monitored:
                index.monitored_by_category.setdefault(category, []).append(listing)
            for view in views:
                for location in location_keys:
                    view.by_location.setdefault((category, location), []).append(listing)
                for location in broad:
                    view.by_broad.setdefault((category, location), []).append(listing)
                if not located:
                    view.unlocated.setdefault(category, []).append(listing)
    return index


class QdrantHitsError(Exception):
    """A Qdrant call (or the reading of its hits) failed; ``partial`` holds the hits read before that point."""

    def __init__(self, partial):
        super().__init__('Qdrant query failed')
        self.partial = partial


def request_categories(request) -> set:
    return set(request["categories"] or [])


def qdrant_hits(request, vector=None):
    """``[(category, [(postgres_id, score)])]``: the semantic hits of one buyer, as the legacy loop asks for them.

    Categories follow ``list(set)`` order (the later hit wins when a listing is in two of them), so a replay
    must keep the order of this result. Raises QdrantHitsError on any failure."""
    vector = embed(request["normalized_text"]) if vector is None else vector
    done = []
    try:
        categories_to_query = list(request_categories(request)) or [None]
        for category in categories_to_query:
            purposes = PURPOSE_OFFERS.get(request.get('transaction_type') or 'unknown')
            found = qdrant_query(vector, document_type="property_listing", category=category, limit=150,
                                 transaction_types=[*purposes, 'unknown'] if purposes else None)
            pairs = []
            done.append((category, pairs))
            for hit in found:
                pairs.append((hit.get("payload", {}).get("postgres_id"), hit.get("score", 0)))
    except Exception as exc:
        raise QdrantHitsError(done) from exc
    return done


def _hits_of(company_id, request):
    """qdrant_hits that returns its failure; the embedding is not part of the Qdrant call and still raises."""
    with workspace_scope(company_id):
        vector = embed(request["normalized_text"])
        try:
            return qdrant_hits(request, vector)
        except Exception as exc:
            return exc


def iter_qdrant_hits(requests, company_id, threads=None, lookahead=None):
    """One qdrant_hits result (or its exception) per request, in the order of ``requests``.

    The calls run ahead on a thread pool, at most ``lookahead`` requests in front of the consumer. The workers
    enter the company workspace themselves (qdrant.query reads it) and keep their HTTP connection open."""
    threads = qdrant_threads() if threads is None else threads
    if threads <= 1:
        for request in requests:
            yield _hits_of(company_id, request)
        return
    lookahead = lookahead or threads * 4
    pending = deque()
    pool = ThreadPoolExecutor(max_workers=threads, thread_name_prefix='xm-qdrant', initializer=qdrant.enable_keepalive)
    try:
        for request in requests:
            pending.append(pool.submit(_hits_of, company_id, request))
            if len(pending) >= lookahead:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


@dataclass
class MatchContext:
    settings: dict
    scope: object
    location_index: object
    radius: float
    monitored_ids: set
    canonical_by_id: dict

    @property
    def places(self):
        return self.location_index.places


def match_request(request, index: ListingIndex, ctx: MatchContext, hits):
    """The candidate tuples ``(score, listing, location, land, building, price, semantic, explanation, status)`` of one
    buyer, in candidate order, unsorted and without the per-buyer limit. ``hits`` is a ``qdrant_hits`` result, or an
    exception when Qdrant failed (the first 250 listings of each category are then candidates instead)."""
    monitored_ids, places = ctx.monitored_ids, ctx.places
    monitored_buyer = str(request['id']) in monitored_ids
    # A buyer that is not monitored stores only pairs with monitored listings (the check before assess_pair):
    # the others are never collected. Relative order and values of the rest do not change.
    view = index.full if monitored_buyer else index.monitored
    categories = request_categories(request)
    request_tokens = set(request["normalized_text"].split())
    candidate_rows = {}
    failed = isinstance(hits, BaseException)
    try:
        for _category, pairs in (getattr(hits, 'partial', []) if failed else hits):
            for hit_id, score in pairs:
                postgres_id = ctx.canonical_by_id.get(hit_id)
                if postgres_id in index.by_id and (monitored_buyer or postgres_id in monitored_ids):
                    candidate_rows[postgres_id] = (index.by_id[postgres_id], float(score))
    except Exception:
        failed = True
    if failed:
        for category in categories:
            for listing in index.by_category.get(category, [])[:250]:
                if monitored_buyer or str(listing['id']) in monitored_ids:
                    candidate_rows[str(listing["id"])] = (listing, None)
    # Structured retrieval guarantees that exact-location candidates
    # are considered even when they are outside Qdrant's semantic top-K.
    for category in categories:
        # Company/watchlist evidence must not disappear behind semantic
        # top-K or an unindexed location. Preserve legacy retrieval for
        # companies that explicitly use the unfiltered default.
        if ctx.scope.mode == 'sales' or ctx.scope.terms:
            scoped_candidates = index.by_category if monitored_buyer else index.monitored_by_category
            for listing in scoped_candidates.get(category, []):
                candidate_rows.setdefault(str(listing['id']), (listing, None))
        structured_candidates = {}
        for location in request["locations"] or []:
            for listing in view.by_location.get((category, places.canonical(location)), []):
                structured_candidates[str(listing["id"])] = listing
            for area in places.ancestors(location):
                for listing in view.by_broad.get((category, area), []):
                    structured_candidates[str(listing["id"])] = listing
        if request.get('location_strict'):
            # Unconfirmed locations are what the CUSTOM status is for.
            for listing in view.unlocated.get(category, []):
                structured_candidates[str(listing["id"])] = listing
        for listing_id, listing in structured_candidates.items():
            candidate_rows.setdefault(listing_id, (listing, None))
    candidates = []
    # Direct imported edges also retrieve candidates outside semantic top-K, within
    # the company's nearby radius (assess_pair rates those alternatives Custom).
    # Strict-location buyers get no nearby alternatives.
    for cluster in request['_geo_ids']:
        nearby = {cluster} if request.get('location_strict') else \
            {cluster, *(other for other, km in ctx.location_index.neighbors.get(cluster, {}).items() if km <= ctx.radius)}
        for category in categories:
            for target in nearby:
                for listing in view.by_cluster.get((category, target), []):
                    candidate_rows.setdefault(str(listing['id']), (listing, None))
    for listing, qdrant_semantic in candidate_rows.values():
        if not monitored_buyer and str(listing['id']) not in monitored_ids:
            continue
        if not purpose_fits(request, listing):
            continue
        # Forwarded request posts can appear in multiple WhatsApp
        # groups. Never recommend the same text back as a property.
        if _near_duplicate(index.tokens[str(listing["id"])], request_tokens):
            continue
        semantic = max(0.0, qdrant_semantic) * 100 if qdrant_semantic is not None else 50.0
        # Hard attributes (unit type, tower, legal status, floor, financing) are decided by assess_pair;
        # a nearby-cluster alternative comes back as Custom.
        result = assess_pair(request, listing, ctx.settings, semantic, ctx.location_index)
        if not stored(result):
            continue
        candidates.append((result['score'], listing, result['location'], result['land'],
                           result['building'], result['price'], result['semantic'], result['explanation'],
                           result['status']))
    return candidates


def rank_candidates(candidates, limit_per_request=None):
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates if limit_per_request is None else candidates[:limit_per_request]


INSERT_MATCH_SQL = """INSERT INTO xm.matches(id,company_id,buyer_request_id,property_listing_id,score,
            location_score,land_score,building_score,price_score,semantic_score,explanation,status)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)"""


def match_row(company_id, request, candidate):
    """The parameters of INSERT_MATCH_SQL for one candidate tuple."""
    score, listing, loc, land, building, price, semantic, explanation, status = candidate
    return (uuid.uuid4(), company_id, request['id'], listing['id'], round(score, 2), round(loc, 2),
            round(land, 2), round(building, 2), round(price, 2), round(semantic, 2), json.dumps(explanation), status)


def finish_matching(conn, company_id, *, scope, requests, listings, inserted, source, import_id, agent_name,
                    matching_mode, progress):
    """The steps after the pairs are stored: cache, matching mode, "new match" history, stock snapshot, audit, commit."""
    progress.report('match', len(requests), len(requests), force=True)
    progress.report('finish', 0, 0, force=True)
    refresh_workspace_cache(conn, company_id)
    # The mode applied by this upload also governs later maintenance runs.
    if matching_mode is not None:
        conn.execute('UPDATE xm.app_preferences SET matching_mode=%s, updated_at=now() WHERE company_id=%s',
                     (scope.mode, company_id))
    found = log_matches(conn, company_id, source, import_id, agent_name)
    if source == 'import':
        import stock
        stock.snapshot_stock(conn, company_id, 'import', import_id=import_id, agent_name=agent_name)
    conn.execute(
        "INSERT INTO xm.audit_events(event_type, entity_type, details) VALUES ('matching_completed','match',%s::jsonb)",
        (json.dumps({"matches": inserted, "requests": len(requests), "listings": len(listings), "new_matches": found['new'], "source": source, "matching_mode": scope.mode}),),
    )
    conn.commit()


def recompute_matches(company_id: str | None = None, limit_per_request: int | None = None, *,
                      source: str = 'recompute', import_id=None, agent_name: str | None = None,
                      matching_mode: str | None = None, progress=None) -> int:
    """Rebuild every match of a workspace.

    ``source='import'`` marks a rebuild caused by new chat data: pairs that were
    never seen before are then recorded as *new matches* for the history view.
    Settings-driven rebuilds only refresh the baseline.
    """
    company_id = company_id or workspace_id()
    with workspace_scope(company_id):
        return _recompute_matches(company_id, limit_per_request, source, import_id, agent_name, matching_mode, progress)


def incremental_mode() -> str:
    """``XM_INCREMENTAL_MATCHING``: ``off`` (default; anything unknown is off), ``shadow`` or ``on``. Read on every run."""
    value = os.getenv('XM_INCREMENTAL_MATCHING', '').strip().lower()
    return value if value in ('shadow', 'on') else 'off'


def _recompute_matches(company_id, limit_per_request, source='recompute', import_id=None, agent_name=None, matching_mode=None, progress=None):
    flag = incremental_mode()
    if flag != 'off':
        return _recompute_matches_tracked(company_id, limit_per_request, source, import_id, agent_name, matching_mode, progress, flag)
    run = _recompute_matches_fast if fast_enabled() else _recompute_matches_legacy
    return run(company_id, limit_per_request, source, import_id, agent_name, matching_mode, progress)


def _recompute_matches_tracked(company_id, limit_per_request, source, import_id, agent_name, matching_mode, progress, flag):
    """``XM_INCREMENTAL_MATCHING`` shadow or on: the fast pieces, recording the state an incremental run starts from, and for
    ``on`` the incremental run itself when it is allowed (see ``matching_incremental``)."""
    import matching_incremental
    progress = progress or job_progress.current()
    with connect() as conn:
        return matching_incremental.run(conn, company_id, limit_per_request=limit_per_request, source=source, import_id=import_id,
                                        agent_name=agent_name, matching_mode=matching_mode, progress=progress, flag=flag)


def _recompute_matches_legacy(company_id, limit_per_request, source='recompute', import_id=None, agent_name=None, matching_mode=None, progress=None):
    progress = progress or job_progress.current()
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('xm.workspace_id'), 9042026))")
        # Documents stored before v4.10 get their content key first, so this run already groups by content.
        backfill_content_keys(conn, company_id)
        scope = load_matching_scope(conn, company_id, matching_mode)
        settings = conn.execute(
            "SELECT * FROM xm.match_settings WHERE company_id = %s", (company_id,)
        ).fetchone()
        # Only messages inside the analysis window take part; older documents keep their rows but get no matches.
        window = window_start(conn, company_id)
        requests = conn.execute(
            "SELECT d.*,r.raw_text FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id WHERE d.company_id=%s AND d.document_type='buyer_request' AND d.active"
            + in_window_sql('r') + " ORDER BY d.id",
            (company_id, window),
        ).fetchall()
        listings = conn.execute(
            "SELECT d.*,r.raw_text FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id WHERE d.company_id=%s AND d.document_type='property_listing' AND d.active AND d.review_status='auto'"
            + in_window_sql('r') + " ORDER BY d.id",
            (company_id, window),
        ).fetchall()
        location_index = load_index(conn, company_id)
        radius = location_radius(settings)
        # Copies of one content share one evaluation (a part of a multi-context bubble is
        # its own text); membership preserves every posting/contact and both
        # directions resolve through the group cache.
        unique_listings = {}
        canonical_by_id = {}
        monitored_ids = set()
        for row in listings:
            canonical = unique_listings.setdefault(content_group(row),row)
            canonical_by_id[str(row['id'])] = str(canonical['id'])
            if scope.includes(row):
                monitored_ids.add(str(canonical['id']))
        listings = list(unique_listings.values())
        unique_requests = {}
        for row in requests:
            canonical = unique_requests.setdefault(content_group(row), row)
            if scope.includes(row):
                monitored_ids.add(str(canonical['id']))
        requests = list(unique_requests.values())
        progress.plan(match=len(requests))
        progress.report('match', 0, len(requests))
        for row in requests + listings:
            # matching_rules reads the part's own text (segment_text) for a split bubble.
            prepare_document(row,location_index)
        listings_by_id = {str(row['id']):row for row in listings}
        listing_tokens = {str(row["id"]): set(row["normalized_text"].split()) for row in listings}
        listings_by_category = {}
        monitored_by_category = {}
        listings_by_category_location = {}
        listings_by_category_broad = {}
        listings_by_cluster = {}
        unlocated_by_category = {}
        places = location_index.places
        for listing in listings:
            for cluster in listing['_geo_ids']:
                for category in listing['categories'] or []:
                    listings_by_cluster.setdefault((category, cluster), []).append(listing)
            # A place also retrieves for every area that contains it ("Surabaya Barat" finds Citraland);
            # so does a cluster the location index placed the listing in (its names and development).
            names = list(listing["locations"] or [])
            for cluster in listing['_geo_ids']:
                if cluster in location_index.clusters:
                    names += location_index.cluster_places(cluster)
            location_keys = set()
            for location in names:
                location_keys.update((location, places.canonical(location)))
                location_keys.update(places.ancestors(location))
            # A listing that only names a broad area ("Surabaya", "Surabaya Barat") is retrieved for
            # buyers asking for any place inside it; assess_pair decides warm or custom.
            named = {places.canonical(location) for location in listing["locations"] or []}
            broad = set() if listing['_geo_ids'] else \
                {p for p in named if places.located(p) and not any(p in places.ancestors(o) for o in named if o != p)}
            located = listing['_geo_ids'] or any(places.located(location) for location in listing["locations"] or [])
            for category in listing["categories"] or []:
                listings_by_category.setdefault(category, []).append(listing)
                if str(listing['id']) in monitored_ids:
                    monitored_by_category.setdefault(category, []).append(listing)
                for location in location_keys:
                    listings_by_category_location.setdefault((category, location), []).append(listing)
                for location in broad:
                    listings_by_category_broad.setdefault((category, location), []).append(listing)
                if not located:
                    unlocated_by_category.setdefault(category, []).append(listing)
        conn.execute("DELETE FROM xm.matches WHERE company_id=%s", (company_id,))
        inserted = 0
        pending = []
        insert_sql = """INSERT INTO xm.matches(id,company_id,buyer_request_id,property_listing_id,score,
            location_score,land_score,building_score,price_score,semantic_score,explanation,status)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)"""
        for request_number, request in enumerate(requests,1):
            request_categories = set(request["categories"] or [])
            request_tokens = set(request["normalized_text"].split())
            request_vector = embed(request["normalized_text"])
            candidate_rows = {}
            try:
                categories_to_query = list(request_categories) or [None]
                for category in categories_to_query:
                    purposes = PURPOSE_OFFERS.get(request.get('transaction_type') or 'unknown')
                    for hit in qdrant_query(request_vector, document_type="property_listing", category=category, limit=150,
                                            transaction_types=[*purposes, 'unknown'] if purposes else None):
                        postgres_id = canonical_by_id.get(hit.get("payload", {}).get("postgres_id"))
                        if postgres_id in listings_by_id:
                            candidate_rows[postgres_id] = (listings_by_id[postgres_id], float(hit.get("score", 0)))
            except Exception:
                for category in request_categories:
                    for listing in listings_by_category.get(category, [])[:250]:
                        candidate_rows[str(listing["id"])] = (listing, None)
            # Structured retrieval guarantees that exact-location candidates
            # are considered even when they are outside Qdrant's semantic top-K.
            for category in request_categories:
                # Company/watchlist evidence must not disappear behind semantic
                # top-K or an unindexed location. Preserve legacy retrieval for
                # companies that explicitly use the unfiltered default.
                if scope.mode == 'sales' or scope.terms:
                    scoped_candidates = (listings_by_category if str(request['id']) in monitored_ids else monitored_by_category)
                    for listing in scoped_candidates.get(category, []):
                        candidate_rows.setdefault(str(listing['id']), (listing, None))
                structured_candidates = {}
                for location in request["locations"] or []:
                    for listing in listings_by_category_location.get((category, places.canonical(location)), []):
                        structured_candidates[str(listing["id"])] = listing
                    for area in places.ancestors(location):
                        for listing in listings_by_category_broad.get((category, area), []):
                            structured_candidates[str(listing["id"])] = listing
                if request.get('location_strict'):
                    # Unconfirmed locations are what the CUSTOM status is for.
                    for listing in unlocated_by_category.get(category, []):
                        structured_candidates[str(listing["id"])] = listing
                for listing_id, listing in structured_candidates.items():
                    candidate_rows.setdefault(listing_id, (listing, None))
            candidates = []
            # Direct imported edges also retrieve candidates outside semantic top-K, within
            # the company's nearby radius (assess_pair rates those alternatives Custom).
            # Strict-location buyers get no nearby alternatives.
            for cluster in request['_geo_ids']:
                nearby = {cluster} if request.get('location_strict') else \
                    {cluster, *(other for other, km in location_index.neighbors.get(cluster, {}).items() if km <= radius)}
                for category in request_categories:
                    for target in nearby:
                        for listing in listings_by_cluster.get((category, target), []):
                            candidate_rows.setdefault(str(listing['id']), (listing, None))
            for listing, qdrant_semantic in candidate_rows.values():
                if str(request['id']) not in monitored_ids and str(listing['id']) not in monitored_ids:
                    continue
                if not purpose_fits(request, listing):
                    continue
                # Forwarded request posts can appear in multiple WhatsApp
                # groups. Never recommend the same text back as a property.
                if _near_duplicate(listing_tokens[str(listing["id"])], request_tokens):
                    continue
                semantic = max(0.0, qdrant_semantic) * 100 if qdrant_semantic is not None else 50.0
                # Hard attributes (unit type, tower, legal status, floor, financing) are decided by assess_pair;
                # a nearby-cluster alternative comes back as Custom.
                result = assess_pair(request, listing, settings, semantic, location_index)
                if not stored(result):
                    continue
                candidates.append((result['score'], listing, result['location'], result['land'],
                                   result['building'], result['price'], result['semantic'], result['explanation'],
                                   result['status']))
            candidates.sort(key=lambda item: item[0], reverse=True)
            unique_candidates = candidates if limit_per_request is None else candidates[:limit_per_request]
            for score, listing, loc, land, building, price, semantic, explanation, status in unique_candidates:
                pending.append((uuid.uuid4(),company_id,request['id'],listing['id'],round(score,2),round(loc,2),
                                round(land,2),round(building,2),round(price,2),round(semantic,2),json.dumps(explanation),status))
                inserted += 1
            if len(pending)>=1000:
                with conn.cursor() as cur: cur.executemany(insert_sql,pending)
                pending=[]
            if request_number % 100 == 0:
                print(f'Matching {request_number}/{len(requests)} unique buyers; {inserted} pairs',flush=True)
            if request_number % 25 == 0:
                progress.report('match', request_number, len(requests))
        if pending:
            with conn.cursor() as cur: cur.executemany(insert_sql,pending)
        progress.report('match', len(requests), len(requests), force=True)
        progress.report('finish', 0, 0, force=True)
        refresh_workspace_cache(conn,company_id)
        # The mode applied by this upload also governs later maintenance runs.
        if matching_mode is not None:
            conn.execute('UPDATE xm.app_preferences SET matching_mode=%s, updated_at=now() WHERE company_id=%s',
                         (scope.mode, company_id))
        found = log_matches(conn, company_id, source, import_id, agent_name)
        if source == 'import':
            import stock
            stock.snapshot_stock(conn, company_id, 'import', import_id=import_id, agent_name=agent_name)
        conn.execute(
            "INSERT INTO xm.audit_events(event_type, entity_type, details) VALUES ('matching_completed','match',%s::jsonb)",
            (json.dumps({"matches": inserted, "requests": len(requests), "listings": len(listings), "new_matches": found['new'], "source": source, "matching_mode": scope.mode}),),
        )
        conn.commit()
        return inserted


def _peak_rss_mb():
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # KiB on Linux
    except Exception:
        return 0.0


def _recompute_matches_fast(company_id, limit_per_request, source='recompute', import_id=None, agent_name=None, matching_mode=None, progress=None):
    """The legacy run in pieces (see the module docstring); same rows, same side effects."""
    progress = progress or job_progress.current()
    started = time.monotonic()
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('xm.workspace_id'), 9042026))")
        # Documents stored before v4.10 get their content key first, so this run already groups by content.
        backfill_content_keys(conn, company_id)
        scope = load_matching_scope(conn, company_id, matching_mode)
        settings = conn.execute(
            "SELECT * FROM xm.match_settings WHERE company_id = %s", (company_id,)
        ).fetchone()
        # Only messages inside the analysis window take part; older documents keep their rows but get no matches.
        window = window_start(conn, company_id)
        universe = load_universe(conn, company_id, scope, window, with_members=False)
        requests, listings = universe.requests, universe.listings
        location_index = load_index(conn, company_id)
        radius = location_radius(settings)
        loaded = time.monotonic()
        progress.plan(match=len(requests))
        progress.report('match', 0, len(requests))
        for row in requests + listings:
            # matching_rules reads the part's own text (segment_text) for a split bubble.
            prepare_document(row, location_index)
        index = build_listing_index(listings, location_index, universe.monitored_ids)
        ctx = MatchContext(settings, scope, location_index, radius, universe.monitored_ids, universe.canonical_by_id)
        conn.execute("DELETE FROM xm.matches WHERE company_id=%s", (company_id,))
        inserted = 0
        pending = []
        prepared = time.monotonic()
        hits_stream = iter_qdrant_hits(requests, company_id)
        waited = 0.0
        try:
            for request_number, request in enumerate(requests, 1):
                before = time.monotonic()
                hits = next(hits_stream)
                waited += time.monotonic() - before
                candidates = rank_candidates(match_request(request, index, ctx, hits), limit_per_request)
                for candidate in candidates:
                    pending.append(match_row(company_id, request, candidate))
                    inserted += 1
                if len(pending) >= 1000:
                    with conn.cursor() as cur: cur.executemany(INSERT_MATCH_SQL, pending)
                    pending = []
                if request_number % 100 == 0:
                    print(f'Matching {request_number}/{len(requests)} unique buyers; {inserted} pairs', flush=True)
                if request_number % 25 == 0:
                    progress.report('match', request_number, len(requests))
        finally:
            hits_stream.close()
        if pending:
            with conn.cursor() as cur: cur.executemany(INSERT_MATCH_SQL, pending)
        looped = time.monotonic()
        finish_matching(conn, company_id, scope=scope, requests=requests, listings=listings, inserted=inserted,
                        source=source, import_id=import_id, agent_name=agent_name, matching_mode=matching_mode,
                        progress=progress)
        print(f'Matching (fast): load {loaded - started:.1f}s, prepare {prepared - loaded:.1f}s, match {looped - prepared:.1f}s (waiting for Qdrant {waited:.1f}s), '
              f'finish {time.monotonic() - looped:.1f}s; {len(requests)} buyers, {len(listings)} listings, '
              f'{inserted} pairs, peak RSS {_peak_rss_mb():.0f} MB', flush=True)
        return inserted
