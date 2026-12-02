'use client';

import { useState } from 'react';
import { Button, Input, Label, TextField, toast } from '@heroui/react';
import { Check, Plus, RefreshCw, Search, X } from 'lucide-react';
import { ConfirmDialog, ErrorNotice, Notice } from '@/components/app/primitives';
import { errorMessage } from '@/lib/api';
import { number } from '@/lib/format';
import { useUsdPricing } from '@/lib/usd-rate';
import type { AiModel, AiModelCheck, AiModels, AiPricing } from '@/lib/types';
import { cn } from '@/lib/utils';
import { useApi } from '@/lib/workspace-context';

/** The AI Review model list (the default first). The super admin adds a model by pasting its OpenRouter ID:
 *  "Check availability" asks OpenRouter about that one model, then the button turns into "Add to model list". */
export function ModelPicker({ value, onChange, models, error, loading, onReload, admin }: {
  value: string; onChange: (id: string) => void; models?: AiModels; error?: string; loading?: boolean; onReload: () => void; admin: boolean;
}) {
  const api = useApi();
  const list = models?.presets ?? [];
  const selected = list.find((model) => model.id === value);
  const [removing, setRemoving] = useState<AiModel | null>(null);
  const [busy, setBusy] = useState(false);

  async function remove() {
    if (!removing) return;
    setBusy(true);
    try {
      await api.del(`/ai/models/${removing.id.split('/').map(encodeURIComponent).join('/')}`);
      toast.success(`${removing.name} removed from the model list`);
      if (removing.id === value && models) onChange(models.default_model);
      setRemoving(null);
      onReload();
    } catch (reason) {
      toast.danger(errorMessage(reason, 'The model could not be removed.'));
    } finally { setBusy(false); }
  }

  return (
    <div className="space-y-3">
      <ErrorNotice message={error ?? ''} onRetry={onReload} title="The model list could not be loaded" />
      {loading && !models && <p className="text-sm text-muted">Loading the model list…</p>}
      <fieldset aria-label="AI Review models" className="mx-0 grid min-w-0 grid-cols-1 gap-2 border-0 p-0 sm:grid-cols-2">
        {list.map((model) => {
          const on = model.id === value;
          return (
            <div key={model.id} className={cn('relative flex min-w-0 rounded-xl border transition-colors',
              on ? 'border-accent bg-accent-soft/60 ring-2 ring-accent/20' : 'border-border bg-surface hover:border-accent/50')}>
              <button type="button" aria-pressed={on} onClick={() => onChange(model.id)} className="flex min-h-14 min-w-0 flex-1 items-start gap-2.5 p-3 text-left">
                <span aria-hidden="true" className={cn('mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border', on ? 'border-accent bg-accent text-accent-foreground' : 'border-border-secondary')}>
                  {on && <Check className="size-3.5" strokeWidth={3} />}
                </span>
                <span className="min-w-0 pr-6">
                  <span className="block text-sm font-semibold text-foreground">{model.name}{model.default ? <span className="ml-1.5 text-caption font-medium text-accent">Default</span> : null}</span>
                  <span className="block truncate font-mono text-caption text-muted" title={model.id}>{model.id}</span>
                  <span className="block text-caption text-muted"><Price model={model} /></span>
                </span>
              </button>
              {admin && !model.default && (
                <Button isIconOnly size="sm" variant="ghost" className="absolute right-1 top-1" aria-label={`Remove ${model.name} from the model list`} onPress={() => setRemoving(model)}>
                  <X className="size-4" />
                </Button>
              )}
            </div>
          );
        })}
      </fieldset>
      {models && !selected && <Notice status="warning">This model is no longer on the list. Choose another one.</Notice>}
      {selected?.context_length ? <p className="text-caption text-muted">{selected.name}: {number(selected.context_length)} tokens context.</p> : null}
      {admin && <AddModel listed={list} onAdded={(model) => { onReload(); onChange(model.id); }} />}
      {!admin && list.length < 2 && <p className="text-caption text-muted">Only the super admin can add models to this list.</p>}
      <ConfirmDialog open={!!removing} onOpenChange={(open) => { if (!open) setRemoving(null); }} title={`Remove ${removing?.name ?? 'this model'}?`}
        confirmLabel="Remove" busy={busy} onConfirm={() => void remove()}>
        It disappears from the model list for every company. Reviews that already used it keep their results, and you can add it again later.
      </ConfirmDialog>
    </div>
  );
}

