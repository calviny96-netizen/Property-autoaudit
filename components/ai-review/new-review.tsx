'use client';

import { useMemo, useRef, useState } from 'react';
import { Button, Input, Label, ListBox, SearchField, Select, TextField, toast } from '@heroui/react';
import { Bot, Calculator, History, KeyRound, Play, UsersRound } from 'lucide-react';
import {
  Collapsible, EmptyState, ErrorNotice, FilterGroup, LoadingIndicator, Notice, Panel, Segmented, StatusBadge, StatusFilter,
} from '@/components/app/primitives';
import { PeriodPicker, periodFor, periodPresets, type Period } from '@/components/app/period-picker';
import { PromptPicker } from '@/components/ai-review/prompt-picker';
import { ModelPicker } from '@/components/ai-review/model-picker';
import { errorMessage, readResponse } from '@/lib/api';
import { countLabel, dateOnly, number } from '@/lib/format';
import { useUsdPricing } from '@/lib/usd-rate';
import type { AiKey, AiModels, ExportPlan, JevDirections, JevEstimate, JevRun, JevScope, MatchStatus, Temperature } from '@/lib/types';
import { useData } from '@/lib/use-data';
import { cn } from '@/lib/utils';
import { useCompany, useSession } from '@/lib/session';
import { useApi, useWorkspaceFetch } from '@/lib/workspace-context';

const STATUSES: readonly Temperature[] = ['hot', 'warm', 'custom'];
const presets = () => periodPresets(['all', 'today', 'yesterday', 'today_yesterday', 'last_3_days', 'last_7_days', 'last_14_days', 'week', 'month', 'last_month', 'last_1_month', 'last_3_months']);
const DIRECTION_OPTIONS: { id: JevDirections; label: string }[] = [
  { id: 'both', label: 'Both directions' }, { id: 'property', label: 'Listing → Buyer' }, { id: 'buyer', label: 'Buyer → Listing' },
];
const ROWS = 100;
/** Company accounts: the fixed number of pairs one review covers (the server enforces it too). */
const USER_MAX_PAIRS = 100;

/** Reads a progress stream ({"progress": n} lines, then {key: value} or {"error": ...}) from estimate / start. */
async function readProgress<T>(response: Response, key: 'estimate' | 'run', onProgress: (percent: number) => void): Promise<T> {
  if (!response.ok || !response.headers.get('content-type')?.includes('application/x-ndjson')) {
    return readResponse<T>(response);
  }
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
  let pending = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error('The connection was interrupted. Please try again.');
      const lines = (pending + value).split('\n');
      pending = lines.pop() ?? '';
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.error) throw new Error(event.error);
        onProgress(event.progress);
        if (event[key]) return event[key] as T;
      }
    }
  } finally {
    reader.releaseLock();
  }
}

/** Fill in the form (model, dates, statuses, how many pairs), then "Start AI Review". Nothing is counted while the
 *  form changes; the pairs are counted once, when the review starts (the super admin can ask for a cost estimate). */
