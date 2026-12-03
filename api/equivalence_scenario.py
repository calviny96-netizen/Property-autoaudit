"""A two-batch upload scenario for equivalence tests of the matching engine (needs a ``harness.ServerTestCase``).

``build(case)`` makes a company in sales mode, imports a first batch, remembers the time (``Scenario.since``), imports a
second batch and adds, with SQL, a copy of a listing whose id sorts before the canonical's. Everything the second batch
adds is created after ``since``, so a replay of it (``matching_equivalence.replay(..., since=scenario.since)``) starts
from the first batch.

The second batch holds the cases an incremental run has to get right: a new buyer, new listings (sale and rent), a copy
that makes an unmonitored listing group monitored (its contact is on the watchlist), a copy that becomes the canonical
of its group (lowest id), a buyer without a category, and a message older than the analysis window. Dates are relative
to today, so the scenario keeps working as the rolling window moves."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from analysis_window import DEFAULT_MONTHS, rolling_start, today_wib
from db import connect
from reindex import point_id_for

WATCHED = '081234567890'                 # on the sales watchlist
EXTERNAL = {'sari': '081234567891', 'dewi': '081234567892', 'joko': '081234567893'}
LOWEST_ID = '00000000-0000-4000-8000-000000000001'  # sorts before any random (version 4) id

BATCH_ONE = {
    'buyer_monitored': f'Buyer request rumah Surabaya Barat LT 100 Budget 2 M\nContact: Rina {WATCHED}',
    'buyer_external': f'Buyer request rumah Surabaya Barat LT 120 Budget 2,5 M\nContact: Joko {EXTERNAL["joko"]}',
    'buyer_rent': f'Dicari sewa rumah Surabaya Barat budget 120 jt/tahun\nContact: Rina {WATCHED}',
    'listing_monitored': f'Dijual rumah Surabaya Barat LT 100 Harga 1,8 M\nContact: Budi {WATCHED}',
    'listing_external': f'Dijual rumah Surabaya Barat LT 110 Harga 1,9 M\nContact: Sari {EXTERNAL["sari"]}',
    'listing_external_2': f'Dijual rumah Surabaya Barat LT 115 Harga 2 M\nContact: Dewi {EXTERNAL["dewi"]}',
    'listing_rent': f'Disewakan rumah Surabaya Barat LT 100 Harga 100 juta/tahun\nContact: Budi {WATCHED}',
}
BATCH_TWO = {
    'buyer_new': f'Buyer request rumah Surabaya Barat LT 105 Budget 2,2 M\nContact: Rina {WATCHED}',
    'buyer_no_category': f'Buyer request properti Surabaya Barat LT 100 Budget 2 M\nContact: Rina {WATCHED}',
    'listing_new': f'Dijual rumah Surabaya Barat LT 102 Harga 1,85 M\nContact: Budi {WATCHED}',
    'listing_new_rent': f'Disewakan rumah Surabaya Barat LT 120 Harga 110 juta/tahun\nContact: Budi {WATCHED}',
    # The same listing as listing_external with a watched number added: the group becomes monitored.
    'listing_external_copy': BATCH_ONE['listing_external'] + f', {WATCHED}',
}
# Posted before the analysis window: stored as documents, but never matched or indexed.
OUTSIDE = {
    'listing_old': f'Dijual rumah Surabaya Barat LT 100 Harga 1,7 M\nContact: Budi {WATCHED}',
    'buyer_old': f'Buyer request rumah Surabaya Barat LT 100 Budget 1,9 M\nContact: Rina {WATCHED}',
}


@dataclass
class Scenario:
    company_id: str
    owner: dict
    boss: object
    since: datetime = None
    ids: dict = field(default_factory=dict)       # label -> document id (str)
    texts: dict = field(default_factory=dict)     # label -> message text


def _stamp(days_ago: int) -> str:
    return (today_wib() - timedelta(days=days_ago)).isoformat() + 'T10:00:00'


def _old_stamp() -> str:
    return (rolling_start(DEFAULT_MONTHS) - timedelta(days=30)).isoformat() + 'T10:00:00'


def _import(case, scenario, texts, stamps):
    messages = [(text, '~ Agent', stamps[label]) for label, text in texts.items()]
    job = case.upload(scenario.owner, messages=messages, agent='Equivalence', matching_mode='sales')
    case.process(job)
    scenario.texts.update(texts)


def document_id(company_id, text):
    """Id of the active document whose message is exactly ``text`` (the lowest id if several)."""
    with connect() as conn:
        row = conn.execute(
            '''SELECT d.id FROM xm.documents d JOIN xm.raw_messages r ON r.id=d.raw_message_id
               WHERE d.company_id=%s AND r.raw_text=%s ORDER BY d.id LIMIT 1''', (company_id, text)).fetchone()
    return str(row['id']) if row else None


def add_lower_id_copy(company_id, source_id, new_id=LOWEST_ID):
    """Copy a document (with a message of its own, posted an hour later) under an id that sorts before the original's,
    so the copy becomes the canonical of the group. Same content_key, so same group. Returns ``new_id``."""
    with connect() as conn:
        document = conn.execute('SELECT * FROM xm.documents WHERE id=%s', (source_id,)).fetchone()
        raw = conn.execute('SELECT * FROM xm.raw_messages WHERE id=%s', (document['raw_message_id'],)).fetchone()
        position = conn.execute('SELECT max(message_position)+1000 AS p FROM xm.raw_messages WHERE import_id=%s',
                                (raw['import_id'],)).fetchone()['p']
        raw_id = conn.execute('SELECT gen_random_uuid() AS id').fetchone()['id']
        raw = {key: value for key, value in raw.items() if key != 'created_at'}
        raw.update(id=raw_id, message_position=position, message_hash='copy-' + str(raw_id),
                   sent_at=raw['sent_at'] + timedelta(hours=1) if raw['sent_at'] else None)
        conn.execute('INSERT INTO xm.raw_messages(' + ','.join(raw) + ') VALUES (' + ','.join(['%s'] * len(raw)) + ')',
                     tuple(_jsonable(value) for value in raw.values()))
        document.update(id=new_id, raw_message_id=raw_id, entity_id=None, qdrant_point_id=point_id_for(new_id))
        document = {key: value for key, value in document.items() if key not in ('created_at', 'updated_at')}
        conn.execute('INSERT INTO xm.documents(' + ','.join(document) + ') VALUES (' + ','.join(['%s'] * len(document)) + ')',
                     tuple(_jsonable(value) for value in document.values()))
        conn.commit()
    return new_id


def _jsonable(value):
    from psycopg.types.json import Jsonb
    return Jsonb(value) if isinstance(value, dict) else value


def build(case, *, second_batch=True) -> Scenario:
    """Company, watchlist, first batch, then (unless ``second_batch`` is False) the second batch.

    Imports run through ``case.process`` (the real pipeline, Qdrant returning nothing), like production minus Qdrant."""
    company, owner, boss = case.make_company('Equivalence')
    scenario = Scenario(company['company_id'], owner, boss)
    case.call(boss, '/stock/tracked', 'PUT', {'phones': [WATCHED]})
    _import(case, scenario, BATCH_ONE, {label: _stamp(30 - index) for index, label in enumerate(BATCH_ONE)})
    with connect() as conn:
        scenario.since = conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']
    if second_batch:
        batch = {**BATCH_TWO, **OUTSIDE}
        stamps = {label: _stamp(10 - index) for index, label in enumerate(BATCH_TWO)}
        stamps.update({label: _old_stamp() for label in OUTSIDE})
        _import(case, scenario, batch, stamps)
    scenario.ids.update({label: document_id(scenario.company_id, text) for label, text in scenario.texts.items()})
    if second_batch:
        add_lower_id_copy(scenario.company_id, scenario.ids['listing_monitored'])
        scenario.ids['lower_id_copy'] = LOWEST_ID
    return scenario
