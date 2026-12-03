'use client';

import { Button, Chip } from '@heroui/react';
import { Bot, ChevronRight, KeyRound, RefreshCw } from 'lucide-react';
import { EmptyState, ErrorNotice, LoadingRows, Notice, PageHeader, Panel } from '@/components/app/primitives';
import { NewReview } from '@/components/ai-review/new-review';
import { PairHistory } from '@/components/ai-review/pair-history';
import { RunView } from '@/components/ai-review/run-view';
import { countLabel, number, relativeDateTime } from '@/lib/format';
import { RUN_STATUS_COLORS, RUN_STATUS_LABELS, isActiveRun, reviewTitle } from '@/lib/jev';
import { useUsdPricing } from '@/lib/usd-rate';
import { ROUTES, ROUTE_PARAMS, useRoute, type Navigate } from '@/lib/router';
import { useCompany, useSession } from '@/lib/session';
import type { AiKey, AiModels, JevRun } from '@/lib/types';
import { useData } from '@/lib/use-data';
import { useApi } from '@/lib/workspace-context';

/** AI Review (super admins): an AI second opinion on the pairs the matching rules found. */
export default function JevPage({ params, navigate }: { params?: URLSearchParams; navigate?: Navigate }) {
  const { navigate: go } = useRoute();
  const open = navigate ?? go;
  const { company } = useCompany();
  const runId = params?.get(ROUTE_PARAMS.run) ?? '';
  const reviewId = Number(params?.get('review')) || undefined;
  if (!company?.permissions.jev_review) return <Notice>Only company admins can use AI Review.</Notice>;
  if (params?.get('view') === 'history') return <PairHistory onDetail={(run, review) => open(ROUTES.jev, { run, review: String(review) })} back={() => open(ROUTES.jev)} />;
  const archive = params?.get('view') === 'reviews';
  const page = Math.max(1, Math.min(1000000, Number.parseInt(params?.get('page') ?? '1', 10) || 1));
  const openPage = (next: number) => open(ROUTES.jev, { view: 'reviews', page: String(next) });
  if (archive && !runId) return <div className="space-y-6">
    <PageHeader title="Review history" actions={<Button variant="secondary" onPress={() => open(ROUTES.jev)}>Back to AI Review</Button>} />
    <ReviewList key={page} page={page} archive onPage={openPage}
      onOpenRun={id => open(ROUTES.jev, { view: 'reviews', page: String(page), [ROUTE_PARAMS.run]: id })} />
  </div>;
  if (runId) return <RunView key={`${runId}:${reviewId ?? ''}`} runId={runId} reviewId={reviewId}
    onBack={() => archive ? openPage(page) : open(ROUTES.jev, reviewId ? { view: 'history' } : {})}
    onOpenRun={(id) => open(ROUTES.jev, archive ? { view: 'reviews', page: String(page), [ROUTE_PARAMS.run]: id } : { [ROUTE_PARAMS.run]: id })} />;
  return <Overview onPage={openPage} onHistory={() => open(ROUTES.jev, { view: 'history' })} onOpenRun={(id) => open(ROUTES.jev, { [ROUTE_PARAMS.run]: id })} onOpenKeys={() => open(ROUTES.settings, { [ROUTE_PARAMS.tab]: 'ai' })} />;
}

function Overview({ onOpenRun, onOpenKeys, onHistory, onPage }: { onPage: (page: number) => void; onHistory: () => void; onOpenRun: (id: string) => void; onOpenKeys: () => void }) {
  const api = useApi();
  const { user } = useSession();
  const technical = user.role === 'admin';
  // The AI Review model list is short and kept in the database: no OpenRouter call while the page opens. Only the super
  // admin sees and chooses the model; company accounts use the default model.
  const models = useData((signal) => api.get<AiModels>('/ai/models', signal), [technical], technical);
  const keys = useData((signal) => api.get<{ keys: AiKey[] }>('/ai/keys', signal), [technical], technical);
  const keyList = keys.data?.keys ?? [];

  return (
    <div className="space-y-6">
      <PageHeader title="AI Review" actions={<Button variant="secondary" onPress={onHistory}>Matching history</Button>}
        description="An AI second opinion on the pairs the matching rules found. It reads both messages the way an experienced agent would, knows your location table, distances and glossary, and tells you which pairs are worth recommending." />
      {technical && keys.data && keyList.length === 0 && (
        <Notice status="warning" title="Add an OpenRouter API key first" action={<Button size="sm" onPress={onOpenKeys}><KeyRound className="size-4" aria-hidden="true" />Open AI keys</Button>}>
          AI Review uses your company’s OpenRouter account. Keys are stored encrypted and are never shown again.
        </Notice>
      )}
      <ErrorNotice message={keys.error} onRetry={keys.reload} title="The API keys could not be loaded" />
      <div className="grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_22rem]">
        <NewReview models={models.data} modelsError={models.error} modelsLoading={models.loading} reloadModels={models.reload}
          keys={keyList} onStarted={(run) => onOpenRun(run.id)} onOpenKeys={onOpenKeys} />
        <ReviewList page={1} onPage={onPage} onOpenRun={onOpenRun} />
      </div>
    </div>
  );
}