export function NewReview({ models, modelsError, modelsLoading, reloadModels, keys, onStarted, onOpenKeys }: {
  models?: AiModels; modelsError?: string; modelsLoading?: boolean; reloadModels: () => void;
  keys: AiKey[]; onStarted: (run: JevRun) => void; onOpenKeys: () => void;
}) {
  const api = useApi();
  const { user } = useSession();
  const { company } = useCompany();
  const technical = user.role === 'admin';
  const credits = useData((signal) => api.get<AiCredits>('/ai/credits', signal), []);
  const attempt = useRef<{ scope: string; id: string } | null>(null);
  const [modelChoice, setModel] = useState<string | null>(null);
  // Company accounts never see or choose the model: their runs use the default model the server picks.
  const model = modelChoice ?? models?.last_model ?? models?.default_model ?? 'z-ai/glm-5.3-flash';
  const modelListed = !technical || !models || models.presets.some((entry) => entry.id === model);
  const [keyChoice, setKey] = useState<string | null>(null);
  const keyId = keyChoice && keys.some((key) => key.id === keyChoice) ? keyChoice : keys.find((key) => key.is_default)?.id ?? keys[0]?.id ?? '';
  const [customPrompt, setCustomPrompt] = useState('');
  const [directions, setDirections] = useState<JevDirections>('both');
  const [buyerPeriod, setBuyerPeriod] = useState<Period>(() => periodFor(company?.matching_filter_defaults?.buyer_period ?? 'today_yesterday'));
  const [listingPeriod, setListingPeriod] = useState<Period>(() => periodFor(company?.matching_filter_defaults?.listing_period ?? 'last_3_months'));
  const [statuses, setStatuses] = useState<Temperature[]>([...STATUSES]);
  const [maxPairs, setMaxPairs] = useState('100');
  // null = every sender / sales contact; a set = only these raw group keys.
  const [picked, setPicked] = useState<Set<string> | null>(null);
  // "Ignore Memory Matching": off by default, so pairs that earlier reviews already checked are skipped as before.
  const [ignoreReviewed, setIgnoreReviewed] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState('');

  // Company accounts review at most 100 pairs per run (fixed); the super admin chooses up to 2,000.
  const limit = technical ? Number(maxPairs) : USER_MAX_PAIRS;
  const limitOk = Number.isInteger(limit) && limit >= 1 && limit <= 2000;
  const periods = useMemo(() => ({
    buyer_date_from: buyerPeriod.from, buyer_date_to: buyerPeriod.to, listing_date_from: listingPeriod.from, listing_date_to: listingPeriod.to,
  }), [buyerPeriod, listingPeriod]);

  // The same people list as "Export both directions" (the company's sender / sales contact grouping).
  const [peopleOpen, setPeopleOpen] = useState(false);
  const plan = useData((signal) => api.post<ExportPlan>('/export/all/plan', {
    direction: directions === 'property' ? 'property' : 'buyer', combined: directions === 'both',
    statuses: statuses.join(','), ...periods,
  }, signal), [directions, statuses, periods], peopleOpen);
  // The Sales watchlist arrives at once; the pair counts per person come from the plan, which can take a minute.
  const quickPeople = useData((signal) => api.get<ReviewPeople>('/ai/review-people', signal), [], peopleOpen);
  const groups: PickerGroup[] = useMemo(() => {
    const counted: PickerGroup[] = plan.data?.groups ?? [];
    const quick: PickerGroup[] = quickPeople.data?.groups ?? [];
    if (!quick.length) return counted;
    // The watchlist order stays as it is when the plan arrives; the plan only adds the pair counts (and people the watchlist does not list).
    const byKey = new Map(counted.map((group) => [group.key, group]));
    const known = new Set(quick.map((group) => group.key));
    return [...quick.map((group) => ({ ...group, ...byKey.get(group.key) })), ...counted.filter((group) => !known.has(group.key))];
  }, [plan.data, quickPeople.data]);
  const groupKeys = useMemo(() => (picked ? Array.from(picked) : undefined), [picked]);

  const scope: JevScope = useMemo(() => ({
    source: 'match', custom_prompt: customPrompt, ...(technical ? { model, key_id: keyId || undefined } : {}), directions, statuses, max_pairs: limitOk ? limit : USER_MAX_PAIRS,
    buyer_date_from: periods.buyer_date_from, buyer_date_to: periods.buyer_date_to,
    listing_date_from: periods.listing_date_from, listing_date_to: periods.listing_date_to,
    ...(groupKeys ? { group_keys: groupKeys } : {}),
    ...(ignoreReviewed ? { ignore_reviewed: true } : {}),
  }), [customPrompt, model, keyId, technical, directions, statuses, limit, limitOk, periods, groupKeys, ignoreReviewed]);
  const workspaceFetch = useWorkspaceFetch();
  const fingerprint = JSON.stringify(scope);
  const [progress, setProgress] = useState(0);
  // The super admin's optional cost estimate, for the form as it was when "Estimate cost" was pressed.
  const [estimate, setEstimate] = useState<{ scope: string; data?: JevEstimate; error: string } | null>(null);
  const [estimating, setEstimating] = useState(false);

  async function progressCall<T>(path: string, body: object, key: 'estimate' | 'run') {
    setProgress(0);
    const response = await workspaceFetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/x-ndjson' }, body: JSON.stringify(body),
    });
    return readProgress<T>(response, key, setProgress);
  }

  async function estimateCost() {
    if (estimating || starting) return;
    setEstimating(true); setEstimate(null);
    try {
      setEstimate({ scope: fingerprint, data: await progressCall<JevEstimate>('/ai/review-runs/estimate', { ...scope, key_id: undefined }, 'estimate'), error: '' });
    } catch (reason) { setEstimate({ scope: fingerprint, error: errorMessage(reason, 'The estimate could not be made. Please try again.') }); } finally { setEstimating(false); }
  }

  async function start() {
    if (starting || estimating || (technical && !keyId)) return;
    setStarting(true); setStartError('');
    try {
      if (!attempt.current || attempt.current.scope !== fingerprint) attempt.current = { scope: fingerprint, id: crypto.randomUUID() };
      const run = await progressCall<JevRun>('/ai/review-runs', { ...scope, request_id: attempt.current.id }, 'run');
      attempt.current = null;
      const parts = run.batches && run.batches.length > 1 ? run.batches : null;
      toast.success('AI Review started', { description: parts
        ? `${countLabel(parts.reduce((sum, batch) => sum + batch.total, 0), 'pair')} in ${parts.length} batches reviewed at the same time; sales with their own preference get their own batch. You can leave this page.`
        : `${countLabel(run.total, 'pair')} are being reviewed. You can leave this page.` });
      onStarted(run);
    } catch (reason) { setStartError(errorMessage(reason, 'The review could not be started. Please try again.')); } finally { setStarting(false); credits.reload(); }
  }

  const shown = estimate?.scope === fingerprint ? estimate : null;
  const data = shown?.data;
  const grouping = plan.data?.group_by ?? quickPeople.data?.group_by ?? data?.group_by ?? company?.listing_group_by ?? 'sender';
  const byPhone = grouping !== 'sender';
  const unit: [string, string] = byPhone ? ['sales contact', 'sales contacts'] : ['sender', 'senders'];
  const noPeople = !!groupKeys && groupKeys.length === 0;
  const formOk = limitOk && modelListed && !noPeople;
  const canStart = (technical || !!credits.data?.remaining) && (!technical || !!keyId) && formOk && !estimating && !(data && data.pairs === 0);

  return (
    <Panel title={<span className="flex items-center gap-2"><Bot className="size-5 text-accent" aria-hidden="true" />New review</span>}
      description="Fill in the form, then start. The AI reads each pair the matching rules found, with your location table, distances and glossary, and says whether it is worth recommending. Nothing changes in your matches.">
      <div className="space-y-6 [&_.toggle-button]:min-w-0 [&_.toggle-button]:whitespace-normal [&_.toggle-button]:px-2 [&_.search-field__input]:min-w-0 [&_.search-field__input]:w-full">
        {!technical && <CreditsBox credits={credits.data} error={credits.error} onRetry={credits.reload} />}
        {/* Company accounts always use the standard instructions: no prompt choice, like the model. */}
        {technical && <PromptPicker value={customPrompt} onChange={setCustomPrompt} />}
        {technical && <FilterGroup label="Model">
          <ModelPicker value={model} onChange={setModel} models={models} error={modelsError} loading={modelsLoading} onReload={reloadModels} admin={technical} />
        </FilterGroup>}

        {technical && <FilterGroup label="API key" hint={keys.length ? undefined : 'Add an OpenRouter key in Settings → AI keys first.'}>
          {keys.length ? (
            <Select value={keyId || null} onChange={(next) => { if (next !== null) setKey(String(next)); }} aria-label="API key" fullWidth className="sm:max-w-md">
              <Select.Trigger><Select.Value /><Select.Indicator /></Select.Trigger>
              <Select.Popover>
                <ListBox>
                  {keys.map((key) => (
                    <ListBox.Item key={key.id} id={key.id} textValue={`${key.label} ${key.masked}`}>
                      <span className="truncate">{key.label} <span className="font-mono text-muted">{key.masked}</span>{key.is_default ? <span className="text-muted"> · default</span> : null}</span>
                      <ListBox.ItemIndicator />
                    </ListBox.Item>
                  ))}
                </ListBox>
              </Select.Popover>
            </Select>
          ) : <Button variant="secondary" onPress={onOpenKeys}><KeyRound className="size-4" aria-hidden="true" />Add an API key</Button>}
        </FilterGroup>}

        <FilterGroup label="Directions" hint={directions === 'both' ? 'Pairs from the listings’ side and from the buyers’ side. The same two messages are only sent to the AI once.' : undefined}>
          <Segmented label="Directions" value={directions} onChange={(next) => { setDirections(next); setPicked(null); }} options={DIRECTION_OPTIONS} fullWidth />
        </FilterGroup>

        <div className="grid gap-5 lg:grid-cols-2">
          <FilterGroup label="Buyers posted">
            <PeriodPicker value={buyerPeriod} onChange={(next) => { setBuyerPeriod(next); setPicked(null); }} presets={presets()} label="Buyer posting dates" />
          </FilterGroup>
          <FilterGroup label="Listings posted">
            <PeriodPicker value={listingPeriod} onChange={(next) => { setListingPeriod(next); setPicked(null); }} presets={presets()} label="Listing posting dates" />
          </FilterGroup>
        </div>

        <div className={cn('grid gap-5', technical && 'sm:grid-cols-[minmax(0,1fr)_auto]')}>
          <FilterGroup label="Pairs to review" hint={technical ? undefined : `Up to ${USER_MAX_PAIRS} pairs per review: Hot first, then Warm, then Custom, newest messages first.`}>
            <StatusFilter value={statuses} options={STATUSES} label="Pairs to review"
              onChange={(next: MatchStatus[]) => { setStatuses(next.filter((s): s is Temperature => s !== 'unmatched')); setPicked(null); }} />
          </FilterGroup>
          {technical && <TextField type="number" value={maxPairs} onChange={setMaxPairs} isInvalid={!limitOk} className="w-full sm:w-44">
            <Label className="text-sm font-semibold">Most pairs</Label>
            <Input min={1} max={2000} inputMode="numeric" />
            {!limitOk && <p className="mt-1 text-caption text-danger">1 to 2,000.</p>}
          </TextField>}
        </div>

        <PeoplePicker open={peopleOpen} onOpen={setPeopleOpen} groups={groups} counted={!!plan.data && !plan.loading} loading={plan.loading} error={plan.error || (plan.data ? '' : quickPeople.error)} onRetry={() => { plan.reload(); quickPeople.reload(); }} unit={unit} picked={picked} onPick={setPicked} />

        <IgnoreMemory checked={ignoreReviewed} onChange={setIgnoreReviewed} />

        {noPeople && <Notice status="warning">Select at least one {unit[0]}, or select all.</Notice>}
        {estimating && <Progress label="Counting the pairs…" progress={progress} />}
        {shown && !estimating && <EstimateBox estimate={data} error={shown.error} onRetry={() => void estimateCost()} unit={unit} ignoreReviewed={ignoreReviewed} />}
        {starting && <Progress label={progress >= 95 ? 'Starting the review…' : 'Finding the pairs to review…'} progress={progress} />}

        <ErrorNotice message={startError} title="The review did not start" />
        <div className="flex flex-wrap items-center justify-end gap-3">
          {technical && !keyId && <p className="text-sm text-muted">An API key is needed to start.</p>}
          {technical && <Button size="lg" variant="secondary" isPending={estimating} isDisabled={!formOk || starting} onPress={() => void estimateCost()}>
            <Calculator className="size-4" aria-hidden="true" />Estimate cost</Button>}
          <Button size="lg" isPending={starting} isDisabled={!canStart} onPress={() => void start()}><Play className="size-4" aria-hidden="true" />
            {`Start AI Review${data && data.pairs ? ` · ${countLabel(data.pairs, 'pair')}` : ''}${technical ? '' : ' · 1 credit'}`}</Button>
        </div>
      </div>
    </Panel>
  );
}

