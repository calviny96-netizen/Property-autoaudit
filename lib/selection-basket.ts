'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from '@heroui/react';
import { errorMessage } from '@/lib/api';
import { cleanName, displaySender, formatPhone, matchStatusOf } from '@/lib/format';
import { usePreferenceQueue } from '@/lib/preference-queue';
import type { Direction, GroupBy, MatchStatus, Row } from '@/lib/types';
import { useApi } from '@/lib/workspace-context';

/** The most pairs one PDF export takes (api/export_all.py Selection). */
export const BASKET_MAX = 200;
/** Raw group key of messages without a WhatsApp author (see api/workspace_cache.py). */
const NO_SENDER = 'Tanpa nama pengirim';
const VERSION = 1;

/**
 * One ticked pair. Besides the IDs the API needs, it keeps what the tray shows and what decides the person it
 * belongs to (the source's sender and sales contact), so the tray never has to load anything.
 */
export type BasketItem = {
  direction: Direction;
  source_id: string;
  target_id: string | null;
  source_public_id?: string | null;
  source_author?: string | null;
  source_contact_name?: string | null;
  source_phone?: string | null;
  source_phones?: string[];
  target_public_id?: string | null;
  target_name?: string | null;
  status: MatchStatus;
  added_at: number;
};

export const basketKey = (direction: Direction, sourceId: string, targetId?: string | null) => `${direction}:${sourceId}:${targetId ?? ''}`;
const keyOf = (item: BasketItem) => basketKey(item.direction, item.source_id, item.target_id);

export function basketItem(direction: Direction, source: Row, target: Row | null): BasketItem {
  const bubblePhones = (source.raw_text ?? '').normalize('NFKC').match(/(?<![0-9])(?:\+?62[ .-]?|0)8[0-9 .-]{6,15}[0-9](?![0-9])/g) ?? [];
  return {
    direction, source_id: source.id, target_id: target?.id ?? null, source_public_id: source.public_id,
    source_author: source.author, source_contact_name: source.contact_name, source_phone: source.contact_phone,
    source_phones: [...new Set([...(source.contact_phones ?? []), ...bubblePhones.map((phone) => phone.replace(/[^0-9]/g, '').replace(/^0/, '62'))])],
    target_public_id: target?.public_id, target_name: target ? cleanName(target.contact_name) || null : null,
    status: target ? matchStatusOf(target) : 'unmatched', added_at: Date.now(),
  };
}

/** The person a pair is grouped under in the export: the same key as the server's company grouping. */
export function personOf(item: BasketItem, groupBy: GroupBy, tracked: Set<string>) {
  if (groupBy === 'sales') {
    const phone = [item.source_phone ?? '', ...(item.source_phones ?? [])].find((number) => tracked.has(number)) ?? '';
    return { key: phone, title: phone ? formatPhone(phone) : 'Outside sales watchlist', phone };
  }
  if (groupBy === 'phone') {
    const phone = item.source_phone ?? '';
    const name = cleanName(item.source_contact_name);
    return { key: phone, title: phone ? `${name ? `${name} · ` : ''}${formatPhone(phone)}` : 'No phone number', phone };
  }
  const key = (item.source_author ?? '').trim() || NO_SENDER;
  return { key, title: key === NO_SENDER ? 'Unknown sender' : displaySender(key) || 'Unknown sender', phone: item.source_phone ?? '' };
}

function read(storageKey: string): BasketItem[] {
  try {
    const saved = JSON.parse(window.localStorage.getItem(storageKey) ?? 'null') as { v?: number; items?: BasketItem[] } | null;
    if (saved?.v !== VERSION || !Array.isArray(saved.items)) return [];
    return saved.items.filter((item) => item && (item.direction === 'buyer' || item.direction === 'property') && typeof item.source_id === 'string').slice(0, BASKET_MAX);
  } catch { return []; }
}

export type BasketOutput = 'grouped' | 'single';
type MatchPreferences = {
  basket: BasketItem[] | null;
  export_format: BasketOutput | null;
  custom_status_hint_seen: boolean | null;
};
type MatchPatch = Partial<Pick<MatchPreferences, 'export_format' | 'custom_status_hint_seen'>>;
type AddResult = { basket: BasketItem[]; added: number; skipped: number };
const PATH = '/preferences/match';
const LEGACY_OUTPUT = 'xm.match.basket-output';
const LEGACY_CUSTOM_HINT = 'xm.match.custom-added';
const EMPTY_BASKET: BasketItem[] = [];

