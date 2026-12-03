'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { Button, Chip, Modal, ProgressBar, toast } from '@heroui/react';
import { ArrowRight, Ban, FileArchive, FileText, RotateCcw, Undo2 } from 'lucide-react';
import {
  Collapsible, DetailList, EmptyState, ErrorNotice, IdChip, Notice, PageHeader, Panel, ReasonList, SkeletonList, StatusBadge,
} from '@/components/app/primitives';
import { DecisionBadge } from '@/components/ai-review/jev-badge';
import { errorMessage } from '@/lib/api';
import { countLabel, dateTime, number, prettyRange, todayWib } from '@/lib/format';
import { DECISION_LABELS, DECISION_STYLES, DECISION_SYMBOLS, RUN_STATUS_COLORS, RUN_STATUS_LABELS, highlightPieces, isActiveRun, percent, reviewTitle } from '@/lib/jev';
import { useUsdPricing } from '@/lib/usd-rate';
import type { Direction, JevDecision, JevResultGroup, JevResults, JevReview, JevRun, JevStart } from '@/lib/types';
import { useData } from '@/lib/use-data';
import { cn } from '@/lib/utils';
import { useSession } from '@/lib/session';
import { useApi } from '@/lib/workspace-context';

type Filter = 'all' | JevDecision | 'failed' | 'pending';
const FILTERS: { id: Filter; label: string }[] = [
  { id: 'all', label: 'All' }, { id: 'recommend', label: '✓ Recommended' }, { id: 'reject', label: '✗ Rejected' },
  { id: 'unsure', label: '? Unsure' }, { id: 'failed', label: 'Failed' }, { id: 'pending', label: 'Waiting' },
];
const DIRECTION_TITLES: Record<Direction, string> = { property: 'Listing → Buyer', buyer: 'Buyer → Listing' };
const ITEMS_STEP = 40;

function countFor(run: JevRun | JevStart, filter: Filter) {
  if (filter === 'all') return run.total;
  if (filter === 'pending') return run.pending;
  return run[filter];
}

/** One review: progress, cost, the AI's verdicts per sender / sales contact, overrides and the AI-approved export. A start
 * split into batches (company batches reviewed at the same time, one batch per sales with its own preference) is shown as
 * one review: overall progress, a breakdown per batch, and one download once every batch has finished. */
