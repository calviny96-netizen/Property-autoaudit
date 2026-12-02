'use client';

import { useSyncExternalStore } from 'react';

/**
 * Counts API requests the person is waiting for, so the top progress bar can show that the app is working.
 *
 * Only requests that follow an interaction count: one started within INTERACTION_WINDOW_MS of a click, key
 * press or page change, or while such a request is still running (pages often load in a short chain).
 * Background polls fire from timers, so they never make the bar flicker on their own.
 */
const INTERACTION_WINDOW_MS = 1500;

let lastInteraction = 0;
let active = 0;
let listening = false;
const listeners = new Set<() => void>();

function emit() {
  for (const listener of listeners) listener();
}

function listen() {
  if (listening || typeof window === 'undefined') return;
  listening = true;
  const mark = () => { lastInteraction = performance.now(); };
  window.addEventListener('pointerdown', mark, { capture: true, passive: true });
  window.addEventListener('keydown', mark, { capture: true, passive: true });
  window.addEventListener('hashchange', mark);
  window.addEventListener('popstate', mark);
}

/** Call when a request starts; returns the function to call when it settles (safe to call more than once). */
export function trackRequest(): () => void {
  if (typeof window === 'undefined') return () => {};
  listen();
  const userInitiated = active > 0 || performance.now() - lastInteraction < INTERACTION_WINDOW_MS;
  if (!userInitiated) return () => {};
  active += 1;
  if (active === 1) emit();
  let done = false;
  return () => {
    if (done) return;
    done = true;
    active -= 1;
    if (active === 0) emit();
  };
}

function subscribe(listener: () => void) {
  listen();
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** True while at least one request the person is waiting for is still running. */
export function useRequestsBusy() {
  return useSyncExternalStore(subscribe, () => active > 0, () => false);
}