/** "Ignore Memory Matching": pairs that earlier reviews already checked are normally skipped. Ticked, they are reviewed
 *  again in a new run (for example after a prompt change), so their AI-approved pairs can be exported again. */
function IgnoreMemory({ checked, onChange }: { checked: boolean; onChange: (checked: boolean) => void }) {
  return (
    <label className={cn('grid cursor-pointer grid-cols-[auto_minmax(0,1fr)] items-start gap-x-3 gap-y-1 rounded-2xl border p-4 text-sm',
      checked ? 'border-accent/40 bg-accent-soft/35' : 'border-border bg-surface hover:bg-surface-secondary/70')}>
      <input type="checkbox" checked={checked} onChange={(event) => onChange(event.target.checked)}
        className="row-span-2 mt-0.5 size-5 shrink-0 cursor-pointer accent-[var(--accent)]" />
      <span className="flex items-center gap-2 font-semibold text-foreground"><History className="size-4 text-muted" aria-hidden="true" />Ignore Memory Matching</span>
      <span className="text-muted">
        {checked
          ? 'Pairs that earlier reviews already checked are reviewed again, so you can export them again. Answers with the same model, prompt and sales preference are reused with no AI cost; the review itself still counts as 1 credit for a company account. Changes to the glossary, places or distances are not read again for a reused answer. A limit on the pairs can fill up with already checked pairs.'
          : 'Off: pairs that earlier reviews already checked are skipped. Tick to review them again and export again.'}
      </span>
    </label>
  );
}

