'use client';

/*
 * "Edit preference" on the Sales watchlist: a dialog with the AI Review tolerances of one sales number
 * (PUT /stock/tracked/preferences). Only AI Review reads them, for pairs with this number's buyers or listings;
 * matching keeps the company setting. An empty field follows the company setting. The strict mode (switches and
 * custom prompt, prompt review-v6) is off by default and adds strict location / size rules and this sales number's own
 * prompt to its pairs (after a run's additional instructions).
 */

import { useState } from 'react';
import { Button, Input, Label, Modal, Switch, TextArea, TextField } from '@heroui/react';
import { Notice } from '@/components/app/primitives';
import { decimal, formatPhone } from '@/lib/format';
import type { SalesPreferenceField, SalesPreferences } from '@/lib/types';

export const PREFERENCE_FIELDS: SalesPreferenceField[] = ['price_up_pct', 'land_down_pct', 'land_up_pct', 'building_down_pct', 'building_up_pct'];

type Factor = { label: string; help: string; below?: SalesPreferenceField; above: SalesPreferenceField };
const FACTORS: Factor[] = [
  { label: 'Price', help: 'How far above the buyer’s budget a listing may be. Cheaper is always fine.', above: 'price_up_pct' },
  { label: 'Land area (LT)', help: 'How far below the buyer’s minimum or above a maximum.', below: 'land_down_pct', above: 'land_up_pct' },
  { label: 'Building area (LB)', help: 'Same rule for the building size.', below: 'building_down_pct', above: 'building_up_pct' },
];
const SHORT: Record<SalesPreferenceField, string> = {
  price_up_pct: 'Price +', land_down_pct: 'LT −', land_up_pct: 'LT +', building_down_pct: 'LB −', building_up_pct: 'LB +',
};

const pct = (value: number) => `${decimal(value, 2)}%`;
export const MAX_INSTRUCTIONS = 4000;
type StrictField = 'strict_location' | 'strict_size';
const STRICT: { key: StrictField; label: string; help: string; short: string }[] = [
  { key: 'strict_location', label: 'Strict location', short: 'Strict location',
    help: 'Only the city/regency the buyer named; never another city. Inside it, the named area or a nearby cluster within the company radius (location table). Areas the buyer allows (“bisa luar …”) still count.' },
  { key: 'strict_size', label: 'Strict size', short: 'Strict size',
    help: 'A single number is a target; the LT and LB tolerances above apply below it as well as above it.' },
];

/** "Price +20% · LT −7.5% · Strict location · Instructions" for what is set, or '' when the number follows the company setting. */
export function preferenceSummary(preferences?: SalesPreferences | null) {
  if (!preferences) return '';
  return [
    ...PREFERENCE_FIELDS.filter((field) => preferences[field] != null).map((field) => SHORT[field] + pct(preferences[field] as number)),
    ...STRICT.filter((item) => preferences[item.key]).map((item) => item.short),
    ...(preferences.review_instructions?.trim() ? ['Custom prompt'] : []),
  ].join(' · ');
}

/** True when anything differs from the company setting (a tolerance, a strict switch or instructions). */
export function hasPreference(preferences?: SalesPreferences | null) {
  return preferenceSummary(preferences) !== '';
}

const parse = (text: string) => (text.trim() === '' ? null : Number(text.trim().replace(',', '.')));
const invalid = (value: number | null) => value != null && (!Number.isFinite(value) || value < 0 || value > 100);

type Sales = { name: string; phone: string; preferences?: SalesPreferences };

/** The "Edit preference" dialog. Open while `sales` is set; `onSubmit` resolves true once saved. */
export function PreferenceModal({ sales, company, busy, onClose, onSubmit }: {
  sales: Sales | null; company?: Record<SalesPreferenceField, number>; busy: boolean;
  onClose: () => void; onSubmit: (preferences: SalesPreferences) => Promise<boolean>;
}) {
  return (
    <Modal.Backdrop isOpen={!!sales} onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <Modal.Container size="lg" scroll="inside">
        {/* Mounted each time the dialog opens, so it always starts from what is saved. */}
        <Modal.Dialog>{sales && <PreferenceForm sales={sales} company={company} busy={busy} onSubmit={onSubmit} />}</Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  );
}

