"""One calculation for Home and the Home PDF: what the whole WhatsApp market asks, next to the company's own team.

* **Market** counts every message in the uploaded chats, whoever posted it.
* **Team** counts only messages inside the company's matching scope (Sales watchlist or keywords), exactly as
  ``dashboard.compute_overview`` does; that result is embedded, so Home and the PDF can never disagree.

Counting rules: a *buyer* is one unique request text (reposts and copies count once); a *post* is one request in one
chat at one moment (the same group exported by two admin accounts counts once). Places roll up to their region:
"Citraland" is Surabaya Barat. ``XM_MARKET_REPORT=0`` switches back to the team-only Home and the old PDF.
"""
import os
from collections import Counter, defaultdict
from datetime import datetime
from typing import Literal

from fastapi import APIRouter

import dashboard
from dashboard import (CATEGORY_LABELS, DEFAULT_PERIOD, TRANSACTION_LABELS, WIB, bounds, bucket_series,
                       budget_histogram, change, load_team_docs, resolve_period)
from db import connect
from locations import ROOT_PLACES, SURABAYA_REGIONS
from matching_scope import document_scope_filter, load_matching_scope
from runtime_cache import daily_snapshot
from tenant import workspace_id

router = APIRouter(prefix='/dashboard')

VERSION = 1
MAX_REGIONS = 7              # the rest is added up as "other cities"
AREA_REGIONS, AREA_ROWS = 2, 6
OPPORTUNITY_MIN_BUYERS, OPPORTUNITY_ROWS = 3, 8
APPENDIX_PER_SALES = 10
STALE_DAYS = 30
CITY_ONLY = 'surabaya'       # a buyer who only says "Surabaya" names no region
OTHER = 'other'


def enabled():
    return os.getenv('XM_MARKET_REPORT', '1').strip().lower() not in ('0', 'false', 'off', 'no')


# ---------------------------------------------------------------- places
class Regions:
    """Region and neighbourhood of the place names stored with a message."""

    def __init__(self, places):
        self.places = places

    def regions(self, names):
        found = {self.places.region_of(name) for name in names or ()} - {None}
        if not found and any(self.places.canonical(name) == CITY_ONLY for name in names or ()):
            found = {CITY_ONLY}
        return found

    def areas(self, names):
        """Neighbourhoods the text itself names (never a whole region or city)."""
        out = {}
        for name in names or ():
            region, place = self.places.region_of(name), self.places.canonical(name)
            if region and place not in SURABAYA_REGIONS and place not in ROOT_PLACES:
                out[place] = region
        return out

    def inside(self, names):
        """Every place a listing lies in: "Northwest Park" is in Northwest, in Citraland and in Surabaya Barat."""
        out = set()
        for name in names or ():
            out |= {self.places.canonical(name), *self.places.ancestors(name)}
        return out


def company_regions(conn):
    from parser import _glossary_model
    from reindex import glossary_entries
    return Regions(_glossary_model(glossary_entries(conn)).places)


def region_label(key):
    return {CITY_ONLY: 'Surabaya (umum)', OTHER: 'Kota lain'}.get(key, key.title())


# ---------------------------------------------------------------- pure calculations (unit tested)
def demand(buyers, previous, stock, regions):
    """Buyers per region against the ready stock there. A buyer naming two regions counts in both."""
    now, before, ready = Counter(), Counter(), Counter()
    none = unknown = 0
    for row in buyers:
        found = regions.regions(row['locations'])
        now.update(found)
        if not row['locations']:
            none += 1
        elif not found:
            unknown += 1
    for row in previous:
        before.update(regions.regions(row['locations']))
    for row in stock:
        ready.update(regions.regions(row['locations']))
    order = sorted(now, key=lambda key: (-now[key], key))
    shown, rest = order[:MAX_REGIONS], set(order[MAX_REGIONS:])
    rows = [{'key': key, 'label': region_label(key), 'buyers': now[key], 'buyers_prev': before[key],
             'change': change(now[key], before[key]), 'stock': ready[key]} for key in shown]
    if rest:
        # Added up per message, so a buyer naming two of the small cities still counts once here.
        def total(items):
            return sum(1 for row in items if regions.regions(row['locations']) & rest)
        current, earlier = total(buyers), total(previous)
        rows.append({'key': OTHER, 'label': region_label(OTHER), 'buyers': current, 'buyers_prev': earlier,
                     'change': change(current, earlier), 'stock': total(stock)})
    return {'regions': rows, 'no_location': none, 'unknown_location': unknown}


