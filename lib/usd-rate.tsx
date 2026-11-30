'use client';

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { DEFAULT_USD_IDR_RATE, priceText, usd } from '@/lib/jev';
import { usePreferenceQueue } from '@/lib/preference-queue';
import { useCompany, useSession } from '@/lib/session';
import type { AiPricing } from '@/lib/types';
import { useApi } from '@/lib/workspace-context';

const PATH = '/preferences/ai-review';
const LEGACY_KEY = 'xm.ai.usd-idr-rate';
type RateResponse = { usd_idr_rate: number | null; configured: boolean };
type RateContext = { rate: number; ready: boolean; save: (value: number | null) => Promise<number> };
const UsdRateContext = createContext<RateContext | null>(null);

function legacyRate() {
  try {
    const value = Number(window.localStorage.getItem(LEGACY_KEY));
    return Number.isFinite(value) && value > 0 ? value : null;
  } catch { return null; }
}

export function UsdRateProvider({ children }: { children: ReactNode }) {
  const api = useApi();
  const { user } = useSession();
  const { company } = useCompany();
  const enqueue = usePreferenceQueue();
  const admin = user.role === 'admin';
  const enabled = admin || !!company?.permissions.jev_review;
  const [value, setValue] = useState<RateResponse>();

  useEffect(() => {
    if (!enabled) return;
    let active = true;
    const refresh = () => {
      void enqueue(async () => {
        let next = await api.get<RateResponse>(PATH);
        if (!active) return;
        if (admin && !next.configured) {
          const rate = legacyRate();
          if (rate !== null) {
            try { next = await api.patch<RateResponse>(PATH, { usd_idr_rate: rate, if_unset: true }); } catch { /* retry migration on the next refresh */ }
          }
        }
        if (admin && next.configured) {
          try { window.localStorage.removeItem(LEGACY_KEY); } catch { /* storage blocked */ }
        }
        if (active) setValue(next);
      }).catch(() => {});
    };
    refresh();
    window.addEventListener('focus', refresh);
    return () => { active = false; window.removeEventListener('focus', refresh); };
  }, [admin, api, enabled, enqueue]);

  const save = useCallback((value: number | null) => enqueue(async () => {
    const next = await api.patch<RateResponse>(PATH, { usd_idr_rate: value });
    setValue(next);
    return next.usd_idr_rate ?? DEFAULT_USD_IDR_RATE;
  }), [api, enqueue]);

  const rate = (enabled ? value?.usd_idr_rate : null) ?? DEFAULT_USD_IDR_RATE;
  const ready = enabled && value !== undefined;
  const settings = useMemo(() => ({ rate, ready, save }), [rate, ready, save]);
  return <UsdRateContext.Provider value={settings}>{children}</UsdRateContext.Provider>;
}

export function useUsdPricing() {
  const value = useContext(UsdRateContext);
  if (!value) throw new Error('useUsdPricing must be used inside <UsdRateProvider>');
  return {
    ...value,
    usd: (amount: number | null | undefined, technical = false) => usd(amount, technical, value.rate),
    priceText: (pricing: AiPricing | null | undefined) => priceText(pricing, value.rate),
  };
}
