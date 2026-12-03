"""Company knowledge for one AI Review pair (prompt review-v2 and later).

The matching engine judges a pair with the company's location table (clusters, developments, distances between
neighbouring clusters), its nearby radius and its glossary. The AI used to see none of it and rejected the nearby
alternatives the company accepts. ``Knowledge`` loads that data once per run plan and describes each pair with it;
``knowledge_text`` renders the description for the prompt. Everything here is read-only.

Prompt review-v4 adds the tolerances: the company's Warm allowances (match_settings), or the AI Review preferences of a
sales number on the company's Sales watchlist (xm.tracked_sales). The matching engine never reads those preferences.

Prompt review-v6 adds the strict mode of a watchlist sales number (strict location, strict size, a custom prompt). It is
off by default; a pair whose chosen sales has none of it keeps the review-v5 cache key and no strict lines. For every pair
the Tolerances line now says the "above" tolerance also caps sizes when the buyer states no maximum.
"""
import os
import re

from location_data import SURABAYA_KECAMATAN, SURABAYA_KECAMATAN_NEIGHBORS
from location_index import key, load_index
from locations import ROOT_PLACES, SURABAYA_REGIONS, Places, default_places, normalize_place
from locations import glossary_entries as place_entries
from matching_rules import hot_price_floor, location_radius, tolerances
from reindex import glossary_entries
from tenant import workspace_id

MAX_PLACES = 3
MAX_GLOSSARY = 12
MAX_AREAS = 4
# Abbreviations the system prompt already explains; repeating them per pair only costs tokens.
PROMPT_TERMS = frozenset({'lt', 'lb', 'kt', 'km', 'shm', 'shgb', 'hgb', 'shmrs', 'kpr', 'kpa', 'ppjb', 'imb', 'pbb', 'nego', 'dinego',
                          'furnish', 'furnished', 'fs', 'fr', 'br', 'jt', 'rb'})
# The engine's own location reason (location_index.compare and matching_rules.assess_pair), in English.
_NEARBY = re.compile(r'^Nearby alternative: (?P<source>.+?) (?:→|->) (?P<target>.+?) · (?P<km>[\d.]+) km$')
_REQUESTED = re.compile(r'^Inside requested area: (?P<area>.+)$')
_INSIDE = re.compile(r'^Inside (?P<area>[^:]+): (?P<target>.+)$')
_SAME_CLUSTER = re.compile(r'^Same cluster: (?P<target>.+)$')
_SAME_AREA = re.compile(r'^Same area: (?P<area>.+)$')
_DEVELOPMENT = re.compile(r'^Same development \((?P<area>.+?)\); exact cluster not confirmed')
# AI Review tolerances a sales number on the watchlist may set (xm.tracked_sales columns, %). Cheaper than the budget is
# always fine for AI Review, so there is no "price below" preference.
PREFERENCE_FIELDS = ('price_up_pct', 'land_down_pct', 'land_up_pct', 'building_down_pct', 'building_up_pct')
# Strict mode of a watchlist sales number (prompt review-v6; xm.tracked_sales columns, default off / NULL).
STRICT_FIELDS = ('strict_location', 'strict_size')
INSTRUCTIONS_FIELD = 'review_instructions'
MAX_INSTRUCTIONS = 4000
def prompt_choice():
    """The AI Review prompt in use: 'review-v8' (default; review-v7 plus listing-as-buyer, nearness and strictness rules), or 'review-v5' when XM_AI_REVIEW_PROMPT=review-v5 is set on the
    API and worker (a rollback without a deploy; restart them to apply). review-v5 means: no size cap without a maximum,
    no sales strict mode or custom prompt and no split per sales, exactly as before review-v6."""
    return 'review-v5' if os.getenv('XM_AI_REVIEW_PROMPT', '').strip().lower() == 'review-v5' else 'review-v9'


_NEAR_AREA = re.compile(r'^Listing area (?P<area>.+?) is near (?P<source>.+?); exact cluster not confirmed')


