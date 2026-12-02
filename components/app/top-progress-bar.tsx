'use client';

import { useEffect, useState } from 'react';
import { useRequestsBusy } from '@/lib/request-activity';

/** Waits this long before showing, so quick responses never flash the bar. */
const SHOW_DELAY_MS = 150;

type Phase = 'idle' | 'start' | 'running' | 'done';

/**
 * A thin bar along the top edge while data the person asked for is loading (menu changes, filters, saves).
 * It creeps towards 90 % while requests run and completes when the last one settles. Decorative: pages keep
 * their own aria-busy states for assistive technology.
 */
export function TopProgressBar() {
  const busy = useRequestsBusy();
  const [phase, setPhase] = useState<Phase>('idle');

  useEffect(() => {
    if (busy) {
      // Render at 0 first, then switch to the creeping width on the next frame so the transition runs.
      let frame = 0;
      const timer = window.setTimeout(() => {
        setPhase('start');
        frame = window.requestAnimationFrame(() => { frame = window.requestAnimationFrame(() => setPhase('running')); });
      }, SHOW_DELAY_MS);
      return () => { window.clearTimeout(timer); window.cancelAnimationFrame(frame); };
    }
    // Finish only if the bar was visible; a request shorter than the delay leaves it idle.
    const finish = window.setTimeout(() => setPhase((current) => (current === 'idle' ? 'idle' : 'done')), 0);
    const hide = window.setTimeout(() => setPhase('idle'), 450);
    return () => { window.clearTimeout(finish); window.clearTimeout(hide); };
  }, [busy]);

  if (phase === 'idle') return null;
  const width = phase === 'start' ? '0%' : phase === 'running' ? '90%' : '100%';
  const transition = phase === 'running'
    ? 'width 10s cubic-bezier(0.08, 0.7, 0.2, 1)'
    : phase === 'done' ? 'width 200ms ease-out, opacity 250ms ease-in 200ms' : 'none';
  return (
    <div aria-hidden="true" className="pointer-events-none fixed inset-x-0 top-0 z-[100] h-[3px]">
      <div
        className="h-full rounded-r-full bg-accent shadow-[0_0_8px_color-mix(in_oklab,var(--accent)_55%,transparent)] motion-reduce:transition-none"
        style={{ width, transition, opacity: phase === 'done' ? 0 : 1 }}
      />
    </div>
  );
}