def area_panels(buyers, stock, regions, region_rows):
    """The most named neighbourhoods of the busiest regions, with the team's ready listings inside them."""
    asked = defaultdict(Counter)
    for row in buyers:
        for place, region in regions.areas(row['locations']).items():
            asked[region][place] += 1
    ready = Counter()
    for row in stock:
        ready.update(regions.inside(row['locations']))
    panels = []
    for region in (row['key'] for row in region_rows):
        if asked.get(region) and len(panels) < AREA_REGIONS:
            top = sorted(asked[region].items(), key=lambda item: (-item[1], item[0]))[:AREA_ROWS]
            panels.append({'region': region, 'label': region_label(region),
                           'rows': [{'key': place, 'label': place.title(), 'buyers': count, 'stock': ready[place]}
                                    for place, count in top]})
    return panels


def _deals(kind):
    return ('sale', 'rent') if kind == 'both' else (kind,) if kind in ('sale', 'rent') else ()


def _types(row):
    return {t for t in [*(row.get('categories') or []), row.get('primary_category')] if t and t != 'unknown'}


def opportunities(buyers, stock, regions):
    """Neighbourhood + property type + buy/rent where more buyers ask than the team has ready listings."""
    wanted, ready = Counter(), Counter()
    for row in buyers:
        kind = row.get('primary_category')
        if kind and kind != 'unknown':
            wanted.update((area, kind, deal) for area in regions.areas(row['locations']) for deal in _deals(row['transaction_type']))
    for row in stock:
        ready.update((area, kind, deal) for area in regions.inside(row['locations']) for kind in _types(row)
                     for deal in _deals(row['transaction_type']))
    rows = [{'area': area, 'area_label': area.title(), 'category': kind, 'category_label': CATEGORY_LABELS.get(kind, kind),
             'transaction': deal, 'transaction_label': TRANSACTION_LABELS[deal], 'buyers': count,
             'stock': ready[area, kind, deal], 'short': count - ready[area, kind, deal]}
            for (area, kind, deal), count in wanted.items()
            if count >= OPPORTUNITY_MIN_BUYERS and count > ready[area, kind, deal]]
    rows.sort(key=lambda r: (-r['short'], -r['buyers'], r['area'], r['category'], r['transaction']))
    return rows[:OPPORTUNITY_ROWS]


def post_series(posts, previous, info):
    """Posts per day (or week) of the period, next to the same days of the period before."""
    start, end = info['start'], info['end']
    now = Counter(row['sent_at'].date() for row in posts)
    shifted = Counter(start + (row['sent_at'].date() - info['prev_start']) for row in previous)
    bucket, labels, values = bucket_series(now, start, end)
    shifted = {day: count for day, count in shifted.items() if day <= end}
    return {'bucket': bucket, 'labels': labels, 'current': values, 'previous': bucket_series(shifted, start, end)[2]}


def hour_matrix(posts):
    counts = [[0] * 24 for _ in range(7)]
    for row in posts:
        counts[row['sent_at'].weekday()][row['sent_at'].hour] += 1
    return counts


def stock_ages(newest, today):
    counts = Counter()
    for day in newest:
        age = (today - day).days
        counts['week' if age <= 7 else 'month' if age <= STALE_DAYS else 'old'] += 1
    return {key: counts[key] for key in ('week', 'month', 'old')}


def facts(market, team):
    """What the highlights say, as data: the PDF words them in Indonesian, Home in English."""
    out = []
    named = [row for row in market['regions'] if row['key'] not in (CITY_ONLY, OTHER)]
    if named and market['kpi']['buyers']:
        top = named[0]
        areas = next((p['rows'][:2] for p in market['areas'] if p['region'] == top['key']), [])
        out.append({'kind': 'region', 'label': top['label'], 'buyers': top['buyers'], 'total': market['kpi']['buyers'],
                    'areas': [{'label': a['label'], 'buyers': a['buyers']} for a in areas]})
    if market['opportunities']:
        out.append({'kind': 'opportunity', **market['opportunities'][0]})
    if team['ages']['old']:
        out.append({'kind': 'stale', 'listings': team['ages']['old'], 'total': team['kpi']['ready']})
    return out