function ReviewList({ page, archive = false, onPage, onOpenRun }: {
  page: number; archive?: boolean; onPage: (page: number) => void; onOpenRun: (id: string) => void;
}) {
  const { usd } = useUsdPricing();
  const api = useApi();
  const technical = useSession().user.role === 'admin';
  const runs = useData((signal) => api.get<{ runs: JevRun[]; has_more: boolean }>(
    `/ai/review-runs?limit=15&offset=${(page - 1) * 15}`, signal), [page]);
  const list = runs.data?.runs ?? [];
  return (
        <Panel title="Reviews" description="Newest first." flush
          actions={<Button isIconOnly size="sm" variant="ghost" aria-label="Refresh the reviews" isDisabled={runs.loading} onPress={runs.reload}><RefreshCw className="size-4" /></Button>}>
          <div className="px-4 pb-4 sm:px-6">
            <ErrorNotice message={runs.error} onRetry={runs.reload} />
            {runs.loading && !runs.data && <LoadingRows rows={2} />}
          </div>
          {runs.data && list.length === 0 && <EmptyState compact icon={<Bot />} title="No reviews yet" description="Start your first review on the left." />}
          {list.length > 0 && (
            <ul className="divide-y divide-separator border-t border-separator">
              {list.map((run) => {
                // A start split into batches is one entry with the counts of every batch.
                const view = run.start ?? run;
                return (
                <li key={run.id}>
                  <button type="button" onClick={() => onOpenRun(run.id)} className="flex w-full items-start gap-3 px-4 py-3 text-left hover:bg-surface-secondary/70 sm:px-6">
                    <span className="min-w-0 flex-1 space-y-1">
                      <span className="flex flex-wrap items-center gap-2">
                        <span className="truncate text-sm font-semibold text-foreground">{reviewTitle(run, technical)}</span>
                        <Chip size="sm" variant="soft" color={RUN_STATUS_COLORS[view.status]}>{RUN_STATUS_LABELS[view.status]}</Chip>
                      </span>
                      <span className="block text-caption text-muted">{relativeDateTime(run.created_at)}{run.created_by_name ? ` · ${run.created_by_name}` : ''}</span>
                      <span className="block text-caption text-muted">
                        {isActiveRun(view.status) ? `${number(view.done + view.failed)} of ${countLabel(view.total, 'pair')}` : countLabel(view.total, 'pair')}
                        {' · '}<span className="font-semibold text-success">✓ {number(view.recommend)}</span>
                        {' · '}<span className="font-semibold text-danger">✗ {number(view.reject)}</span>
                        {' · '}? {number(view.unsure)} · {technical ? usd(view.cost, true) : `${run.start?.credits_charged ?? run.payload.credits_charged ?? 0} credit`}
                      </span>
                    </span>
                    <ChevronRight className="mt-1 size-4 shrink-0 text-muted" aria-hidden="true" />
                  </button>
                </li>
                );
              })}
            </ul>
          )}
          <div className="flex gap-2 px-4 py-3">
            {archive && page > 1 && <Button variant="secondary" onPress={() => onPage(page - 1)}>Previous</Button>}
            {runs.data?.has_more && <Button variant="secondary" onPress={() => onPage(page + 1)}>{archive ? 'Next' : 'Load more'}</Button>}
          </div>
        </Panel>
  );
}
