"""Personal preferences shared between the web UI and authenticated MCP tools."""
from contextlib import contextmanager
from time import time_ns
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from auth import current_user
from db import connect
from export_all import SelectedPair
from tenant import workspace_id

router = APIRouter(prefix='/preferences')

BASKET_LIMIT = 200
IGNORED_LIMIT = 500
ExportFormat = Literal['grouped', 'single']
DisplayText = Annotated[str, StringConstraints(max_length=1000)]
Phone = Annotated[str, StringConstraints(max_length=64)]
Place = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250)]
Rate = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class BasketItem(SelectedPair):
    model_config = ConfigDict(extra='forbid')

    source_public_id: DisplayText | None = None
    source_author: DisplayText | None = None
    source_contact_name: DisplayText | None = None
    source_phone: Phone | None = None
    source_phones: list[Phone] = Field(default_factory=list, max_length=200)
    target_public_id: DisplayText | None = None
    target_name: DisplayText | None = None
    status: Literal['hot', 'warm', 'custom', 'unmatched']
    added_at: int = Field(default_factory=lambda: time_ns() // 1_000_000, ge=0)


class MatchPreferencesFields(BaseModel):
    export_format: ExportFormat | None = None
    custom_status_hint_seen: bool | None = None


class MatchPreferencesUpdate(MatchPreferencesFields):
    model_config = ConfigDict(extra='forbid')

    if_unset: bool = False


class MatchPreferences(MatchPreferencesFields):
    basket: list[BasketItem] | None = None


class BasketAdd(BaseModel):
    model_config = ConfigDict(extra='forbid')

    items: list[BasketItem] = Field(min_length=1, max_length=BASKET_LIMIT)
    if_unset: bool = False


class BasketRemove(BaseModel):
    model_config = ConfigDict(extra='forbid')

    keys: list[Annotated[str, StringConstraints(min_length=1, max_length=82)]] = Field(min_length=1, max_length=BASKET_LIMIT)


class Basket(BaseModel):
    basket: list[BasketItem]


class BasketAdded(Basket):
    added: int
    skipped: int


class RateFields(BaseModel):
    usd_idr_rate: Rate | None


class RateUpdate(RateFields):
    model_config = ConfigDict(extra='forbid')

    if_unset: bool = False


class RateState(RateFields):
    configured: bool


class IgnoredPlacesUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ignore: list[Place] = Field(default_factory=list, max_length=IGNORED_LIMIT)
    restore: list[Place] = Field(default_factory=list, max_length=IGNORED_LIMIT)


class IgnoredPlaces(BaseModel):
    ignored: list[Place] | None = None


def _scope(request, home=False):
    user = current_user(request)
    return user['id'], user['workspace_id'] if home else workspace_id()


def _load(scope):
    with connect() as conn:
        row = conn.execute('''SELECT preferences FROM xm.user_workspace_preferences
                              WHERE user_id=%s AND company_id=%s''', scope).fetchone()
    return row['preferences'] if row else {}


@contextmanager
def _edit(scope):
    with connect() as conn:
        conn.execute('''INSERT INTO xm.user_workspace_preferences(user_id, company_id) VALUES (%s,%s)
                        ON CONFLICT DO NOTHING''', scope)
        row = conn.execute('''SELECT preferences FROM xm.user_workspace_preferences
                              WHERE user_id=%s AND company_id=%s FOR UPDATE''', scope).fetchone()
        preferences = row['preferences']
        yield preferences
        conn.execute('''UPDATE xm.user_workspace_preferences SET preferences=%s
                        WHERE user_id=%s AND company_id=%s''', (Jsonb(preferences), *scope))


def _match_state(preferences):
    return MatchPreferences(basket=preferences.get('basket'), export_format=preferences.get('export_format'),
                            custom_status_hint_seen=preferences.get('custom_status_hint_seen'))


def _basket_key(item):
    return f"{item['direction']}:{item['source_id']}:{item['target_id'] or ''}"


@router.get('/match', response_model=MatchPreferences)
def get_match_preferences(request: Request):
    """Read the personal Match selection and display preferences in the active company."""
    return _match_state(_load(_scope(request)))


@router.patch('/match', response_model=MatchPreferences)
def update_match_preferences(payload: MatchPreferencesUpdate, request: Request):
    """Set the preferred PDF format or mark the Custom match hint as seen."""
    changes = payload.model_dump(exclude={'if_unset'}, exclude_unset=True)
    with _edit(_scope(request)) as preferences:
        for key, value in changes.items():
            if not payload.if_unset or key not in preferences:
                preferences[key] = value
    return _match_state(preferences)


@router.post('/match/basket/add', response_model=BasketAdded)
def add_basket_items(payload: BasketAdd, request: Request):
    """Add pairs to the Match selection in order, skipping existing or excess entries."""
    with _edit(_scope(request)) as preferences:
        basket = preferences.get('basket') or []
        if payload.if_unset and 'basket' in preferences:
            return {'basket': basket, 'added': 0, 'skipped': 0}
        known = {_basket_key(item) for item in basket}
        additions = {}
        for pair in payload.items:
            item = pair.model_dump(mode='json')
            key = _basket_key(item)
            if key not in known:
                additions.setdefault(key, item)
        accepted = list(additions.values())[:BASKET_LIMIT - len(basket)]
        basket = basket + accepted
        preferences['basket'] = basket
    return {'basket': basket, 'added': len(accepted), 'skipped': len(additions) - len(accepted)}


@router.post('/match/basket/remove', response_model=Basket)
def remove_basket_items(payload: BasketRemove, request: Request):
    """Remove Match selections by direction:source_id:target_id, with an empty target for unmatched rows."""
    keys = set(payload.keys)
    with _edit(_scope(request)) as preferences:
        basket = [item for item in preferences.get('basket') or [] if _basket_key(item) not in keys]
        preferences['basket'] = basket
    return {'basket': basket}


@router.delete('/match/basket', response_model=Basket)
def clear_basket(request: Request):
    """Clear the personal Match selection in the active company."""
    with _edit(_scope(request)) as preferences:
        preferences['basket'] = []
    return {'basket': []}


@router.get('/ai-review', response_model=RateState)
def get_ai_review_preferences(request: Request):
    """Read the actor's AI Review display rate across their workspaces."""
    preferences = _load(_scope(request, home=True))
    return {'usd_idr_rate': preferences.get('usd_idr_rate'), 'configured': 'usd_idr_rate' in preferences}


@router.patch('/ai-review', response_model=RateState)
def update_ai_review_preferences(payload: RateUpdate, request: Request):
    """Set the actor's USD-to-IDR display rate or use null to restore the default."""
    with _edit(_scope(request, home=True)) as preferences:
        if not payload.if_unset or 'usd_idr_rate' not in preferences:
            preferences['usd_idr_rate'] = payload.usd_idr_rate
    return {'usd_idr_rate': preferences['usd_idr_rate'], 'configured': True}


@router.get('/locations', response_model=IgnoredPlaces)
def get_ignored_places(request: Request):
    """Read the actor's ignored location suggestions in the active company."""
    return {'ignored': _load(_scope(request)).get('ignored')}


@router.patch('/locations', response_model=IgnoredPlaces)
def update_ignored_places(payload: IgnoredPlacesUpdate, request: Request):
    """Hide suggested location phrases or restore them to the suggestion list."""
    with _edit(_scope(request)) as preferences:
        restored = set(payload.restore)
        ignored = list(dict.fromkeys((preferences.get('ignored') or []) + payload.ignore))
        ignored = [place for place in ignored if place not in restored][-IGNORED_LIMIT:]
        preferences['ignored'] = ignored
    return {'ignored': ignored}