# ---------------------------------------------------------------- data
def _load_market_docs(conn, start, end, scope):
    """Everything posted on the dates by anyone, read once into a temporary table; ``own`` = inside the team's scope."""
    clause, params = scope
    fields = f'''SELECT d.id, d.document_type, d.entity_id, r.chat_id, r.sent_at, r.author, (true{clause}) AS own, d.locations, d.primary_category,
                        d.transaction_type, d.price_min, d.price_max, d.price_basis, d.rent_price_min, d.rent_price_max, d.rent_price_basis
                 FROM xm.raw_messages r JOIN xm.documents d ON d.raw_message_id = r.id JOIN xm.entities e ON e.entity_id = d.entity_id'''
    unfiltered = fields.replace(f'(true{clause})', 'true')
    conn.execute(f'CREATE TEMP TABLE market_docs ON COMMIT DROP AS {unfiltered} WITH NO DATA')
    conn.execute(f"""INSERT INTO market_docs {fields} WHERE r.company_id = current_setting('xm.workspace_id') AND r.sent_at >= %s AND r.sent_at < %s
                       AND d.active AND d.document_type IN ('buyer_request', 'property_listing') AND e.status <> 'deleted'""", [*params, *bounds(start, end)])


def _buyer_docs(conn):
    return conn.execute("SELECT * FROM market_docs WHERE document_type = 'buyer_request' ORDER BY sent_at, id").fetchall()


def buyer_period(rows, first, last):
    """(posts, buyers, own buyer ids) of the dates. A post is one request in one chat at one moment, so a group that
    two admin accounts exported counts once; a buyer is one unique request, as its newest post was read."""
    posts, buyers, own = {}, {}, set()
    for row in rows:
        if first <= row['sent_at'].date() <= last:
            posts.setdefault((row['entity_id'], row['chat_id'], row['sent_at']), row)
            buyers[row['entity_id']] = row
            if row['own']:
                own.add(row['entity_id'])
    return list(posts.values()), buyers, own


def _market_listings(conn, info):
    """Unique listings posted by anyone in the period and in the one it is compared with."""
    now, before = bounds(info['start'], info['end']), bounds(info['prev_start'], info['prev_end'])
    row = conn.execute(
        '''SELECT count(DISTINCT entity_id) FILTER (WHERE sent_at >= %s) AS now, count(DISTINCT entity_id) FILTER (WHERE sent_at < %s) AS before
           FROM market_docs WHERE document_type = 'property_listing' ''', (now[0], before[1])).fetchone()
    return row['now'], row['before']


def _source(conn, start, end):
    """Chats and messages behind the figures; a message exported again (or by two admins) is one message."""
    low, high = bounds(start, end)
    return conn.execute(
        '''SELECT count(DISTINCT chat_id) AS chats, count(DISTINCT message_hash) AS messages FROM xm.raw_messages
           WHERE company_id = current_setting('xm.workspace_id') AND sent_at >= %s AND sent_at < %s''', (low, high)).fetchone()


def _ready_stock(conn):
    """The team's ready listings, one row each, as the newest post was read."""
    return conn.execute(
        '''SELECT DISTINCT ON (entity_id) entity_id, public_id, locations, primary_category, categories, transaction_type,
                  land_area_min, land_area_max, building_area_min, building_area_max, price_min, price_max, price_basis,
                  rent_price_min, rent_price_max, rent_price_basis, sent_at
           FROM team_docs WHERE document_type = 'property_listing' AND status = 'ready'
           ORDER BY entity_id, sent_at DESC NULLS LAST, id''').fetchall()


def _team_posters(conn, start, end):
    """Who posts which document: per entity and contact the newest post, and the newest one inside the period."""
    low, high = bounds(start, end)
    return conn.execute(
        '''SELECT document_type, entity_id, status, contact_phone, contact_phones, author, contact_name,
                  max(sent_at) AS newest, max(sent_at) FILTER (WHERE sent_at >= %s AND sent_at < %s) AS in_period
           FROM team_docs
           WHERE status <> 'deleted' AND (document_type = 'property_listing' OR (sent_at >= %s AND sent_at < %s))
           GROUP BY 1,2,3,4,5,6,7''', (low, high, low, high)).fetchall()