function Price({ model }: { model: Pick<AiModel, 'pricing' | 'checked_at'> }) {
  const { priceText } = useUsdPricing();
  if (!model.pricing && model.checked_at === null) return <>Price is being checked…</>;
  return <>{priceText(model.pricing)}</>;
}

/** Super admin: paste an OpenRouter model ID → Check availability → Add to model list. */
function AddModel({ listed, onAdded }: { listed: AiModel[]; onAdded: (model: AiModel) => void }) {
  const api = useApi();
  const { priceText } = useUsdPricing();
  const [text, setText] = useState('');
  const [check, setCheck] = useState<AiModelCheck | null>(null);
  const [checkError, setCheckError] = useState('');
  const [busy, setBusy] = useState<'check' | 'add' | null>(null);
  const pasted = text.trim();
  // A result belongs to the text it was checked for; editing the ID asks for a new check.
  const current = check && pasted && (check.id === pasted || pasted.replace(/^https:\/\/openrouter\.ai\//, '').split('?')[0].replace(/\/+$/, '') === check.id) ? check : null;
  const onList = current ? current.listed || listed.some((model) => model.id === current.id) : false;
  const canAdd = !!current?.available && !onList;

  async function checkModel() {
    if (!pasted) return;
    setBusy('check'); setCheckError(''); setCheck(null);
    try { setCheck(await api.post<AiModelCheck>('/ai/models/check', { id: pasted })); } catch (reason) {
      setCheckError(errorMessage(reason, 'The model could not be checked. Please try again.'));
    } finally { setBusy(null); }
  }

  async function add() {
    if (!current) return;
    setBusy('add'); setCheckError('');
    try {
      const model = await api.post<AiModel>('/ai/models', { id: current.id });
      toast.success(`${model.name} added to the model list`);
      setText(''); setCheck(null);
      onAdded(model);
    } catch (reason) {
      setCheckError(errorMessage(reason, 'The model could not be added. Please try again.'));
    } finally { setBusy(null); }
  }

  return (
    <section aria-label="Add a model" className="space-y-2 rounded-2xl border border-dashed border-border p-3">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <TextField value={text} onChange={setText} className="min-w-0 flex-1" aria-label="OpenRouter model ID">
          <Label className="text-sm font-semibold">Add a model <span className="font-normal text-muted">(super admin)</span></Label>
          <Input className="font-mono" placeholder="z-ai/glm-5.3-flash" autoComplete="off" spellCheck={false}
            onKeyDown={(event) => { if (event.key === 'Enter') { event.preventDefault(); if (canAdd) void add(); else void checkModel(); } }} />
        </TextField>
        {canAdd ? (
          <Button isPending={busy === 'add'} onPress={() => void add()}><Plus className="size-4" aria-hidden="true" />Add to model list</Button>
        ) : (
          <Button variant="secondary" isPending={busy === 'check'} isDisabled={!pasted || onList} onPress={() => void checkModel()}>
            {current ? <RefreshCw className="size-4" aria-hidden="true" /> : <Search className="size-4" aria-hidden="true" />}
            {onList ? 'Already on the list' : current ? 'Check again' : 'Check availability'}
          </Button>
        )}
      </div>
      <p className="text-caption text-muted">Copy the model ID (or the page link) from openrouter.ai. Only that one model is checked.</p>
      {checkError && <ErrorNotice message={checkError} title="Check failed" />}
      {current && !current.available && <Notice status="danger" title={current.name ?? current.id}>{current.message}</Notice>}
      {current?.available && (
        <Notice status={onList ? 'default' : 'success'} title={`${current.name ?? current.id} is available`}>
          <span className="block font-mono text-caption">{current.id}</span>
          <span className="block text-caption">
            {priceText(current.pricing as AiPricing | null)} · {current.providers === 1 ? '1 provider' : `${number(current.providers ?? 0)} providers`}
            {current.context_length ? ` · ${number(current.context_length)} tokens context` : ''}
            {current.json_mode === false ? ' · no JSON mode (answers are still read as JSON)' : ''}
          </span>
          {onList && <span className="mt-1 block text-caption">It is already on the model list.</span>}
        </Notice>
      )}
    </section>
  );
}