function readLocal(key: string) {
  try { return window.localStorage.getItem(key); } catch { return null; }
}

function clearLocal(key: string) {
  try { window.localStorage.removeItem(key); } catch { /* storage blocked */ }
}

/** Selections and export format are shared with MCP for this account and company. */
export function useSelectionBasket(storageKey: string) {
  const api = useApi();
  const enqueue = usePreferenceQueue();
  const [prefs, setPrefs] = useState<MatchPreferences>();
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    const refresh = () => {
      void enqueue(async () => {
        let current = await api.get<MatchPreferences>(PATH);
        if (!active) return;
        const legacyItems = read(storageKey);
        if (current.basket === null && legacyItems.length) {
          try {
            const result = await api.post<AddResult>(PATH + '/basket/add', { items: legacyItems, if_unset: true });
            current = { ...current, basket: result.basket };
            clearLocal(storageKey);
          } catch { /* Keep local data available for retry if migration fails. */ }
        } else if (current.basket !== null) clearLocal(storageKey);

        const fields: MatchPatch = {};
        const output = readLocal(LEGACY_OUTPUT);
        if (current.export_format === null && (output === 'grouped' || output === 'single')) fields.export_format = output;
        if (current.custom_status_hint_seen === null && readLocal(LEGACY_CUSTOM_HINT) === '1') fields.custom_status_hint_seen = true;
        if (Object.keys(fields).length) {
          try { current = await api.patch<MatchPreferences>(PATH, { ...fields, if_unset: true }); } catch { /* Retry on the next mount. */ }
        }
        if (current.export_format !== null) clearLocal(LEGACY_OUTPUT);
        if (current.custom_status_hint_seen !== null) clearLocal(LEGACY_CUSTOM_HINT);
        if (active) setPrefs(current);
      }).catch(() => {}).finally(() => { if (active) setLoaded(true); });
    };
    refresh();
    window.addEventListener('focus', refresh);
    return () => { active = false; window.removeEventListener('focus', refresh); };
  }, [api, enqueue, storageKey]);

  const patch = useCallback((fields: MatchPatch) => enqueue(async () => {
    setPrefs(await api.patch<MatchPreferences>(PATH, fields));
  }), [api, enqueue]);

  const mutate = useCallback(async <T extends { basket: BasketItem[] }>(task: () => Promise<T>) => {
    setSaving(true);
    try {
      return await enqueue(async () => {
        const result = await task();
        setPrefs((current) => current && { ...current, basket: result.basket });
        return result;
      });
    } catch (reason) {
      toast.danger(errorMessage(reason, 'The selection could not be saved.'));
      return undefined;
    } finally {
      setSaving(false);
    }
  }, [enqueue]);

  const add = useCallback((items: BasketItem[]) => mutate(() => api.post<AddResult>(PATH + '/basket/add', { items })), [api, mutate]);
  const remove = useCallback((keys: string[]) => mutate(() => api.post<{ basket: BasketItem[] }>(PATH + '/basket/remove', { keys })), [api, mutate]);
  const clear = useCallback(() => mutate(() => api.del<{ basket: BasketItem[] }>(PATH + '/basket')), [api, mutate]);
  const setOutput = useCallback(async (export_format: BasketOutput) => {
    setSaving(true);
    try { await patch({ export_format }); }
    catch (reason) { toast.danger(errorMessage(reason, 'The export format could not be saved.')); }
    finally { setSaving(false); }
  }, [patch]);
  const markCustomHintSeen = useCallback(() => patch({ custom_status_hint_seen: true }).catch(() => {}), [patch]);

  const items = prefs?.basket ?? EMPTY_BASKET;
  const keys = useMemo(() => new Set(items.map(keyOf)), [items]);
  const has = useCallback((key: string) => keys.has(key), [keys]);
  const ready = prefs !== undefined;
  const output = prefs?.export_format ?? 'grouped';
  const customHintSeen = prefs?.custom_status_hint_seen === true;
  return { items, has, add, remove, clear, keyOf, ready, loaded, saving, output, setOutput, customHintSeen, markCustomHintSeen };
}

export type SelectionBasket = ReturnType<typeof useSelectionBasket>;