def poster_key(row, group_by, tracked):
    """The sales a post belongs to, as the Home chart groups them."""
    if group_by == 'sender':
        from workspace_cache import NO_SENDER
        return row['author'] or NO_SENDER
    if group_by == 'sales':
        return next((p for p in [row['contact_phone'], *(row['contact_phones'] or [])] if p in tracked), '')
    return row['contact_phone'] or ''


def sales_rows(posters, stock, group_by, tracked, today):
    """One line per sales: ready listings, listings and buyers posted in the period, listings not posted for 30+ days.
    A listing two sales post counts with both, so the lines can add up to more than the team's total."""
    details = {row['entity_id']: row for row in stock}
    groups = defaultdict(lambda: {'ready': {}, 'listings': {}, 'buyers': set(), 'names': Counter(), 'phones': Counter()})
    for row in posters:
        key = poster_key(row, group_by, tracked)
        group = groups[key]
        if row['contact_name']:
            group['names'][row['contact_name']] += 1
        if row['contact_phone']:
            group['phones'][row['contact_phone']] += 1
        if row['document_type'] == 'buyer_request':
            group['buyers'].add(row['entity_id'])
            continue
        if row['in_period']:
            group['listings'][row['entity_id']] = max(row['in_period'], group['listings'].get(row['entity_id'], row['in_period']))
        if row['entity_id'] in details and row['newest']:
            group['ready'][row['entity_id']] = max(row['newest'], group['ready'].get(row['entity_id'], row['newest']))
    out = []
    for key, group in groups.items():
        name, phone = poster_label(key, group, group_by, tracked)
        posted = sorted(((when, details[entity]) for entity, when in group['listings'].items() if entity in details),
                        key=lambda item: (item[0], item[1]['public_id'] or ''), reverse=True)
        out.append({'key': key, 'label': name, 'phone': phone, 'ready': len(group['ready']), 'listings': len(group['listings']),
                    'buyers': len(group['buyers']),
                    'old': sum(1 for when in group['ready'].values() if (today - when.date()).days > STALE_DAYS),
                    'recent': [{**{k: v for k, v in row.items() if k not in ('entity_id', 'sent_at')}, 'posted': when.date().isoformat()}
                               for when, row in posted[:APPENDIX_PER_SALES]]})
    out.sort(key=lambda row: (-row['ready'], -row['listings'], row['label']))
    return out


def poster_label(key, group, group_by, tracked):
    """(name, phone) without ever repeating the number: a watchlist label that is only digits is not a name."""
    from stock import clean_contact_name, display_phone, sender_title
    from workspace_cache import NO_SENDER
    if group_by == 'sender':
        name = 'Pengirim tidak diketahui' if key == NO_SENDER else (sender_title(key) or key)
        phone = group['phones'].most_common(1)[0][0] if group['phones'] else ''
    else:
        phone = key
        label = tracked.get(key) or ''
        common = group['names'].most_common(1)[0][0] if group['names'] else ''
        name = next((n for n in (label, clean_contact_name(common)) if n and any(c.isalpha() for c in n)), '')
    shown = display_phone(phone) if phone else ''
    return (name or shown or 'Tanpa nomor HP'), (shown if name and shown != name else '')