def company_tolerances(settings):
    """The company's Warm allowances for the PREFERENCE_FIELDS (defaults 15 %, as the engine uses them)."""
    _, price_up = tolerances(settings, 'price')
    land_down, land_up = tolerances(settings, 'land')
    building_down, building_up = tolerances(settings, 'building')
    return {'price_up_pct': price_up, 'land_down_pct': land_down, 'land_up_pct': land_up,
            'building_down_pct': building_down, 'building_up_pct': building_up}


def strict_preferences(row):
    """The strict mode of one tracked_sales row: {'strict_location': True, 'strict_size': True, 'review_instructions': '…'},
    only the parts that are on or filled (an empty dict when the number has no strict mode)."""
    values = {field: True for field in STRICT_FIELDS if row.get(field)}
    instructions = (row.get(INSTRUCTIONS_FIELD) or '').strip()
    if instructions:
        values[INSTRUCTIONS_FIELD] = instructions
    return values


def sales_preferences(conn, company, strict=True):
    """{phone: {field: value}} for the watchlist numbers with at least one AI Review preference: tolerances in % and the
    strict mode (unset tolerances, switches that are off and empty instructions left out). ``strict=False`` (the
    review-v5 rollback) reads the tolerances only, so a number that has just a strict mode or a custom prompt is no
    preference at all, as before review-v6."""
    rows = conn.execute('SELECT phone, ' + ', '.join((*PREFERENCE_FIELDS, *STRICT_FIELDS, INSTRUCTIONS_FIELD))
                        + ' FROM xm.tracked_sales WHERE company_id=%s', (company,)).fetchall()
    out = {}
    for row in rows:
        values = {field: float(row[field]) for field in PREFERENCE_FIELDS if row.get(field) is not None}
        if strict:
            values.update(strict_preferences(row))
        if values:
            out[row['phone']] = values
    return out


def row_phones(row):
    """The sales numbers of a candidate row, signature number first."""
    phones = [row.get('contact_phone'), *(row.get('contact_phones') or [])] if row else []
    return list(dict.fromkeys(phone for phone in phones if phone))


def engine_location(explanation, radius):
    """(relation sentence, kind, distance in km) from the engine's explanation lines, or (None, None, None)."""
    for line in explanation or []:
        line = str(line).strip()
        if found := _NEARBY.match(line):
            km = float(found['km'])
            return (f"nearby alternative: the buyer's {found['source']} and the listing's {found['target']} are {km:g} km "
                    f'apart, inside the company radius of {radius:g} km', 'nearby', km)
        if found := _REQUESTED.match(line):
            return f"inside the area the buyer insists on ({found['area']})", 'exact', None
        if found := _SAME_CLUSTER.match(line):
            return f"same cluster ({found['target']})", 'exact', None
        if found := _SAME_AREA.match(line):
            return f"same development or area ({found['area']})", 'exact', None
        if found := _DEVELOPMENT.match(line):
            return f"same development ({found['area']}), exact cluster not confirmed", 'unconfirmed', None
        if found := _NEAR_AREA.match(line):
            return (f"the listing's development {found['area']} is near {found['source']}; exact cluster not confirmed",
                    'unconfirmed', None)
        if found := _INSIDE.match(line):
            return f"inside {found['area']} ({found['target']})", 'exact', None
    return None, None, None


def prompt_glossary(entries):
    """{term: entry} of the glossary entries worth showing the AI. Canonical values read "meaning -- description"; an
    entry that only repeats the word adds nothing, unless it is a place inside a parent area
    ("kapas krampung (location, inside surabaya timur)")."""
    out = {}
    for entry in entries:
        term = key(entry['term'] or '')
        repeats = key((entry['canonical'] or '').split(' -- ')[0]) == term
        if term and term not in PROMPT_TERMS and (not repeats or (entry.get('kind') == 'location' and entry.get('parent'))):
            out[term] = entry
    return out


