"""Exchange scored match snapshots and external AI Review results as JSON."""
from datetime import datetime
import hashlib
import json
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, HTTPException, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ai_review import (EXTERNAL_MODEL, EXTERNAL_MODEL_LABEL, batch_label, input_hash, parsed_hints, prompt_text, system_prompt,
                       sales_batches)
from auth import current_user
from company import company_row
from db import connect
from export_all import person_key
from matching_scope import match_pair_scope
from review_context import Knowledge, knowledge_text, row_phones
from tenant import workspace_id
from workspace_cache import group_title, grouping

router = APIRouter(prefix='/ai/external-batches', tags=['External AI Review'])
MAX_PAIRS = 200
PAIR_NAMESPACE = uuid5(NAMESPACE_URL, 'property-autoaudit/ai-review/pair')
# external-v2: every candidate carries the company knowledge of its pair (the structured ``knowledge`` dict and the
# rendered COMPANY KNOWLEDGE ``knowledge_text`` that text-model runs send: tolerances, places, distances, radius,
# glossary, sales strict mode), and the pairs of each sales number with an AI Review preference get their own batch with
# that sales number's rules and custom prompt. Fields are additive; external-v1 batches stay readable and importable.
PROMPT_VERSION = 'external-v2'
LEGACY_PROMPT_VERSION = 'external-v1'


class ExternalBatchRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    limit: int = Field(default=MAX_PAIRS, ge=1, le=MAX_PAIRS)


class ExternalCandidate(BaseModel):
    pair_id: UUID
    buyer_entity_id: UUID
    listing_entity_id: UUID
    buyer_public_id: str
    listing_public_id: str
    buyer_text: str
    listing_text: str
    engine_score: float
    engine_status: Literal['hot', 'warm', 'custom']
    engine_explanation: list[str]
    knowledge: dict | None = Field(default=None, description='Company knowledge of the pair (external-v2), as text-model runs use it.')
    knowledge_text: str | None = Field(default=None, description='The rendered COMPANY KNOWLEDGE block of the pair (external-v2).')


class ExternalSales(BaseModel):
    phone: str
    label: str | None = None
    tolerances: dict[str, float]
    strict_location: bool
    strict_size: bool
    custom_prompt: str | None = None
    rules: str = Field(description='Text to add after the standard prompt for every pair of this batch.')


class ExternalBatchRef(BaseModel):
    batch_id: UUID
    label: str
    sales_phone: str | None = None
    pairs: int


class ExternalBatch(BaseModel):
    batch_id: UUID
    created_at: datetime
    candidates: list[ExternalCandidate]
    prompt_version: str = LEGACY_PROMPT_VERSION
    system_prompt: str | None = Field(default=None, description='The standard AI Review prompt (external-v2).')
    label: str | None = Field(default=None, description='"Company setting" or "Sales <name>" when the request was split.')
    sales: ExternalSales | None = Field(default=None, description='The sales number of this batch and its rules; null = company setting.')
    batches: list[ExternalBatchRef] | None = Field(default=None, description='Every batch of the same request when it was split per sales.')


class ExternalDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')

    pair_id: UUID
    decision: Literal['recommend', 'reject', 'unsure']
    confidence: float = Field(ge=0, le=1, strict=True, allow_inf_nan=False)
    reasons: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]] = Field(
        max_length=20, description='Ordered reasons or an empty list.'
    )


class ExternalResults(BaseModel):
    model_config = ConfigDict(extra='forbid')

    results: list[ExternalDecision] = Field(min_length=1, max_length=MAX_PAIRS)


class ExternalImport(BaseModel):
    batch_id: UUID
    run_id: UUID
    saved: int
    already_imported: bool