/** A person of "Only some sales contacts": a watchlist number at once, its pair counts once the plan has them. */
type PickerGroup = { key: string; title: string; phone?: string; hot?: number; warm?: number; custom?: number };
/** GET /ai/review-people: the Sales watchlist (Sales grouping), or null groups for the other groupings. */
type ReviewPeople = { group_by: string; groups: PickerGroup[] | null };

function PeoplePicker({ open, onOpen, groups, counted, loading, error, onRetry, unit, picked, onPick }: {
  open: boolean; onOpen: (open: boolean) => void; groups: PickerGroup[]; counted: boolean; loading: boolean; error: string; onRetry: () => void;
  unit: [string, string]; picked: Set<string> | null; onPick: (next: Set<string> | null) => void;
}) {
  const [search, setSearch] = useState('');
  const [shown, setShown] = useState(ROWS);
  const query = search.trim().toLowerCase();
  const filtered = useMemo(() => (query ? groups.filter((group) => `${group.title} ${group.key} ${group.phone ?? ''}`.toLowerCase().includes(query)) : groups), [groups, query]);
  const isOn = (key: string) => !picked || picked.has(key);
  const count = picked ? groups.filter((group) => picked.has(group.key)).length : groups.length;
  const pairs = (group: PickerGroup) => (group.hot ?? 0) + (group.warm ?? 0) + (group.custom ?? 0);

  function toggle(key: string) {
    const next = new Set(picked ?? groups.map((group) => group.key));
    if (next.has(key)) next.delete(key); else next.add(key);
    onPick(groups.every((group) => next.has(group.key)) ? null : next);
  }

  return (
    <Collapsible open={open} onOpenChange={onOpen} title={`Only some ${unit[1]} (optional)`} icon={<UsersRound />}
      description={!open && !picked ? `All ${unit[1]}` : !groups.length && loading ? `Loading ${unit[1]}…` : picked ? `${number(count)} of ${countLabel(groups.length, unit[0], unit[1])} selected` : `All ${countLabel(groups.length, unit[0], unit[1])}`}>
      <div className="space-y-3">
        <ErrorNotice message={error} onRetry={onRetry} title={`The ${unit[1]} could not be loaded`} />
        {!groups.length && loading && <LoadingIndicator message={`Loading ${unit[1]}… With many messages this can take about a minute.`} />}
        {!loading && !groups.length && !error && <p className="text-sm text-muted">No {unit[1]} have pairs with these filters.</p>}
        {groups.length > 0 && (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-sm font-semibold text-foreground tabular-nums">{picked ? `${number(count)} of ${number(groups.length)} selected` : `All ${number(groups.length)} selected`}</p>
              <div className="flex gap-2">
                <Button size="sm" variant="secondary" isDisabled={!picked} onPress={() => onPick(null)}>Select all</Button>
                <Button size="sm" variant="secondary" isDisabled={count === 0} onPress={() => onPick(new Set())}>Unselect all</Button>
              </div>
            </div>
            {loading
              ? <LoadingIndicator message="Counting the pairs of each one… You can already tick and untick." />
              : <p className="text-caption text-muted">The same people list as “Export both directions”.</p>}
            {groups.length > 6 && (
              <SearchField value={search} onChange={(value) => { setSearch(value); setShown(ROWS); }} aria-label={`Search ${unit[1]}`}>
                <Label className="sr-only">Search {unit[1]}</Label>
                <SearchField.Group><SearchField.SearchIcon /><SearchField.Input placeholder="Search by name or phone" /><SearchField.ClearButton /></SearchField.Group>
              </SearchField>
            )}
            <ul className="max-h-80 divide-y divide-separator overflow-y-auto overscroll-contain rounded-2xl border border-border bg-surface">
              {filtered.slice(0, shown).map((group) => (
                <li key={group.key || '__none'}>
                  <label className={cn('grid min-h-12 cursor-pointer grid-cols-[auto_minmax(0,1fr)] items-start gap-x-3 px-3 py-2.5 sm:px-4', isOn(group.key) ? 'bg-accent-soft/35' : 'hover:bg-surface-secondary/70')}>
                    <input type="checkbox" checked={isOn(group.key)} onChange={() => toggle(group.key)} className="row-span-2 mt-0.5 size-5 shrink-0 cursor-pointer accent-[var(--accent)]" />
                    <span className="truncate text-sm font-semibold text-foreground" title={group.title}>{group.title || group.key}</span>
                    <span className="mt-1 flex flex-wrap items-center gap-1.5">
                      {(['hot', 'warm', 'custom'] as const).map((status) => ((group[status] ?? 0) > 0
                        ? <StatusBadge key={status} status={status} count={group[status] ?? 0} size="sm" explain={false} showIcon={false} /> : null))}
                      {counted && pairs(group) === 0 && <span className="text-caption text-muted">No pairs with these filters</span>}
                    </span>
                  </label>
                </li>
              ))}
              {filtered.length === 0 && <li className="px-4 py-5 text-center text-sm text-muted">No {unit[1]} match “{search.trim()}”.</li>}
              {filtered.length > shown && <li className="p-2"><Button size="sm" variant="secondary" fullWidth onPress={() => setShown((value) => value + ROWS)}>Show more</Button></li>}
            </ul>
          </>
        )}
      </div>
    </Collapsible>
  );
}