class Knowledge:
    """The company's location table, radius and glossary, loaded once for many pairs."""

    def __init__(self, conn):
        company = workspace_id()
        self.index = load_index(conn, company)
        settings = conn.execute('SELECT * FROM xm.match_settings WHERE company_id=%s', (company,)).fetchone()
        self.radius = location_radius(settings)
        self.company_tolerances = company_tolerances(settings)
        self.hot_floor = hot_price_floor(settings)
        self.preferences = sales_preferences(conn, company, strict=prompt_choice() != 'review-v5')
        entries = glossary_entries(conn)
        self.glossary = prompt_glossary(entries)
        located = place_entries(entries)
        # The built-in Surabaya area tree with the company's own places, as the parser reads them.
        self.area_tree = Places(located) if any(e['kind'] == 'location' for e in located) else default_places()
        names = sorted(self.glossary, key=len, reverse=True)
        self.pattern = re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(t) for t in names) + r')(?!\w)') if names else None

    def places(self, text, listing=False):
        """Location-table places a text names: cluster (development), at most MAX_PLACES."""
        index, out = self.index, []
        for ident in index.resolve(text, listing=listing)[:MAX_PLACES]:
            cluster = index.clusters.get(ident)
            if not cluster:
                continue
            out.append(self.cluster_label(ident))
        return out

    def cluster_label(self, ident):
        """'Graha Famili', or 'Bukit Palma (development CitraLand Utara)' when the name does not say it already."""
        name, area = self.index.clusters[ident]['name'], self.index.area_of.get(ident)
        label = self.index.area_label(area) if area else ''
        return name + (f' (development {label})' if label and key(label) not in key(name) else '')

    def neighbour_distance(self, buyer_text, listing_text):
        """km between the one cluster each side names, when the location table lists them as neighbours."""
        buyers, listings = self.index.resolve(buyer_text), self.index.resolve(listing_text, listing=True)
        if len(listings) != 1 or not buyers:
            return None
        distances = [self.index.neighbors[b][listings[0]] for b in buyers if listings[0] in self.index.neighbors.get(b, {})]
        return min(distances) if distances else None

    def terms(self, *texts):
        """Glossary entries and location-table aliases the texts use: [{'term', 'meaning'}], at most MAX_GLOSSARY."""
        found, seen = [], set()
        for text in texts:
            value = key(text or '')
            if self.pattern:
                for match in self.pattern.finditer(value):
                    term = match.group()
                    entry = self.glossary[term]
                    if term in seen:
                        continue
                    seen.add(term)
                    canonical = entry['canonical'] if len(entry['canonical']) <= 140 else entry['canonical'][:139] + '\u2026'
                    meaning = canonical + f" ({entry['kind']}" + (f", inside {entry['parent']}" if entry.get('parent') else '') + ')'
                    found.append({'term': entry['term'], 'meaning': meaning})
            index = self.index
            if index.pattern:
                for match in index.pattern.finditer(value):
                    term = match.group()
                    if term in seen:
                        continue
                    if term in index.terms and index.terms[term] in index.clusters:
                        name = index.clusters[index.terms[term]]['name']
                        meaning = self.cluster_label(index.terms[term]) + ' (cluster)'
                    elif term in index.area_terms:
                        name = index.area_label(index.area_terms[term])
                        meaning = f'{name} (development or area)'
                    else:
                        continue
                    if key(name) == term:
                        continue  # the text already uses the full name
                    seen.add(term)
                    found.append({'term': term, 'meaning': meaning})
        found.sort(key=lambda item: not item['meaning'].endswith(('(location)', '(cluster)', '(development or area)')) and ', inside' not in item['meaning'])
        return found[:MAX_GLOSSARY]

    def areas(self, text, listing=False):
        """Places of the area tree a text names, with the areas holding them: [{'place', 'chain', 'kecamatan'}]."""
        tree, out = getattr(self, 'area_tree', None), []
        if tree is None:
            return out
        for place in tree.recognize(normalize_place(text)):
            if place in SURABAYA_REGIONS or place in ROOT_PLACES:
                continue
            chain = list(tree.ancestors(place))
            if not chain:
                continue
            out.append({'place': place, 'chain': chain, 'kecamatan': tree.kecamatan(place)})
        return out[:MAX_AREAS]

    def area_facts(self, buyer_text, listing_text):
        """{'buyer', 'listing', 'district'} from the area tree; district compares the Surabaya kecamatan of both sides."""
        buyer, listing = self.areas(buyer_text), self.areas(listing_text, listing=True)
        own = {item['kecamatan'] for item in listing}
        wanted = {item['kecamatan'] for item in buyer}
        district = None
        if buyer and listing and None not in own and None not in wanted:
            if own & wanted:
                district = 'same kecamatan'
            elif any(k in SURABAYA_KECAMATAN_NEIGHBORS.get(w, ()) for k in own for w in wanted):
                district = 'neighbouring kecamatan (they only border each other: not a distance, not a reason to call them near)'
            else:
                district = 'different kecamatan that do not border each other'
        return {'buyer': buyer, 'listing': listing, 'district': district}

    def tolerance_for(self, buyer_phones=(), listing_phones=()):
        """The pair's tolerances: the preferences of the buyer's sales number when it has any, else those of the listing's
        sales number, else the company's. A preference that is not set takes the company value. The strict mode
        (review-v6) comes from the same sales number and is left out when that number has none. ``phone`` is kept for
        audit only; the prompt never shows it."""
        values, source, phone = dict(self.company_tolerances), 'company', None
        for side, phones in (('buyer_sales', buyer_phones), ('listing_sales', listing_phones)):
            found = next((number for number in phones or () if number in self.preferences), None)
            if found:
                values.update(self.preferences[found])
                source, phone = side, found
                break
        return {**values, 'hot_floor_pct': self.hot_floor, 'source': source, 'phone': phone}

    def for_pair(self, buyer_text, listing_text, explanation, buyer_hints, buyer_phones=(), listing_phones=()):
        relation, kind, distance = engine_location(explanation, self.radius)
        if relation is None:
            distance = self.neighbour_distance(buyer_text, listing_text)
            if distance is not None:
                relation, kind = (f'neighbouring clusters {distance:g} km apart in the location table '
                                  f'(company radius {self.radius:g} km)'), 'nearby' if distance <= self.radius else 'far'
        strict = list(buyer_hints.get('strict_locations') or [])
        tolerance = self.tolerance_for(buyer_phones, listing_phones)
        legacy = prompt_choice() == 'review-v5'
        if legacy:  # rollback: the review-v5 knowledge, prompt and cache key
            tolerance = {field: value for field, value in tolerance.items() if field not in (*STRICT_FIELDS, INSTRUCTIONS_FIELD)}
        glossary = self.terms(buyer_text, listing_text)
        areas = None if legacy else self.area_facts(buyer_text, listing_text)
        if areas:  # a place the area tree already shows is not repeated as a local term
            shown = {item['place'] for side in ('buyer', 'listing') for item in areas[side]}
            glossary = [item for item in glossary if not (', inside' in item['meaning'] and normalize_place(item['term']) in shown)]
        return {'buyer_places': self.places(buyer_text), 'listing_places': self.places(listing_text, listing=True),
                'relation': relation, 'relation_kind': kind, 'distance_km': distance, 'radius_km': self.radius,
                'buyer_strict': bool(buyer_hints.get('location_strict') or strict), 'strict_places': strict,
                'exclusions': list(buyer_hints.get('exclusions') or []), 'glossary': glossary,
                'tolerances': tolerance, **({} if legacy else {'size_cap': True, 'areas': areas})}