export function RunView({ runId, reviewId, onBack, onOpenRun }: { runId: string; reviewId?: number; onBack: () => void; onOpenRun?: (id: string) => void }) {
  const { usd } = useUsdPricing();
  const api = useApi();
  const { user } = useSession();
  const technical = user.role === 'admin';
  const [filter, setFilter] = useState<Filter>('all');
  const [tick, setTick] = useState(0);
  const [resultsTick, setResultsTick] = useState(0);
  const [part, setPart] = useState('');  // '' = every batch of the start
  const summary = useData((signal) => api.get<JevRun>(`/ai/review-runs/${runId}`, signal), [runId, tick]);
  const results = useData((signal) => api.get<JevResults>(`/ai/review-runs/${runId}/results?decision=${filter}${part ? `&part=${part}` : ''}`, signal), [runId, filter, part, resultsTick]);
  const run = summary.data ?? results.data?.run;
  const start = run?.start;
  const view = start ?? run;  // the whole start when the review was split into batches
  const batches = start ? run?.batches ?? [] : [];
  const active = isActiveRun(view?.status);
  const [cancelling, setCancelling] = useState(false);
  const [retryOpen, setRetryOpen] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [exporting, setExporting] = useState<'' | 'grouped' | 'single'>('');

  // Live progress every 3 s; the (heavier) result list every 9 s and once more when the run ends.
  useEffect(() => {
    if (!active) return;
    let beats = 0;
    const timer = window.setInterval(() => {
      beats += 1;
      setTick((value) => value + 1);
      if (beats % 3 === 0) setResultsTick((value) => value + 1);
    }, 3000);
    return () => window.clearInterval(timer);
  }, [active]);
  const wasActive = useRef(false);
  useEffect(() => {
    if (wasActive.current && !active) setResultsTick((value) => value + 1);
    wasActive.current = active;
  }, [active]);

  async function cancel() {
    setCancelling(true);
    try {
      summary.setData(await api.post<JevRun>(`/ai/review-runs/${runId}/cancel`));
      toast('Review cancelled', { description: 'Pairs the AI already answered stay in the results.' });
    } catch (reason) { toast.danger(errorMessage(reason, 'The review could not be cancelled.')); } finally { setCancelling(false); }
  }

  function download(blob: Blob, name: string) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url; link.download = name; link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }

  async function retry() {
    setRetrying(true);
    try {
      summary.setData(await api.post<JevRun>(`/ai/review-runs/${runId}/retry`));
      setRetryOpen(false);
      setResultsTick((value) => value + 1);
      toast.success('AI Review started again', { description: 'The pairs without an answer are being reviewed. You can leave this page.' });
    } catch (reason) { toast.danger(errorMessage(reason, 'The review could not be started again.')); } finally { setRetrying(false); }
  }

  async function exportApproved(output: 'grouped' | 'single') {
    setExporting(output);
    try {
      const filename = run?.model === 'external' ? 'External-Review-Approved' : 'AI-Approved';
      if (start) {  // one ZIP for the whole start: company batches merged, each sales batch in its own folder / PDF
        download(await api.file(`/ai/review-runs/${runId}/export-start?output=${output}`), `${filename}-All-Batches-${todayWib()}.zip`);
        toast.success(output === 'grouped' ? 'ZIP downloaded: one PDF per person, sales batches in their own folder' : 'ZIP downloaded: one PDF per part');
        return;
      }
      download(await api.file(`/ai/review-runs/${runId}/export?output=${output}`), `${filename}-${todayWib()}.${output === 'grouped' ? 'zip' : 'pdf'}`);
      toast.success(output === 'grouped' ? 'ZIP with one PDF per person downloaded' : 'PDF downloaded');
    } catch (reason) { toast.danger(errorMessage(reason, 'The export could not be created.')); } finally { setExporting(''); }
  }

  async function exportBatch(batch: JevRun) {
    setExporting('grouped');
    try {
      const label = (batch.payload.batch_label ?? 'Batch').replace(/[^A-Za-z0-9]+/g, '-');
      download(await api.file(`/ai/review-runs/${batch.id}/export?output=grouped`), `AI-Approved-${label}-${todayWib()}.zip`);
      toast.success(`${batch.payload.batch_label ?? 'Batch'}: ZIP downloaded`);
    } catch (reason) { toast.danger(errorMessage(reason, 'The export could not be created.')); } finally { setExporting(''); }
  }

  function updated(next: JevReview & { also_updated?: number[] }) {
    results.setData((current) => current ? {
      ...current, groups: current.groups.map((group) => ({ ...group, items: group.items.map((item) => (item.id === next.id ? next : item)) })),
    } : current);
    setTick((value) => value + 1);
    // The same pair in the other direction (under the other person) changed too.
    if (next.also_updated?.length) setResultsTick((value) => value + 1);
  }

  const fraction = view && view.total ? (view.done + view.failed) / view.total : 0;
  const downloadReady = !!view && !!view.recommend && (!start || start.finished);
  const external = run?.model === 'external';
  const payload = run?.payload ?? {};
  const statuses = (payload.statuses ?? []).map((status) => status[0].toUpperCase() + status.slice(1)).join(', ');
  const dates = (from?: string, to?: string) => (from || to ? prettyRange(from ?? '', to ?? '') : 'All dates');

  return (
    <div className="space-y-6">
      <PageHeader back={{ label: reviewId ? 'Matching history' : 'All AI Reviews', onPress: onBack }} title="AI Review"
        description={run ? `${reviewTitle(run, technical)} · started ${dateTime(run.created_at)}${run.created_by_name ? ` by ${run.created_by_name}` : ''}` : undefined}
        actions={run && (
          <>
            {active && <Button variant="danger-soft" isPending={cancelling} onPress={cancel}><Ban className="size-4" aria-hidden="true" />Cancel review</Button>}
            <Button isDisabled={!downloadReady || !!exporting} isPending={exporting === 'grouped'} onPress={() => void exportApproved('grouped')}>
              <FileArchive className="size-4" aria-hidden="true" />{external ? 'Export recommended pairs' : 'Export AI-approved'}
            </Button>
            <Button variant="secondary" isDisabled={!downloadReady || !!exporting} isPending={exporting === 'single'} onPress={() => void exportApproved('single')}>
              <FileText className="size-4" aria-hidden="true" />{start ? 'One PDF per part' : 'One PDF'}
            </Button>
          </>
        )} />

      <ErrorNotice message={summary.error && !run ? summary.error : ''} onRetry={summary.reload} title="The review could not be loaded" />
      {!run && !summary.error && <SkeletonList rows={2} />}

      {run && view && (
        <Panel title={<span className="flex flex-wrap items-center gap-2">Progress <Chip size="sm" variant="soft" color={RUN_STATUS_COLORS[view.status]}>{RUN_STATUS_LABELS[view.status]}</Chip></span>}
          actions={!external && !active && view.pending + view.failed > 0 ? (
            <Button size="sm" variant="secondary" onPress={() => setRetryOpen(true)}><RotateCcw className="size-4" aria-hidden="true" />Retry AI Review</Button>
          ) : undefined}>
          <div className="space-y-5">
            {view.status === 'failed' && view.error && <Notice status="danger" title="The review stopped">{view.error}</Notice>}
            {!start && run.batches && run.batches.length > 1 && (  // imported External AI Review batches: each import is its own review
              <Notice title={`Part ${run.batches.findIndex((batch) => batch.id === run.id) + 1} of ${run.batches.length} of one request`}>
                <p>Sales numbers with their own AI Review preference are reviewed separately, each with its own rules.</p>
                <div className="mt-2 flex flex-wrap gap-2">
                  {run.batches.map((batch) => (
                    <Button key={batch.id} size="sm" variant={batch.id === run.id ? 'secondary' : 'tertiary'} isDisabled={batch.id === run.id || !onOpenRun}
                      onPress={() => onOpenRun?.(batch.id)}>
                      {batch.payload.batch_label ?? 'Review'} · {countLabel(batch.total, 'pair')}
                    </Button>
                  ))}
                </div>
              </Notice>
            )}
            <ProgressBar aria-label="Review progress" value={Math.round(fraction * 100)} color="accent" size="lg">
              <div className="mb-1.5 flex items-baseline justify-between gap-3 text-sm">
                <span className="font-semibold">{number(view.done + view.failed)} of {countLabel(view.total, 'pair')} reviewed{start ? ` · ${countLabel(batches.length, 'batch', 'batches')}` : ''}</span>
                <ProgressBar.Output className="font-semibold tabular-nums" />
              </div>
              <ProgressBar.Track><ProgressBar.Fill /></ProgressBar.Track>
            </ProgressBar>
            {start && (
              <BatchBreakdown batches={batches} part={part} onPart={setPart} start={start} exporting={!!exporting} onExport={(batch) => void exportBatch(batch)} />
            )}
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
              <Stat label="✓ Recommended" value={number(view.recommend)} tone="text-success" />
              <Stat label="✗ Rejected" value={number(view.reject)} tone="text-danger" />
              <Stat label="? Unsure" value={number(view.unsure)} tone="text-warning" />
              <Stat label="Failed" value={number(view.failed)} />
              <Stat label={active ? 'Waiting' : 'Not reviewed'} value={number(view.pending)} />
              {external ? <Stat label="AI Review credits" value="0" /> : technical
                ? <Stat label={view.cost_estimated ? 'Cost (part estimated)' : 'Cost'} value={usd(view.cost, technical)} hint={`${number(view.tokens_in + view.tokens_out)} tokens`} />
                : <Stat label="AI Review credits" value={String(start?.credits_charged ?? payload.credits_charged ?? 0)} hint="1 credit per manual run" />}
            </div>
            {(start ? batches : [run]).filter((batch) => batch.payload.sales_batch).map((batch) => {
              const sales = batch.payload.sales_batch!;
              return (
                <Collapsible key={batch.id} title={`Rules of ${batch.payload.batch_label ?? 'this sales'}`} description="Added to the standard prompt for every pair of this batch, on top of the company knowledge.">
                  <DetailList columns={2} items={[
                    { label: 'Strict location', value: sales.strict_location ? 'On' : 'Off' },
                    { label: 'Strict size', value: sales.strict_size ? 'On' : 'Off' },
                    { label: 'Tolerances', value: `Price +${sales.tolerances.price_up_pct}% · LT −${sales.tolerances.land_down_pct}% / +${sales.tolerances.land_up_pct}% · LB −${sales.tolerances.building_down_pct}% / +${sales.tolerances.building_up_pct}%` },
                  ]} />
                  {sales.custom_prompt && <p className="mt-3 whitespace-pre-wrap break-words text-sm"><span className="font-semibold">Custom prompt: </span>{sales.custom_prompt}</p>}
                </Collapsible>
              );
            })}
            <Collapsible title="What was reviewed" description={`${countLabel(view.total, 'pair')} · ${number(view.cached)} reused answers`}>
              <DetailList columns={2} items={[
                ...(technical ? [{ label: 'Model', value: <span>{run.model_label} <span className="font-mono text-caption text-muted">{run.model}</span></span> }] : []),
                ...(technical && !external ? [{ label: 'API key', value: run.key_label ? `${run.key_label} ${run.key_masked ?? ''}` : 'Deleted' }] : []),
                { label: 'Directions', value: payload.directions === 'both' ? 'Both directions' : DIRECTION_TITLES[(payload.directions ?? 'buyer') as Direction] },
                { label: 'Pair statuses', value: statuses },
                { label: 'Source', value: external ? 'External JSON import' : payload.source === 'recent' ? 'Recent Match' : 'Match' },
                ...(payload.source === 'recent' ? [{ label: 'New matches found', value: dates(payload.found_from, payload.found_to) }] : [
                  { label: 'Buyers posted', value: dates(payload.buyer_date_from, payload.buyer_date_to) },
                  { label: 'Listings posted', value: dates(payload.listing_date_from, payload.listing_date_to) },
                ]),
                { label: 'People', value: payload.group_keys ? countLabel(payload.group_keys.length, 'selected person', 'selected people') : 'Everyone' },
                ...(payload.ignore_reviewed ? [{ label: 'Memory Matching', value: 'Ignored: pairs reviewed before were reviewed again' }] : []),
                ...(technical && !external ? [{ label: 'Prompt version', value: run.prompt_version }] : []),
              ]} />
            </Collapsible>
            {!external && technical && <Collapsible title="Prompt used" description="Instructions saved when this review started.">
              <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">{run.prompt_version.startsWith('jev-d') ? (payload.decision_questions ? JSON.stringify(payload.decision_questions, null, 2) : 'Standard prompt snapshot unavailable for this older run.') : payload.system_prompt ?? 'Standard prompt snapshot unavailable for this older run.'}</pre>
              <p className="mt-3 whitespace-pre-wrap break-words text-sm">{payload.custom_prompt || 'Standard instructions; no additional custom prompt.'}</p>
            </Collapsible>}
          </div>
        </Panel>
      )}

      {run && view && (
        <section aria-label={external ? 'External review results' : 'AI Review results'} className="space-y-4">
          <fieldset aria-label="Show" className="xm-scroll-x -mx-4 flex min-w-0 gap-2 border-0 px-4 pb-1 sm:mx-0 sm:flex-wrap sm:px-0">
            {FILTERS.map((item) => {
              const on = filter === item.id;
              return (
                <Button key={item.id} variant={on ? 'primary' : 'secondary'} className="shrink-0" aria-pressed={on} onPress={() => setFilter(item.id)}>
                  {item.id === 'pending' && !active ? 'Not reviewed' : item.label} <span className="tabular-nums opacity-75">{number(countFor(part ? batches.find((batch) => batch.id === part) ?? view : view, item.id))}</span>
                </Button>
              );
            })}
          </fieldset>
          <ErrorNotice message={results.error} onRetry={results.reload} />
          {results.loading && !results.data && <SkeletonList rows={3} />}
          {results.data && results.data.groups.length === 0 && (
            <EmptyState compact title={active ? 'The AI is still working' : 'Nothing here'} description={active ? 'Answers appear here as AI Reviews the pairs.' : 'No pair has this result.'} />
          )}
          {results.data?.groups.map((group, index) => (
            <GroupSection key={`${filter}:${group.key}`} group={group} reviewId={reviewId} defaultOpen={!reviewId && index === 0} active={active} onUpdated={updated} />
          ))}
        </section>
      )}

      <Modal.Backdrop isOpen={retryOpen} onOpenChange={(open) => { if (!open && !retrying) setRetryOpen(false); }}>
        <Modal.Container size="sm">
          <Modal.Dialog>
            <Modal.Header><Modal.Heading>Retry AI Review?</Modal.Heading></Modal.Header>
            <Modal.Body className="space-y-2 text-sm">
              <p>The {view ? countLabel(view.pending + view.failed, 'pair') : 'pairs'} without an answer {start ? 'in every batch ' : ''}are sent to the AI again, with your company’s current API key.</p>
              <p className="font-semibold">{technical ? 'Platform admin: no AI Review credit is used.' : 'This uses 1 AI Review credit.'}</p>
            </Modal.Body>
            <Modal.Footer>
              <Button variant="secondary" isDisabled={retrying} onPress={() => setRetryOpen(false)}>Cancel</Button>
              <Button isPending={retrying} onPress={() => void retry()}>Confirm</Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </div>
  );
}