type AiCredits = { total: number; remaining: number; used: number; max_pairs?: number; resets_at?: string | null };

/** Company accounts: the month's credits. They refill to the full amount on the 1st and never carry over. */
function CreditsBox({ credits, error, onRetry }: { credits?: AiCredits; error: string; onRetry: () => void }) {
  const refill = credits?.resets_at ? dateOnly(credits.resets_at, true) : '';
  return (
    <section className="rounded-2xl border border-accent/20 bg-accent-soft/40 p-4" aria-label="AI Review credits">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="font-semibold">AI Review credits</h3>
        <span className="text-xl font-semibold tabular-nums">{credits ? `${number(credits.remaining)} / ${number(credits.total)}` : '…'} <span className="text-sm font-normal">left this month</span></span>
      </div>
      <p className="mt-2 text-sm text-muted">
        Your company gets {number(credits?.total ?? 100)} credits every month. 1 review = 1 credit, up to {number(credits?.max_pairs ?? USER_MAX_PAIRS)} pairs per review.
        {' '}Credits refill to {number(credits?.total ?? 100)}{refill ? ` on ${refill}` : ' on the 1st of each month'}; unused credits do not carry over.
      </p>
      {credits?.remaining === 0 && <p className="mt-2 text-sm text-danger">No credits left this month. They refill{refill ? ` on ${refill}` : ' on the 1st of next month'}.</p>}
      <ErrorNotice message={error} onRetry={onRetry} />
    </section>
  );
}