def tolerance_values(knowledge):
    """The tolerance numbers the prompt shows (part of the cache key), or None for knowledge without them. The strict
    mode is added only when it is on, so pairs without it keep the review-v5 key."""
    tolerance = (knowledge or {}).get('tolerances')
    if not tolerance:
        return None
    return {**{field: tolerance[field] for field in (*PREFERENCE_FIELDS, 'hot_floor_pct')}, **strict_preferences(tolerance)}


def strict_mode(knowledge):
    """The strict mode of the pair's chosen sales from its knowledge ({} when off, for older runs and other sales)."""
    return strict_preferences((knowledge or {}).get('tolerances') or {})


_TOLERANCE_SOURCE = {'company': 'company setting', 'buyer_sales': "preference of the buyer's sales",
                     'listing_sales': "preference of the listing's sales"}


def tolerance_text(tolerance, size_cap=False):
    """'Tolerances (company setting): price up to 15 % above the budget ceiling (Hot from 80 % of the budget); …'"""
    pct = lambda value: f'{float(value):g} %'
    # review-v6 (``size_cap`` in the knowledge): the "above" tolerance also caps a size the buyer gave without a maximum.
    beyond = ', or above the stated size when there is no maximum' if size_cap else ''
    return (f"Tolerances ({_TOLERANCE_SOURCE.get(tolerance.get('source'), 'company setting')}): "
            f"price up to {pct(tolerance['price_up_pct'])} above the budget ceiling (Hot from {pct(tolerance['hot_floor_pct'])} of the budget); "
            f"land area down to {pct(tolerance['land_down_pct'])} below a stated minimum and up to {pct(tolerance['land_up_pct'])} above a stated maximum{beyond}; "
            f"building area down to {pct(tolerance['building_down_pct'])} below a stated minimum and up to {pct(tolerance['building_up_pct'])} above a stated maximum{beyond}")