def _candidate_rows(conn, limit):
    scope_sql, params = match_pair_scope(conn)
    # A repost can create more than one document edge for the same entities.
    # Keep its highest-scored edge and break ties on stable document IDs.
    return conn.execute("""
        WITH best AS (
          SELECT DISTINCT ON (be.entity_id,le.entity_id)
            m.score, m.status, m.explanation,
            br.id AS buyer_document_id, pl.id AS listing_document_id,
            be.entity_id AS buyer_entity_id, le.entity_id AS listing_entity_id,
            be.public_id AS buyer_public_id, le.public_id AS listing_public_id
          FROM xm.matches m
          JOIN xm.documents br ON br.id=m.buyer_request_id AND br.company_id=m.company_id AND br.active
          JOIN xm.documents pl ON pl.id=m.property_listing_id AND pl.company_id=m.company_id AND pl.active
          JOIN xm.entities be ON be.entity_id=br.entity_id AND be.company_id=m.company_id AND be.status='ready'
          JOIN xm.entities le ON le.entity_id=pl.entity_id AND le.company_id=m.company_id AND le.status='ready'
          WHERE m.company_id=current_setting('xm.workspace_id')
    """ + scope_sql + """
          ORDER BY be.entity_id,le.entity_id,m.score DESC,br.id,pl.id
        ), selected AS (
          SELECT * FROM best ORDER BY score DESC,buyer_entity_id,listing_entity_id LIMIT %s
        )
        SELECT s.*, br.normalized_text AS buyer_normalized_text, br.segment_text AS buyer_segment_text,
          br.segment_count AS buyer_segment_count, rb.raw_text AS buyer_raw_text,
          pl.normalized_text AS listing_normalized_text, pl.segment_text AS listing_segment_text,
          pl.segment_count AS listing_segment_count, rl.raw_text AS listing_raw_text,
          rl.author, pl.contact_phone, pl.contact_name
        FROM selected s
        JOIN xm.documents br ON br.id=s.buyer_document_id
        JOIN xm.documents pl ON pl.id=s.listing_document_id
        JOIN xm.raw_messages rb ON rb.id=br.raw_message_id AND rb.company_id=br.company_id
        JOIN xm.raw_messages rl ON rl.id=pl.raw_message_id AND rl.company_id=pl.company_id
        ORDER BY s.score DESC,s.buyer_entity_id,s.listing_entity_id
    """, (*params, limit)).fetchall()


def _sales_labels(conn, rows):
    _, _, group_join = grouping('sales')
    return {row['id']: row for row in conn.execute(f"""
        SELECT d.id,sale.phone,sale.label FROM xm.documents d
        JOIN xm.raw_messages r ON r.id=d.raw_message_id AND r.company_id=d.company_id {group_join}
        WHERE d.company_id=current_setting('xm.workspace_id') AND d.id=ANY(%s::uuid[])
    """, ([row['listing_document_id'] for row in rows],)).fetchall()}


def _documents(conn, rows):
    ids = list({row[f'{side}_document_id'] for row in rows for side in ('buyer', 'listing')})
    return {row['id']: row for row in conn.execute(
        "SELECT * FROM xm.documents WHERE company_id=current_setting('xm.workspace_id') AND id=ANY(%s::uuid[])", (ids,)).fetchall()}


def _snapshot(conn, rows, group_by):
    company = workspace_id()
    sales = _sales_labels(conn, rows) if group_by == 'sales' else {}
    knowledge, documents = Knowledge(conn), _documents(conn, rows)
    snapshots = []
    for row in rows:
        buyer, listing = str(row['buyer_entity_id']), str(row['listing_entity_id'])
        identity = json.dumps([company, buyer, listing], separators=(',', ':'))
        source = {**row, 'id': row['listing_document_id']}
        key = person_key(group_by, source, sales)
        label = sales.get(source['id'], {}).get('label') if group_by == 'sales' else row['contact_name']
        texts = {
            f'{side}_text': prompt_text({field: row[f'{side}_{field}'] for field in
                                        ('raw_text', 'normalized_text', 'segment_count', 'segment_text')})
            for side in ('buyer', 'listing')
        }
        buyer_doc, listing_doc = documents.get(row['buyer_document_id'], {}), documents.get(row['listing_document_id'], {})
        facts = knowledge.for_pair(texts['buyer_text'], texts['listing_text'], list(row['explanation'] or []),
                                   parsed_hints(buyer_doc), row_phones(buyer_doc), row_phones(listing_doc))
        snapshots.append({
            'pair_id': str(uuid5(PAIR_NAMESPACE, identity)),
            'buyer_entity_id': buyer,
            'listing_entity_id': listing,
            'buyer_public_id': row['buyer_public_id'],
            'listing_public_id': row['listing_public_id'],
            'buyer_document_id': str(row['buyer_document_id']),
            'listing_document_id': str(row['listing_document_id']),
            'group_key': key,
            'group_title': group_title(group_by, key, label),
            'engine_score': float(row['score']),
            'engine_status': row['status'],
            'engine_explanation': row['explanation'],
            **texts,
            'knowledge': json.loads(json.dumps(facts, default=str)),
            'knowledge_text': knowledge_text(facts),
        })
    return snapshots