/** The batches of one start: each with its status and progress; pick one to see only its pairs, or download its own ZIP. */
function BatchBreakdown({ batches, part, onPart, start, exporting, onExport }: {
  batches: JevRun[]; part: string; onPart: (id: string) => void; start: JevStart; exporting: boolean; onExport: (batch: JevRun) => void;
}) {
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="text-sm font-semibold">Batches <span className="font-normal text-muted">· reviewed at the same time, one credit in total</span></p>
        <p className="text-caption text-muted">{!start.finished ? `The download is ready when all ${number(batches.length)} batches have finished.`
          : start.status === 'completed' ? 'Every batch has finished: the download covers all of them.'
          : `${start.status === 'cancelled' ? 'Cancelled' : 'Stopped'}: the download covers what was reviewed before the stop.`}</p>
      </div>
      <ul className="divide-y divide-separator rounded-xl border border-border">
        <li>
          <button type="button" aria-pressed={!part} onClick={() => onPart('')} className={cn('flex w-full items-center gap-3 px-3 py-2 text-left text-sm hover:bg-surface-secondary/70', !part && 'bg-surface-secondary')}>
            <span className="flex-1 font-semibold">All batches</span>
            <span className="tabular-nums text-muted">{number(start.done + start.failed)} / {number(start.total)}</span>
          </button>
        </li>
        {batches.map((batch) => {
          const done = batch.done + batch.failed;
          const on = part === batch.id;
          return (
            <li key={batch.id} className={cn('flex items-center gap-2 pr-2', on && 'bg-surface-secondary')}>
              <button type="button" aria-pressed={on} onClick={() => onPart(on ? '' : batch.id)} className="flex min-w-0 flex-1 items-center gap-3 px-3 py-2 text-left text-sm hover:bg-surface-secondary/70">
                <span className="min-w-0 flex-1">
                  <span className="flex flex-wrap items-center gap-2">
                    <span className="truncate font-semibold">{batch.payload.batch_label ?? `Batch ${batch.payload.batch_index ?? ''}`}</span>
                    <Chip size="sm" variant="soft" color={RUN_STATUS_COLORS[batch.status]}>{RUN_STATUS_LABELS[batch.status]}</Chip>
                  </span>
                  <span className="mt-1 block h-1.5 overflow-hidden rounded-full bg-default" aria-hidden="true">
                    <span className="block h-full rounded-full bg-accent" style={{ width: `${batch.total ? Math.round((done / batch.total) * 100) : 0}%` }} />
                  </span>
                </span>
                <span className="shrink-0 text-caption tabular-nums text-muted">{number(done)} / {number(batch.total)} · ✓ {number(batch.recommend)}</span>
              </button>
              <Button size="sm" variant="ghost" aria-label={`Export ${batch.payload.batch_label ?? 'this batch'} only`} isDisabled={!batch.recommend || exporting || isActiveRun(batch.status)}
                onPress={() => onExport(batch)}><FileArchive className="size-4" aria-hidden="true" /></Button>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function Stat({ label, value, hint, tone }: { label: string; value: string; hint?: string; tone?: string }) {
  return (
    <div className="rounded-xl bg-surface-secondary px-3 py-2.5">
      <p className="text-caption text-muted">{label}</p>
      <p className={cn('text-xl font-semibold tabular-nums', tone ?? 'text-foreground')}>{value}</p>
      {hint && <p className="text-caption text-muted">{hint}</p>}
    </div>
  );
}

function GroupSection({ group, defaultOpen, active, onUpdated, reviewId }: { group: JevResultGroup; reviewId?: number; defaultOpen: boolean; active: boolean; onUpdated: (item: JevReview) => void }) {
  const targetIndex = group.items.findIndex(item => item.id === reviewId);
  const [open, setOpen] = useState(defaultOpen || targetIndex >= 0);
  const [shown, setShown] = useState(Math.max(ITEMS_STEP, targetIndex + 1));
  // Counted here (not taken from the server) so an override shows up at once.
  const counts = useMemo(() => {
    const result: JevResultGroup['counts'] = { recommend: 0, reject: 0, unsure: 0, failed: 0, pending: 0 };
    for (const item of group.items) result[item.status === 'done' ? item.effective_decision ?? 'unsure' : item.status] += 1;
    return result;
  }, [group.items]);
  return (
    <Collapsible open={open} onOpenChange={setOpen} title={group.title || group.key || 'Unknown sender'}
      description={countLabel(group.items.length, 'pair')}
      badge={(
        <span className="hidden flex-wrap gap-1.5 sm:flex">
          {(['recommend', 'reject', 'unsure'] as const).map((decision) => (counts[decision] ? (
            <span key={decision} title={DECISION_LABELS[decision]} className={cn('inline-flex h-6 items-center gap-1 rounded-full px-2 text-xs font-semibold tabular-nums', DECISION_STYLES[decision])}>
              <span aria-hidden="true">{DECISION_SYMBOLS[decision]}</span>{number(counts[decision])}<span className="sr-only"> {DECISION_LABELS[decision].toLowerCase()}</span>
            </span>
          ) : null))}
        </span>
      )}>
      {open && (
        <div className="space-y-3">
          <p className="text-caption text-muted">
            {(['recommend', 'reject', 'unsure'] as const).map((decision) => `${number(counts[decision])} ${DECISION_LABELS[decision].toLowerCase()}`).join(' · ')}
            {counts.failed ? ` · ${number(counts.failed)} failed` : ''}{counts.pending ? ` · ${number(counts.pending)} ${active ? 'waiting' : 'not reviewed'}` : ''}
          </p>
          {group.items.slice(0, shown).map((item) => <ReviewCard key={item.id} item={item} focused={item.id === reviewId} active={active} onUpdated={onUpdated} />)}
          {group.items.length > shown && <Button variant="secondary" fullWidth onPress={() => setShown((value) => value + ITEMS_STEP)}>Show {number(Math.min(ITEMS_STEP, group.items.length - shown))} more</Button>}
        </div>
      )}
    </Collapsible>
  );
}

function Highlighted({ text, phrases }: { text: string; phrases?: string[] }) {
  const pieces = useMemo(() => highlightPieces(text, phrases), [text, phrases]);
  return (
    <p className="text-sm leading-relaxed whitespace-pre-wrap text-foreground/85">
      {pieces.map((piece, index) => (piece.mark ? <mark key={index} className="rounded bg-yellow-200/80 px-0.5 text-foreground">{piece.text}</mark> : <span key={index}>{piece.text}</span>))}
    </p>
  );
}

function ReviewCard({ item, active, onUpdated, focused }: { item: JevReview; focused: boolean; active: boolean; onUpdated: (item: JevReview) => void }) {
  const api = useApi();
  const [busy, setBusy] = useState<JevDecision | 'reset' | ''>('');
  const sourceKind = item.direction === 'buyer' ? 'buyer' : 'property';
  const targetKind = item.direction === 'buyer' ? 'property' : 'buyer';
  const buyerPhrases = item.direction === 'buyer' ? item.evidence.source : item.evidence.target;
  const listingPhrases = item.direction === 'buyer' ? item.evidence.target : item.evidence.source;
  const done = item.status === 'done';
  const card = useRef<HTMLElement>(null);
  const [expanded, setExpanded] = useState(focused);
  const messages = useData((signal) => api.get<{ buyer: string | null; listing: string | null }>(
    `/ai/pair-history/${item.id}/messages`, signal), [item.id], expanded);
  useEffect(() => {
    if (focused) card.current?.focus();
  }, [focused]);

  async function override(decision: JevDecision | null) {
    setBusy(decision ?? 'reset');
    try {
      onUpdated(await api.put<JevReview>(`/ai/reviews/${item.id}/override`, { decision }));
      toast.success(decision ? `Marked as ${DECISION_LABELS[decision].toLowerCase()}` : 'Back to the AI’s decision',
        { description: 'Applies to this pair in both directions.' });
    } catch (reason) { toast.danger(errorMessage(reason, 'The decision could not be changed.')); } finally { setBusy(''); }
  }

  return (
    <article ref={card} tabIndex={-1} className="scroll-mt-20 rounded-2xl border border-border bg-surface p-4 shadow-card">
      <div className="flex flex-wrap items-center gap-2">
        <DecisionBadge decision={item.effective_decision} status={item.status} pendingLabel={active ? 'Waiting' : 'Not reviewed'} />
        {done && item.confidence !== null && <span className="text-sm text-muted">Confidence <strong className="font-semibold text-foreground tabular-nums">{percent(item.confidence)}</strong></span>}
        {item.override_decision && <Chip size="sm" variant="soft" color="accent">Set by {item.override_by_name ?? 'an admin'}{item.decision ? ` · AI: ${DECISION_LABELS[item.decision]}` : ''}</Chip>}
        {item.cached && done && <span className="text-caption text-muted">Reused answer</span>}
        {item.batch_label && <Chip size="sm" variant="soft">{item.batch_label}</Chip>}
        <span className="ml-auto flex items-center gap-1.5 text-caption text-muted">Rules <StatusBadge status={item.engine_status} size="sm" explain={false} /></span>
      </div>
      <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
        <span className="text-caption font-semibold text-muted">{DIRECTION_TITLES[item.direction]}</span>
        <div className="grid justify-items-start gap-1"><IdChip id={item.source_public_id ?? undefined} kind={sourceKind} />
          <span className="text-caption text-muted">Last updated · {dateTime(item.source_updated_at)}</span>
        </div>
        <ArrowRight className="size-4 text-muted" aria-hidden="true" />
        <div className="grid justify-items-start gap-1"><IdChip id={item.target_public_id ?? undefined} kind={targetKind} />
          <span className="text-caption text-muted">Last updated · {dateTime(item.target_updated_at)}</span>
        </div>
      </div>
      {!!item.reasons.length && (
        <ul className="mt-3 list-disc space-y-1 pl-5 text-sm text-foreground/90" lang="id" aria-label="The AI's reasons">
          {item.reasons.map((reason, index) => <li key={index}>{reason}</li>)}
        </ul>
      )}
      {!!item.issues.length && (
        <ul className="mt-2 space-y-1 text-sm" lang="id" aria-label="The AI's notes to check">
          {item.issues.map((issue, index) => <li key={index}><span className="font-semibold text-warning-soft-foreground">Check: </span>{issue}</li>)}
        </ul>
      )}
      {item.error && <p className="mt-2 text-caption break-words text-danger">{item.error}</p>}
      <details open={expanded} onToggle={e => setExpanded(e.currentTarget.open)} className="mt-3 rounded-xl border border-border">
        <summary className="xm-summary flex min-h-10 cursor-pointer items-center px-3 text-sm font-semibold">Messages and the rules’ reasons</summary>
        <div className="space-y-4 border-t border-separator p-3">
          <ErrorNotice message={messages.error} onRetry={messages.reload} />
          {messages.loading && !messages.data ? <SkeletonList rows={2} /> : <div className="grid gap-4 md:grid-cols-2">
            {(['buyer', 'listing'] as const).map(side => {
              const original = messages.data?.[side];
              return <div key={side} className="min-w-0 break-words">
                <p className="mb-1 text-caption font-semibold text-muted">{side === 'buyer' ? 'Buyer request' : 'Property listing'}</p>
                {!original && <p className="text-caption text-muted">Saved review excerpt</p>}
                <Highlighted text={original || item[side === 'buyer' ? 'buyer_text' : 'listing_text']} phrases={side === 'buyer' ? buyerPhrases : listingPhrases} />
              </div>;
            })}
          </div>}
          <div>
            <p className="mb-1 text-caption font-semibold text-muted">Matching rules: {item.engine_status}{item.engine_score !== null ? ` (score ${number(item.engine_score)})` : ''}</p>
            <ReasonList reasons={item.engine_explanation} limit={8} />
          </div>
        </div>
      </details>
      {done && (
        <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-separator pt-3">
          <span className="text-caption text-muted">Your decision:</span>
          {(['recommend', 'reject', 'unsure'] as const).map((decision) => {
            const on = item.effective_decision === decision;
            return (
              <Button key={decision} size="sm" variant={on ? 'primary' : 'secondary'} aria-pressed={on} isDisabled={!!busy} isPending={busy === decision}
                onPress={() => { if (!on) void override(decision === item.decision ? null : decision); }}>{DECISION_LABELS[decision]}</Button>
            );
          })}
          {item.override_decision && (
            <Button size="sm" variant="tertiary" isDisabled={!!busy} isPending={busy === 'reset'} onPress={() => void override(null)}><Undo2 className="size-4" aria-hidden="true" />Use the AI’s decision</Button>
          )}
        </div>
      )}
    </article>
  );
}