def knowledge_text(knowledge):
    """The COMPANY KNOWLEDGE block of the prompt; empty without knowledge (older runs)."""
    if not knowledge:
        return ''
    lines = ['COMPANY KNOWLEDGE (reliable company data: the location table, its distances and the glossary):',
             'Buyer places: ' + (', '.join(knowledge['buyer_places']) or 'not in the location table'),
             'Listing places: ' + (', '.join(knowledge['listing_places']) or 'not in the location table'),
             'Location: ' + (knowledge['relation'] or 'not established by the location table; judge it from the texts'),
             'Buyer insists on the location: ' + ('yes' + (f" ({', '.join(knowledge['strict_places'])})" if knowledge['strict_places'] else '')
                                                  if knowledge['buyer_strict'] else 'no')]
    if knowledge.get('tolerances'):
        lines.append(tolerance_text(knowledge['tolerances'], knowledge.get('size_cap', False)))
        strict = strict_mode(knowledge)
        source = _TOLERANCE_SOURCE.get(knowledge['tolerances'].get('source'), 'company setting')
        if strict.get('strict_location'):
            lines.append(f'Strict location: yes ({source}): only the city/regency the buyer named; inside it, only the named area or a nearby cluster within the company radius')
        if strict.get('strict_size'):
            lines.append(f'Strict size: yes ({source}): a single number is a target; the tolerance applies below and above it')
    if knowledge['exclusions']:
        lines.append('Buyer excludes: ' + ', '.join(map(str, knowledge['exclusions'])))
    areas = knowledge.get('areas') or {}
    if areas.get('buyer') or areas.get('listing'):
        lines.append('Area tree (company places and the built-in Surabaya areas; "a → b" means a lies inside b):')
        for side in ('buyer', 'listing'):
            for item in areas.get(side) or []:
                chain = ' → '.join(f'kecamatan {p}' if p in SURABAYA_KECAMATAN else p for p in item['chain'])
                lines.append(f"- {side}: {item['place']} → {chain}")
        if areas.get('district'):
            lines.append(f"- buyer and listing: {areas['district']}")
    if knowledge['glossary']:
        lines.append('Local terms in these texts:')
        lines += [f"- \"{item['term']}\" = {item['meaning']}" for item in knowledge['glossary']]
    return '\n'.join(lines)