def _batch_row(conn, batch_id, *, lock=False):
    query = """SELECT id,created_at,group_by,candidates,imported_hash,prompt_version,batch_group,sales FROM xm.ai_external_batches
              WHERE id=%s AND company_id=current_setting('xm.workspace_id')"""
    row = conn.execute(query + (' FOR UPDATE' if lock else ''), (batch_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'External review batch not found.')
    return row


def _batch_response(conn, row):
    if not row.get('prompt_version'):  # external-v1: the original snapshot only
        return ExternalBatch(batch_id=row['id'], created_at=row['created_at'], candidates=row['candidates'])
    batches = None
    if row.get('batch_group'):
        batches = [ExternalBatchRef(batch_id=ref['id'], label=batch_label(ref['sales']), pairs=ref['pairs'],
                                    sales_phone=(ref['sales'] or {}).get('phone'))
                   for ref in conn.execute("""SELECT id,sales,jsonb_array_length(candidates) AS pairs FROM xm.ai_external_batches
                     WHERE company_id=current_setting('xm.workspace_id') AND batch_group=%s ORDER BY created_at,sales IS NOT NULL,id""",
                     (row['batch_group'],)).fetchall()]
    return ExternalBatch(batch_id=row['id'], created_at=row['created_at'], candidates=row['candidates'],
                         prompt_version=row['prompt_version'], system_prompt=system_prompt(),
                         label=batch_label(row['sales']) if row.get('batch_group') else None, sales=row['sales'], batches=batches)


@router.post('', status_code=201, response_model=ExternalBatch)
def create_external_batch(payload: ExternalBatchRequest):
    """Save a JSON snapshot of up to 200 distinct ready buyer–listing pairs ranked by engine score.

    Pair IDs are stable for the same company and entities across exports. The response
    contains the pair texts, public IDs, engine statuses, scores and explanations, and (external-v2)
    each pair's company knowledge. When pairs belong to a sales number with an AI Review preference,
    those pairs are saved as a separate batch per sales number with its rules and custom prompt; the
    response is the first batch and ``batches`` lists them all (read the others by their ID).
    """
    with connect() as conn:
        rows = _candidate_rows(conn, payload.limit)
        if not rows:
            raise HTTPException(400, 'No ready matches to export.')
        group_by = company_row(conn)['listing_group_by'] or 'sender'
        candidates = _snapshot(conn, rows, group_by)
        batches = sales_batches(conn, [{'hints': {'knowledge': candidate['knowledge']}, 'candidate': candidate}
                                       for candidate in candidates])
        for candidate in candidates:  # the batch's ``sales`` names the number; the pair texts and knowledge never do
            tolerances = candidate['knowledge'].get('tolerances') or {}
            tolerances.pop('phone', None)
            tolerances.pop('review_instructions', None)  # up to 4000 characters, already in the batch's sales.custom_prompt and rules
        group = uuid4() if len(batches) > 1 or batches[0][0] else None
        first = None
        for index, (sales, part) in enumerate(batches):
            row = conn.execute("""
                INSERT INTO xm.ai_external_batches(id,company_id,group_by,candidates,prompt_version,batch_group,sales,created_at)
                VALUES(%s,current_setting('xm.workspace_id'),%s,%s,%s,%s,%s,clock_timestamp())
                RETURNING id,created_at,candidates,prompt_version,batch_group,sales
            """, (group if index == 0 and group else uuid4(), group_by, Jsonb([item['candidate'] for item in part]),
                  PROMPT_VERSION, group, Jsonb(sales) if sales else None)).fetchone()
            first = first or row
        return _batch_response(conn, first)


@router.get('/{batch_id}', response_model=ExternalBatch)
def get_external_batch(batch_id: UUID):
    """Read the original JSON snapshot for an external review batch in the active company."""
    with connect() as conn:
        return _batch_response(conn, _batch_row(conn, batch_id))


@router.get('/{batch_id}/download', response_class=Response,
            responses={200: {'model': ExternalBatch, 'headers': {'Content-Disposition': {'schema': {'type': 'string'}}},
                             'content': {'application/json': {'schema': {'$ref': '#/components/schemas/ExternalBatch'}}}}})
def download_external_batch(batch_id: UUID):
    """Download the same original candidate snapshot as a JSON attachment."""
    batch = get_external_batch(batch_id)
    return Response(batch.model_dump_json(), media_type='application/json', headers={
        'Content-Disposition': f'attachment; filename="external-review-{batch_id}.json"',
    })


def _result_digest(results):
    records = sorted((result.model_dump(mode='json') for result in results), key=lambda item: item['pair_id'])
    for record in records:
        # JSON numbers 0 and -0 describe the same confidence.
        if not record['confidence']:
            record['confidence'] = 0
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _save_external_run(conn, batch, results, user_id):
    batch_id, candidates = batch['id'], batch['candidates']
    payload = {
        'source': 'external',
        'model_label': EXTERNAL_MODEL_LABEL,
        'directions': 'property',
        'statuses': list(dict.fromkeys(pair['engine_status'] for pair in candidates)),
        'max_pairs': len(candidates),
        'credits_charged': 0,
    }
    if batch.get('batch_group'):
        payload.update({'batch_group': str(batch['batch_group']), 'batch_label': batch_label(batch['sales']), 'sales_batch': batch['sales']})
    version = batch.get('prompt_version') or LEGACY_PROMPT_VERSION
    conn.execute("""
        INSERT INTO xm.ai_review_runs(id,company_id,created_by,model,prompt_version,group_by,payload,status,started_at,finished_at)
        VALUES(%s,current_setting('xm.workspace_id'),%s,%s,%s,%s,%s,'completed',now(),now())
    """, (batch_id, user_id, EXTERNAL_MODEL, version, batch['group_by'], Jsonb(payload)))
    records = []
    for position, pair in enumerate(candidates):
        result = results[pair['pair_id']]
        records.append((
            batch_id, position, pair['listing_document_id'], pair['buyer_document_id'],
            pair['listing_entity_id'], pair['buyer_entity_id'], pair['buyer_entity_id'], pair['listing_entity_id'],
            pair['listing_public_id'], pair['buyer_public_id'], pair['group_key'], pair['group_title'],
            pair['engine_status'], pair['engine_score'], Jsonb(pair['engine_explanation']), pair['buyer_text'],
            pair['listing_text'], EXTERNAL_MODEL, version, input_hash(pair['buyer_text'], pair['listing_text']),
            result.decision, result.confidence, Jsonb(result.reasons),
            Jsonb({'knowledge': pair['knowledge']} if pair.get('knowledge') else {}),
        ))
    with conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO xm.ai_reviews(
              run_id,company_id,position,direction,source_document_id,target_document_id,
              source_entity_id,target_entity_id,buyer_entity_id,listing_entity_id,
              source_public_id,target_public_id,group_key,group_title,engine_status,engine_score,engine_explanation,
              buyer_text,listing_text,model,prompt_version,input_hash,status,decision,confidence,reasons,hints,reviewed_at
            ) VALUES(%s,current_setting('xm.workspace_id'),%s,'property',%s,%s,
              %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'done',%s,%s,%s,%s,now())
        """, records)


@router.post('/{batch_id}/results', response_model=ExternalImport)
def import_external_results(batch_id: UUID, payload: ExternalResults, request: Request):
    """Save one external decision, confidence and reasons for each candidate in the batch.

    The full batch is saved atomically as a completed AI Review run. Repeating identical
    results is safe. A conflicting second import returns 409. The matching scores are kept
    from the candidate snapshot and no provider API key or AI Review credits are used.
    """
    results = {str(result.pair_id): result for result in payload.results}
    with connect() as conn:
        batch = _batch_row(conn, batch_id, lock=True)
        expected = {candidate['pair_id'] for candidate in batch['candidates']}
        if len(results) != len(payload.results) or results.keys() != expected:
            raise HTTPException(400, 'Send exactly one result for every pair in the batch.')
        digest = _result_digest(payload.results)
        previous = batch['imported_hash']
        if previous is not None and previous != digest:
            raise HTTPException(409, 'Different results have already been imported for this batch.')
        if previous is None:
            _save_external_run(conn, batch, results, current_user(request)['id'])
            conn.execute("""UPDATE xm.ai_external_batches SET imported_hash=%s
                          WHERE id=%s AND company_id=current_setting('xm.workspace_id')""", (digest, batch_id))
    return ExternalImport(batch_id=batch_id, run_id=batch_id, saved=len(results), already_imported=previous is not None)