function Progress({ label, progress }: { label: string; progress: number }) {
  return (
    <div className="space-y-2 rounded-2xl border border-accent/20 bg-accent/5 p-4 text-sm text-accent" aria-live="polite">
      <div className="flex justify-between"><span>{label}</span><strong>{progress}%</strong></div>
      <progress aria-label={label} max={100} value={progress} className="block h-2 w-full accent-current" />
    </div>
  );
}

/** The super admin's cost estimate for the form as it is. */
function EstimateBox({ estimate, error, onRetry, unit, ignoreReviewed }: { estimate?: JevEstimate; error: string; onRetry: () => void; unit: [string, string]; ignoreReviewed: boolean }) {
  const { usd } = useUsdPricing();
  if (error) return <ErrorNotice message={error} onRetry={onRetry} title="The estimate could not be made" />;
  if (!estimate) return null;
  if (!estimate.pairs) {
    return <EmptyState compact title="No pairs to review" description={`Widen the posting dates, choose more statuses or more ${unit[1]}.${ignoreReviewed ? '' : ' Pairs that earlier reviews already checked are skipped: tick “Ignore Memory Matching” to review them again.'}`} />;
  }
  return (
    <section aria-label="Estimate" className="space-y-3 rounded-2xl bg-surface-secondary p-4">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="mr-1 text-body font-semibold text-foreground">{countLabel(estimate.pairs, 'pair')} to review</span>
        {STATUSES.map((status) => (estimate.by_status[status] ? <StatusBadge key={status} status={status} count={estimate.by_status[status]} size="sm" explain={false} /> : null))}
      </div>
      {estimate.to_call === 0 ? (
        <p className="text-sm text-muted">Every pair was already reviewed with this model and prompt. The earlier answers are reused at no cost.</p>
      ) : (
        <p className="text-sm text-muted">
          The AI reads <strong className="font-semibold text-foreground">{countLabel(estimate.to_call, 'pair')}</strong>
          {estimate.unique_inputs < estimate.pairs ? <> ({number(estimate.pairs - estimate.unique_inputs)} share their two messages with another pair and are answered once)</> : null}
          {estimate.cached ? <>; {countLabel(estimate.cached, 'answer')} from earlier reviews with this model {estimate.cached === 1 ? 'is' : 'are'} reused for free</> : null}.
          {' '}About <strong className="font-semibold text-foreground tabular-nums">{number(estimate.tokens_in + estimate.tokens_out)} tokens</strong>
          {estimate.price_varies
            ? <> · <strong className="font-semibold text-foreground">price not known yet</strong> for this model; the real cost from OpenRouter shows while the review runs.</>
            : <> · about <strong className="font-semibold text-foreground tabular-nums">{usd(estimate.cost, true)}</strong>.</>}
        </p>
      )}
      {estimate.sales_batches && estimate.sales_batches.length > 0 && (
        <p className="text-caption text-muted">
          Reviewed as {countLabel(estimate.sales_batches.length, 'batch', 'batches')} at the same time, one download when all are finished (one credit in total):{' '}
          {estimate.sales_batches.map((batch) => `${batch.label} (${countLabel(batch.pairs, 'pair')})`).join(', ')}.
        </p>
      )}
      {estimate.capped && (
        <p className="text-caption text-muted">Only the first {number(estimate.pairs)} of {estimate.available_approx ? 'about ' : ''}{countLabel(estimate.available, 'pair')}: Hot first, then Warm, then Custom, newest messages first. Raise “Most pairs” to review more.</p>
      )}
    </section>
  );
}