# ---------------------------------------------------------------- the report
def compute_report(period, date_from, date_to, refresh=False):
    info = resolve_period(period, date_from, date_to)
    start, end, prev_start, prev_end = info['start'], info['end'], info['prev_start'], info['prev_end']
    today = datetime.now(WIB).date()
    with connect() as conn:
        load_team_docs(conn)
        # Same snapshot rules and the same numbers as every other reader of the team dashboard.
        team_overview = dashboard.overview_snapshot(period, date_from, date_to, refresh, conn)
        from company import company_row
        group_by = company_row(conn)['listing_group_by'] or 'sender'
        rules = load_matching_scope(conn, workspace_id(), require_sales=False)
        scope = document_scope_filter(conn)
        regions = company_regions(conn)
        # One read from the start of the earlier period; the dates between the two (this month so far) are dropped later.
        _load_market_docs(conn, prev_start, end, scope)
        rows = _buyer_docs(conn)
        listings, listings_prev = _market_listings(conn, info)
        source = _source(conn, start, end)
        latest = conn.execute("SELECT max(sent_at) AS at FROM xm.raw_messages WHERE company_id = current_setting('xm.workspace_id')").fetchone()['at']
        stock = _ready_stock(conn)
        posters = _team_posters(conn, start, end)
        tracked = {row['phone']: row['label'] for row in conn.execute(
            "SELECT phone, label FROM xm.tracked_sales WHERE company_id = current_setting('xm.workspace_id')").fetchall()}
    posts, now, own = buyer_period(rows, start, end)
    previous, before, own_prev = buyer_period(rows, prev_start, prev_end)
    buyers, buyers_prev = list(now.values()), list(before.values())

    def counted(value, earlier):
        return {'value': value, 'previous': earlier, 'change': change(value, earlier)}
    senders, senders_prev = ({row['author'] for row in part if row['author']} for part in (posts, previous))
    kinds = Counter(row['primary_category'] or 'unknown' for row in buyers)
    deals = Counter(row['transaction_type'] or 'unknown' for row in buyers)
    market = {
        'kpi': {'buyers': len(buyers)},
        'cards': {'buyers': counted(len(buyers), len(buyers_prev)), 'posts': counted(len(posts), len(previous)),
                  'senders': counted(len(senders), len(senders_prev)), 'listings': counted(listings, listings_prev)},
        'source': dict(source), 'latest_data_date': latest.date().isoformat() if latest else None,
        **demand(buyers, buyers_prev, stock, regions),
        'categories': [{'key': k, 'label': CATEGORY_LABELS.get(k, k), 'value': n}
                       for k, n in sorted(kinds.items(), key=lambda item: (item[0] == 'unknown', -item[1], item[0]))],
        'transactions': [{'key': k, 'label': TRANSACTION_LABELS.get(k, k), 'value': n}
                         for k, n in sorted(deals.items(), key=lambda item: (item[0] == 'unknown', -item[1], item[0]))],
        'budget': budget_histogram(buyers),
        'posts': post_series(posts, previous, info), 'hours': hour_matrix(posts),
        'opportunities': opportunities(buyers, stock, regions),
    }
    market['areas'] = area_panels(buyers, stock, regions, market['regions'])
    newest = {}
    for row in posters:
        if row['document_type'] == 'property_listing' and row['status'] == 'ready' and row['newest']:
            newest[row['entity_id']] = max(row['newest'], newest.get(row['entity_id'], row['newest']))
    hot, warm = team_overview['matches']['hot'], team_overview['matches']['warm']
    team = {
        'mode': rules.mode, 'terms': list(rules.terms), 'numbers': len(rules.phones),
        # No keyword set: every message belongs to the team, so Team and Market are the same.
        'everyone': rules.mode == 'company' and not rules.terms,
        'group_by': group_by,
        'kpi': {'buyers': len(own), 'ready': len(stock)},
        'cards': {'buyers': counted(len(own), len(own_prev)),
                  'listings': counted(team_overview['kpi']['listings'], team_overview['kpi']['listings_prev']),
                  'matches': counted(hot + warm, team_overview['matches']['main_prev']),
                  'ready': {'value': len(stock), 'previous': None, 'change': None}},
        **demand([row for key, row in now.items() if key in own], [row for key, row in before.items() if key in own_prev], stock, regions),
        'ages': stock_ages([day.date() for day in newest.values()], today),
        'sales': sales_rows(posters, stock, group_by, tracked, today),
    }
    return {'enabled': True, 'period': team_overview['period'], 'market': market, 'team': team,
            'facts': facts(market, team), 'overview': team_overview}


def report_snapshot(period=DEFAULT_PERIOD, date_from='', date_to='', refresh=False):
    return daily_snapshot(workspace_id(), ('report', VERSION, period, date_from, date_to),
                          lambda: compute_report(period, date_from, date_to, refresh), refresh=refresh)


@router.get('/report')
def report(period: Literal['week', 'last_week', 'month', 'last_month', 'last30', 'custom'] = DEFAULT_PERIOD,
           date_from: str = '', date_to: str = '', refresh: bool = False):
    """Home: the whole market and the own team in one answer. ``enabled`` false = team only (``XM_MARKET_REPORT=0``)."""
    resolve_period(period, date_from, date_to)
    if not enabled():
        return {'enabled': False, 'overview': dashboard.overview(period, date_from, date_to, refresh)}
    data = report_snapshot(period, date_from, date_to, refresh)
    # The listing rows of the appendix are only printed.
    sales = [{k: v for k, v in row.items() if k != 'recent'} for row in data['team']['sales']]
    return {**data, 'team': {**data['team'], 'sales': sales}}