function PreferenceForm({ sales, company, busy, onSubmit }: {
  sales: Sales; company?: Record<SalesPreferenceField, number>; busy: boolean; onSubmit: (preferences: SalesPreferences) => Promise<boolean>;
}) {
  const initial = sales.preferences;
  const [text, setText] = useState<Record<SalesPreferenceField, string>>(() => Object.fromEntries(
    PREFERENCE_FIELDS.map((field) => [field, initial?.[field] != null ? String(initial[field]) : '']),
  ) as Record<SalesPreferenceField, string>);
  const [strict, setStrict] = useState<Record<StrictField, boolean>>(() => ({
    strict_location: !!initial?.strict_location, strict_size: !!initial?.strict_size,
  }));
  const [instructions, setInstructions] = useState(initial?.review_instructions ?? '');
  const [tried, setTried] = useState(false);
  const values = {
    ...Object.fromEntries(PREFERENCE_FIELDS.map((field) => [field, parse(text[field])])),
    ...strict, review_instructions: instructions.trim() || null,
  } as SalesPreferences;
  const tooLong = instructions.trim().length > MAX_INSTRUCTIONS;
  const problem = PREFERENCE_FIELDS.some((field) => invalid(values[field]));
  const filled = PREFERENCE_FIELDS.some((key) => text[key].trim() !== '') || strict.strict_location || strict.strict_size || instructions.trim() !== '';
  // Matching finds pairs with the company allowance, so AI Review never sees pairs beyond it.
  const wider = company ? PREFERENCE_FIELDS.filter((field) => values[field] != null && !invalid(values[field]) && (values[field] as number) > company[field]) : [];

  async function submit() {
    setTried(true);
    if (problem || tooLong) return;
    await onSubmit(values);
  }

  const field = (key: SalesPreferenceField, label: string, factor: string) => (
    <TextField key={key} value={text[key]} onChange={(next) => setText((current) => ({ ...current, [key]: next }))} fullWidth isDisabled={busy}
      isInvalid={tried && invalid(values[key])}>
      <Label className="text-sm font-semibold"><span className="sr-only">{factor}: </span>{label}</Label>
      <div className="relative">
        <Input inputMode="decimal" className="pr-9" placeholder={company ? decimal(company[key], 2) : 'Company'} />
        <span aria-hidden="true" className="pointer-events-none absolute top-1/2 right-3 -translate-y-1/2 text-sm text-muted">%</span>
      </div>
    </TextField>
  );

  return (
    <form className="contents" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
      <Modal.CloseTrigger />
      <Modal.Header>
        <Modal.Heading>AI Review preference</Modal.Heading>
        <p className="text-sm text-muted tabular-nums">{sales.name} · {formatPhone(sales.phone)}</p>
      </Modal.Header>
      <Modal.Body className="space-y-5">
        <p className="text-sm text-muted">
          Only AI Review uses these numbers, for pairs with this sales number’s buyers or listings. Matching keeps the company setting.
          Leave a field empty to follow the company setting.
        </p>
        {FACTORS.map((factor) => (
          <fieldset key={factor.label} className="space-y-2">
            <legend className="text-sm font-semibold text-foreground">{factor.label}</legend>
            <p className="text-caption text-muted">
              {factor.help}
              {company && ` Company setting: ${factor.below ? `${pct(company[factor.below])} below, ${pct(company[factor.above])} above` : `${pct(company[factor.above])} above`}.`}
            </p>
            <div className="grid grid-cols-2 gap-3">
              {factor.below && field(factor.below, 'Below', factor.label)}
              {field(factor.above, factor.below ? 'Above' : 'Above budget', factor.label)}
            </div>
          </fieldset>
        ))}
        <fieldset className="space-y-3">
          <legend className="text-sm font-semibold text-foreground">Strict mode</legend>
          <p className="text-caption text-muted">For a sales person who needs exact matches. Off by default; AI Review then follows the normal rules.</p>
          {STRICT.map((item) => (
            <Switch key={item.key} isSelected={strict[item.key]} isDisabled={busy}
              onChange={(next) => setStrict((current) => ({ ...current, [item.key]: next }))}>
              <Switch.Content>
                <Switch.Control><Switch.Thumb /></Switch.Control>
                <span className="text-sm font-semibold">{item.label}
                  <span className="mt-0.5 block font-normal text-muted">{item.help}</span></span>
              </Switch.Content>
            </Switch>
          ))}
        </fieldset>
        <fieldset className="space-y-2">
          <legend className="text-sm font-semibold text-foreground">Custom AI Review prompt for this sales <span className="font-normal text-muted">(optional)</span></legend>
          <TextField value={instructions} onChange={setInstructions} fullWidth isDisabled={busy} isInvalid={tried && tooLong} aria-label="Custom AI Review prompt for this sales">
            <TextArea rows={6} placeholder={'e.g. Only offer listings in the city the buyer asked for. Never offer land more than 15% larger than requested.'} />
          </TextField>
          <p className={`text-caption tabular-nums ${tooLong ? 'text-danger' : 'text-muted'}`}>
            Added automatically to every AI Review of this sales number’s pairs, after a run’s Additional instructions. {instructions.trim().length}/{MAX_INSTRUCTIONS} characters.
          </p>
        </fieldset>
        {filled && (
          <Button size="sm" variant="tertiary" isDisabled={busy}
            onPress={() => {
              setText(Object.fromEntries(PREFERENCE_FIELDS.map((key) => [key, ''])) as Record<SalesPreferenceField, string>);
              setStrict({ strict_location: false, strict_size: false });
              setInstructions('');
            }}>
            Clear all (use company setting)
          </Button>
        )}
        {tried && tooLong && <p className="text-sm font-medium text-danger" role="alert">Keep the custom prompt to {MAX_INSTRUCTIONS} characters or fewer.</p>}
        {tried && problem && <p className="text-sm font-medium text-danger" role="alert">Use a percentage from 0 to 100, or leave the field empty.</p>}
        {wider.length > 0 && company && (
          <Notice status="warning" title="Wider than the company setting">
            Matching still finds pairs with the company setting ({wider.map((key) => SHORT[key] + pct(company[key])).join(', ')}), so AI Review never sees pairs beyond it.
            To review pairs that far out, widen the company’s Warm allowance in Settings → Matching.
          </Notice>
        )}
        <p className="text-caption text-muted">When the buyer’s sales and the listing’s sales both have a preference, the buyer’s sales counts.</p>
      </Modal.Body>
      <Modal.Footer>
        <Button slot="close" variant="tertiary" isDisabled={busy}>Cancel</Button>
        <Button type="submit" isPending={busy}>Save preference</Button>
      </Modal.Footer>
    </form>
  );
}
